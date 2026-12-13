"""Run the isolated, public-Mainnet microstructure observer for a bounded soak."""

from __future__ import annotations

import argparse
import logging
import math
import signal
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from core.microstructure_observer import MicrostructureObserver

logger = logging.getLogger("microstructure_collector")


def _configured_symbols(config_path: Path) -> list[str]:
    raw: Any = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Configuration root in {config_path} must be a mapping")
    exchange = raw.get("exchange")
    if not isinstance(exchange, dict):
        raise ValueError(f"Configuration in {config_path} is missing the exchange section")
    symbols = exchange.get("symbols")
    if not isinstance(symbols, list) or not all(isinstance(item, str) for item in symbols):
        raise ValueError(f"Config 'exchange.symbols' in {config_path} must be a list of strings")
    if not symbols:
        raise ValueError(f"Config 'exchange.symbols' in {config_path} cannot be empty")
    return symbols


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config/config.yaml"))
    parser.add_argument("--symbols", help="comma-separated symbols; defaults to config/config.yaml")
    parser.add_argument("--duration-days", type=float, default=35.0)
    parser.add_argument("--data-directory", type=Path, default=Path("data/microstructure"))
    args = parser.parse_args()
    if not math.isfinite(args.duration_days) or args.duration_days <= 0:
        parser.error("--duration-days must be positive")

    symbols = (
        [item.strip().upper() for item in args.symbols.split(",") if item.strip()]
        if args.symbols
        else _configured_symbols(args.config)
    )
    if len(symbols) > 10:
        logger.warning(
            "MicrostructureObserver supports at most 10 symbols (got %d); dropping %s",
            len(symbols),
            symbols[10:],
        )
        symbols = symbols[:10]
    observer = MicrostructureObserver(symbols, data_directory=str(args.data_directory))
    stopping = threading.Event()

    def request_stop(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; stopping collector", signum)
        stopping.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    duration_seconds = args.duration_days * 24 * 60 * 60
    started_at = time.monotonic()
    observer.start()
    logger.info(
        "Collecting public Spot Mainnet telemetry for %s into %s (duration %.1f days)",
        observer.symbols,
        args.data_directory,
        args.duration_days,
    )
    try:
        while not stopping.wait(30.0):
            elapsed = time.monotonic() - started_at
            if elapsed >= duration_seconds:
                break
            try:
                stale_depth = any(
                    (sample := observer.snapshot(symbol))["depth_age_ms"] is None
                    or sample["depth_age_ms"] > 30_000
                    for symbol in observer.symbols
                )
                if observer.should_rotate() or stale_depth:
                    logger.warning("Restarting observer market-data connection after rotation/staleness")
                    observer.force_restart()
            except Exception:
                logger.exception("Collector health check failed")
    finally:
        observer.stop()
    logger.info("Collector stopped; dropped telemetry records=%d", observer.dropped_records)
    return 0


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    raise SystemExit(main())
