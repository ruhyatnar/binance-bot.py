"""CLI entrypoint for offline ML research workflows (WP2: build-dataset; WP3: train, evaluate)."""

from __future__ import annotations

import argparse
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any, Callable, Sequence

from core.history_store import HistoricalKlineStore, interval_to_ms
from ml.dataset import build_dataset_from_store, save_dataset
from ml.features import LabelConfig, require_ml_libs


def _load_dataset(dataset_path: str, report_path: str | None) -> tuple[Any, dict[str, Any]]:
    _, pd = require_ml_libs()
    path = Path(dataset_path)
    if path.suffix == ".parquet":
        df = pd.read_parquet(path)
    else:
        df = pd.read_csv(path)
    rp = Path(report_path) if report_path else Path(str(path) + ".report.json")
    report = json.loads(rp.read_text(encoding="utf-8"))
    return df, report


def _cmd_build_dataset(args: argparse.Namespace) -> int:
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    label_cfg = LabelConfig(
        horizon_bars=args.horizon,
        fee_bps_per_side=args.fee_bps,
        slippage_bps_per_side=args.slippage_bps,
        spread_bps=args.spread_bps,
        neutral_threshold_bps=args.neutral_threshold_bps,
        label_mode=args.label_mode,
    )
    with closing(HistoricalKlineStore(args.db_path)) as store:
        df, report = build_dataset_from_store(
            store,
            symbols=symbols,
            timeframe=args.timeframe,
            label_config=label_cfg,
            include_btc_context=bool(args.include_btc_context),
            start_ms=args.start_ms,
            end_ms=args.end_ms,
            as_of_ms=args.as_of_ms,
            drop_unlabeled=not bool(args.keep_unlabeled),
        )
    saved = save_dataset(df, report, args.output, file_format=args.format)
    summary = {
        "data_path": saved["data_path"],
        "report_path": saved["report_path"],
        "format": saved["format"],
        "parquet_fallback_to_csv": saved["parquet_fallback_to_csv"],
        "total_rows": report["total_rows"],
        "dataset_sha256": report["dataset_sha256"],
        "feature_schema_version": report["feature_schema_version"],
        "class_counts": report["class_counts"],
    }
    print(json.dumps(summary, indent=2))
    return 0


def _strategy_baseline(
    db_path: str, config_path: str, timeframe: str, label_config: dict[str, Any]
) -> Callable[[Any], float]:
    """Replay the built-in scanner over a row set's time span, per 100 of capital per trade."""
    from core.config import load_config
    from scripts.backtest import run_backtest

    config = load_config(config_path, env_path=None)
    iv_ms = interval_to_ms(timeframe)
    htf_interval = config.strategy.mtf_kline_interval

    def replay(rows: Any) -> float:
        total = 0.0
        with closing(HistoricalKlineStore(db_path)) as store:
            for symbol, part in rows.groupby("symbol"):
                start, end = int(part["open_time"].min()), int(part["close_time"].max())
                warmup = config.strategy.kline_limit * iv_ms
                candles = store.load_klines(str(symbol), timeframe, start_ms=start - warmup, end_ms=end)
                if not candles:
                    raise ValueError(f"No {timeframe} klines for {symbol} in {db_path}")
                htf = None
                if config.strategy.enable_mtf_regime and htf_interval != timeframe:
                    htf_start = start - config.strategy.mtf_ema_period * interval_to_ms(htf_interval)
                    htf = store.load_klines(str(symbol), htf_interval, start_ms=htf_start, end_ms=end)
                result = run_backtest(
                    candles,
                    config,
                    symbol=str(symbol),
                    htf_candles=htf,
                    fee_rate=Decimal(str(label_config["fee_bps_per_side"])) / Decimal(10000),
                    slippage_bps=Decimal(str(label_config["slippage_bps_per_side"])),
                    simulate_grid_tp=bool(config.risk.grid_tp_enabled),
                    entry_start_ts_ms=start,
                )
                total += float(result["net_pnl"]) / float(config.risk.order_quote_usdt) * 100.0
        return total

    return replay


def _cmd_train(args: argparse.Namespace) -> int:
    from ml.train import save_model_artifact, train_and_evaluate

    df, report = _load_dataset(args.dataset, args.report)
    model_names = [m.strip() for m in args.models.split(",") if m.strip()]
    class_weight = None if args.class_weight == "none" else args.class_weight
    eval_res = train_and_evaluate(
        df,
        report,
        model_names=model_names,
        n_folds=args.folds,
        holdout_ratio=args.holdout_ratio,
        embargo_bars=args.embargo_bars,
        min_prob_up=args.min_prob_up,
        min_prob_margin=args.min_prob_margin,
        seed=args.seed,
        calibrate=not bool(args.no_calibrate),
        class_weight=class_weight,
        prior_trials=args.prior_trials,
        strategy_baseline=(
            _strategy_baseline(args.baseline_db, args.baseline_config, report["timeframe"], report["label_config"])
            if args.baseline_db
            else None
        ),
    )
    saved = save_model_artifact(
        eval_res,
        models_root=args.models_root,
        model_id=args.model_id,
        model_version=args.model_version,
    )
    print(
        json.dumps(
            {
                "selected_model": eval_res["selected_model"],
                "selected_status": eval_res["selected_status"],
                "prior_trials": eval_res["prior_trials"],
                "num_trials": eval_res["num_trials"],
                "class_weight": eval_res["class_weight"],
                "model_dir": saved["model_dir"],
                "artifact_sha256": saved["artifact_sha256"],
                "candidates": {
                    k: {
                        "status": v["status"],
                        "validation_net_pnl": v["validation_trading"]["net_pnl"],
                        "holdout_net_pnl": v["holdout_trading"]["net_pnl"],
                        "gate_passed": v["validation_gate"]["passed"],
                    }
                    for k, v in eval_res["candidates"].items()
                },
            },
            indent=2,
        )
    )
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    from ml.train import evaluate_saved_model

    df, report = _load_dataset(args.dataset, args.report)
    out = evaluate_saved_model(
        args.model_dir,
        df,
        report,
        min_prob_up=args.min_prob_up,
        min_prob_margin=args.min_prob_margin,
    )
    if args.output:
        Path(args.output).write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(out, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/ml_train.py",
        description="Offline ML Decision Engine CLI (never executes trades or activates models).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build-dataset", help="Build reproducible feature/label dataset from HistoricalKlineStore.")
    p_build.add_argument("--db-path", default="data/market_history.db")
    p_build.add_argument("--symbols", default="BTCUSDT,SOLUSDT,XRPUSDT")
    p_build.add_argument("--timeframe", default="15m")
    p_build.add_argument("--horizon", type=int, default=4)
    p_build.add_argument("--fee-bps", type=float, default=10.0)
    p_build.add_argument("--slippage-bps", type=float, default=5.0)
    p_build.add_argument("--spread-bps", type=float, default=0.0)
    p_build.add_argument("--neutral-threshold-bps", type=float, default=20.0)
    p_build.add_argument("--label-mode", choices=("three_class", "binary"), default="three_class")
    p_build.add_argument("--include-btc-context", action="store_true")
    p_build.add_argument("--start-ms", type=int, default=None)
    p_build.add_argument("--end-ms", type=int, default=None)
    p_build.add_argument("--as-of-ms", type=int, default=None)
    p_build.add_argument("--keep-unlabeled", action="store_true")
    p_build.add_argument("--output", required=True)
    p_build.add_argument("--format", choices=("auto", "csv", "parquet"), default="auto")
    p_build.set_defaults(handler=_cmd_build_dataset)

    p_train = sub.add_parser("train", help="Run purged walk-forward training and save immutable artifact.")
    p_train.add_argument("--dataset", required=True)
    p_train.add_argument("--report", default=None)
    p_train.add_argument("--models-root", default="models")
    p_train.add_argument("--model-id", required=True)
    p_train.add_argument("--model-version", required=True)
    p_train.add_argument("--models", default="logreg,hist_gb,lightgbm")
    p_train.add_argument("--folds", type=int, default=4)
    p_train.add_argument("--holdout-ratio", type=float, default=0.20)
    p_train.add_argument("--embargo-bars", type=int, default=None)
    p_train.add_argument("--min-prob-up", type=float, default=0.60)
    p_train.add_argument("--min-prob-margin", type=float, default=0.10)
    p_train.add_argument("--seed", type=int, default=42)
    p_train.add_argument("--no-calibrate", action="store_true")
    p_train.add_argument("--class-weight", choices=("none", "balanced"), default="none")
    p_train.add_argument("--prior-trials", type=int, default=0)
    p_train.add_argument(
        "--baseline-db",
        default=None,
        help="Kline DB for replaying the current non-ML strategy; without it no model can be APPROVED_FOR_SHADOW.",
    )
    p_train.add_argument("--baseline-config", default="config/config.example.yaml")
    p_train.set_defaults(handler=_cmd_train)

    p_eval = sub.add_parser("evaluate", help="Evaluate a saved checksum-verified artifact on a dataset.")
    p_eval.add_argument("--model-dir", required=True)
    p_eval.add_argument("--dataset", required=True)
    p_eval.add_argument("--report", default=None)
    p_eval.add_argument("--min-prob-up", type=float, default=0.60)
    p_eval.add_argument("--min-prob-margin", type=float, default=0.10)
    p_eval.add_argument("--output", default=None)
    p_eval.set_defaults(handler=_cmd_evaluate)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (FileExistsError, FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
