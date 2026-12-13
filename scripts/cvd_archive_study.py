"""CVD-only (M3) event study from the public Binance Spot aggTrades archive (no credentials).

Events are every 15 minutes on a UTC grid. CVD60 imbalance uses trades in (t-60s, t]; the
outcome is the forward 5-minute long return from the last trade price at t to the last trade
price at t+5m. Costs, split and decision rules mirror ``microstructure_phase3_report``.
Exploratory single-feature evidence only: it can never open the Phase 3 gate (OBI and
microprice have no historical archive).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import urllib.request
import zipfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import fmean

from scripts.microstructure_phase3_report import (
    CORE_SYMBOLS, EMBARGO_MS, FEE_BPS, block_bootstrap_ci,
)

URL = "https://data.binance.vision/data/spot/daily/aggTrades/{s}/{s}-aggTrades-{d}.zip"
STEP_MS = 15 * 60_000
HORIZON_MS = 5 * 60_000
WINDOW_MS = 60_000


def day_events(symbol: str, day: date) -> list[tuple[int, float, float]]:
    """(t_ms, cvd60_imbalance, fwd_bps) per valid 15-minute grid point of one UTC day."""
    with urllib.request.urlopen(URL.format(s=symbol, d=day.isoformat()), timeout=120) as resp:
        blob = resp.read()
    day0 = int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)
    grid = [day0 + k * STEP_MS for k in range(96)]
    buy, tot = [0.0] * 96, [0.0] * 96
    p0: list[float | None] = [None] * 96
    p5: list[float | None] = [None] * 96
    i = j = 0
    last: float | None = None
    with zipfile.ZipFile(io.BytesIO(blob)) as zf, zf.open(zf.namelist()[0]) as raw:
        for row in csv.reader(io.TextIOWrapper(raw)):
            ts = int(row[5])
            if ts > 10**14:  # microsecond timestamps in newer archives
                ts //= 1000
            while i < 96 and ts > grid[i]:
                p0[i] = last
                i += 1
            while j < 96 and ts > grid[j] + HORIZON_MS:
                p5[j] = last
                j += 1
            price = float(row[1])
            if i < 96 and grid[i] - ts < WINDOW_MS:
                notional = price * float(row[2])
                tot[i] += notional
                # is_buyer_maker=True means aggressor sold
                buy[i] += -notional if row[6] == "True" else notional
            last = price
    out = []
    for k in range(96):
        if p0[k] and p5[k] and tot[k] > 0:
            out.append((grid[k], buy[k] / tot[k], 1e4 * (p5[k] / p0[k] - 1)))
    return out


def symbol_events(args: tuple[str, list[date]]) -> tuple[str, list[tuple[int, float, float]]]:
    symbol, days = args
    events: list[tuple[int, float, float]] = []
    for day in days:
        events.extend(day_events(symbol, day))
    return symbol, events


def evaluate(events_by_symbol: dict[str, list[tuple[int, float, float]]], slippage_bps: float) -> dict:
    cost = 2 * (FEE_BPS + slippage_bps)
    report: dict = {"feature": "cvd_60s_imbalance>0", "slippage_bps": slippage_bps, "symbols": {}}
    pooled_b: list[float] = []
    pooled_m: list[float] = []
    for symbol, events in events_by_symbol.items():
        events.sort()
        start, end = events[0][0], events[-1][0]
        cut = start + 0.8 * (end - start) + EMBARGO_MS  # holdout = final 20% after embargo
        hold = [e for e in events if e[0] >= cut]
        base = [e[2] - cost for e in hold]
        filt = [e[2] - cost for e in hold if e[1] > 0]
        pooled_b += base
        pooled_m += filt
        report["symbols"][symbol] = _row(len(events), base, filt, symbol)
    report["pooled"] = _row(sum(len(v) for v in events_by_symbol.values()), pooled_b, pooled_m, "pooled")
    wins = sum(1 for s in report["symbols"].values() if s["passes"])
    report["gate_like_passed"] = bool(wins >= 2 and report["pooled"]["passes"])
    report["note"] = "exploratory CVD-only; does not satisfy or open the Phase 3 gate"
    return report


def _row(total: int, base: list[float], filt: list[float], seed_key: str) -> dict:
    row = {"events_total": total, "holdout_baseline_n": len(base), "holdout_filtered_n": len(filt)}
    if not base or not filt:
        return {**row, "passes": False}
    mb, mf = fmean(base), fmean(filt)
    ci = block_bootstrap_ci(filt, seed=sum(map(ord, seed_key)))
    row.update(
        baseline_mean_net_bps=mb, filtered_mean_net_bps=mf, filtered_ci95=ci,
        passes=bool(mf > 0 and ci[0] > 0 and mf - mb >= 0.10 * abs(mb)),
    )
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--end", type=date.fromisoformat, default=date.today() - timedelta(days=3))
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--output", type=Path, default=Path("data/cvd_archive_report.json"))
    args = parser.parse_args(argv)
    days = [args.end - timedelta(days=n) for n in range(args.days - 1, -1, -1)]
    with ProcessPoolExecutor(max_workers=len(CORE_SYMBOLS)) as pool:
        events = dict(pool.map(symbol_events, [(s, days) for s in CORE_SYMBOLS]))
    report = evaluate(events, args.slippage_bps)
    report.update(start=days[0].isoformat(), end=days[-1].isoformat())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
