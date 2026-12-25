"""Risk management guards, cooldowns, fee-adjusted sizing, and exit levels."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Optional

from strategy.drift_monitor import CusumDriftMonitor
from strategy.trade_policy import compute_atr_bracket, compute_bracket

if TYPE_CHECKING:
    from core.config import RiskConfig
    from core.database import DatabaseManager

logger = logging.getLogger(__name__)

_HUNDRED = Decimal("100")
_ZERO = Decimal("0")
_BTC_HISTORY_MAXLEN = 1000


def _fmt_signed_usd(value: float) -> str:
    """Format a USD float with leading sign before the dollar symbol."""
    return f"-${abs(value):.2f}" if value < 0 else f"${value:.2f}"


class RiskManager:
    """Enforces trading risk limits, cooldowns, and position exit calculations."""

    def __init__(
        self,
        config: RiskConfig,
        state: Any,
        db: Optional[DatabaseManager] = None,
    ) -> None:
        self.config = config
        self.state = state
        self.db = db
        self._cooldowns: dict[str, float] = {}
        self._loss_streak: int = 0
        self._loss_streak_pause_until: float = 0.0
        self._daily_entries: int = 0
        self._daily_entries_date: str = self._utc_date()
        self._rolling_pnl_history: list[float] = []
        self._btc_price_history: deque[tuple[float, float]] = deque()
        self._last_btc_price_ts: Optional[float] = None
        self._pair_daily_pnl: dict[str, float] = {}
        self._pair_quarantined: set[str] = set()
        self._pending_partial_pnl: dict[str, float] = {}
        self._pending_partial_notional: dict[str, float] = {}
        self._pair_locks: dict[str, dict[str, Any]] = {}
        self._last_breaker_log_ts: Optional[float] = None
        self._last_btc_stale_log_ts: Optional[float] = None
        self._lock = threading.RLock()
        self.cusum_monitor = CusumDriftMonitor(**self._cusum_params_from_config(config))
        self._load_persisted_state()

    @staticmethod
    def _cusum_params_from_config(config: Any) -> dict[str, Any]:
        raw_min = getattr(config, "cusum_min_trades", None)
        raw_slack = getattr(config, "cusum_slack_k", None)
        raw_h = getattr(config, "cusum_threshold_h", None)
        raw_hard = getattr(config, "cusum_hard_threshold_h", None)
        return {
            "enabled": bool(getattr(config, "cusum_enabled", True)),
            "min_trades": int(raw_min) if raw_min is not None else 15,
            "slack_k": float(raw_slack) if raw_slack is not None else 0.5,
            "threshold_h": float(raw_h) if raw_h is not None else 4.0,
            "hard_threshold_h": float(raw_hard) if raw_hard is not None else 6.0,
            "action": str(getattr(config, "cusum_action", "throttle") or "throttle"),
        }

    def _sync_cusum_config(self) -> None:
        self.cusum_monitor.sync_config(**self._cusum_params_from_config(self.config))

    @staticmethod
    def _utc_date(ts: Optional[float] = None) -> str:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else datetime.now(timezone.utc)
        return dt.strftime("%Y-%m-%d")

    def _load_persisted_state(self) -> None:
        if self.db is None:
            return
        data = self.db.get_risk_state("risk_runtime")
        if data:
            self._cooldowns = {str(k): float(v) for k, v in data.get("cooldowns", {}).items()}
            self._loss_streak = int(data.get("loss_streak", 0))
            self._loss_streak_pause_until = float(data.get("loss_streak_pause_until", 0.0))
            self._daily_entries = int(data.get("daily_entries", 0))
            self._daily_entries_date = str(data.get("daily_entries_date", self._utc_date()))
            self._rolling_pnl_history = [float(x) for x in data.get("rolling_pnl_history", [])]
            self._pair_daily_pnl = {str(k): float(v) for k, v in data.get("pair_daily_pnl", {}).items()}
            self._pair_quarantined = {str(s) for s in data.get("pair_quarantined", [])}
            self._pending_partial_pnl = {
                str(k).upper(): float(v) for k, v in (data.get("pending_partial_pnl") or {}).items()
            }
            self._pending_partial_notional = {
                str(k).upper(): float(v) for k, v in (data.get("pending_partial_notional") or {}).items()
            }
            self._roll_daily_entries_if_needed()
        cusum_data = self.db.get_risk_state("cusum_drift_v1")
        if cusum_data:
            self.cusum_monitor.load_dict(cusum_data)
        get_locks = getattr(self.db, "get_active_pair_locks", None)
        if callable(get_locks):
            try:
                for item in get_locks(now_ts=0.0) or []:
                    sym = str(item.get("symbol", "")).upper()
                    if sym:
                        self._pair_locks[sym] = dict(item)
            except Exception as exc:
                logger.warning("Failed to load persisted pair locks from DB: %s", exc)

    def lock_pair(
        self,
        symbol: str,
        minutes: float,
        reason: str = "manual",
        now: Optional[float] = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        sym = symbol.strip().upper() or "*"
        mins = max(0.1, float(minutes))
        expires_at = ts + mins * 60.0
        entry = {
            "symbol": sym,
            "expires_at": expires_at,
            "remaining_seconds": mins * 60.0,
            "reason": str(reason or "manual"),
        }
        with self._lock:
            self._pair_locks[sym] = entry
            upsert = getattr(self.db, "upsert_pair_lock", None)
            if callable(upsert):
                upsert(sym, expires_at, entry["reason"])
        return dict(entry)

    def unlock_pair(self, symbol: str) -> bool:
        sym = symbol.strip().upper() or "*"
        with self._lock:
            existed = sym in self._pair_locks
            self._pair_locks.pop(sym, None)
            delete_fn = getattr(self.db, "delete_pair_lock", None)
            if callable(delete_fn):
                existed = bool(delete_fn(sym)) or existed
        return existed

    def get_active_pair_locks(self, now: Optional[float] = None) -> list[dict[str, Any]]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            expired = [k for k, v in self._pair_locks.items() if float(v.get("expires_at", 0.0)) <= ts]
            for k in expired:
                self._pair_locks.pop(k, None)
            out: list[dict[str, Any]] = []
            for sym in sorted(self._pair_locks):
                item = self._pair_locks[sym]
                exp = float(item.get("expires_at", 0.0))
                out.append(
                    {
                        "symbol": sym,
                        "expires_at": exp,
                        "remaining_seconds": round(max(0.0, exp - ts), 1),
                        "reason": str(item.get("reason", "manual")),
                    }
                )
            return out

    def _get_cash_usdt_and_spot_mtm(self) -> tuple[float, float, bool]:
        """Return (cash_usdt, open_spot_mtm_usdt, has_cash_balance_in_state)."""
        cash = 0.0
        has_cash_bal = False
        get_bal = getattr(self.state, "get_asset_balance", None) or getattr(self.state, "get_balance", None)
        if callable(get_bal):
            try:
                val = float(get_bal("USDT"))
                if math.isfinite(val) and val > 0.0:
                    cash = val
                    has_cash_bal = True
            except (TypeError, ValueError):
                pass
        if not has_cash_bal:
            try:
                raw_b = getattr(self.state, "balance_usdt", 0.0)
                val = float(raw_b) if raw_b is not None else 0.0
                if math.isfinite(val) and val > 0.0:
                    cash = val
                    has_cash_bal = True
            except (TypeError, ValueError):
                pass

        raw_positions = self.state.get_positions() if hasattr(self.state, "get_positions") else []
        pos_iter = raw_positions.values() if isinstance(raw_positions, dict) else (raw_positions or ())
        get_depth = getattr(self.state, "get_depth", None)
        spot_val = 0.0
        for pos in pos_iter:
            if not isinstance(pos, dict):
                continue
            sym = str(pos.get("symbol", "")).upper()
            try:
                qty = float(pos.get("quantity", 0.0) or 0.0)
                price = float(pos.get("entry_price", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if qty <= 0.0:
                continue
            if callable(get_depth) and sym:
                try:
                    depth = get_depth(sym)
                    if isinstance(depth, dict):
                        m = float(depth.get("mid_price", 0.0) or 0.0)
                        if math.isfinite(m) and m > 0.0:
                            price = m
                except Exception:
                    pass
            if price > 0.0:
                spot_val += qty * price
        return cash, spot_val, has_cash_bal

    def compute_mtm_equity(self) -> float:
        """Compute cash USDT plus live mark-to-market spot valuation of open positions."""
        cash, spot_val, _ = self._get_cash_usdt_and_spot_mtm()
        return round(cash + spot_val, 4)

    def compute_unrealized_pnl(self) -> float:
        """Compute live unrealized PnL (USD) across open positions using current L2 mid prices."""
        raw_positions = self.state.get_positions() if hasattr(self.state, "get_positions") else []
        pos_iter = raw_positions.values() if isinstance(raw_positions, dict) else (raw_positions or ())
        get_depth = getattr(self.state, "get_depth", None)
        total = 0.0
        for pos in pos_iter:
            if not isinstance(pos, dict):
                continue
            sym = str(pos.get("symbol", "")).upper()
            try:
                qty = float(pos.get("quantity", 0.0) or 0.0)
                entry = float(pos.get("entry_price", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if qty <= 0.0 or entry <= 0.0 or not callable(get_depth) or not sym:
                continue
            try:
                depth = get_depth(sym)
                if isinstance(depth, dict):
                    mid = float(depth.get("mid_price", 0.0) or 0.0)
                    if math.isfinite(mid) and mid > 0.0:
                        total += (mid - entry) * qty
            except Exception:
                logger.warning("unrealized PnL calc failed; daily-loss may be understated", exc_info=True)
        return round(total, 4)

    def _rolling_window_size(self) -> int:
        raw = getattr(self.config, "rolling_drawdown_window_trades", 50)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return max(1, int(raw))
        return 50

    def _persist_state(self) -> None:
        if self.db is None:
            return
        win = self._rolling_window_size()
        self.db.set_risk_state(
            "risk_runtime",
            {
                "cooldowns": self._cooldowns,
                "loss_streak": self._loss_streak,
                "loss_streak_pause_until": self._loss_streak_pause_until,
                "daily_entries": self._daily_entries,
                "daily_entries_date": self._daily_entries_date,
                "rolling_pnl_history": self._rolling_pnl_history[-win:],
                "pair_daily_pnl": self._pair_daily_pnl,
                "pair_quarantined": sorted(self._pair_quarantined),
                "pending_partial_pnl": dict(self._pending_partial_pnl),
                "pending_partial_notional": dict(self._pending_partial_notional),
            },
        )

    def _persist_cusum_state(self) -> None:
        if self.db is None:
            return
        self.db.set_risk_state("cusum_drift_v1", self.cusum_monitor.to_dict())

    def reset_cusum(self, now: Optional[float] = None) -> dict[str, Any]:
        """Reset CUSUM alpha-decay drift state and persist cleanly to SQLite."""
        with self._lock:
            self._sync_cusum_config()
            status = self.cusum_monitor.reset(now=now)
            self._persist_cusum_state()
            return status

    def _roll_daily_entries_if_needed(self, ts: Optional[float] = None) -> None:
        today = self._utc_date(ts)
        if self._daily_entries_date != today:
            self._daily_entries_date = today
            self._daily_entries = 0
            self._pair_daily_pnl.clear()
            self._pair_quarantined.clear()
            if bool(getattr(self.config, "rolling_drawdown_reset_daily", False)):
                self._rolling_pnl_history.clear()

    def update_btc_price(self, price: float, now: Optional[float] = None) -> None:
        """Record a BTCUSDT price sample for the crash regime guard."""
        if price <= 0:
            return
        ts = time.time() if now is None else float(now)
        window = max(0, int(getattr(self.config, "btc_crash_window_seconds", 900)))
        with self._lock:
            self._btc_price_history.append((ts, float(price)))
            self._last_btc_price_ts = ts
            if window > 0:
                cutoff = ts - window
                while self._btc_price_history and self._btc_price_history[0][0] < cutoff:
                    self._btc_price_history.popleft()
            else:
                while len(self._btc_price_history) > _BTC_HISTORY_MAXLEN:
                    self._btc_price_history.popleft()

    @staticmethod
    def _in_utc_session_window(ts: float, windows: list[str]) -> bool:
        """Return True if UTC timestamp falls within any configured HH:MM-HH:MM window."""
        if not windows:
            return True
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        current_min = dt.hour * 60 + dt.minute
        for raw in windows:
            parts = raw.split("-")
            if len(parts) != 2:
                continue
            try:
                sh, sm = (int(x) for x in parts[0].strip().split(":"))
                eh, em = (int(x) for x in parts[1].strip().split(":"))
            except ValueError:
                continue
            start_min = sh * 60 + sm
            end_min = eh * 60 + em
            if start_min <= end_min:
                if start_min <= current_min < end_min:
                    return True
            else:
                if current_min >= start_min or current_min < end_min:
                    return True
        return False

    def check_total_exposure(self, new_and_pending_usdt: Decimal) -> tuple[bool, Decimal]:
        """Return ``(allowed, total)`` for open positions (at mid) plus new and pending buys.

        ``risk.max_total_exposure_usdt <= 0`` disables the cap. Never consulted on exits.
        """
        cap = Decimal(str(getattr(self.config, "max_total_exposure_usdt", 0.0) or 0.0))
        if cap <= _ZERO:
            return True, _ZERO
        open_usdt = self._get_cash_usdt_and_spot_mtm()[1]
        total = Decimal(str(round(open_usdt, 8))) + new_and_pending_usdt
        return total <= cap, total

    def check_total_open_risk(self, new_and_pending_usdt: Decimal) -> tuple[bool, Decimal]:
        """Return ``(allowed, total)`` capital lost if every stop filled, plus new and pending buys.

        ``risk.max_total_open_risk_usdt <= 0`` disables the cap. A position with no stop counts in full.
        Gaps and slippage past a stop are not modelled.
        """
        cap = Decimal(str(getattr(self.config, "max_total_open_risk_usdt", 0.0) or 0.0))
        if cap <= _ZERO:
            return True, _ZERO
        total = new_and_pending_usdt
        for pos in self.state.get_positions():
            entry = Decimal(str(pos.get("entry_price") or 0))
            stop = Decimal(str(pos.get("stop_loss_price") or 0))
            qty = Decimal(str(pos.get("quantity") or 0))
            total += max(_ZERO, entry - stop) * qty
        return total <= cap, total

    def can_open_position(
        self,
        symbol: str,
        now: Optional[float] = None,
        *,
        pending_entry_count: int = 0,
    ) -> tuple[bool, str]:
        """Return ``(allowed, reason)`` indicating whether a new position may be opened."""
        if not self.state.is_running:
            return False, "bot_paused"
        if getattr(self.state, "reconcile_required", False) is True:
            return False, "reconciliation_required"

        daily_pnl = (
            float(self.state.get_daily_pnl())
            if hasattr(self.state, "get_daily_pnl")
            else float(getattr(self.state, "daily_pnl", 0.0) or 0.0)
        )
        include_unrl = bool(getattr(self.config, "include_unrealized_in_daily_loss", True))
        unrealized_pnl = self.compute_unrealized_pnl()
        effective_daily_pnl = daily_pnl + (unrealized_pnl if include_unrl else 0.0)

        if effective_daily_pnl <= -self.config.daily_max_loss_usdt:
            mono = time.monotonic()
            with self._lock:
                should_log = (
                    self._last_breaker_log_ts is None
                    or (mono - self._last_breaker_log_ts) >= 60.0
                )
                if should_log:
                    self._last_breaker_log_ts = mono
            if should_log:
                logger.warning(
                    "Daily loss circuit breaker active for %s (effective_pnl=%.2f, realized=%.2f, unrealized=%.2f, limit=-%.2f)",
                    symbol,
                    effective_daily_pnl,
                    daily_pnl,
                    unrealized_pnl,
                    self.config.daily_max_loss_usdt,
                )
            return False, "daily_loss_circuit_breaker"

        if self.state.get_position(symbol) is not None:
            return False, "position_already_open"

        pending_cnt = max(0, int(pending_entry_count or 0))
        if (len(self.state.get_positions()) + pending_cnt) >= self.config.max_open_positions:
            return False, "max_open_positions_reached"

        ts = time.time() if now is None else float(now)
        sym = symbol.upper()
        profit_lock = float(getattr(self.config, "daily_profit_lock_usdt", 0.0) or 0.0)
        if profit_lock > 0.0 and daily_pnl >= profit_lock:
            return False, "daily_profit_lock"

        with self._lock:
            self._roll_daily_entries_if_needed(ts)
            for lock_key, code in (("*", "global_pair_lock"), (sym, "pair_locked")):
                lock_item = self._pair_locks.get(lock_key)
                if lock_item is not None:
                    if float(lock_item.get("expires_at", 0.0)) > ts:
                        return False, code
                    self._pair_locks.pop(lock_key, None)

            if (
                self.config.max_trades_per_day > 0
                and (self._daily_entries + pending_cnt) >= self.config.max_trades_per_day
            ):
                return False, "max_trades_per_day"

            if getattr(self.config, "pair_daily_max_loss_usdt", 0.0) > 0 and sym in self._pair_quarantined:
                return False, "pair_daily_quarantine"

            utc_windows = getattr(self.config, "utc_session_windows", None)
            if utc_windows and not self._in_utc_session_window(ts, utc_windows):
                return False, "outside_utc_session_window"

            btc_drop_pct = float(getattr(self.config, "btc_crash_drop_pct", 0.0) or 0.0)
            if btc_drop_pct > 0:
                btc_feed_reason = self._btc_feed_stale_reason_locked(ts)
                if btc_feed_reason is not None:
                    mono = time.monotonic()
                    if self._last_btc_stale_log_ts is None or (mono - self._last_btc_stale_log_ts) >= 60.0:
                        self._last_btc_stale_log_ts = mono
                        stale_sec = int(getattr(self.config, "btc_crash_stale_seconds", 120))
                        logger.warning(
                            "BTCUSDT feed %s (stale_limit=%ss); failing closed on btc_crash_guard",
                            btc_feed_reason,
                            stale_sec,
                        )
                    return False, btc_feed_reason
                if self._is_btc_crash_active_locked(ts):
                    return False, "btc_crash_guard"

            if self._loss_streak_pause_until > 0.0 and ts >= self._loss_streak_pause_until:
                self._loss_streak = 0
                self._loss_streak_pause_until = 0.0
                self._persist_state()
            if (
                self.config.max_loss_streak > 0
                and self._loss_streak >= self.config.max_loss_streak
                and ts < self._loss_streak_pause_until
            ):
                return False, "loss_streak_pause"

            if (
                self.config.rolling_drawdown_limit_usdt > 0
                and self._compute_rolling_drawdown_locked() >= self.config.rolling_drawdown_limit_usdt
            ):
                return False, "rolling_drawdown_limit"

            self._sync_cusum_config()
            if self.cusum_monitor.is_paused():
                return False, "cusum_alpha_decay_pause"

            last_ts = self._cooldowns.get(sym)

        if last_ts is not None and (ts - last_ts) < self.config.symbol_cooldown_seconds:
            return False, "symbol_in_cooldown"

        return True, "ok"

    def _compute_rolling_drawdown_locked(self) -> float:
        """Compute peak-to-trough drawdown across the rolling PnL window (caller holds lock)."""
        win = self._rolling_window_size()
        equity = 0.0
        peak = 0.0
        for pnl in self._rolling_pnl_history[-win:]:
            equity += pnl
            if equity > peak:
                peak = equity
        return max(0.0, peak - equity)

    def _btc_feed_stale_reason_locked(self, ts: float) -> Optional[str]:
        """Return fail-closed reason when BTC crash guard is enabled but BTC feed is unavailable/stale."""
        btc_drop_pct = float(getattr(self.config, "btc_crash_drop_pct", 0.0) or 0.0)
        if btc_drop_pct <= 0:
            return None
        if self._last_btc_price_ts is None:
            return "btc_feed_unavailable"
        stale_sec = int(getattr(self.config, "btc_crash_stale_seconds", 120))
        if (ts - self._last_btc_price_ts) > stale_sec:
            return "btc_feed_stale"
        return None

    def _is_btc_crash_active_locked(self, ts: float) -> bool:
        """Return True when BTC drawdown over the configured window breaches limit (caller holds lock)."""
        btc_drop_pct = float(getattr(self.config, "btc_crash_drop_pct", 0.0) or 0.0)
        if btc_drop_pct <= 0 or self._btc_feed_stale_reason_locked(ts) is not None:
            return False
        window = max(0, int(getattr(self.config, "btc_crash_window_seconds", 900)))
        cutoff = ts - window if window > 0 else 0.0
        recent = [(t, p) for t, p in self._btc_price_history if t >= cutoff]
        if not recent:
            return False
        peak = max(p for _, p in recent)
        latest = recent[-1][1]
        return peak > 0 and ((peak - latest) / peak) * 100.0 >= btc_drop_pct

    def get_runtime_status(self, now: Optional[float] = None) -> dict[str, Any]:
        """Return a thread-safe snapshot of runtime risk guard and circuit breaker states."""
        ts = time.time() if now is None else float(now)
        daily_pnl = (
            float(self.state.get_daily_pnl())
            if hasattr(self.state, "get_daily_pnl")
            else float(getattr(self.state, "daily_pnl", 0.0) or 0.0)
        )
        unrealized_pnl = self.compute_unrealized_pnl()
        include_unrl = bool(getattr(self.config, "include_unrealized_in_daily_loss", True))
        effective_daily_pnl = daily_pnl + (unrealized_pnl if include_unrl else 0.0)
        with self._lock:
            self._roll_daily_entries_if_needed(ts)
            self._sync_cusum_config()
            max_loss_streak = int(getattr(self.config, "max_loss_streak", 0) or 0)
            if self._loss_streak_pause_until > 0.0 and ts >= self._loss_streak_pause_until:
                self._loss_streak = 0
                self._loss_streak_pause_until = 0.0
                self._persist_state()
            loss_streak_paused = (
                max_loss_streak > 0
                and self._loss_streak >= max_loss_streak
                and ts < self._loss_streak_pause_until
            )
            loss_streak_pause_remaining_s = (
                max(0.0, self._loss_streak_pause_until - ts)
                if loss_streak_paused
                else 0.0
            )
            active_cooldowns: dict[str, float] = {}
            cooldown_sec = float(self.config.symbol_cooldown_seconds)
            if cooldown_sec > 0:
                for sym, last_ts in self._cooldowns.items():
                    rem = cooldown_sec - (ts - last_ts)
                    if rem > 0:
                        active_cooldowns[sym] = rem

            btc_feed_reason = self._btc_feed_stale_reason_locked(ts)
            btc_feed_stale = btc_feed_reason is not None
            btc_crash_active = self._is_btc_crash_active_locked(ts)
            btc_drop_pct = float(getattr(self.config, "btc_crash_drop_pct", 0.0) or 0.0)
            btc_window_sec = max(0, int(getattr(self.config, "btc_crash_window_seconds", 900) or 0))

            utc_windows = getattr(self.config, "utc_session_windows", None)
            in_utc_session = (
                True
                if not utc_windows
                else self._in_utc_session_window(ts, utc_windows)
            )

            daily_loss_limit = float(getattr(self.config, "daily_max_loss_usdt", 0.0) or 0.0)
            daily_loss_breaker_active = (
                daily_loss_limit > 0.0 and effective_daily_pnl <= -daily_loss_limit
            )
            profit_lock = float(getattr(self.config, "daily_profit_lock_usdt", 0.0) or 0.0)
            daily_profit_lock_active = profit_lock > 0.0 and daily_pnl >= profit_lock
            active_locks = self.get_active_pair_locks(now=ts)

            rolling_dd = self._compute_rolling_drawdown_locked()
            rolling_dd_limit = float(getattr(self.config, "rolling_drawdown_limit_usdt", 0.0) or 0.0)
            rolling_dd_active = (
                rolling_dd_limit > 0.0 and rolling_dd >= rolling_dd_limit
            )
            cusum_status = self.cusum_monitor.get_status()

            max_trades = int(getattr(self.config, "max_trades_per_day", 0) or 0)
            max_trades_reached = max_trades > 0 and self._daily_entries >= max_trades

            active_breakers: list[dict[str, Any]] = []
            if daily_loss_breaker_active:
                active_breakers.append(
                    {
                        "code": "daily_loss_circuit_breaker",
                        "label": "Daily Loss Circuit Breaker",
                        "severity": "critical",
                        "detail": (
                            f"MTM Daily PnL {_fmt_signed_usd(effective_daily_pnl)} "
                            f"(realized {_fmt_signed_usd(daily_pnl)}, unreal {_fmt_signed_usd(unrealized_pnl)}) "
                            f"<= limit -${daily_loss_limit:.2f}"
                        ),
                        "reset_hint": "Resets at 00:00 UTC or raise daily_max_loss_usdt",
                    }
                )
            if rolling_dd_active:
                active_breakers.append(
                    {
                        "code": "rolling_drawdown_limit",
                        "label": "Rolling Drawdown Limit",
                        "severity": "critical",
                        "detail": (
                            f"Rolling DD ${rolling_dd:.2f} >= limit ${rolling_dd_limit:.2f}"
                            f" (last {self._rolling_window_size()} trades)"
                        ),
                        "reset_hint": (
                            "Resets at 00:00 UTC or raise rolling_drawdown_limit_usdt"
                            if getattr(self.config, "rolling_drawdown_reset_daily", False)
                            else "Multi-day window: recover via winning trades or raise rolling_drawdown_limit_usdt"
                        ),
                    }
                )
            if cusum_status["status"] == "PAUSED":
                active_breakers.append(
                    {
                        "code": "cusum_alpha_decay_pause",
                        "label": "CUSUM Alpha Decay Pause",
                        "severity": "critical",
                        "detail": (
                            f"CUSUM S_t={cusum_status['stat']:.2f} "
                            f"(threshold h={cusum_status['threshold_h']:.1f} / hard={cusum_status['hard_threshold_h']:.1f})"
                        ),
                        "reset_hint": "Reset via POST /api/v1/risk/cusum/reset or Telegram /cusum_reset",
                    }
                )
            elif cusum_status["status"] == "THROTTLED":
                active_breakers.append(
                    {
                        "code": "cusum_alpha_decay_throttle",
                        "label": "CUSUM Alpha Decay Throttle (0.5x)",
                        "severity": "warning",
                        "detail": (
                            f"CUSUM S_t={cusum_status['stat']:.2f} >= h={cusum_status['threshold_h']:.1f} — sizing scaled to 50%"
                        ),
                        "reset_hint": "Reset via /cusum_reset or recovers automatically on positive performance",
                    }
                )
            if loss_streak_paused:
                mins, secs = divmod(int(math.ceil(loss_streak_pause_remaining_s)), 60)
                rem_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"
                active_breakers.append(
                    {
                        "code": "loss_streak_pause",
                        "label": "Loss Streak Pause",
                        "severity": "critical",
                        "detail": f"Loss streak {self._loss_streak}/{max_loss_streak} — paused {rem_str}",
                        "reset_hint": "Auto-resumes when pause timer expires or raise max_loss_streak",
                    }
                )
            if btc_feed_stale:
                stale_sec = int(getattr(self.config, "btc_crash_stale_seconds", 120))
                active_breakers.append(
                    {
                        "code": btc_feed_reason,
                        "label": (
                            "BTC Feed Unavailable"
                            if btc_feed_reason == "btc_feed_unavailable"
                            else "BTC Feed Stale"
                        ),
                        "severity": "critical",
                        "detail": (
                            "No BTCUSDT price sample received yet while BTC crash guard is enabled"
                            if btc_feed_reason == "btc_feed_unavailable"
                            else f"BTCUSDT feed stale (>{stale_sec}s) while BTC crash guard is enabled"
                        ),
                        "reset_hint": "Auto-clears once fresh BTCUSDT market depth resumes",
                    }
                )
            if btc_crash_active:
                active_breakers.append(
                    {
                        "code": "btc_crash_guard",
                        "label": "BTC Crash Guard",
                        "severity": "critical",
                        "detail": f"BTC dropped >= {btc_drop_pct:.2f}% within {btc_window_sec}s window",
                        "reset_hint": "Auto-clears when BTC drawdown recovers",
                    }
                )
            if max_trades_reached:
                active_breakers.append(
                    {
                        "code": "max_trades_per_day",
                        "label": "Daily Trade Limit",
                        "severity": "warning",
                        "detail": f"Daily entries {self._daily_entries} / {max_trades} reached",
                        "reset_hint": "Resets at 00:00 UTC or raise max_trades_per_day",
                    }
                )
            if not in_utc_session:
                active_breakers.append(
                    {
                        "code": "outside_utc_session_window",
                        "label": "Outside UTC Session",
                        "severity": "warning",
                        "detail": f"Current UTC time outside windows ({', '.join(utc_windows or [])})",
                        "reset_hint": "Resumes automatically at next UTC session window",
                    }
                )
            if daily_profit_lock_active:
                active_breakers.append(
                    {
                        "code": "daily_profit_lock",
                        "label": "Daily Profit Lock",
                        "severity": "warning",
                        "detail": f"Daily PnL {_fmt_signed_usd(daily_pnl)} >= target +${profit_lock:.2f}",
                        "reset_hint": "Resets at 00:00 UTC or raise daily_profit_lock_usdt",
                    }
                )
            if any(lk["symbol"] == "*" for lk in active_locks):
                active_breakers.append(
                    {
                        "code": "global_pair_lock",
                        "label": "Manual Global Entry Lock",
                        "severity": "warning",
                        "detail": "All new entries paused via manual '*' pair lock",
                        "reset_hint": "Unlock via System & Diagnostics or Telegram /unlock *",
                    }
                )

            return {
                "loss_streak": self._loss_streak,
                "max_loss_streak": max_loss_streak,
                "loss_streak_paused": loss_streak_paused,
                "loss_streak_pause_remaining_s": loss_streak_pause_remaining_s,
                "daily_entries": self._daily_entries,
                "max_trades_per_day": self.config.max_trades_per_day,
                "max_trades_reached": max_trades_reached,
                "daily_pnl": round(daily_pnl, 4),
                "unrealized_pnl": round(unrealized_pnl, 4),
                "effective_daily_pnl": round(effective_daily_pnl, 4),
                "daily_max_loss_usdt": daily_loss_limit,
                "daily_loss_breaker_active": daily_loss_breaker_active,
                "daily_profit_lock_usdt": profit_lock,
                "daily_profit_lock_active": daily_profit_lock_active,
                "mtm_equity_usdt": self.compute_mtm_equity(),
                "cusum": cusum_status,
                "active_pair_locks": active_locks,
                "rolling_drawdown_usdt": round(rolling_dd, 4),
                "rolling_drawdown_limit_usdt": rolling_dd_limit,
                "rolling_drawdown_active": rolling_dd_active,
                "pair_quarantined": sorted(self._pair_quarantined),
                "active_cooldowns": active_cooldowns,
                "btc_crash_active": btc_crash_active,
                "btc_feed_stale": btc_feed_stale,
                "btc_feed_reason": btc_feed_reason,
                "in_utc_session": in_utc_session,
                "circuit_breaker_active": len(active_breakers) > 0,
                "active_breakers": active_breakers,
            }

    def record_entry(self, symbol: str, now: Optional[float] = None) -> None:
        """Record a new position entry for cooldown and daily trade count."""
        ts = time.time() if now is None else float(now)
        sym = symbol.upper()
        with self._lock:
            self._roll_daily_entries_if_needed(ts)
            self._cooldowns[sym] = ts
            self._daily_entries += 1
            self._pending_partial_pnl.pop(sym, None)
            self._pending_partial_notional.pop(sym, None)
            self._persist_state()

    def record_trade_result(
        self,
        symbol: str,
        realized_pnl: Decimal,
        now: Optional[float] = None,
        *,
        is_partial: bool = False,
        notional_usdt: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Record trade PnL, accumulating partial legs until final close for drawdown, streak, and CUSUM."""
        ts = time.time() if now is None else float(now)
        sym = symbol.upper()
        pnl_dec = realized_pnl if isinstance(realized_pnl, Decimal) else Decimal(str(realized_pnl))
        pnl_float = float(pnl_dec)
        cusum_transition: Optional[dict[str, Any]] = None
        with self._lock:
            self._roll_daily_entries_if_needed(ts)
            self._pair_daily_pnl[sym] = self._pair_daily_pnl.get(sym, 0.0) + pnl_float
            pair_limit = float(getattr(self.config, "pair_daily_max_loss_usdt", 0.0))
            if pair_limit > 0 and self._pair_daily_pnl[sym] <= -pair_limit:
                self._pair_quarantined.add(sym)

            if is_partial:
                self._pending_partial_pnl[sym] = self._pending_partial_pnl.get(sym, 0.0) + pnl_float
                if notional_usdt is not None and float(notional_usdt) > 0.0:
                    self._pending_partial_notional[sym] = (
                        self._pending_partial_notional.get(sym, 0.0) + float(notional_usdt)
                    )
                self._persist_state()
                return None

            pending_pnl = self._pending_partial_pnl.pop(sym, 0.0)
            pending_notional = self._pending_partial_notional.pop(sym, 0.0)
            combined_pnl_dec = pnl_dec + Decimal(str(pending_pnl))
            combined_pnl_float = float(combined_pnl_dec)

            self._cooldowns[sym] = ts
            if combined_pnl_dec < _ZERO:
                self._loss_streak += 1
                if (
                    self.config.max_loss_streak > 0
                    and self._loss_streak >= self.config.max_loss_streak
                ):
                    self._loss_streak_pause_until = ts + self.config.loss_streak_pause_seconds
            else:
                self._loss_streak = 0
                self._loss_streak_pause_until = 0.0

            win = self._rolling_window_size()
            self._rolling_pnl_history.append(combined_pnl_float)
            if len(self._rolling_pnl_history) > win:
                self._rolling_pnl_history = self._rolling_pnl_history[-win:]

            self._sync_cusum_config()
            if bool(getattr(self.config, "cusum_enabled", True)):
                final_notional = float(notional_usdt) if (notional_usdt is not None and float(notional_usdt) > 0.0) else 0.0
                total_notional = final_notional + pending_notional
                ref_notional = (
                    total_notional
                    if total_notional > 0.0
                    else float(getattr(self.config, "order_quote_usdt", 25.0) or 25.0)
                )
                ret_pct = (combined_pnl_float / ref_notional) if ref_notional > 0.0 else 0.0
                res = self.cusum_monitor.record_trade(ret_pct, pnl_usdt=combined_pnl_float, now=ts)
                if res.get("transitioned") and res.get("status") in ("THROTTLED", "PAUSED", "ALERT"):
                    cusum_transition = res
                self._persist_cusum_state()

            self._persist_state()
        return cusum_transition

    def flush_pending_partial_pnl(
        self, symbol: str, now: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        """Flush stranded partial-leg PnL (e.g. when remainder closes as dust) into streak/CUSUM."""
        sym = symbol.upper()
        with self._lock:
            if sym not in self._pending_partial_pnl:
                return None
        return self.record_trade_result(sym, _ZERO, now=now, is_partial=False, notional_usdt=0.0)

    def _effective_nav_usdt(self, available_usdt: Decimal) -> Decimal:
        """Compute MTM portfolio equity baseline, falling back cleanly when state lacks cash balance."""
        cash, spot_mtm, has_cash_bal = self._get_cash_usdt_and_spot_mtm()
        if has_cash_bal:
            return Decimal(str(cash)) + Decimal(str(spot_mtm))
        if spot_mtm > 0.0:
            return available_usdt + Decimal(str(spot_mtm))
        open_notional = _ZERO
        if hasattr(self.state, "get_positions"):
            raw_pos = self.state.get_positions() or []
            pos_iter = raw_pos.values() if isinstance(raw_pos, dict) else raw_pos
            for pos in pos_iter:
                if not isinstance(pos, dict):
                    continue
                try:
                    open_notional += Decimal(str(pos.get("entry_price", 0))) * Decimal(str(pos.get("quantity", 0)))
                except Exception:
                    pass
        return available_usdt + open_notional

    def calculate_order_quote_usdt(
        self,
        entry_price: Decimal,
        stop_price: Decimal,
        available_usdt: Decimal,
        *,
        atr_value: Optional[Decimal] = None,
    ) -> Decimal:
        """Calculate order quote size in USDT using fixed, fixed-fractional, vol-targeted, or Kelly sizing."""
        self._sync_cusum_config()
        cusum_mult_f = self.cusum_monitor.get_size_multiplier()
        if cusum_mult_f <= 0.0:
            return _ZERO
        cusum_mult = Decimal("1") if cusum_mult_f == 1.0 else Decimal(str(cusum_mult_f))

        mode = str(getattr(self.config, "sizing_mode", "fixed") or "fixed").strip().lower()
        base_quote = Decimal(str(self.config.order_quote_usdt))

        if mode not in ("fixed_fractional", "risk_based", "volatility_targeted", "fractional_kelly"):
            return base_quote if cusum_mult_f == 1.0 else (base_quote * cusum_mult)

        if available_usdt <= _ZERO:
            return _ZERO

        if entry_price <= _ZERO:
            return min(base_quote, available_usdt * Decimal("0.99")) * cusum_mult

        nav_usdt = self._effective_nav_usdt(available_usdt)
        if nav_usdt <= _ZERO:
            nav_usdt = available_usdt
        max_alloc = nav_usdt * Decimal(str(self.config.max_symbol_allocation_pct)) / _HUNDRED
        max_avail = available_usdt * Decimal("0.99")
        stop_dist_pct = abs(entry_price - stop_price) / entry_price

        if mode == "volatility_targeted":
            vol_pct = (
                (atr_value / entry_price)
                if (atr_value is not None and atr_value > _ZERO)
                else stop_dist_pct
            )
            if vol_pct <= _ZERO:
                return min(base_quote, max_alloc, max_avail) * cusum_mult
            target_vol = Decimal(str(getattr(self.config, "target_volatility_pct", 1.0) or 1.0))
            quote = (nav_usdt * target_vol / _HUNDRED) / vol_pct
            return min(quote, max_alloc, max_avail) * cusum_mult

        if mode == "fractional_kelly":
            min_trades = max(10, int(getattr(self.config, "kelly_min_trades", 30) or 30))
            metrics = (
                self.db.get_performance_metrics()
                if self.db is not None and callable(getattr(self.db, "get_performance_metrics", None))
                else None
            )
            total_trades = int(metrics.get("total_trades", 0) or 0) if isinstance(metrics, dict) else 0
            if isinstance(metrics, dict) and total_trades >= min_trades:
                wins = int(metrics.get("wins", 0) or 0)
                losses = int(metrics.get("losses", 0) or 0)
                avg_win = float(metrics.get("avg_win_usdt", 0.0) or 0.0)
                avg_loss = abs(float(metrics.get("avg_loss_usdt", 0.0) or 0.0))
                if wins <= 0 or avg_win <= 0.0:
                    return _ZERO
                p = wins / float(total_trades)
                if losses <= 0 or avg_loss <= 1e-12:
                    f_star = 1.0
                else:
                    b = avg_win / avg_loss
                    f_star = p - ((1.0 - p) / b)
                if f_star <= 0.0:
                    return _ZERO
                kelly_frac = min(0.25, max(0.0, float(getattr(self.config, "kelly_fraction", 0.25) or 0.25)))
                max_alloc_pct = Decimal(str(self.config.max_symbol_allocation_pct)) / _HUNDRED
                f_eff = min(max_alloc_pct, Decimal(str(f_star)) * Decimal(str(kelly_frac)))
                return min(nav_usdt * f_eff, max_avail) * cusum_mult
            # Safe cold-start fallback before kelly_min_trades is reached -> fixed_fractional

        if stop_dist_pct <= _ZERO:
            return min(base_quote, max_alloc, max_avail) * cusum_mult

        risk_usdt = nav_usdt * Decimal(str(self.config.risk_per_trade_pct)) / _HUNDRED
        quote = risk_usdt / stop_dist_pct
        return min(quote, max_alloc, max_avail) * cusum_mult

    def calculate_net_sell_qty(
        self,
        symbol: str,
        executed_qty: Decimal,
        fills: list[dict[str, Any]],
        base_asset: str,
        filters: Any,
    ) -> Decimal:
        """Compute net sellable quantity after deducting base-asset commissions."""
        base_upper = base_asset.upper()
        base_commission = _ZERO

        for fill in fills:
            if str(fill.get("commissionAsset", "")).upper() == base_upper:
                base_commission += Decimal(str(fill.get("commission", 0) or 0))

        qty = executed_qty if isinstance(executed_qty, Decimal) else Decimal(str(executed_qty))
        net_qty = max(_ZERO, qty - base_commission)
        return filters.round_qty(symbol, net_qty)

    def compute_protection_levels(
        self,
        entry_price: Decimal,
        *,
        atr_value: Optional[Decimal] = None,
    ) -> tuple[Decimal, Decimal]:
        """Compute ``(take_profit_price, stop_loss_price)`` using ATR or fixed percentages."""
        sl_mode = str(getattr(self.config, "sl_mode", "fixed_pct") or "fixed_pct").strip().lower()
        if sl_mode == "atr" and atr_value is not None and atr_value > _ZERO:
            bracket = compute_atr_bracket(
                entry_price=entry_price,
                atr_value=atr_value,
                sl_mult=Decimal(str(getattr(self.config, "atr_sl_multiplier", 1.5) or 1.5)),
                tp_mult=Decimal(str(getattr(self.config, "atr_tp_multiplier", 3.0) or 3.0)),
            )
            return bracket.tp_price, bracket.sl_price
        bracket = compute_bracket(
            entry_price=entry_price,
            tp_pct=Decimal(str(self.config.take_profit_pct)),
            sl_pct=Decimal(str(self.config.stop_loss_pct)),
        )
        return bracket.tp_price, bracket.sl_price
