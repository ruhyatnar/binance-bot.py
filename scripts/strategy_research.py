"""Pre-registered long-only daily strategy screen (public klines, no credentials).

Three fixed-parameter strategies (no tuning) are evaluated per symbol with fee 0.1%/side
plus slippage. Signals use closed bars and fill at the next open. The last 30% of each
series is the out-of-sample holdout; the verdict uses holdout trades only.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from statistics import fmean

from core.history_store import fetch_public_klines

SYMBOLS = ("BTCUSDT", "SOLUSDT", "XRPUSDT")
FEE_BPS = 10.0


def _sma(x: list[float], n: int, i: int) -> float:
    return fmean(x[i - n + 1 : i + 1])


def _ema(x: list[float], n: int) -> list[float]:
    k, out = 2 / (n + 1), [x[0]]
    for v in x[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def _rsi2(c: list[float]) -> list[float | None]:
    out: list[float | None] = [None] * len(c)
    g = l = None
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        up, dn = max(d, 0.0), max(-d, 0.0)
        g = up if g is None else (g + up) / 2
        l = dn if l is None else (l + dn) / 2
        out[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def trades(strategy: str, candles: list[dict]) -> list[tuple[int, float]]:
    """Return (entry_open_time_ms, gross_return) for each completed long trade."""
    if not candles:
        return []
    o = [float(c["open"]) for c in candles]
    h = [float(c["high"]) for c in candles]
    lo = [float(c["low"]) for c in candles]
    cl = [float(c["close"]) for c in candles]
    t = [int(c["open_time"]) for c in candles]
    ema100 = _ema(cl, 100)
    rsi = _rsi2(cl)
    out: list[tuple[int, float]] = []
    entry: float | None = None
    entry_t = held = 0
    for i in range(200, len(cl) - 1):
        if entry is None:
            if strategy == "donchian_55_20":
                sig = cl[i] > max(h[i - 55 : i])
            elif strategy == "ema100_trend":
                sig = cl[i] > ema100[i] and cl[i - 1] <= ema100[i - 1]
            else:  # rsi2_pullback
                sig = rsi[i] is not None and rsi[i] < 10 and cl[i] > _sma(cl, 200, i)
            if sig:
                entry, entry_t, held = o[i + 1], t[i + 1], 0
        else:
            held += 1
            if strategy == "donchian_55_20":
                ex = cl[i] < min(lo[i - 20 : i])
            elif strategy == "ema100_trend":
                ex = cl[i] < ema100[i]
            else:
                ex = (rsi[i] or 0) > 65 or held >= 10
            if ex:
                out.append((entry_t, o[i + 1] / entry - 1))
                entry = None
    return out


def ci95(values: list[float], n: int = 2000) -> list[float]:
    rng = random.Random(7)
    means = sorted(fmean(rng.choices(values, k=len(values))) for _ in range(n))
    return [means[int(0.025 * n)], means[int(0.975 * n) - 1]]


def evaluate(data: dict[str, list[dict]], slippage_bps: float = 5.0) -> dict:
    cost = 2 * (FEE_BPS + slippage_bps) / 1e4
    report: dict = {"slippage_bps": slippage_bps, "strategies": {}}
    for strat in ("donchian_55_20", "ema100_trend", "rsi2_pullback"):
        per: dict = {}
        for sym, candles in data.items():
            if not candles:
                per[sym] = {"holdout_trades": 0, "passes": False}
                continue
            cut = int(candles[0]["open_time"]) + 0.7 * (int(candles[-1]["open_time"]) - int(candles[0]["open_time"]))
            hold = [r - cost for ts, r in trades(strat, candles) if ts >= cut]
            row = {"holdout_trades": len(hold)}
            if hold:
                row.update(mean_net=fmean(hold), win_rate=sum(r > 0 for r in hold) / len(hold))
            if len(hold) >= 20:  # fewer holdout trades is statistically uninformative
                row["ci95"] = ci95(hold)
            row["passes"] = bool(len(hold) >= 20 and row["mean_net"] > 0 and row["ci95"][0] > 0)
            per[sym] = row
        report["strategies"][strat] = {
            "symbols": per,
            "passed": sum(1 for r in per.values() if r["passes"]) >= 2,
        }
    report["num_trials"] = 3
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=2500)
    parser.add_argument("--interval", default="1d")
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--output", type=Path, default=Path("data/reports/strategy_research.json"))
    args = parser.parse_args(argv)
    data = {s: fetch_public_klines(s, args.interval, args.days) for s in SYMBOLS}
    report = evaluate(data, args.slippage_bps)
    report["candles"] = {s: len(c) for s, c in data.items()}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
