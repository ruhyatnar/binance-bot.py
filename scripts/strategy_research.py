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
from typing import Any

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.history_store import HistoricalKlineStore, fetch_public_klines, interval_to_ms
from strategy.validation import deflated_sharpe_ratio, monte_carlo_bootstrap

SYMBOLS = ("BTCUSDT", "SOLUSDT", "XRPUSDT")
STRATEGIES = ("donchian_55_20", "ema100_trend", "rsi2_pullback")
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


def classify_regimes(
    candles: list[dict[str, Any]],
    window: int = 50,
    bull_threshold: float = 0.15,
    bear_threshold: float = -0.15,
) -> dict[int, str]:
    """Classify each bar causally using strictly trailing window return."""
    if not candles:
        return {}
    w = max(1, int(window))
    regimes: dict[int, str] = {}
    closes = [float(c["close"]) for c in candles]
    for i, candle in enumerate(candles):
        ts = int(candle["open_time"])
        if i < w:
            regimes[ts] = "chop"
            continue
        prev_close = closes[i - w]
        if prev_close <= 0.0:
            regimes[ts] = "chop"
            continue
        ret = (closes[i] / prev_close) - 1.0
        if ret >= bull_threshold:
            regimes[ts] = "bull"
        elif ret <= bear_threshold:
            regimes[ts] = "bear"
        else:
            regimes[ts] = "chop"
    return regimes


def evaluate_wfo_folds(
    trade_list: list[tuple[int, float]],
    candles: list[dict[str, Any]],
    *,
    cost: float,
    n_folds: int = 4,
    embargo_bars: int = 5,
) -> list[dict[str, Any]]:
    """Evaluate trades across chronological sequential folds with post-boundary embargo."""
    n = len(candles)
    if n < 2:
        return []
    folds = min(max(1, int(n_folds)), n)
    chunk = n // folds
    if chunk < 1:
        return []
    embargo = max(0, int(embargo_bars))
    step_ms = min(
        (
            int(candles[i]["open_time"]) - int(candles[i - 1]["open_time"])
            for i in range(1, n)
            if int(candles[i]["open_time"]) > int(candles[i - 1]["open_time"])
        ),
        default=86_400_000,
    )
    embargo_ms = embargo * step_ms
    out: list[dict[str, Any]] = []
    for k in range(folds):
        start_idx = k * chunk
        end_idx = (k + 1) * chunk if k < folds - 1 else n
        fold_start_ms = int(candles[start_idx]["open_time"])
        fold_end_ms = int(candles[end_idx - 1]["open_time"])
        applied_embargo_ms = embargo_ms if k > 0 else 0
        effective_start_ms = fold_start_ms + applied_embargo_ms
        upper_ms = int(candles[end_idx]["open_time"]) if k < folds - 1 else (fold_end_ms + max(1, step_ms))
        fold_rets = [r - cost for ts, r in trade_list if effective_start_ms <= ts < upper_ms]
        out.append(
            {
                "fold": k + 1,
                "start_ms": fold_start_ms,
                "effective_start_ms": effective_start_ms,
                "end_ms": fold_end_ms,
                "embargo_ms": applied_embargo_ms,
                "trades": len(fold_rets),
                "mean_net": round(fmean(fold_rets), 6) if fold_rets else 0.0,
                "win_rate": round(sum(r > 0 for r in fold_rets) / len(fold_rets), 4) if fold_rets else 0.0,
                "total_return": round(sum(fold_rets), 6) if fold_rets else 0.0,
            }
        )
    return out


def evaluate(
    data: dict[str, list[dict[str, Any]]],
    slippage_bps: float = 5.0,
    *,
    slippage_bps_grid: tuple[float, ...] = (5.0, 10.0, 15.0),
    n_folds: int = 4,
    embargo_bars: int = 5,
) -> dict[str, Any]:
    grid = tuple(float(x) for x in slippage_bps_grid) if slippage_bps_grid else (float(slippage_bps),)
    total_trials = len(STRATEGIES) * len(grid)
    cost = 2 * (FEE_BPS + float(slippage_bps)) / 1e4

    regimes_by_sym: dict[str, dict[int, str]] = {}
    prev_ts_by_sym: dict[str, dict[int, int]] = {}
    cut_by_sym: dict[str, float] = {}
    for sym, candles in data.items():
        if not candles:
            regimes_by_sym[sym] = {}
            prev_ts_by_sym[sym] = {}
            cut_by_sym[sym] = 0.0
            continue
        regimes_by_sym[sym] = classify_regimes(candles)
        prev_ts_by_sym[sym] = {
            int(candles[i]["open_time"]): int(candles[i - 1]["open_time"])
            for i in range(1, len(candles))
        }
        cut_by_sym[sym] = int(candles[0]["open_time"]) + 0.7 * (
            int(candles[-1]["open_time"]) - int(candles[0]["open_time"])
        )

    report: dict[str, Any] = {
        "slippage_bps": float(slippage_bps),
        "slippage_bps_grid": list(grid),
        "n_folds": max(1, int(n_folds)),
        "embargo_bars": max(0, int(embargo_bars)),
        "strategies": {},
    }
    for strat in STRATEGIES:
        per: dict[str, dict[str, Any]] = {}
        raw_trades_by_sym: dict[str, list[tuple[int, float]]] = {}
        for sym, candles in data.items():
            if not candles:
                raw_trades_by_sym[sym] = []
                per[sym] = {
                    "holdout_trades": 0,
                    "passes": False,
                    "regimes": {
                        rg: {"trades": 0, "mean_net": 0.0, "win_rate": 0.0, "total_return": 0.0}
                        for rg in ("bull", "bear", "chop")
                    },
                    "wfo_folds": [],
                    "dsr": deflated_sharpe_ratio([], num_trials=total_trials),
                    "monte_carlo": monte_carlo_bootstrap([], initial_capital=100.0, n_simulations=500),
                }
                continue
            raw_list = trades(strat, candles)
            raw_trades_by_sym[sym] = raw_list
            cut = cut_by_sym[sym]
            hold = [r - cost for ts, r in raw_list if ts >= cut]
            row: dict[str, Any] = {"holdout_trades": len(hold)}
            if hold:
                row.update(mean_net=fmean(hold), win_rate=sum(r > 0 for r in hold) / len(hold))
            if len(hold) >= 20:  # fewer holdout trades is statistically uninformative
                row["ci95"] = ci95(hold)
            row["passes"] = bool(len(hold) >= 20 and row["mean_net"] > 0 and row["ci95"][0] > 0)

            regimes = regimes_by_sym[sym]
            prev_ts = prev_ts_by_sym[sym]
            regime_buckets: dict[str, list[float]] = {"bull": [], "bear": [], "chop": []}
            for ts, r in raw_list:
                label = regimes.get(prev_ts.get(ts, ts), "chop")
                regime_buckets.setdefault(label, []).append(r - cost)
            row["regimes"] = {
                rg: {
                    "trades": len(vals),
                    "mean_net": round(fmean(vals), 6) if vals else 0.0,
                    "win_rate": round(sum(v > 0 for v in vals) / len(vals), 4) if vals else 0.0,
                    "total_return": round(sum(vals), 6) if vals else 0.0,
                }
                for rg, vals in regime_buckets.items()
            }
            row["wfo_folds"] = evaluate_wfo_folds(
                raw_list,
                candles,
                cost=cost,
                n_folds=n_folds,
                embargo_bars=embargo_bars,
            )
            row["dsr"] = deflated_sharpe_ratio(hold, num_trials=total_trials)
            row["monte_carlo"] = monte_carlo_bootstrap(
                [r * 100.0 for r in hold],
                initial_capital=100.0,
                n_simulations=500,
            )
            per[sym] = row

        friction_stress: list[dict[str, Any]] = []
        for sbps in grid:
            s_cost = 2 * (FEE_BPS + sbps) / 1e4
            s_symbols: dict[str, dict[str, Any]] = {}
            s_all_hold: list[float] = []
            for sym, candles in data.items():
                if not candles:
                    s_symbols[sym] = {
                        "holdout_trades": 0,
                        "mean_net": 0.0,
                        "win_rate": 0.0,
                        "passes": False,
                    }
                    continue
                cut = cut_by_sym[sym]
                s_hold = [r - s_cost for ts, r in raw_trades_by_sym[sym] if ts >= cut]
                s_all_hold.extend(s_hold)
                s_row: dict[str, Any] = {
                    "holdout_trades": len(s_hold),
                    "mean_net": round(fmean(s_hold), 6) if s_hold else 0.0,
                    "win_rate": round(sum(r > 0 for r in s_hold) / len(s_hold), 4) if s_hold else 0.0,
                }
                if len(s_hold) >= 20:
                    s_ci = ci95(s_hold)
                    s_row["ci95"] = s_ci
                    s_row["passes"] = bool(s_row["mean_net"] > 0 and s_ci[0] > 0)
                else:
                    s_row["passes"] = False
                s_symbols[sym] = s_row
            friction_stress.append(
                {
                    "slippage_bps": sbps,
                    "round_trip_cost_bps": round(2.0 * (FEE_BPS + sbps), 4),
                    "holdout_trades": len(s_all_hold),
                    "mean_net": round(fmean(s_all_hold), 6) if s_all_hold else 0.0,
                    "dsr": deflated_sharpe_ratio(s_all_hold, num_trials=total_trials),
                    "passed": sum(1 for r in s_symbols.values() if r["passes"]) >= 2,
                    "symbols": s_symbols,
                }
            )

        report["strategies"][strat] = {
            "symbols": per,
            "passed": sum(1 for r in per.values() if r["passes"]) >= 2,
            "friction_stress": friction_stress,
        }
    report["num_trials"] = total_trials
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=2500)
    parser.add_argument("--interval", default="1d")
    parser.add_argument("--slippage-bps", type=float, default=5.0)
    parser.add_argument("--use-cache", action="store_true", help="Load klines from local SQLite history cache")
    parser.add_argument("--cache-db", type=Path, default=Path("data/market_history.db"))
    parser.add_argument("--folds", type=int, default=4, help="Chronological WFO fold count (default: 4)")
    parser.add_argument("--embargo-bars", type=int, default=5, help="Post-boundary embargo bars per WFO fold (default: 5)")
    parser.add_argument("--output", type=Path, default=Path("data/reports/strategy_research.json"))
    args = parser.parse_args(argv)
    if args.folds < 1:
        parser.error("--folds must be >= 1")
    if args.embargo_bars < 0:
        parser.error("--embargo-bars must be >= 0")
    try:
        interval_to_ms(args.interval)
    except ValueError as exc:
        parser.error(str(exc))

    if args.use_cache:
        data: dict[str, list[dict[str, Any]]] = {}
        with HistoricalKlineStore(str(args.cache_db)) as store:
            for s in SYMBOLS:
                cov = store.get_coverage(s, args.interval)
                max_ot = cov.get("max_open_time")
                if max_ot is None:
                    data[s] = []
                else:
                    start_ms = max(0, int(max_ot) - max(1, int(args.days)) * 86_400_000)
                    data[s] = store.load_klines(s, args.interval, start_ms=start_ms, end_ms=int(max_ot))
    else:
        data = {s: fetch_public_klines(s, args.interval, args.days) for s in SYMBOLS}
    report = evaluate(data, args.slippage_bps, n_folds=args.folds, embargo_bars=args.embargo_bars)
    report["candles"] = {s: len(c) for s, c in data.items()}
    report["use_cache"] = bool(args.use_cache)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
