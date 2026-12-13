"""Offline Phase 3 evaluation of recorded microstructure telemetry (no network, no credentials).

Reads closed ``data/microstructure/*.jsonl.gz`` partitions, evaluates the pre-registered
filters (OBI>0, microprice>0, CVD60>0, all three) against the unfiltered baseline on the
forward 5-minute long return, and writes a report that ``scripts/microstructure_replay.py``
consumes. Only ``--event-source candidate`` can ever set ``gate_passed=true``; the
``periodic`` source is exploratory and always reports ``gate_passed=false``.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import json
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from statistics import fmean

EMBARGO_MS = 15 * 60_000
HORIZON_MS = 5 * 60_000
MAX_HORIZON_LAG_MS = 15_000
MIN_DAYS = 30
MIN_EVENTS = 300
CORE_SYMBOLS = ("BTCUSDT", "SOLUSDT", "XRPUSDT")
FEE_BPS = 10.0
VARIANTS = {
    "B0": lambda s: True,
    "M1": lambda s: s["obi"] is not None and s["obi"] > 0,
    "M2": lambda s: s["microprice_delta_bps"] is not None and s["microprice_delta_bps"] > 0,
    "M3": lambda s: bool(s["cvd_60s_valid"]) and (s["cvd_60s_imbalance"] or 0) > 0,
}
VARIANTS["M4"] = lambda s: all(VARIANTS[k](s) for k in ("M1", "M2", "M3"))


def _ms(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp).timestamp() * 1000)


def load_samples(directory: Path) -> dict[str, list[dict[str, Any]]]:
    """Load every partition; a corrupt/truncated gzip raises (never silently skipped)."""
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(directory.glob("*.jsonl.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                if row.get("schema_version") != 1:
                    raise ValueError(f"{path.name}: unsupported schema_version")
                row["t_ms"] = _ms(row["receipt_time_utc"])
                by_symbol.setdefault(row["symbol"], []).append(row)
    for rows in by_symbol.values():
        rows.sort(key=lambda r: r["t_ms"])
    return by_symbol


def build_events(rows: list[dict[str, Any]], source: str) -> tuple[list[dict[str, Any]], int]:
    """Events spaced >=15 min with a valid forward 5-minute mid; returns (events, invalid)."""
    periodic = [r for r in rows if r["sample_type"] == "periodic"]
    p_times = [r["t_ms"] for r in periodic]
    pool = [r for r in rows if r["sample_type"] == ("candidate" if source == "candidate" else "periodic")]
    events: list[dict[str, Any]] = []
    invalid = 0
    last = -EMBARGO_MS
    for row in pool:
        if row["t_ms"] - last < EMBARGO_MS:
            continue
        i = bisect.bisect_left(p_times, row["t_ms"] + HORIZON_MS)
        fresh = (
            row["orderbook_valid"]
            and not row["depth_stale"]
            and row["mid"]
            and i < len(p_times)
            and p_times[i] - (row["t_ms"] + HORIZON_MS) <= MAX_HORIZON_LAG_MS
            and periodic[i]["orderbook_valid"]
        )
        if not fresh:
            invalid += 1
            continue
        last = row["t_ms"]
        events.append({**row, "fwd_bps": 1e4 * (periodic[i]["mid"] / row["mid"] - 1)})
    return events, invalid


def block_bootstrap_ci(values: list[float], seed: int, block: int = 4, n: int = 2000) -> list[float]:
    arr = list(values)
    if len(arr) < block:
        return [float("nan"), float("nan")]
    rng = random.Random(seed)
    starts = len(arr) - block + 1
    k = -(-len(arr) // block)
    means = sorted(
        fmean([v for s in (rng.randrange(starts) for _ in range(k)) for v in arr[s : s + block]])
        for _ in range(n)
    )
    return [means[int(0.025 * n)], means[int(0.975 * n) - 1]]


def evaluate(by_symbol: dict[str, list[dict[str, Any]]], source: str, slippage_bps: float = 5.0) -> dict[str, Any]:
    cost = 2 * (FEE_BPS + slippage_bps)
    all_t = [r["t_ms"] for rows in by_symbol.values() for r in rows]
    start, end = (min(all_t), max(all_t)) if all_t else (0, 0)
    span = start + (end - start) * 0.8  # holdout starts at 80% (60/20 train+val, embargoed)
    report: dict[str, Any] = {
        "source": source, "slippage_bps": slippage_bps, "fee_bps_per_side": FEE_BPS,
        "data_start_ms": start, "data_end_ms": end, "days": (end - start) / 86_400_000,
        "symbols": {},
    }
    positive = 0
    for symbol in CORE_SYMBOLS:
        events, invalid = build_events(by_symbol.get(symbol, []), source)
        hold = [e for e in events if e["t_ms"] >= span + EMBARGO_MS]
        res: dict[str, Any] = {"events_total": len(events), "events_invalid": invalid, "holdout_events": len(hold)}
        for name, rule in VARIANTS.items():
            net = [e["fwd_bps"] - cost for e in hold if rule(e)]
            res[name] = {
                "n": len(net),
                "mean_net_bps": fmean(net) if net else None,
                "ci95": block_bootstrap_ci(net, seed=sum(map(ord, symbol + name))),
            }
        base = res["B0"]["mean_net_bps"]
        res["passing"] = [
            name for name in ("M1", "M2", "M3", "M4")
            if res[name]["mean_net_bps"] is not None and res[name]["mean_net_bps"] > 0
            and res[name]["ci95"][0] > 0
            and base is not None and res[name]["mean_net_bps"] - base >= 0.10 * abs(base)
        ]
        positive += bool(res["passing"])
        report["symbols"][symbol] = res
    events_ok = sum(s["holdout_events"] for s in report["symbols"].values())
    report["total_events"] = sum(s["events_total"] for s in report["symbols"].values())
    report["gate_passed"] = bool(
        source == "candidate" and report["days"] >= MIN_DAYS
        and report["total_events"] >= MIN_EVENTS and events_ok > 0 and positive >= 2
    )
    report["gate_notes"] = [] if source == "candidate" else [
        "periodic source is exploratory: gate_passed is forced to false"
    ]
    if report["days"] < MIN_DAYS:
        report["gate_notes"].append(f"need >= {MIN_DAYS} days of data, have {report['days']:.2f}")
    if report["total_events"] < MIN_EVENTS:
        report["gate_notes"].append(f"need >= {MIN_EVENTS} events, have {report['total_events']}")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-directory", type=Path, default=Path("data/microstructure"))
    parser.add_argument("--event-source", choices=("candidate", "periodic"), default="candidate")
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--output", type=Path, default=Path("data/phase3_report.json"))
    args = parser.parse_args(argv)
    report = evaluate(load_samples(args.data_directory), args.event_source, args.slippage_bps)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"gate_passed={report['gate_passed']} days={report['days']:.2f} events={report['total_events']}")
    for note in report["gate_notes"]:
        print(f"- {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
