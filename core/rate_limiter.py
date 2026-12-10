"""Priority-lane rate limit governor for Binance REST API weights."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Literal, Optional


class WeightGovernor:
    """Thread-safe rolling-60s weight governor with a reserved high-priority lane."""

    def __init__(
        self,
        max_weight_per_min: int = 6000,
        soft_limit_ratio: float = 0.7,
        high_priority_reserve: int = 300,
    ) -> None:
        self.max_weight_per_min = max_weight_per_min
        self.soft_limit_ratio = soft_limit_ratio
        self.high_priority_reserve = high_priority_reserve

        self._soft_limit = int(max_weight_per_min * soft_limit_ratio)
        self._high_limit = max(self._soft_limit, int(max_weight_per_min * 0.90)) if max_weight_per_min >= 1000 else self._soft_limit
        self._normal_ceiling = max(0, self._soft_limit - high_priority_reserve)

        self._cond = threading.Condition()
        self._window: deque[tuple[float, int]] = deque()
        self._window_sum: int = 0
        self._observed_used_weight: int = 0
        self._observed_at: float = 0.0
        self._observed_wall_min: int = 0
        self._since_observed_sum: int = 0

    def _prune(self, now: float) -> None:
        cutoff = now - 60.0
        while self._window and self._window[0][0] <= cutoff:
            _, w = self._window.popleft()
            self._window_sum -= w
        if self._observed_used_weight > 0:
            cur_wall_min = int(time.time() // 60)
            rolled_minute = (now - self._observed_at) >= 1.0 and cur_wall_min > self._observed_wall_min
            if self._observed_at <= cutoff or rolled_minute:
                self._observed_used_weight = 0
                self._since_observed_sum = 0

    def _current_used(self, now: float) -> int:
        self._prune(now)
        obs_total = (self._observed_used_weight + self._since_observed_sum) if self._observed_used_weight > 0 else 0
        return max(self._window_sum, obs_total)

    def observe_used_weight(self, used_weight_1m: int) -> None:
        """Synchronize local usage estimate with Binance X-MBX-USED-WEIGHT-1M header."""
        now = time.monotonic()
        with self._cond:
            self._prune(now)
            self._observed_used_weight = max(0, int(used_weight_1m))
            self._observed_at = now
            self._observed_wall_min = int(time.time() // 60)
            self._since_observed_sum = 0
            self._cond.notify_all()

    def snapshot(self) -> dict[str, float | int]:
        """Return current 1-minute weight usage metrics without blocking."""
        now = time.monotonic()
        with self._cond:
            used = self._current_used(now)
            max_w = max(1, int(self.max_weight_per_min))
            return {
                "used_weight_1m": int(used),
                "max_weight_1m": int(self.max_weight_per_min),
                "soft_limit": int(self._soft_limit),
                "weight_pct": round((used / float(max_w)) * 100.0, 2),
            }

    def acquire(
        self,
        weight: int,
        priority: Literal["high", "normal"] = "normal",
        timeout_s: float = 5.0,
    ) -> bool:
        """Acquire request weight from the rolling 60s budget, blocking up to timeout_s."""
        if weight <= 0:
            return True

        ceiling = self._high_limit if priority == "high" else self._normal_ceiling
        deadline = time.monotonic() + max(0.0, timeout_s)

        with self._cond:
            while True:
                now = time.monotonic()
                used = self._current_used(now)
                if used + weight <= ceiling:
                    self._window.append((now, weight))
                    self._window_sum += weight
                    if self._observed_used_weight > 0:
                        self._since_observed_sum += weight
                    return True

                remaining = deadline - now
                if remaining <= 0:
                    return False

                wait_s = remaining
                if self._window_sum + weight > ceiling and self._window:
                    oldest_expiry = self._window[0][0] + 60.0 - now
                    if oldest_expiry > 0:
                        wait_s = min(wait_s, oldest_expiry)
                if self._observed_used_weight + self._since_observed_sum + weight > ceiling and self._observed_at > 0:
                    sec_in_min = time.time() % 60.0
                    min_reset_in = max(0.05, 60.0 - sec_in_min)
                    obs_expiry = min(self._observed_at + 60.0 - now, min_reset_in)
                    if obs_expiry > 0:
                        wait_s = min(wait_s, obs_expiry)

                self._cond.wait(timeout=max(0.0, wait_s))


class OrderCountTracker:
    """Thread-safe rolling 10s/1m order count tracker with proactive 80% ceiling."""

    def __init__(
        self,
        max_orders_10s: int = 100,
        max_orders_1m: int = 1200,
        soft_limit_ratio: float = 0.8,
    ) -> None:
        self.max_orders_10s = max_orders_10s
        self.max_orders_1m = max_orders_1m
        self.soft_limit_ratio = soft_limit_ratio

        self._ceiling_10s = int(max_orders_10s * soft_limit_ratio)
        self._ceiling_1m = int(max_orders_1m * soft_limit_ratio)

        self._cond = threading.Condition()
        self._window_10s: deque[tuple[float, int]] = deque()
        self._window_1m: deque[tuple[float, int]] = deque()
        self._sum_10s: int = 0
        self._sum_1m: int = 0
        self._observed_10s: int = 0
        self._observed_10s_at: float = 0.0
        self._observed_1m: int = 0
        self._observed_1m_at: float = 0.0

    def _prune(self, now: float) -> None:
        cutoff_10s = now - 10.0
        while self._window_10s and self._window_10s[0][0] <= cutoff_10s:
            _, c = self._window_10s.popleft()
            self._sum_10s -= c
        if self._observed_10s_at <= cutoff_10s:
            self._observed_10s = 0

        cutoff_1m = now - 60.0
        while self._window_1m and self._window_1m[0][0] <= cutoff_1m:
            _, c = self._window_1m.popleft()
            self._sum_1m -= c
        if self._observed_1m_at <= cutoff_1m:
            self._observed_1m = 0

    def observe_order_counts(
        self,
        count_10s: Optional[int] = None,
        count_1m: Optional[int] = None,
    ) -> None:
        """Synchronize local order counts with Binance X-MBX-ORDER-COUNT-* headers."""
        now = time.monotonic()
        with self._cond:
            self._prune(now)
            if count_10s is not None:
                self._observed_10s = max(0, int(count_10s))
                self._observed_10s_at = now
            if count_1m is not None:
                self._observed_1m = max(0, int(count_1m))
                self._observed_1m_at = now
            self._cond.notify_all()

    def snapshot(self) -> dict[str, int]:
        """Return rolling 10s/1m order count usage without blocking."""
        now = time.monotonic()
        with self._cond:
            self._prune(now)
            used_10s = max(self._sum_10s, self._observed_10s)
            used_1m = max(self._sum_1m, self._observed_1m)
            return {
                "order_count_10s": int(used_10s),
                "max_orders_10s": int(self.max_orders_10s),
                "order_count_1m": int(used_1m),
                "max_orders_1m": int(self.max_orders_1m),
            }

    def acquire(self, count: int = 1, timeout_s: float = 5.0) -> bool:
        """Acquire order-count budget from 10s and 1m windows, blocking up to timeout_s."""
        if count <= 0:
            return True

        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._cond:
            while True:
                now = time.monotonic()
                self._prune(now)
                used_10s = max(self._sum_10s, self._observed_10s)
                used_1m = max(self._sum_1m, self._observed_1m)
                if used_10s + count <= self._ceiling_10s and used_1m + count <= self._ceiling_1m:
                    self._window_10s.append((now, count))
                    self._window_1m.append((now, count))
                    self._sum_10s += count
                    self._sum_1m += count
                    return True

                remaining = deadline - now
                if remaining <= 0:
                    return False

                wait_s = remaining
                if used_10s + count > self._ceiling_10s:
                    if self._sum_10s + count > self._ceiling_10s and self._window_10s:
                        exp = self._window_10s[0][0] + 10.0 - now
                        if exp > 0:
                            wait_s = min(wait_s, exp)
                    if self._observed_10s + count > self._ceiling_10s and self._observed_10s_at > 0:
                        exp = self._observed_10s_at + 10.0 - now
                        if exp > 0:
                            wait_s = min(wait_s, exp)
                if used_1m + count > self._ceiling_1m:
                    if self._sum_1m + count > self._ceiling_1m and self._window_1m:
                        exp = self._window_1m[0][0] + 60.0 - now
                        if exp > 0:
                            wait_s = min(wait_s, exp)
                    if self._observed_1m + count > self._ceiling_1m and self._observed_1m_at > 0:
                        exp = self._observed_1m_at + 60.0 - now
                        if exp > 0:
                            wait_s = min(wait_s, exp)

                self._cond.wait(timeout=max(0.0, wait_s))
