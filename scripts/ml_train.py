"""CLI entrypoint for offline ML research workflows (WP2: build-dataset)."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import sys
from typing import Sequence

from core.history_store import HistoricalKlineStore
from ml.dataset import build_dataset_from_store, save_dataset
from ml.features import LabelConfig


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts/ml_train.py",
        description="Offline ML Decision Engine CLI (never executes trades).",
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
