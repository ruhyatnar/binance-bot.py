"""Pure-Python one-sided CUSUM alpha-decay monitor and position-throttle state machine."""

from __future__ import annotations

from collections import deque
import math
import threading
import time
from typing import Any, Optional

_VALID_ACTIONS = frozenset({"throttle", "pause", "alert_only"})


class CusumDriftMonitor:
    """Detects live strategy alpha decay via one-sided negative CUSUM on closed trade returns."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        min_trades: int = 15,
        slack_k: float = 0.5,
        threshold_h: float = 4.0,
        hard_threshold_h: float = 6.0,
        action: str = "throttle",
        window_size: int = 200,
    ) -> None:
        self._lock = threading.Lock()
        self.enabled = bool(enabled)
        self.min_trades = max(5, int(min_trades))
        self.slack_k = max(0.0, float(slack_k))
        self.threshold_h = max(0.5, float(threshold_h))
        self.hard_threshold_h = max(0.0, float(hard_threshold_h))
        norm_act = str(action or "throttle").strip().lower()
        self.action = norm_act if norm_act in _VALID_ACTIONS else "throttle"

        self._returns: deque[float] = deque(maxlen=max(30, int(window_size)))
        self._cusum_stat: float = 0.0
        self._trades_observed: int = 0
        self._ref_mu: Optional[float] = None
        self._ref_sigma: Optional[float] = None
        self._status: str = "NORMAL"
        self._latched_paused: bool = False
        self._last_updated_at: Optional[float] = None
        self._last_reset_at: Optional[float] = None

    def sync_config(
        self,
        *,
        enabled: bool,
        min_trades: int,
        slack_k: float,
        threshold_h: float,
        hard_threshold_h: float,
        action: str,
    ) -> None:
        with self._lock:
            self.enabled = bool(enabled)
            self.min_trades = max(5, int(min_trades))
            self.slack_k = max(0.0, float(slack_k))
            self.threshold_h = max(0.5, float(threshold_h))
            self.hard_threshold_h = max(0.0, float(hard_threshold_h))
            norm_act = str(action or "throttle").strip().lower()
            self.action = norm_act if norm_act in _VALID_ACTIONS else "throttle"
            if self.action == "alert_only":
                self._latched_paused = False
            self._status = self._evaluate_status_locked()

    @staticmethod
    def _mean_std(vals: list[float]) -> tuple[float, float]:
        if not vals:
            return 0.0, 0.005
        n = len(vals)
        mean = sum(vals) / n
        if n < 2:
            return mean, 0.005
        var = sum((v - mean) ** 2 for v in vals) / n
        return mean, max(0.005, math.sqrt(max(0.0, var)))

    def _evaluate_status_locked(self) -> str:
        if not self.enabled:
            return "NORMAL"
        if self.action == "alert_only":
            if (self.hard_threshold_h > 0.0 and self._cusum_stat >= self.hard_threshold_h) or (
                self._cusum_stat >= self.threshold_h
            ):
                return "ALERT"
            return "NORMAL"
        if self._latched_paused:
            return "PAUSED"
        if self.hard_threshold_h > 0.0 and self._cusum_stat >= self.hard_threshold_h:
            if self.action in ("throttle", "pause"):
                self._latched_paused = True
                return "PAUSED"
            return "ALERT"
        if self._cusum_stat >= self.threshold_h:
            if self.action == "pause":
                self._latched_paused = True
                return "PAUSED"
            if self.action == "throttle":
                return "THROTTLED"
            return "ALERT"
        return "NORMAL"

    def record_trade(
        self,
        return_pct: float,
        *,
        pnl_usdt: float = 0.0,
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        """Record a closed trade return (e.g. -0.02 for -2%) and update CUSUM state."""
        del pnl_usdt
        ts = time.time() if now is None else float(now)
        r = float(return_pct) if math.isfinite(return_pct) else 0.0
        with self._lock:
            prev_status = self._status
            self._returns.append(r)
            self._trades_observed += 1
            self._last_updated_at = ts

            if not self.enabled:
                self._status = "NORMAL"
                return self._status_dict_locked(prev_status=prev_status, transitioned=False)

            if self._trades_observed < self.min_trades:
                self._status = "NORMAL"
                return self._status_dict_locked(prev_status=prev_status, transitioned=False)

            if self._ref_mu is None or self._ref_sigma is None:
                raw_mean, raw_std = self._mean_std(list(self._returns))
                # Strategy edge baseline cannot reward sustained negative expectancy.
                self._ref_mu = max(0.0, raw_mean)
                self._ref_sigma = max(0.005, raw_std)

            if self._trades_observed == self.min_trades:
                # If the initial warm-up itself is already consistently negative, start evaluating right away.
                if sum(self._returns) < 0.0:
                    z_raw = (r - self._ref_mu) / self._ref_sigma
                    z_t = max(-5.0, min(5.0, z_raw))
                    self._cusum_stat = max(0.0, self._cusum_stat + (-z_t) - self.slack_k)
            else:
                z_raw = (r - self._ref_mu) / self._ref_sigma
                z_t = max(-5.0, min(5.0, z_raw))
                self._cusum_stat = max(0.0, self._cusum_stat + (-z_t) - self.slack_k)
                if self._cusum_stat == 0.0 and not self._latched_paused:
                    # Slowly refresh baseline only while system is healthy (S_t == 0).
                    raw_mean, raw_std = self._mean_std(list(self._returns))
                    self._ref_mu = max(0.0, 0.85 * self._ref_mu + 0.15 * max(0.0, raw_mean))
                    self._ref_sigma = max(0.005, 0.85 * self._ref_sigma + 0.15 * raw_std)

            self._status = self._evaluate_status_locked()
            transitioned = self._status != prev_status
            return self._status_dict_locked(prev_status=prev_status, transitioned=transitioned)

    def get_size_multiplier(self) -> float:
        with self._lock:
            if not self.enabled or self.action == "alert_only":
                return 1.0
            if self._status == "PAUSED":
                return 0.0
            if self._status == "THROTTLED":
                return 0.5
            return 1.0

    def is_paused(self) -> bool:
        with self._lock:
            return self.enabled and self.action != "alert_only" and self._status == "PAUSED"

    def reset(self, now: Optional[float] = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            prev_status = self._status
            self._cusum_stat = 0.0
            self._latched_paused = False
            self._status = "NORMAL"
            self._ref_mu = None
            self._ref_sigma = None
            self._returns.clear()
            self._trades_observed = 0
            self._last_reset_at = ts
            self._last_updated_at = ts
            return self._status_dict_locked(prev_status=prev_status, transitioned=(prev_status != "NORMAL"))

    def _status_dict_locked(
        self,
        *,
        prev_status: Optional[str] = None,
        transitioned: bool = False,
    ) -> dict[str, Any]:
        mult = 1.0
        if self.enabled and self.action != "alert_only":
            if self._status == "PAUSED":
                mult = 0.0
            elif self._status == "THROTTLED":
                mult = 0.5
        out = {
            "enabled": self.enabled,
            "action": self.action,
            "status": self._status,
            "stat": round(self._cusum_stat, 4),
            "threshold_h": self.threshold_h,
            "hard_threshold_h": self.hard_threshold_h,
            "slack_k": self.slack_k,
            "min_trades": self.min_trades,
            "trades_observed": self._trades_observed,
            "multiplier": mult,
            "ref_mu": round(self._ref_mu, 6) if self._ref_mu is not None else None,
            "ref_sigma": round(self._ref_sigma, 6) if self._ref_sigma is not None else None,
            "last_updated_at": self._last_updated_at,
            "last_reset_at": self._last_reset_at,
        }
        if prev_status is not None:
            out["prev_status"] = prev_status
            out["transitioned"] = transitioned
        return out

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_dict_locked()

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "returns": list(self._returns),
                "cusum_stat": float(self._cusum_stat),
                "trades_observed": int(self._trades_observed),
                "ref_mu": self._ref_mu,
                "ref_sigma": self._ref_sigma,
                "status": self._status,
                "latched_paused": bool(self._latched_paused),
                "last_updated_at": self._last_updated_at,
                "last_reset_at": self._last_reset_at,
            }

    def load_dict(self, data: Optional[dict[str, Any]]) -> None:
        if not isinstance(data, dict):
            return
        with self._lock:
            self._returns.clear()
            for v in data.get("returns", []) or []:
                try:
                    fv = float(v)
                    if math.isfinite(fv):
                        self._returns.append(fv)
                except (TypeError, ValueError):
                    pass
            try:
                self._cusum_stat = max(0.0, float(data.get("cusum_stat", 0.0) or 0.0))
            except (TypeError, ValueError):
                self._cusum_stat = 0.0
            self._trades_observed = max(0, int(data.get("trades_observed", len(self._returns)) or 0))
            raw_mu = data.get("ref_mu")
            raw_sig = data.get("ref_sigma")
            self._ref_mu = float(raw_mu) if raw_mu is not None else None
            self._ref_sigma = max(0.005, float(raw_sig)) if raw_sig is not None else None
            self._latched_paused = bool(data.get("latched_paused", False))
            self._last_updated_at = (
                float(data["last_updated_at"]) if data.get("last_updated_at") is not None else None
            )
            self._last_reset_at = (
                float(data["last_reset_at"]) if data.get("last_reset_at") is not None else None
            )
            self._status = self._evaluate_status_locked()
