"""Local Binance order book depth cache manager."""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from binance_common.configuration import ConfigurationWebSocketStreams
from binance_common.constants import SPOT_WS_STREAMS_PROD_URL, SPOT_WS_STREAMS_TESTNET_URL
from binance_sdk_spot.spot import Spot
from binance_sdk_spot.websocket_streams.models.enums import (
    KlineIntervalEnum,
    PartialBookDepthLevelsEnum,
    PartialBookDepthUpdateSpeedEnum,
)

from core.async_bridge import LoopThread

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OrderBookSnapshot:
    version: int
    bids: tuple[tuple[float, float], ...]
    asks: tuple[tuple[float, float], ...]
    age_seconds: Optional[float]
    stale: bool
    exchange_time_ms: Optional[int]
    received_time_ms: Optional[int]


def _normalize_kline_intervals(intervals: Optional[list[str]]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in intervals or []:
        if not isinstance(raw, str):
            continue
        iv = raw.strip()
        if iv and iv not in seen:
            seen.add(iv)
            result.append(iv)
    return result


class DepthCacheEngine:
    """Manages local synchronized L2 order book depth caches and optional WS kline streams."""

    def __init__(
        self,
        symbols: list[str],
        testnet: bool = True,
        kline_intervals: Optional[list[str]] = None,
        on_kline: Optional[Callable[[str, str, dict[str, Any], bool], None]] = None,
        on_agg_trade: Optional[Callable[[str, Any], None]] = None,
    ) -> None:
        self.symbols = [s.upper() for s in symbols]
        self.testnet = testnet
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._client = None
        self._conn = None
        self._loop: Optional[LoopThread] = None
        self._handles: dict = {}
        self._kline_intervals: list[str] = _normalize_kline_intervals(kline_intervals)
        self._on_kline_cb = on_kline
        self._on_agg_trade_cb = on_agg_trade
        self._kline_handles: dict[tuple[str, str], Any] = {}
        self._agg_trade_handles: dict[str, Any] = {}
        self._last_kline_ts: dict[tuple[str, str], float] = {}
        self._symbol_recovery_attempts: dict[str, int] = {}
        self._books: dict[str, tuple[tuple[tuple[float, float], ...], tuple[tuple[float, float], ...]]] = {}
        self._versions: dict[str, int] = {}
        self._last_update_id: dict[str, int] = {}
        self._started_at: Optional[float] = None
        self._last_start_attempt_at: Optional[float] = None
        self._ever_started = False
        self._symbol_started_at: dict[str, float] = {}
        self._last_update_ts: dict[str, float] = {}
        self._last_exchange_time_ms: dict[str, int] = {}
        self._last_received_time_ms: dict[str, int] = {}

    def _subscribe_depth(self, sym: str) -> None:
        handle = self._loop.run(
            self._conn.partial_book_depth(
                symbol=sym.lower(),
                levels=PartialBookDepthLevelsEnum.LEVELS_10,
                update_speed=PartialBookDepthUpdateSpeedEnum.UPDATE_SPEED_100ms,
            ),
            10,
        )
        handle.on("message", lambda msg, s=sym: self._on_depth(s, msg))
        with self._lock:
            self._handles[sym] = handle

    def _subscribe_kline(self, sym: str, interval: str) -> None:
        if self._conn is None or self._loop is None:
            return
        kline_fn = getattr(self._conn, "kline", None)
        if not callable(kline_fn):
            return
        handle = self._loop.run(
            kline_fn(symbol=sym.lower(), interval=KlineIntervalEnum(interval)),
            10,
        )
        handle.on("message", lambda msg, s=sym, iv=interval: self._on_kline(s, iv, msg))
        with self._lock:
            self._kline_handles[(sym, interval)] = handle

    def _subscribe_agg_trade(self, sym: str) -> None:
        if self._conn is None or self._loop is None or self._on_agg_trade_cb is None:
            return
        agg_trade_fn = getattr(self._conn, "agg_trade", None)
        if not callable(agg_trade_fn):
            raise RuntimeError("Binance SDK WebSocket connection does not support agg_trade")
        handle = self._loop.run(agg_trade_fn(symbol=sym.lower()), 10)
        handle.on("message", lambda msg, s=sym: self._on_agg_trade(s, msg))
        with self._lock:
            self._agg_trade_handles[sym] = handle

    def _on_agg_trade(self, sym: str, msg: Any) -> None:
        callback = self._on_agg_trade_cb
        if callback is None:
            return
        try:
            callback(sym, getattr(msg, "actual_instance", msg))
        except Exception as exc:
            logger.warning("Aggregate trade callback failed for %s: %s", sym, exc)

    def _subscribe(self, sym: str) -> None:
        self._subscribe_depth(sym)
        with self._lock:
            intervals = list(self._kline_intervals)
        if self._on_agg_trade_cb is not None:
            self._subscribe_agg_trade(sym)
        for iv in intervals:
            try:
                self._subscribe_kline(sym, iv)
            except Exception as exc:
                logger.warning("Failed to subscribe kline %s@%s: %s", sym, iv, exc)

    def _on_kline(self, sym: str, interval: str, msg: Any) -> None:
        try:
            msg = getattr(msg, "actual_instance", msg)
            if isinstance(msg, dict):
                payload = msg.get("data") if isinstance(msg.get("data"), dict) else msg
                k = payload.get("k") if isinstance(payload, dict) else None
                if k is None and isinstance(payload, dict) and "t" in payload and "c" in payload:
                    k = payload
            else:
                k = getattr(msg, "k", None)
            if k is None:
                return

            if isinstance(k, dict):
                raw_t = k.get("t")
                raw_T = k.get("T", 0)
                raw_o = k.get("o")
                raw_h = k.get("h")
                raw_l = k.get("l")
                raw_c = k.get("c")
                raw_v = k.get("v")
                raw_x = k.get("x", False)
            else:
                raw_t = getattr(k, "t", None)
                raw_T = getattr(k, "T", 0) or 0
                raw_o = getattr(k, "o", None)
                raw_h = getattr(k, "h", None)
                raw_l = getattr(k, "l", None)
                raw_c = getattr(k, "c", None)
                raw_v = getattr(k, "v", None)
                raw_x = getattr(k, "x", False)

            if raw_t is None or raw_c is None:
                return
            open_time_ms = int(raw_t)
            close_time_ms = int(raw_T) if raw_T is not None else 0
            o_f = float(raw_o)
            h_f = float(raw_h)
            l_f = float(raw_l)
            c_f = float(raw_c)
            v_f = float(raw_v) if raw_v is not None else 0.0
            if open_time_ms <= 0 or not (
                math.isfinite(o_f)
                and math.isfinite(h_f)
                and math.isfinite(l_f)
                and math.isfinite(c_f)
                and math.isfinite(v_f)
                and c_f > 0.0
            ):
                return
            is_closed = bool(raw_x)
            candle = {
                "time": open_time_ms // 1000,
                "open_time": open_time_ms,
                "open": o_f,
                "high": h_f,
                "low": l_f,
                "close": c_f,
                "volume": max(0.0, v_f),
                "close_time": close_time_ms,
            }
            with self._lock:
                self._last_kline_ts[(sym, interval)] = time.monotonic()
                cb = self._on_kline_cb
            if cb is not None:
                cb(sym, interval, candle, is_closed)
        except Exception as exc:
            logger.warning("Bad kline message for %s@%s: %s", sym, interval, exc)

    def _on_depth(self, sym: str, msg) -> None:
        try:
            msg = getattr(msg, "actual_instance", msg)
            if isinstance(msg, dict):
                raw_bids = msg.get("bids") or ()
                raw_asks = msg.get("asks") or ()
                raw_uid = msg.get("lastUpdateId", msg.get("last_update_id"))
                raw_exchange_time = msg.get("E", msg.get("event_time"))
            else:
                # Direct attribute access avoids Pydantic model_dump() allocation at 50Hz.
                raw_bids = getattr(msg, "bids", None) or ()
                raw_asks = getattr(msg, "asks", None) or ()
                raw_uid = getattr(msg, "last_update_id", getattr(msg, "lastUpdateId", None))
                extras = getattr(msg, "additional_properties", {})
                raw_exchange_time = getattr(msg, "E", None)
                if raw_exchange_time is None and isinstance(extras, dict):
                    raw_exchange_time = extras.get("E", extras.get("event_time"))

            bids = tuple(
                (float(lv[0]), float(lv[1]))
                for lv in raw_bids[:10]
                if len(lv) >= 2
                and math.isfinite(float(lv[0]))
                and math.isfinite(float(lv[1]))
                and float(lv[0]) > 0.0
                and float(lv[1]) > 0.0
            )
            asks = tuple(
                (float(lv[0]), float(lv[1]))
                for lv in raw_asks[:10]
                if len(lv) >= 2
                and math.isfinite(float(lv[0]))
                and math.isfinite(float(lv[1]))
                and float(lv[0]) > 0.0
                and float(lv[1]) > 0.0
            )
            if not bids or not asks:
                return
            if bids[0][0] >= asks[0][0]:
                logger.warning("Ignoring crossed depth frame for %s (bid=%s >= ask=%s)", sym, bids[0][0], asks[0][0])
                return

            uid: Optional[int] = None
            if raw_uid is not None:
                try:
                    uid = int(raw_uid)
                except (TypeError, ValueError):
                    uid = None
            try:
                exchange_time_ms = int(raw_exchange_time) if raw_exchange_time is not None else None
                if exchange_time_ms is not None and exchange_time_ms <= 0:
                    exchange_time_ms = None
            except (TypeError, ValueError):
                exchange_time_ms = None

            with self._lock:
                if uid is not None:
                    prev_uid = self._last_update_id.get(sym)
                    if prev_uid is not None and uid < prev_uid:
                        return
                    self._last_update_id[sym] = uid
                self._books[sym] = (bids, asks)
                self._versions[sym] = self._versions.get(sym, 0) + 1
                self._last_update_ts[sym] = time.monotonic()
                self._last_received_time_ms[sym] = time.time_ns() // 1_000_000
                if exchange_time_ms is not None:
                    self._last_exchange_time_ms[sym] = exchange_time_ms
        except Exception as exc:
            logger.warning("Bad depth message for %s: %s", sym, exc)

    def start(self) -> None:
        with self._lifecycle_lock:
            now = time.monotonic()
            with self._lock:
                self._ever_started = True
                self._last_start_attempt_at = now
            url = SPOT_WS_STREAMS_TESTNET_URL if self.testnet else SPOT_WS_STREAMS_PROD_URL
            client = Spot(config_ws_streams=ConfigurationWebSocketStreams(stream_url=url))
            # shortcut: SDK subscribes with stream_url="" but connects with url_path=None unless url_paths=[""] ("" alone is falsy at websocket.py:372); drop when fixed upstream
            client.websocket_streams.url_paths = [""]
            loop = LoopThread("depth")
            try:
                conn = loop.run(client.websocket_streams.create_connection(), 15)
            except Exception:
                loop.stop()
                raise
            with self._lock:
                self._client = client
                self._loop = loop
                self._conn = conn
                syms = list(self.symbols)
            for sym in syms:
                try:
                    self._subscribe(sym)
                except Exception as exc:
                    logger.warning("Failed to subscribe depth for %s: %s", sym, exc)
            now = time.monotonic()
            with self._lock:
                self._started_at = now
                self._symbol_started_at = {m: now for m in syms}
            logger.info("Started DepthCacheEngine (%s) for %s", "testnet" if self.testnet else "prod", syms)

    def update_symbols(self, desired_symbols: list[str]) -> tuple[list[str], list[str]]:
        desired: list[str] = []
        seen: set[str] = set()
        for raw in desired_symbols:
            sym = raw.strip().upper()
            if sym and sym not in seen:
                seen.add(sym)
                desired.append(sym)

        with self._lifecycle_lock:
            with self._lock:
                current_set = set(self.symbols)
                desired_set = set(desired)
                added = [s for s in desired if s not in current_set]
                removed = [s for s in self.symbols if s not in desired_set]
                conn = self._conn
                loop = self._loop

            if not added and not removed:
                return [], []

            now = time.monotonic()
            if conn is not None and loop is not None:
                for sym in added:
                    try:
                        self._subscribe(sym)
                    except Exception as exc:
                        logger.warning("Failed to add market-data streams for %s: %s", sym, exc)
                for sym in removed:
                    with self._lock:
                        handle = self._handles.pop(sym, None)
                        k_handles = [
                            self._kline_handles.pop(k)
                            for k in list(self._kline_handles.keys())
                            if k[0] == sym
                        ]
                        agg_trade_handle = self._agg_trade_handles.pop(sym, None)
                    for stream_handle in [handle, *k_handles, agg_trade_handle]:
                        if stream_handle is None:
                            continue
                        try:
                            loop.run(stream_handle.unsubscribe(), 10)
                        except Exception as exc:
                            logger.warning("Failed to unsubscribe a stream for %s: %s", sym, exc)

            with self._lock:
                for sym in added:
                    self._symbol_started_at[sym] = now
                for sym in removed:
                    self._symbol_started_at.pop(sym, None)
                    self._last_update_ts.pop(sym, None)
                    self._last_exchange_time_ms.pop(sym, None)
                    self._last_received_time_ms.pop(sym, None)
                    self._last_update_id.pop(sym, None)
                    self._books.pop(sym, None)
                    self._versions.pop(sym, None)
                    self._symbol_recovery_attempts.pop(sym, None)
                    for k in [k for k in self._kline_handles if k[0] == sym]:
                        self._kline_handles.pop(k, None)
                    for k in [k for k in self._last_kline_ts if k[0] == sym]:
                        self._last_kline_ts.pop(k, None)
                self.symbols = desired

            logger.info(
                "Updated DepthCacheEngine symbols: added=%s removed=%s total=%d",
                added,
                removed,
                len(desired),
            )
            return added, removed

    def update_kline_intervals(self, intervals: Optional[list[str]]) -> tuple[list[str], list[str]]:
        """Update multiplexed WS kline intervals cleanly at runtime."""
        desired = _normalize_kline_intervals(intervals)
        with self._lifecycle_lock:
            with self._lock:
                cur_set = set(self._kline_intervals)
                des_set = set(desired)
                added = [iv for iv in desired if iv not in cur_set]
                removed = [iv for iv in self._kline_intervals if iv not in des_set]
                conn = self._conn
                loop = self._loop
                syms = list(self.symbols)

            if not added and not removed:
                return [], []

            if conn is not None and loop is not None:
                for sym in syms:
                    for iv in removed:
                        with self._lock:
                            kh = self._kline_handles.pop((sym, iv), None)
                        if kh is not None:
                            try:
                                loop.run(kh.unsubscribe(), 10)
                            except Exception as exc:
                                logger.warning("Failed to unsubscribe kline %s@%s: %s", sym, iv, exc)
                    for iv in added:
                        try:
                            self._subscribe_kline(sym, iv)
                        except Exception as exc:
                            logger.warning("Failed to subscribe kline %s@%s: %s", sym, iv, exc)

            with self._lock:
                self._kline_intervals = desired
                for iv in removed:
                    for k in [k for k in self._last_kline_ts if k[1] == iv]:
                        self._last_kline_ts.pop(k, None)
            return added, removed

    def is_kline_stream_healthy(
        self,
        symbol: str,
        interval: str,
        max_age_seconds: float = 90.0,
        now: Optional[float] = None,
    ) -> bool:
        """Return True when multiplexed WS klines have delivered a recent frame for (symbol, interval)."""
        sym = symbol.upper()
        iv = interval.strip()
        with self._lock:
            if self._conn is None or self._started_at is None:
                return False
            if iv not in self._kline_intervals or (sym, iv) not in self._kline_handles:
                return False
            last_ts = self._last_kline_ts.get((sym, iv))
        if last_ts is None:
            return False
        current = time.monotonic() if now is None else now
        return (current - last_ts) <= max_age_seconds

    def resubscribe_symbol(self, symbol: str) -> bool:
        """Attempt per-symbol WS stream recovery without restarting the full multiplexed socket."""
        sym = symbol.strip().upper()
        with self._lifecycle_lock:
            with self._lock:
                conn = self._conn
                loop = self._loop
                if conn is None or loop is None or sym not in self.symbols:
                    return False
                old_handle = self._handles.pop(sym, None)
                old_k_handles = [
                    self._kline_handles.pop(k)
                    for k in list(self._kline_handles.keys())
                    if k[0] == sym
                ]
                old_agg_trade_handle = self._agg_trade_handles.pop(sym, None)
                intervals = list(self._kline_intervals)
                self._symbol_recovery_attempts[sym] = self._symbol_recovery_attempts.get(sym, 0) + 1

            try:
                if old_handle is not None:
                    try:
                        loop.run(old_handle.unsubscribe(), 10)
                    except Exception as exc:
                        logger.debug("Ignoring depth unsubscribe error during recovery for %s: %s", sym, exc)
                for kh in old_k_handles:
                    try:
                        loop.run(kh.unsubscribe(), 10)
                    except Exception:
                        pass
                if old_agg_trade_handle is not None:
                    try:
                        loop.run(old_agg_trade_handle.unsubscribe(), 10)
                    except Exception:
                        pass
                with self._lock:
                    self._last_update_id.pop(sym, None)
                    self._last_exchange_time_ms.pop(sym, None)
                    self._last_received_time_ms.pop(sym, None)
                    self._symbol_started_at[sym] = time.monotonic()
                    for k in [k for k in self._last_kline_ts if k[0] == sym]:
                        self._last_kline_ts.pop(k, None)
                self._subscribe_depth(sym)
                if self._on_agg_trade_cb is not None:
                    self._subscribe_agg_trade(sym)
                for iv in intervals:
                    try:
                        self._subscribe_kline(sym, iv)
                    except Exception as exc:
                        logger.warning("Failed to resubscribe kline %s@%s: %s", sym, iv, exc)
                with self._lock:
                    self._symbol_started_at[sym] = time.monotonic()
                logger.info("Recovered WS depth subscription for %s without global restart", sym)
                return True
            except Exception as exc:
                logger.warning("Per-symbol WS resubscribe failed for %s: %s", sym, exc)
                return False

    def get_orderbook_with_version(
        self,
        symbol: str,
        limit: int = 10,
    ) -> tuple[int, tuple[tuple[float, float], ...], tuple[tuple[float, float], ...]]:
        """Return (version, bids, asks) with zero float/list reallocation."""
        try:
            sym = symbol.upper()
            with self._lock:
                ver = self._versions.get(sym, 0)
                bids, asks = self._books.get(sym, ((), ()))
            return ver, bids[:limit], asks[:limit]
        except Exception as exc:
            logger.warning("Failed to read depth cache for %s: %s", symbol, exc)
            return 0, (), ()

    def get_orderbook_snapshot(
        self,
        symbol: str,
        limit: int = 10,
        max_age_seconds: float = 1.0,
        now: Optional[float] = None,
    ) -> OrderBookSnapshot:
        """Return a consistent book snapshot and its monotonic freshness."""
        sym = symbol.upper()
        current = time.monotonic() if now is None else now
        with self._lock:
            version = self._versions.get(sym, 0)
            bids, asks = self._books.get(sym, ((), ()))
            updated_at = self._last_update_ts.get(sym)
            exchange_time_ms = self._last_exchange_time_ms.get(sym)
            received_time_ms = self._last_received_time_ms.get(sym)
        age = None if updated_at is None else max(0.0, current - updated_at)
        return OrderBookSnapshot(
            version=version,
            bids=bids[:limit],
            asks=asks[:limit],
            age_seconds=age,
            stale=age is None or age > max_age_seconds,
            exchange_time_ms=exchange_time_ms,
            received_time_ms=received_time_ms,
        )

    def has_agg_trade_subscription(self, symbol: str) -> bool:
        with self._lock:
            return symbol.upper() in self._agg_trade_handles

    def get_orderbook(
        self,
        symbol: str,
        limit: int = 10,
    ) -> tuple[list[list[float]], list[list[float]]]:
        _, bids, asks = self.get_orderbook_with_version(symbol, limit=limit)
        return [[lv[0], lv[1]] for lv in bids], [[lv[0], lv[1]] for lv in asks]

    def is_stale(
        self,
        symbol: str,
        max_age_seconds: float,
        now: Optional[float] = None,
    ) -> bool:
        sym = symbol.upper()
        with self._lock:
            if self._ever_started and self._conn is None and self._started_at is None:
                return True
            last_ts = self._last_update_ts.get(sym)
            if last_ts is not None:
                ref_ts: Optional[float] = last_ts
            elif sym in self._symbol_started_at:
                ref_ts = self._symbol_started_at[sym]
            else:
                ref_ts = self._started_at
        if ref_ts is None:
            return False
        current = time.monotonic() if now is None else now
        return (current - ref_ts) > max_age_seconds

    def should_rotate(
        self,
        max_age_seconds: float = 23 * 3600,
        now: Optional[float] = None,
    ) -> bool:
        with self._lock:
            started_at = self._started_at
            ever_started = self._ever_started
            last_attempt = self._last_start_attempt_at
        if started_at is None:
            if ever_started and last_attempt is not None:
                current = time.monotonic() if now is None else now
                return (current - last_attempt) >= 60.0
            return False
        current = time.monotonic() if now is None else now
        return (current - started_at) >= max_age_seconds

    def force_restart(self) -> None:
        logger.warning("Forcing DepthCacheEngine restart due to stale stream")
        with self._lifecycle_lock:
            with self._lock:
                self._ever_started = True
                self._last_start_attempt_at = time.monotonic()
            self.stop()
            try:
                self.start()
            except Exception as exc:
                logger.warning("DepthCacheEngine restart failed: %s", exc)

    def stop(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                loop, client, conn = self._loop, self._client, self._conn
                self._client = self._conn = self._loop = None
                self._handles.clear()
                self._kline_handles.clear()
                self._agg_trade_handles.clear()
                self._last_kline_ts.clear()
                self._symbol_recovery_attempts.clear()
                self._books.clear()
                self._versions.clear()
                self._last_update_id.clear()
                self._last_update_ts.clear()
                self._last_exchange_time_ms.clear()
                self._last_received_time_ms.clear()
                self._symbol_started_at.clear()
                self._started_at = None
            try:
                if loop is not None and client is not None and conn is not None:
                    loop.run(client.websocket_streams.close_connection(), 10)
            except Exception as exc:
                logger.warning("Error stopping DepthCacheEngine: %s", exc)
            try:
                if loop is not None:
                    loop.stop()
            except Exception as exc:
                logger.warning("Error stopping depth loop: %s", exc)
