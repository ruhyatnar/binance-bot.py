"""Read-only Mainnet market-data observer, isolated from trading execution."""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

from core.depth_manager import DepthCacheEngine
from core.microstructure_recorder import MicrostructureRecorder
from strategy.microstructure import OrderBookFeatures, RollingCVD, calculate_orderbook_features

logger = logging.getLogger(__name__)

_SYMBOL = re.compile(r"^[A-Z0-9]{2,20}$")
_MAX_SYMBOLS = 10
_SAMPLE_INTERVAL_SECONDS = 5.0
_MAX_DEPTH_AGE_SECONDS = 1.0


def _utc_iso(timestamp_ms: int | None) -> str | None:
    if timestamp_ms is None:
        return None
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat()


class MicrostructureObserver:
    """Collect and persist public Spot Mainnet order-book and aggTrade telemetry."""

    def __init__(
        self,
        symbols: list[str],
        data_directory: str = "data/microstructure",
    ) -> None:
        self._lock = threading.RLock()
        self._cvd: dict[str, RollingCVD] = {}
        self._last_trade_time_ms: dict[str, int] = {}
        self._last_trade_received_ms: dict[str, int] = {}
        self._last_candidate_candle: dict[str, int | str] = {}
        self._symbols: list[str] = []
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._candidate_queue: queue.Queue[tuple[str, int | str]] = queue.Queue(maxsize=500)
        self._sampler_thread: threading.Thread | None = None
        self._started = False
        self._recorder = MicrostructureRecorder(data_directory)
        self._depth_engine = DepthCacheEngine(
            symbols=[],
            testnet=False,
            on_agg_trade=self._on_agg_trade,
        )
        self.update_symbols(symbols)

    @staticmethod
    def _normalize_symbols(symbols: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in symbols:
            if not isinstance(raw, str):
                raise ValueError("observer symbols must be strings")
            symbol = raw.strip().upper()
            if not symbol:
                continue
            if not _SYMBOL.fullmatch(symbol):
                raise ValueError(f"invalid observer symbol: {raw!r}")
            if symbol not in seen:
                seen.add(symbol)
                normalized.append(symbol)
        if len(normalized) > _MAX_SYMBOLS:
            raise ValueError(f"observer supports at most {_MAX_SYMBOLS} symbols")
        if not normalized:
            raise ValueError("observer requires at least one symbol")
        return normalized

    @property
    def symbols(self) -> list[str]:
        with self._lock:
            return list(self._symbols)

    @property
    def dropped_records(self) -> int:
        return self._recorder.dropped_records

    def update_symbols(self, symbols: list[str]) -> tuple[list[str], list[str]]:
        desired = self._normalize_symbols(symbols)
        with self._lock:
            current = list(self._symbols)
            added = [symbol for symbol in desired if symbol not in current]
            removed = [symbol for symbol in current if symbol not in desired]
            for symbol in added:
                self._cvd[symbol] = RollingCVD()
        try:
            self._depth_engine.update_symbols(desired)
        except Exception:
            with self._lock:
                for symbol in added:
                    self._cvd.pop(symbol, None)
            raise
        with self._lock:
            if self._started:
                missing = [
                    symbol
                    for symbol in added
                    if not self._depth_engine.has_agg_trade_subscription(symbol)
                ]
                if missing:
                    logger.error("Observer is missing aggTrade subscriptions for %s", missing)
            for symbol in removed:
                self._cvd.pop(symbol, None)
                self._last_trade_time_ms.pop(symbol, None)
                self._last_trade_received_ms.pop(symbol, None)
                self._last_candidate_candle.pop(symbol, None)
            self._symbols = desired
        return added, removed

    def request_candidate_sample(self, symbol: str, candle_key: int | str) -> bool:
        normalized = symbol.strip().upper()
        if isinstance(candle_key, bool) or not isinstance(candle_key, (int, str)) or not str(candle_key):
            return False
        with self._lock:
            if normalized not in self._cvd or self._last_candidate_candle.get(normalized) == candle_key:
                return False
            self._last_candidate_candle[normalized] = candle_key
            try:
                self._candidate_queue.put_nowait((normalized, candle_key))
            except queue.Full:
                logger.warning("Microstructure candidate queue is full; dropped %s sample", normalized)
                return False
            self._wake_event.set()
            return True

    def _on_agg_trade(self, symbol: str, payload: Any) -> None:
        with self._lock:
            tracker = self._cvd.get(symbol)
        if tracker is None or not tracker.add_trade(payload):
            return
        message = getattr(payload, "actual_instance", payload)
        try:
            trade_time_ms = int(
                message["T"] if isinstance(message, dict) else getattr(message, "T")
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        received_time_ms = time.time_ns() // 1_000_000
        with self._lock:
            if self._cvd.get(symbol) is not tracker:
                return
            self._last_trade_time_ms[symbol] = trade_time_ms
            self._last_trade_received_ms[symbol] = received_time_ms

    def snapshot(self, symbol: str) -> dict[str, object]:
        normalized = symbol.strip().upper()
        now_monotonic = time.monotonic()
        now_epoch_ms = time.time_ns() // 1_000_000
        book = self._depth_engine.get_orderbook_snapshot(
            normalized,
            limit=10,
            max_age_seconds=_MAX_DEPTH_AGE_SECONDS,
            now=now_monotonic,
        )
        orderbook_features = (
            calculate_orderbook_features(book.bids, book.asks)
            if not book.stale
            else OrderBookFeatures(None, None, None, False)
        )
        with self._lock:
            tracker = self._cvd.get(normalized)
            trade_time_ms = self._last_trade_time_ms.get(normalized)
            trade_received_ms = self._last_trade_received_ms.get(normalized)
        if tracker is None:
            raise KeyError(f"observer is not tracking {normalized}")
        cvd = tracker.snapshot(now_monotonic=now_monotonic, now_epoch_ms=now_epoch_ms)
        best_bid = book.bids[0][0] if book.bids else None
        best_ask = book.asks[0][0] if book.asks else None
        midpoint = (
            (best_bid + best_ask) / 2.0
            if best_bid is not None and best_ask is not None
            else None
        )
        return {
            "schema_version": 1,
            "sample_type": "periodic",
            "market_data_source": "binance_spot_mainnet",
            "symbol": normalized,
            "receipt_time_utc": datetime.fromtimestamp(
                now_epoch_ms / 1000,
                tz=timezone.utc,
            ).isoformat(),
            "depth_exchange_time_ms": book.exchange_time_ms,
            "depth_received_time_utc": _utc_iso(book.received_time_ms),
            "depth_age_ms": None if book.age_seconds is None else round(book.age_seconds * 1000, 3),
            "depth_stale": book.stale,
            "depth_version": book.version,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid": midpoint,
            "obi": orderbook_features.obi,
            "microprice": orderbook_features.microprice,
            "microprice_delta_bps": orderbook_features.microprice_delta_bps,
            "orderbook_valid": orderbook_features.valid,
            "trade_time_ms": trade_time_ms,
            "trade_received_time_utc": _utc_iso(trade_received_ms),
            "cvd_60s_quote": cvd.window_60s.cvd_quote,
            "cvd_60s_imbalance": cvd.window_60s.cvd_imbalance,
            "cvd_60s_valid": cvd.window_60s.valid,
            "cvd_300s_quote": cvd.window_300s.cvd_quote,
            "cvd_300s_imbalance": cvd.window_300s.cvd_imbalance,
            "cvd_300s_valid": cvd.window_300s.valid,
        }

    def _sample_loop(self) -> None:
        next_periodic = time.monotonic()
        while True:
            self._drain_candidate_samples()
            if self._stop_event.is_set():
                return
            now = time.monotonic()
            if now >= next_periodic:
                for symbol in self.symbols:
                    try:
                        self._recorder.record(self.snapshot(symbol))
                    except Exception as exc:
                        logger.error("Could not sample microstructure data for %s: %s", symbol, exc)
                next_periodic = time.monotonic() + _SAMPLE_INTERVAL_SECONDS
            self._wake_event.wait(max(0.0, next_periodic - time.monotonic()))
            self._wake_event.clear()

    def _drain_candidate_samples(self) -> None:
        while True:
            try:
                symbol, candle_key = self._candidate_queue.get_nowait()
            except queue.Empty:
                return
            try:
                if symbol not in self.symbols:
                    continue
                sample = self.snapshot(symbol)
                sample["sample_type"] = "candidate"
                sample["candidate_candle_key"] = candle_key
                self._recorder.record(sample)
            except Exception as exc:
                logger.error("Could not sample candidate microstructure data for %s: %s", symbol, exc)
            finally:
                self._candidate_queue.task_done()

    def start(self) -> None:
        with self._lock:
            if self._sampler_thread is not None and self._sampler_thread.is_alive():
                return
        try:
            self._depth_engine.start()
            missing = [
                symbol
                for symbol in self.symbols
                if not self._depth_engine.has_agg_trade_subscription(symbol)
            ]
            if missing:
                raise RuntimeError(f"aggTrade subscription unavailable for {missing}")
            self._recorder.start()
        except Exception:
            self._depth_engine.stop()
            raise
        self._stop_event.clear()
        self._wake_event.clear()
        self._sampler_thread = threading.Thread(
            target=self._sample_loop,
            name="microstructure-observer",
            daemon=True,
        )
        self._sampler_thread.start()
        with self._lock:
            self._started = True
        logger.info("Started read-only Mainnet microstructure observer for %s", self.symbols)

    def should_rotate(self) -> bool:
        return self._depth_engine.should_rotate()

    def force_restart(self) -> None:
        self._depth_engine.force_restart()

    def stop(self) -> None:
        with self._lock:
            self._started = False
        self._stop_event.set()
        self._wake_event.set()
        thread = self._sampler_thread
        self._sampler_thread = None
        if thread is not None:
            thread.join(timeout=10.0)
            if thread.is_alive():
                logger.error("Microstructure sampler did not stop within 10 seconds")
        self._depth_engine.stop()
        self._recorder.stop()
