"""Walk-forward test of the configured scanner strategy; writes the readiness report.

Public klines only, no credentials, no orders. The configured values are tested as
they are (no parameter search), and every configured symbol must pass
``evaluate_validation_gate``.

    python -m scripts.validate_strategy [--config config/config.yaml] [--days 365]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.config import AppConfig, load_config
from core.history_store import HistoricalKlineStore, interval_to_ms
from core.validation_report import DEFAULT_REPORT_PATH, MIN_DAYS, strategy_fingerprint
from strategy.scanner import get_effective_strategy
from strategy.validation import evaluate_validation_gate, run_walk_forward_optimization

MIN_TRIALS = 10  # deflate for the strategy ideas already tried on this market
FOLDS = 4
EMBARGO_BARS = 5


def _load(store: HistoricalKlineStore, symbol: str, interval: str, start: int, end: int) -> list[dict[str, Any]]:
    store.sync_from_binance(symbol, interval, start_ms=start, end_ms=end)
    return store.load_klines(symbol, interval, start_ms=start, end_ms=end)


def build_report(
    config: AppConfig,
    store: HistoricalKlineStore,
    days: int,
    *,
    slippage_bps: float = 5.0,
    dsr_trials: int = MIN_TRIALS,
    end_ms: int | None = None,
) -> dict[str, Any]:
    end = end_ms if end_ms is not None else int(time.time() * 1000)
    start = end - days * 86_400_000
    fee = Decimal(str(max(0.1, float(config.risk.estimated_fee_rate_pct)))) / Decimal("100")
    symbols: dict[str, Any] = {}
    for symbol in sorted({s.upper() for s in config.exchange.symbols}):
        strat = get_effective_strategy(config.strategy, symbol)
        interval = strat.kline_interval
        candles = _load(store, symbol, interval, start, end)
        # Require the history to really span the window, not just a recent slice.
        if not candles or int(candles[-1]["open_time"]) - int(candles[0]["open_time"]) < 0.95 * (end - start):
            symbols[symbol] = {"gate": {"passed": False, "reasons": ["not enough price history"]}}
            continue
        htf = None
        if strat.enable_mtf_regime and strat.mtf_kline_interval != interval:
            warmup = strat.mtf_ema_period * interval_to_ms(strat.mtf_kline_interval)
            htf = _load(store, symbol, strat.mtf_kline_interval, start - warmup, end)
        wfo = run_walk_forward_optimization(
            candles,
            config,
            param_grid=[{}],
            n_windows=FOLDS,
            symbol=symbol,
            htf_candles=htf,
            fee_rate=fee,
            slippage_bps=Decimal(str(max(5.0, slippage_bps))),
            simulate_grid_tp=bool(config.risk.grid_tp_enabled),
            simulate_limit_entry=str(config.risk.entry_order_type).upper() != "MARKET",
            dsr_num_trials=max(MIN_TRIALS, dsr_trials),
            embargo_ms=EMBARGO_BARS * interval_to_ms(interval),
        )
        symbols[symbol] = {
            "gate": evaluate_validation_gate(wfo),
            "out_of_sample": wfo.get("stitched_summary"),
            "dsr": wfo.get("dsr"),
        }
    return {
        "generated_at": datetime.fromtimestamp(end / 1000, timezone.utc).isoformat(),
        "fingerprint": strategy_fingerprint(config),
        "days": days,
        "passed": bool(symbols) and all(r["gate"]["passed"] for r in symbols.values()),
        "symbols": symbols,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/config.yaml")
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--slippage-bps", type=float, default=5.0, help="per side, minimum 5")
    parser.add_argument("--dsr-trials", type=int, default=MIN_TRIALS, help="ideas tried so far, minimum 10")
    parser.add_argument("--cache-db", default="data/market_history.db")
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT_PATH)
    args = parser.parse_args(argv)
    if args.days < MIN_DAYS:
        parser.error(f"--days must be >= {MIN_DAYS}")

    config = load_config(args.config)
    with HistoricalKlineStore(args.cache_db) as store:
        report = build_report(
            config, store, args.days, slippage_bps=args.slippage_bps, dsr_trials=args.dsr_trials
        )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    for symbol, row in report["symbols"].items():
        print(symbol, "PASS" if row["gate"]["passed"] else "FAIL", "; ".join(row["gate"]["reasons"]))
    print(f"{'PASSED' if report['passed'] else 'FAILED'}: report written to {args.output}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
