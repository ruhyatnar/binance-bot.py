"""Pure calculations and bounded rolling state for market microstructure research."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class OrderBookFeatures:
    obi: float | None
    microprice: float | None
    microprice_delta_bps: float | None
    valid: bool


def calculate_orderbook_features(
    bids: Sequence[Sequence[float]],
    asks: Sequence[Sequence[float]],
) -> OrderBookFeatures:
    """Calculate weighted quote-notional OBI and top-level microprice."""
    invalid = OrderBookFeatures(None, None, None, False)
    if not bids or not asks:
        return invalid

    try:
        bid_levels = [(float(level[0]), float(level[1])) for level in bids[:10]]
        ask_levels = [(float(level[0]), float(level[1])) for level in asks[:10]]
    except (IndexError, TypeError, ValueError):
        return invalid

    if not bid_levels or not ask_levels:
        return invalid
    if any(
        not math.isfinite(price)
        or not math.isfinite(quantity)
        or price <= 0
        or quantity <= 0
        for price, quantity in (*bid_levels, *ask_levels)
    ):
        return invalid
    if bid_levels[0][0] >= ask_levels[0][0]:
        return invalid

    bid_notional = sum(price * quantity * (2.0 ** -idx) for idx, (price, quantity) in enumerate(bid_levels))
    ask_notional = sum(price * quantity * (2.0 ** -idx) for idx, (price, quantity) in enumerate(ask_levels))
    total_notional = bid_notional + ask_notional
    bid_price, bid_quantity = bid_levels[0]
    ask_price, ask_quantity = ask_levels[0]
    top_quantity = bid_quantity + ask_quantity
    midpoint = (bid_price + ask_price) / 2.0
    if (
        not math.isfinite(total_notional)
        or total_notional <= 0
        or not math.isfinite(top_quantity)
        or top_quantity <= 0
        or not math.isfinite(midpoint)
        or midpoint <= 0
    ):
        return invalid

    microprice = (ask_price * bid_quantity + bid_price * ask_quantity) / top_quantity
    obi = (bid_notional - ask_notional) / total_notional
    microprice_delta_bps = 10_000.0 * (microprice - midpoint) / midpoint
    if not math.isfinite(microprice) or not math.isfinite(obi) or not math.isfinite(microprice_delta_bps):
        return invalid
    return OrderBookFeatures(
        obi=obi,
        microprice=microprice,
        microprice_delta_bps=microprice_delta_bps,
        valid=True,
    )


@dataclass(frozen=True)
class CVDWindow:
    cvd_quote: float | None
    cvd_imbalance: float | None
    valid: bool


@dataclass(frozen=True)
class CVDFeatures:
    window_60s: CVDWindow
    window_300s: CVDWindow


class RollingCVD:
    """Bounded trade-time CVD buckets with duplicate, gap, and freshness tracking."""

    def __init__(self, stale_after_seconds: float = 5.0) -> None:
        if not math.isfinite(stale_after_seconds) or stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds must be finite and positive")
        self._stale_after = stale_after_seconds
        self._lock = threading.Lock()
        self._buckets: dict[int, tuple[float, float]] = {}
        self._last_id: int | None = None
        self._last_trade_time_ms: int | None = None
        self._last_received_monotonic: float | None = None
        self._coverage_since: float | None = None

    def add_trade(
        self,
        payload: Any,
        received_monotonic: float | None = None,
    ) -> bool:
        """Add a Binance aggTrade payload; return False for malformed/duplicate/out-of-order data."""
        try:
            msg = getattr(payload, "actual_instance", payload)
            if isinstance(msg, dict):
                trade_id = int(msg["a"])
                price = float(msg["p"])
                quantity = float(msg["q"])
                trade_time_ms = int(msg["T"])
                buyer_is_maker = msg["m"]
            else:
                trade_id = int(getattr(msg, "a"))
                price = float(getattr(msg, "p"))
                quantity = float(getattr(msg, "q"))
                trade_time_ms = int(getattr(msg, "T"))
                buyer_is_maker = getattr(msg, "m")
            if not isinstance(buyer_is_maker, bool):
                return False
            if (
                trade_id < 0
                or trade_time_ms <= 0
                or not math.isfinite(price)
                or not math.isfinite(quantity)
                or price <= 0
                or quantity <= 0
            ):
                return False
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            return False

        received = time.monotonic() if received_monotonic is None else received_monotonic
        if not math.isfinite(received):
            return False
        with self._lock:
            if (
                self._last_received_monotonic is not None
                and received - self._last_received_monotonic > self._stale_after
            ):
                self._coverage_since = received
            if self._last_id is not None and trade_id <= self._last_id:
                if trade_id < self._last_id:
                    self._coverage_since = received
                return False
            if self._last_trade_time_ms is not None and trade_time_ms < self._last_trade_time_ms:
                self._coverage_since = received
                return False
            if self._last_id is not None and trade_id != self._last_id + 1:
                self._coverage_since = received

            bucket = trade_time_ms // 1000
            notional = price * quantity
            if not math.isfinite(notional):
                return False
            signed = -notional if buyer_is_maker else notional
            old_signed, old_total = self._buckets.get(bucket, (0.0, 0.0))
            self._buckets[bucket] = (old_signed + signed, old_total + notional)
            self._last_id = trade_id
            self._last_trade_time_ms = trade_time_ms
            self._last_received_monotonic = received
            if self._coverage_since is None:
                self._coverage_since = received
            self._prune(trade_time_ms)
            return True

    def _prune(self, latest_trade_time_ms: int) -> None:
        cutoff_bucket = latest_trade_time_ms // 1000 - 299
        for bucket in tuple(self._buckets):
            if bucket < cutoff_bucket:
                del self._buckets[bucket]

    def snapshot(
        self,
        now_monotonic: float | None = None,
        now_epoch_ms: int | None = None,
    ) -> CVDFeatures:
        current_mono = time.monotonic() if now_monotonic is None else now_monotonic
        current_epoch_ms = int(time.time() * 1000) if now_epoch_ms is None else now_epoch_ms
        if not math.isfinite(current_mono):
            raise ValueError("now_monotonic must be finite")
        with self._lock:
            fresh = (
                self._last_received_monotonic is not None
                and current_mono - self._last_received_monotonic <= self._stale_after
            )
            return CVDFeatures(
                window_60s=self._window(60, current_mono, current_epoch_ms, fresh),
                window_300s=self._window(300, current_mono, current_epoch_ms, fresh),
            )

    def _window(
        self,
        seconds: int,
        now_monotonic: float,
        now_epoch_ms: int,
        fresh: bool,
    ) -> CVDWindow:
        covered = (
            self._coverage_since is not None
            and now_monotonic - self._coverage_since >= seconds
        )
        if not fresh or not covered:
            return CVDWindow(None, None, False)
        start_bucket = (now_epoch_ms - seconds * 1000) // 1000 + 1
        end_bucket = now_epoch_ms // 1000
        signed = 0.0
        total = 0.0
        for bucket, (bucket_signed, bucket_total) in self._buckets.items():
            if start_bucket <= bucket <= end_bucket:
                signed += bucket_signed
                total += bucket_total
        if not math.isfinite(signed) or not math.isfinite(total) or total <= 0:
            return CVDWindow(None, None, False)
        imbalance = signed / total
        if not math.isfinite(imbalance):
            return CVDWindow(None, None, False)
        return CVDWindow(signed, imbalance, True)
