"""Pre-registered daily trend/momentum candidates (public klines only, no credentials).

Candidates, costs, holdout start and pass criteria are fixed in
docs/STRATEGY_COMPARISON.md and were committed before this script saw any data.
Nothing here is fitted or tuned. Weights decided at close[t] are filled at open[t+1].

    python -m scripts.candidate_research [--section candidates|screen|baseline|all]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from statistics import fmean, pstdev
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core import history_store
from core.history_store import HistoricalKlineStore, interval_to_ms
from scripts import strategy_research as sr
from strategy.validation import deflated_sharpe_ratio

DAY_MS = 86_400_000
CANDIDATES = ("tsmom_30", "sma_20_100", "tsmom_30_voltgt", "xs_mom_weekly")
BENCHMARK = "buy_hold"
NUM_TRIALS = 10  # 6 from the earlier 1d/4h screen + 4 candidates here
WARMUP = 101  # bars a symbol needs before any candidate (or the benchmark) may hold it
FEE_BPS = 10.0
SLIPPAGE_BPS = (5.0, 15.0)  # base, stress


def _ms(date: str) -> int:
    return int(datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp() * 1000)


DATA_START = _ms("2018-01-01")
DATA_END = _ms("2026-12-24") - 1  # last closed daily bar is 2026-12-23
HOLDOUT_START = _ms("2024-01-01")
RECORD_END = _ms("2026-12-13") - 1  # date of the earlier recorded results


def target_weights(name: str, closes: dict[str, list[float]], day: int, prev: dict[str, float]) -> dict[str, float]:
    """Weights from closes up to and including the decision day (closes are per symbol, trailing)."""
    live = {s: c for s, c in closes.items() if len(c) >= WARMUP}
    if not live:
        return {}
    share = 1.0 / len(live)
    if name == BENCHMARK:
        return {s: share for s in live}
    if name == "sma_20_100":
        return {s: share for s, c in live.items() if fmean(c[-20:]) > fmean(c[-100:])}
    momentum = {s: c[-1] / c[-31] - 1.0 for s, c in live.items()}
    if name == "tsmom_30":
        return {s: share for s, m in momentum.items() if m > 0}
    if name == "tsmom_30_voltgt":
        out = {}
        for s, c in live.items():
            if momentum[s] <= 0:
                continue
            vol = pstdev([c[i] / c[i - 1] - 1.0 for i in range(len(c) - 30, len(c))]) * math.sqrt(365)
            out[s] = share * min(1.0, 0.60 / vol) if vol > 0 else share
        return out
    if name == "xs_mom_weekly":
        if day % 7 != 0:
            return prev
        best = max(momentum, key=momentum.__getitem__)
        return {best: 1.0} if momentum[best] > 0 else {}
    raise ValueError(f"unknown candidate: {name}")


def simulate(name: str, data: dict[str, list[dict[str, Any]]], cost_per_side: float) -> list[dict[str, Any]]:
    """Daily net portfolio returns. Intraday weight drift is ignored (rebalanced to target)."""
    bars = {s: {int(c["open_time"]): c for c in rows} for s, rows in data.items()}
    days = sorted({t for b in bars.values() for t in b})
    closes: dict[str, list[float]] = {s: [] for s in data}
    prev: dict[str, float] = {}
    out: list[dict[str, Any]] = []
    for i, t in enumerate(days[:-2]):
        for s, b in bars.items():
            if t in b:
                closes[s].append(float(b[t]["close"]))
        nxt, after = days[i + 1], days[i + 2]
        tradable = {s: closes[s][-150:] for s, b in bars.items() if t in b and nxt in b and after in b}
        weights = target_weights(name, tradable, t // DAY_MS, prev)
        turnover = sum(abs(weights.get(s, 0.0) - prev.get(s, 0.0)) for s in data)
        gross = sum(w * (float(bars[s][after]["open"]) / float(bars[s][nxt]["open"]) - 1.0) for s, w in weights.items())
        out.append(
            {
                "t": nxt,
                "ret": gross - turnover * cost_per_side,
                "entries": sum(1 for s, w in weights.items() if w > 0 and prev.get(s, 0.0) <= 0),
                "exposure": sum(weights.values()),
            }
        )
        prev = weights
    return out


def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    rets = [r["ret"] for r in rows]
    if len(rets) < 3:
        return {"days": len(rets)}
    equity = peak = 1.0
    max_dd = 0.0
    for r in rets:
        equity *= 1.0 + r
        peak = max(peak, equity)
        max_dd = max(max_dd, 1.0 - equity / peak)
    std = pstdev(rets)
    return {
        "days": len(rets),
        "total_return": equity - 1.0,
        "cagr": equity ** (365.0 / len(rets)) - 1.0 if equity > 0 else -1.0,
        "sharpe": fmean(rets) / std * math.sqrt(365) if std > 0 else 0.0,
        "max_drawdown": max_dd,
        "entries": sum(r["entries"] for r in rows),
        "avg_exposure": fmean(r["exposure"] for r in rows),
    }


def evaluate_candidates(data: dict[str, list[dict[str, Any]]], holdout_start: int = HOLDOUT_START) -> dict[str, Any]:
    base, stress = ((FEE_BPS + s) / 1e4 for s in SLIPPAGE_BPS)
    report: dict[str, Any] = {}
    bench: dict[str, Any] = {}
    for name in (BENCHMARK, *CANDIDATES):
        rows = simulate(name, data, base)
        hold = [r for r in rows if r["t"] >= holdout_start]
        stressed = [r for r in simulate(name, data, stress) if r["t"] >= holdout_start]
        years: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            years.setdefault(datetime.fromtimestamp(r["t"] / 1000, timezone.utc).year, []).append(r)
        row: dict[str, Any] = {
            "development": metrics([r for r in rows if r["t"] < holdout_start]),
            "holdout": metrics(hold),
            "holdout_stress": metrics(stressed),
            "years": {y: metrics(v) for y, v in sorted(years.items())},
            "dsr": deflated_sharpe_ratio([r["ret"] for r in hold], num_trials=NUM_TRIALS),
        }
        if name == BENCHMARK:
            bench = row["holdout"]
        else:
            row["checks"] = gate(row, bench)
            row["passed"] = all(row["checks"].values())
        report[name] = row
    return report


def gate(row: dict[str, Any], bench: dict[str, Any]) -> dict[str, bool]:
    hold, stress = row["holdout"], row["holdout_stress"]
    positive_years = sum(
        1 for y, m in row["years"].items() if y >= 2024 and m.get("total_return", 0.0) > 0
    )
    return {
        "net_profit": hold.get("total_return", 0.0) > 0,
        "dsr_090": row["dsr"]["dsr_probability"] >= 0.90,
        "beats_buy_hold_sharpe": hold.get("sharpe", 0.0) > bench.get("sharpe", 0.0),
        "smaller_drawdown": hold.get("max_drawdown", 1.0) < bench.get("max_drawdown", 0.0),
        "survives_stress": stress.get("total_return", 0.0) > 0,
        "positive_years_2_of_3": positive_years >= 2,
        "entries_30": hold.get("entries", 0) >= 30,
    }


def load(store: HistoricalKlineStore, symbol: str, interval: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    store.sync_from_binance(symbol, interval, start_ms=start_ms, end_ms=end_ms)
    rows = store.load_klines(symbol, interval, start_ms=start_ms, end_ms=end_ms)
    if not rows:
        raise SystemExit(f"No {interval} klines for {symbol}; refusing to report on empty data")
    return rows


def run_screen(store: HistoricalKlineStore) -> dict[str, Any]:
    """Re-run of the earlier strategy_research screen, cut off at its recorded date."""
    out = {}
    for interval in ("1d", "4h"):
        start = RECORD_END - 2500 * DAY_MS
        data = {s: load(store, s, interval, start, RECORD_END) for s in sr.SYMBOLS}
        out[interval] = sr.evaluate(data)
    return out


def run_baseline(store: HistoricalKlineStore, config_path: str, intervals: list[str]) -> dict[str, Any]:
    """Replay the built-in momentum scanner (bar-close approximation) as previously evaluated."""
    from core.config import load_config
    from scripts.backtest import run_backtest
    from strategy.validation import evaluate_validation_gate, run_walk_forward_optimization

    config = load_config(config_path, env_path=None)
    fee, slip = Decimal("0.001"), Decimal("5")
    start = RECORD_END - 730 * DAY_MS
    out: dict[str, Any] = {}
    for interval in intervals:
        htf_interval = config.strategy.mtf_kline_interval
        for symbol in sr.SYMBOLS:
            candles = load(store, symbol, interval, start, RECORD_END)
            htf = None
            if config.strategy.enable_mtf_regime and htf_interval != interval:
                warmup = config.strategy.mtf_ema_period * interval_to_ms(htf_interval)
                htf = load(store, symbol, htf_interval, start - warmup, RECORD_END)
            kwargs: dict[str, Any] = {
                "symbol": symbol,
                "htf_candles": htf,
                "fee_rate": fee,
                "slippage_bps": slip,
                "simulate_grid_tp": bool(config.risk.grid_tp_enabled),
            }
            res = run_backtest(candles, config, **kwargs)
            row = {
                k: float(res[k]) if res[k] is not None else None
                for k in ("total_trades", "gross_pnl", "net_pnl", "profit_factor", "expectancy", "max_drawdown_pct")
            }
            if interval != "5m":  # 9-combo WFO on 210k bars is too slow to be worth it
                wfo = run_walk_forward_optimization(
                    candles, config, n_windows=4, embargo_ms=5 * interval_to_ms(interval), **kwargs
                )
                row["wfo"] = {"oos": wfo["stitched_summary"], "dsr": wfo["dsr"], "gate": evaluate_validation_gate(wfo)}
            out[f"{symbol}_{interval}"] = row
            print(symbol, interval, json.dumps(row, default=str), flush=True)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--section", choices=("candidates", "screen", "baseline", "all"), default="all")
    parser.add_argument("--config", default=str(_ROOT / "config" / "config.example.yaml"))
    parser.add_argument("--baseline-intervals", default="5m,15m,1h")
    parser.add_argument("--cache-db", default="data/market_history.db")
    parser.add_argument("--output", type=Path, default=Path("data/reports/candidate_research.json"))
    args = parser.parse_args(argv)

    # Binance's market-data-only host. api.binance.com answers HTTP 451 in some regions,
    # which the shared fetcher does not fall back from.
    history_store._MAINNET_PUBLIC_KLINE_BASES = ("https://data-api.binance.vision",)

    report: dict[str, Any] = {}
    with HistoricalKlineStore(args.cache_db) as store:
        if args.section in ("candidates", "all"):
            data = {s: load(store, s, "1d", DATA_START, DATA_END) for s in sr.SYMBOLS}
            report["coverage"] = {s: [len(r), r[0]["open_time"], r[-1]["open_time"]] for s, r in data.items()}
            report["candidates"] = evaluate_candidates(data)
        if args.section in ("screen", "all"):
            report["screen"] = run_screen(store)
        if args.section in ("baseline", "all"):
            report["baseline"] = run_baseline(store, args.config, args.baseline_intervals.split(","))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
