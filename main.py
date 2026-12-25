"""Main orchestrator for the Binance Spot Trading Bot."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict
from decimal import Decimal
import inspect
import logging
import math
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
from typing import Any, Optional

import uvicorn


def validate_bind_safety(host: str, admin_token: str) -> None:
    """Reject non-loopback server binds unless BOT_ADMIN_TOKEN is at least 32 characters and non-placeholder."""
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    is_loopback = host.strip().lower() in loopback_hosts
    token = admin_token or ""
    has_placeholder = any(marker in token.lower() for marker in _PLACEHOLDER_MARKERS)

    if not is_loopback:
        if len(token) < 32:
            raise ValueError(
                f"Refusing to bind server to non-loopback host '{host}' with "
                "BOT_ADMIN_TOKEN shorter than 32 characters."
            )
        if has_placeholder:
            raise ValueError(
                f"Refusing to bind server to non-loopback host '{host}' with "
                "a placeholder BOT_ADMIN_TOKEN."
            )
    if not is_loopback:
        logger.warning("Binding to non-loopback host '%s' over plain HTTP: the admin token is sent unencrypted. "
                       "Use an SSH tunnel/VPN or a TLS reverse proxy.", host)
    if is_loopback and has_placeholder:
        logger.warning("BOT_ADMIN_TOKEN appears to contain a placeholder value on loopback host '%s'.", host)

from core.config import AppConfig, ScreenerConfig, load_config
from core.database import DatabaseManager
from core.depth_manager import DepthCacheEngine
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache
from core.instance_lock import ModeScopedInstanceLock
from core.rest_client import BinanceRestClient
from core.risk_manager import RiskManager
from core.state import SystemState, system_state
from core.telegram_rpc import TelegramRpcHandler, TelegramRpcRunner
from core.ws_client import SpeedExecutionEngine
from scripts.backtest import interval_to_ms
from scripts.setup_wizard import ensure_admin_token
from server.app import create_app
from strategy.correlation import evaluate_portfolio_correlation
from strategy.indicators import atr
from strategy.pair_screener import TrendPairScreener
from strategy.scanner import VolatilityDetector, get_effective_strategy
from strategy.trade_policy import compute_atr_bracket

logger = logging.getLogger(__name__)

_KLINE_REFRESH_INTERVAL_SECONDS = 30.0
_ENGINE_POLL_INTERVAL_SECONDS = 0.5
_HTF_REFRESH_INTERVAL_SECONDS = 60.0
_RECONCILE_INTERVAL_SECONDS = 30.0
_PLACEHOLDER_MARKERS = ("your_", "placeholder", "changeme", "xxx")
RESTART_EXIT_CODE = 42


def _resolve_loop_interval(
    config: Any,
    field_name: str,
    module_val: float,
    default_val: float,
    minimum: float = 0.05,
) -> float:
    """Resolve loop cadence from exchange config while honoring test monkeypatches."""
    if module_val != default_val:
        return max(0.001, float(module_val))
    raw = getattr(getattr(config, "exchange", None), field_name, default_val)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return max(minimum, float(raw))
    return float(module_val)


class _SecretRedactingFilter(logging.Filter):
    """Mask Telegram tokens, Discord webhooks, Bearer tokens, and configured secrets in log output."""

    _PATTERN_RE = re.compile(
        r"(https?://api\.telegram\.org/bot)[^/\s]+|"
        r"\bbot\d+:[A-Za-z0-9_-]{20,}|"
        r"(https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/[^/\s]+/)[^\s]+|"
        r"(Bearer\s+)[A-Za-z0-9._-]{8,}",
        re.IGNORECASE,
    )

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._literals: set[str] = set()

    def register_secret(self, secret: Optional[str]) -> None:
        val = str(secret or "").strip()
        if len(val) >= 8 and not any(m in val.lower() for m in _PLACEHOLDER_MARKERS):
            with self._lock:
                self._literals.add(val)

    def redact(self, text: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            if match.group(1):
                return f"{match.group(1)}[REDACTED]"
            if match.group(2):
                return f"{match.group(2)}[REDACTED]"
            if match.group(3):
                return f"{match.group(3)}[REDACTED]"
            return "bot[REDACTED]"

        masked = self._PATTERN_RE.sub(_repl, text)
        with self._lock:
            literals = tuple(sorted(self._literals, key=len, reverse=True))
        for sec in literals:
            if sec in masked:
                masked = masked.replace(sec, "[REDACTED]")
        return masked

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        masked = self.redact(rendered)
        if masked != rendered:
            record.msg = masked
            record.args = ()
        return True


_LOG_SECRET_FILTER = _SecretRedactingFilter()


def _register_config_secrets(config: AppConfig) -> None:
    _LOG_SECRET_FILTER.register_secret(getattr(config, "binance_api_key", ""))
    _LOG_SECRET_FILTER.register_secret(getattr(config, "binance_api_secret", ""))
    _LOG_SECRET_FILTER.register_secret(getattr(config, "bot_admin_token", ""))
    notif = getattr(config, "notifications", None)
    if notif is not None:
        _LOG_SECRET_FILTER.register_secret(getattr(notif, "telegram_bot_token", ""))
        _LOG_SECRET_FILTER.register_secret(getattr(notif, "discord_webhook_url", ""))
        _LOG_SECRET_FILTER.register_secret(getattr(notif, "alert_webhook_url", ""))


class StateLogHandler(logging.Handler):
    """Logging handler that forwards INFO+ log records into SystemState."""

    def __init__(self, state: SystemState) -> None:
        super().__init__(level=logging.INFO)
        self.state = state

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            self.state.add_log(record.levelname, message)
        except Exception:
            self.handleError(record)


def configure_logging(state: SystemState) -> None:
    """Configure console logging and attach the SystemState log forwarding handler."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # Prevent httpx/httpcore from logging INFO request lines containing the plaintext Telegram bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    has_stream = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, StateLogHandler)
        for h in root.handlers
    )
    if not has_stream:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(logging.INFO)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

    has_state_handler = any(isinstance(h, StateLogHandler) for h in root.handlers)
    if not has_state_handler:
        state_handler = StateLogHandler(state)
        state_handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        root.addHandler(state_handler)

    for handler in root.handlers:
        if _LOG_SECRET_FILTER not in handler.filters:
            handler.addFilter(_LOG_SECRET_FILTER)


def _has_valid_credentials(config: AppConfig) -> bool:
    api_key = (config.binance_api_key or "").strip()
    if not api_key or any(marker in api_key.lower() for marker in _PLACEHOLDER_MARKERS):
        return False

    api_secret = (config.binance_api_secret or "").strip()
    has_secret = bool(api_secret) and not any(
        marker in api_secret.lower() for marker in _PLACEHOLDER_MARKERS
    )
    key_path = getattr(config, "binance_private_key_path", None)
    has_key_file = bool(key_path) and Path(str(key_path)).is_file()
    return has_secret or has_key_file


def _parse_klines(raw_klines: list[Any]) -> list[dict[str, Any]]:
    """Normalize Binance REST kline arrays into candle dictionaries."""
    candles: list[dict[str, Any]] = []
    for item in raw_klines:
        if isinstance(item, dict):
            normalized = dict(item)
            if "time" not in normalized and "open_time" in normalized:
                raw_ts = int(normalized["open_time"])
                normalized["time"] = raw_ts // 1000 if raw_ts > 1_000_000_000_000 else raw_ts
            candles.append(normalized)
        elif isinstance(item, (list, tuple)) and len(item) >= 6:
            open_time_ms = int(item[0])
            candles.append(
                {
                    "time": open_time_ms // 1000,
                    "open_time": open_time_ms,
                    "open": float(item[1]),
                    "high": float(item[2]),
                    "low": float(item[3]),
                    "close": float(item[4]),
                    "volume": float(item[5]),
                    "close_time": int(item[6]) if len(item) > 6 else 0,
                }
            )
    return candles


def _compute_volume_stats(
    candles: list[dict[str, Any]],
    lookback_bars: int = 20,
) -> tuple[float, float]:
    """Return (latest_closed_volume, avg_previous_volume) from stored candle series."""
    if not candles:
        return 0.0, 0.0
    lb = max(1, int(lookback_bars))
    volumes = [float(c.get("volume") or 0.0) for c in candles]
    if len(volumes) >= 3:
        latest_volume = volumes[-2]
        prev_volumes = volumes[-(lb + 2) : -2]
    else:
        latest_volume = volumes[-1]
        prev_volumes = volumes[:-1]
    avg_volume = sum(prev_volumes) / len(prev_volumes) if prev_volumes else 0.0
    return latest_volume, avg_volume


def _load_initial_balances(rest_client: BinanceRestClient, state: SystemState) -> None:
    account = rest_client.get_account() or {}
    monitored = state.get_monitored_symbols() if hasattr(state, "get_monitored_symbols") else []
    relevant = {"USDT"}
    for sym in monitored or []:
        s = str(sym).strip().upper()
        if s.endswith("USDT") and len(s) > 4:
            relevant.add(s[:-4])
    for bal in account.get("balances", []):
        asset = bal.get("asset")
        free = bal.get("free")
        if asset is None or free is None:
            continue
        asset_up = str(asset).upper()
        free_val = float(free)
        if free_val > 0.0 or asset_up in relevant:
            state.update_balance(asset_up, free_val)


def _find_first_candle_gap_ms(candles: list[dict[str, Any]], expected_ms: int) -> Optional[int]:
    if len(candles) < 2 or expected_ms <= 0:
        return None
    threshold_ms = int(expected_ms * 1.5)
    for idx in range(len(candles) - 1):
        cur_t = int(candles[idx].get("open_time") or int(candles[idx].get("time", 0)) * 1000)
        nxt_t = int(candles[idx + 1].get("open_time") or int(candles[idx + 1].get("time", 0)) * 1000)
        if nxt_t - cur_t > threshold_ms:
            return cur_t
    return None


def _refresh_klines_for_symbols(
    rest_client: BinanceRestClient,
    config: AppConfig,
    state: SystemState,
    volume_stats_cache: dict[str, tuple[float, float]] | None = None,
    symbols: list[str] | None = None,
    volume_stats_lock: Optional[threading.Lock] = None,
) -> None:
    target_symbols = list(symbols) if symbols else list(config.exchange.symbols)
    vol_lock_ctx = volume_stats_lock if volume_stats_lock is not None else nullcontext()
    strategy_cfg = getattr(config, "strategy", None)
    raw_interval = getattr(strategy_cfg, "kline_interval", "1m")
    interval = raw_interval if isinstance(raw_interval, str) and raw_interval.strip() else "1m"
    raw_limit = getattr(strategy_cfg, "kline_limit", 100)
    limit = int(raw_limit) if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool) else 100
    try:
        expected_ms = interval_to_ms(interval)
    except ValueError:
        expected_ms = 0
    for sym in target_symbols:
        try:
            raw = rest_client.get_klines(
                symbol=sym,
                interval=interval,
                limit=limit,
            )
            candles = _parse_klines(raw or [])
            gap_start = _find_first_candle_gap_ms(candles, expected_ms)
            if gap_start is not None:
                logger.warning("Detected candle sequence gap for %s near %s; auto-backfilling", sym, gap_start)
                try:
                    patch_raw = rest_client.get_klines(
                        symbol=sym,
                        interval=interval,
                        limit=min(limit, 50),
                        start_time=gap_start,
                    )
                except TypeError:
                    patch_raw = rest_client.get_klines(sym, interval, min(limit, 50))
                by_ts: dict[int, dict[str, Any]] = {}
                for c in candles + _parse_klines(patch_raw or []):
                    t_key = int(c.get("open_time") or int(c.get("time", 0)) * 1000)
                    by_ts[t_key] = c
                candles = [by_ts[k] for k in sorted(by_ts)][-limit:]
                still_gapped = _find_first_candle_gap_ms(candles, expected_ms) is not None
                if candles:
                    candles[-1]["has_bar_gap"] = still_gapped
            if candles:
                state.set_candles(sym, candles)
                if volume_stats_cache is not None:
                    eff_strat = get_effective_strategy(strategy_cfg, sym)
                    raw_lb = getattr(eff_strat, "volume_lookback_bars", 20)
                    lb = (
                        max(1, int(raw_lb))
                        if isinstance(raw_lb, (int, float)) and not isinstance(raw_lb, bool)
                        else 20
                    )
                    stats = _compute_volume_stats(candles, lookback_bars=lb)
                    with vol_lock_ctx:
                        volume_stats_cache[sym] = stats
        except Exception as exc:
            logger.warning("Failed to refresh klines for %s: %s", sym, exc)


def _collect_pinned_symbols(
    state: SystemState,
    db: Optional[DatabaseManager],
    executor: Optional[OrderLifecycleManager],
) -> list[str]:
    pinned: list[str] = []
    seen: set[str] = set()

    def _add(sym: Any) -> None:
        s = str(sym or "").strip().upper()
        if s and s not in seen:
            seen.add(s)
            pinned.append(s)

    for pos in state.get_positions():
        _add(pos.get("symbol"))
    if db is not None:
        try:
            for pos in db.get_open_positions():
                _add(pos.get("symbol"))
        except Exception as exc:
            logger.debug("Failed to read DB open positions for pinned symbols: %s", exc)
    for order in state.get_open_orders():
        _add(order.get("symbol"))
    if executor is not None and hasattr(executor, "get_active_symbols"):
        for sym in executor.get_active_symbols():
            _add(sym)
    return pinned


def _build_monitored_symbols(
    entry_symbols: list[str],
    pinned_symbols: list[str],
) -> list[str]:
    monitored: list[str] = []
    seen: set[str] = set()
    for sym in list(entry_symbols) + list(pinned_symbols) + ["BTCUSDT"]:
        s = sym.strip().upper()
        if s and s not in seen:
            seen.add(s)
            monitored.append(s)
    return monitored


def _resolve_entry_symbols(state: Any, config: Any) -> list[str]:
    """Return active entry symbols, preserving an explicit empty list (CASH mode)."""
    has_sets_fn = getattr(state, "has_symbol_sets", None)
    if callable(has_sets_fn) and has_sets_fn() is True:
        raw_entry = state.get_entry_symbols() if hasattr(state, "get_entry_symbols") else []
        if isinstance(raw_entry, (list, tuple, set)):
            return [str(s).strip().upper() for s in raw_entry if str(s).strip()]
        return []
    raw_entry = state.get_entry_symbols() if hasattr(state, "get_entry_symbols") else None
    if isinstance(raw_entry, (list, tuple, set)) and raw_entry:
        return [str(s).strip().upper() for s in raw_entry if str(s).strip()]
    return [str(s).strip().upper() for s in config.exchange.symbols if str(s).strip()]


def _apply_symbol_sets(
    entry_symbols: list[str],
    state: SystemState,
    db: Optional[DatabaseManager],
    executor: Optional[OrderLifecycleManager],
    depth_engine: Optional[DepthCacheEngine],
    scanner: Optional[VolatilityDetector],
) -> tuple[list[str], list[str], list[str]]:
    clean_entry = [s.strip().upper() for s in entry_symbols if s and s.strip()]
    pinned = _collect_pinned_symbols(state, db, executor)
    monitored = _build_monitored_symbols(clean_entry, pinned)
    state.set_symbol_sets(clean_entry, pinned, monitored)
    if depth_engine is not None and hasattr(depth_engine, "update_symbols"):
        res = depth_engine.update_symbols(monitored)
        if isinstance(res, tuple) and len(res) == 2:
            added, removed = res
            if added or removed:
                keep = set(monitored)
                state.prune_symbols(keep)
                if scanner is not None:
                    scanner.prune_symbols(keep)
    return clean_entry, pinned, monitored


async def _wait_or_shutdown(shutdown_event: asyncio.Event, timeout: float) -> None:
    try:
        await asyncio.wait_for(shutdown_event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass


def _candle_ts_seconds(candle: dict[str, Any]) -> Optional[float]:
    raw = candle.get("open_time", candle.get("time"))
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val / 1000.0 if val > 1e12 else val


def _compute_candle_high_24h(
    candles: Any,
    *,
    min_span_seconds: float = 12.0 * 3600.0,
) -> Optional[Decimal]:
    """Compute 24h high fallback from closed candles (excluding live candles[-1]).

    Returns None when fewer than 2 closed bars exist or their timestamp span is
    shorter than ``min_span_seconds`` so short windows never masquerade as 24h high.
    """
    if not candles or len(candles) < 2:
        return None
    closed = candles[:-1]
    if len(closed) < 2:
        return None
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    for c in closed:
        if isinstance(c, dict):
            ts = _candle_ts_seconds(c)
            if ts is not None:
                first_ts = ts
                break
    for c in reversed(closed):
        if isinstance(c, dict):
            ts = _candle_ts_seconds(c)
            if ts is not None:
                last_ts = ts
                break
    if first_ts is None or last_ts is None or (last_ts - first_ts) < min_span_seconds:
        return None
    return max(
        (
            Decimal(str(c.get("high")))
            for c in closed
            if isinstance(c, dict) and c.get("high") is not None
        ),
        default=None,
    )


def _get_screener_high_24h(state: Any, symbol: str) -> Optional[Decimal]:
    """Return 24h high for symbol from screener snapshot if available and positive."""
    if isinstance(state, SystemState):
        return state.get_screener_high_24h(symbol)
    if not hasattr(state, "get_screener_snapshot"):
        return None
    snap = state.get_screener_snapshot()
    if not isinstance(snap, dict):
        return None
    sym_upper = symbol.upper()
    for cand in snap.get("candidates") or []:
        if isinstance(cand, dict) and str(cand.get("symbol", "")).upper() == sym_upper:
            raw = cand.get("high_24h")
            if raw is not None:
                try:
                    val = Decimal(str(raw))
                    if val > Decimal("0"):
                        return val
                except Exception:
                    pass
            break
    return None


async def _wait_or_wake(
    shutdown_event: asyncio.Event,
    wake_event: Optional[asyncio.Event],
    timeout: float,
) -> bool:
    """Wait until timeout, shutdown, or optional wake_event. Returns True if wake_event fired."""
    if wake_event is None:
        await _wait_or_shutdown(shutdown_event, timeout)
        return False
    if shutdown_event.is_set():
        return False
    if wake_event.is_set():
        return True
    t_shut = asyncio.create_task(shutdown_event.wait())
    t_wake = asyncio.create_task(wake_event.wait())
    try:
        done, pending = await asyncio.wait(
            {t_shut, t_wake},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return t_wake in done and not shutdown_event.is_set()
    except asyncio.CancelledError:
        for task in (t_shut, t_wake):
            if not task.done():
                task.cancel()
        await asyncio.gather(t_shut, t_wake, return_exceptions=True)
        raise


def _refresh_htf_closes(
    rest_client: BinanceRestClient,
    config: AppConfig,
    htf_closes_cache: dict[str, list[Decimal]],
    symbols: list[str],
    htf_lock: Optional[threading.Lock] = None,
    htf_last_open_ts: Optional[dict[tuple[str, str], int]] = None,
) -> None:
    """Fetch higher-timeframe closed candle closes for MTF regime filtering."""
    lock_ctx = htf_lock if htf_lock is not None else nullcontext()
    for sym in symbols:
        eff_strat = get_effective_strategy(config.strategy, sym)
        mtf_interval = str(
            getattr(
                eff_strat,
                "mtf_kline_interval",
                getattr(config.strategy, "mtf_kline_interval", "15m"),
            )
            or "15m"
        ).strip()
        mtf_ema_p = int(getattr(eff_strat, "mtf_ema_period", getattr(config.strategy, "mtf_ema_period", 50)))
        mtf_slope_b = int(getattr(eff_strat, "mtf_slope_bars", getattr(config.strategy, "mtf_slope_bars", 2)))
        limit = max(60, mtf_ema_p + mtf_slope_b + 15)
        try:
            raw = rest_client.get_klines(symbol=sym, interval=mtf_interval, limit=limit)
            candles = _parse_klines(raw or [])
            if len(candles) >= 2:
                closed_candles = [
                    c for c in candles[:-1] if isinstance(c, dict) and c.get("close") is not None
                ]
                closes = [Decimal(str(c["close"])) for c in closed_candles]
                last_open_ts = int(closed_candles[-1].get("open_time") or 0) if closed_candles else 0
                with lock_ctx:
                    htf_closes_cache[sym] = closes
                    if htf_last_open_ts is not None and last_open_ts > 0:
                        htf_last_open_ts[(sym, mtf_interval)] = last_open_ts
        except Exception as exc:
            logger.debug("Failed to refresh HTF klines (%s) for %s: %s", mtf_interval, sym, exc)


def _resolve_ws_kline_intervals(config: AppConfig) -> list[str]:
    """Return deduplicated [primary, *mtf] intervals required for multiplexed WS kline streams."""
    strategy = getattr(config, "strategy", None)
    if strategy is None:
        return []
    primary = str(getattr(strategy, "kline_interval", "1m") or "1m").strip()
    intervals = [primary]
    seen = {primary}
    default_mtf = str(getattr(strategy, "mtf_kline_interval", "15m") or "15m").strip()
    if bool(getattr(strategy, "enable_mtf_regime", False)) and default_mtf and default_mtf not in seen:
        intervals.append(default_mtf)
        seen.add(default_mtf)
    for ov in (getattr(strategy, "symbol_overrides", None) or {}).values():
        if not isinstance(ov, dict) or not bool(ov.get("enable_mtf_regime", getattr(strategy, "enable_mtf_regime", False))):
            continue
        ov_mtf = str(ov.get("mtf_kline_interval") or default_mtf).strip()
        if ov_mtf and ov_mtf not in seen:
            intervals.append(ov_mtf)
            seen.add(ov_mtf)
    return intervals


def _required_primary_bars(strategy_cfg: Any, symbol: str) -> int:
    """Minimum contiguous primary candles needed before WS klines can skip REST backfill."""
    eff = get_effective_strategy(strategy_cfg, symbol) if strategy_cfg is not None else None
    raw_limit = getattr(strategy_cfg, "kline_limit", 100)
    kline_limit = int(raw_limit) if isinstance(raw_limit, (int, float)) and not isinstance(raw_limit, bool) else 100
    atr_p = int(getattr(eff, "atr_period", getattr(strategy_cfg, "atr_period", 14)) or 14)
    rsi_p = int(getattr(eff, "rsi_period", getattr(strategy_cfg, "rsi_period", 14)) or 14)
    vol_lb = int(getattr(eff, "volume_lookback_bars", getattr(strategy_cfg, "volume_lookback_bars", 20)) or 20)
    needed = max(20, atr_p + 2, rsi_p + 2, vol_lb + 2)
    return max(2, min(max(2, kline_limit), needed))


def _required_htf_bars(strategy_cfg: Any, symbol: str) -> int:
    """Minimum closed HTF bars needed before WS HTF klines can skip REST backfill."""
    eff = get_effective_strategy(strategy_cfg, symbol) if strategy_cfg is not None else None
    mtf_ema_p = int(getattr(eff, "mtf_ema_period", getattr(strategy_cfg, "mtf_ema_period", 50)) or 50)
    mtf_slope_b = int(getattr(eff, "mtf_slope_bars", getattr(strategy_cfg, "mtf_slope_bars", 2)) or 2)
    return max(2, mtf_ema_p + mtf_slope_b + 1)


def _make_ws_kline_handler(
    config: AppConfig,
    state: SystemState,
    volume_stats_cache: dict[str, tuple[float, float]],
    htf_closes_cache: dict[str, list[Decimal]],
    htf_lock: Optional[threading.Lock] = None,
    htf_last_open_ts: Optional[dict[tuple[str, str], int]] = None,
    volume_stats_lock: Optional[threading.Lock] = None,
) -> Any:
    """Create a thread-safe callback that routes WS kline updates into SystemState and caches."""
    if htf_lock is None:
        htf_lock = threading.Lock()
    if htf_last_open_ts is None:
        htf_last_open_ts = {}
    if volume_stats_lock is None:
        volume_stats_lock = threading.Lock()

    def _on_ws_kline(sym: str, interval: str, candle: dict[str, Any], is_closed: bool) -> None:
        strategy = getattr(config, "strategy", None)
        primary_iv = str(getattr(strategy, "kline_interval", "1m") or "1m").strip()
        eff_strat = get_effective_strategy(strategy, sym) if strategy is not None else None
        mtf_iv = str(
            getattr(eff_strat, "mtf_kline_interval", getattr(strategy, "mtf_kline_interval", "15m"))
            or "15m"
        ).strip()
        if interval == primary_iv:
            appended = state.upsert_candle(sym, candle) if hasattr(state, "upsert_candle") else False
            with volume_stats_lock:
                missing_vol_stats = sym not in volume_stats_cache
            if is_closed or appended or missing_vol_stats:
                candles = state.get_candles(sym)
                if candles:
                    raw_lb = getattr(eff_strat, "volume_lookback_bars", 20)
                    lb = (
                        max(1, int(raw_lb))
                        if isinstance(raw_lb, (int, float)) and not isinstance(raw_lb, bool)
                        else 20
                    )
                    stats = _compute_volume_stats(candles, lookback_bars=lb)
                    with volume_stats_lock:
                        volume_stats_cache[sym] = stats
        elif interval == mtf_iv and is_closed:
            open_ts = int(candle.get("open_time") or 0)
            close_val = candle.get("close")
            if close_val is None:
                return
            close_dec = Decimal(str(close_val))
            key = (sym, interval)
            mtf_ema_p = int(getattr(eff_strat, "mtf_ema_period", getattr(strategy, "mtf_ema_period", 50)))
            mtf_slope_b = int(getattr(eff_strat, "mtf_slope_bars", getattr(strategy, "mtf_slope_bars", 2)))
            max_keep = max(80, mtf_ema_p + mtf_slope_b + 20)
            with htf_lock:
                cur_buf = htf_closes_cache.get(sym)
                new_buf = list(cur_buf) if cur_buf else []
                prev_ts = htf_last_open_ts.get(key, 0) if cur_buf else 0
                if open_ts > prev_ts:
                    new_buf.append(close_dec)
                    htf_last_open_ts[key] = open_ts
                elif open_ts == prev_ts and new_buf:
                    new_buf[-1] = close_dec
                if len(new_buf) > max_keep:
                    new_buf = new_buf[-max_keep:]
                htf_closes_cache[sym] = new_buf

    return _on_ws_kline


async def kline_refresh_loop(
    config: AppConfig,
    rest_client: BinanceRestClient,
    state: SystemState,
    shutdown_event: asyncio.Event,
    volume_stats_cache: dict[str, tuple[float, float]],
    htf_closes_cache: dict[str, list[Decimal]],
    kline_refresh_event: Optional[asyncio.Event] = None,
    depth_engine: Optional[DepthCacheEngine] = None,
    htf_lock: Optional[threading.Lock] = None,
    htf_last_open_ts: Optional[dict[tuple[str, str], int]] = None,
    volume_stats_lock: Optional[threading.Lock] = None,
) -> None:
    """Refresh primary and HTF kline caches in the background without blocking trading ticks."""
    last_kline_refresh = time.monotonic()
    last_htf_refresh = 0.0
    lock_ctx = htf_lock if htf_lock is not None else nullcontext()
    vol_lock_ctx = volume_stats_lock if volume_stats_lock is not None else nullcontext()
    supports_ws_kline_health = depth_engine is not None and (
        (isinstance(DepthCacheEngine, type) and isinstance(depth_engine, DepthCacheEngine))
        or "is_kline_stream_healthy" in getattr(depth_engine, "__dict__", {})
    )
    while not shutdown_event.is_set():
        kline_refresh_sec = _resolve_loop_interval(
            config,
            "kline_refresh_interval_seconds",
            _KLINE_REFRESH_INTERVAL_SECONDS,
            30.0,
            minimum=5.0,
        )
        htf_refresh_sec = _resolve_loop_interval(
            config,
            "htf_refresh_interval_seconds",
            _HTF_REFRESH_INTERVAL_SECONDS,
            60.0,
            minimum=10.0,
        )
        wait_sec = min(kline_refresh_sec, htf_refresh_sec)
        await _wait_or_wake(shutdown_event, kline_refresh_event, wait_sec)
        if shutdown_event.is_set():
            break
        try:
            now_mono = time.monotonic()
            force_reload = False
            if kline_refresh_event is not None and kline_refresh_event.is_set():
                kline_refresh_event.clear()
                with lock_ctx:
                    htf_closes_cache.clear()
                    if htf_last_open_ts is not None:
                        htf_last_open_ts.clear()
                force_reload = True

            raw_monitored = state.get_monitored_symbols() if hasattr(state, "get_monitored_symbols") else None
            monitored_symbols = (
                list(raw_monitored)
                if isinstance(raw_monitored, (list, tuple, set)) and raw_monitored
                else [s.upper() for s in config.exchange.symbols]
            )
            entry_symbols = _resolve_entry_symbols(state, config)
            keep_monitored = {s.upper() for s in monitored_symbols}
            keep_entry = {s.upper() for s in entry_symbols}
            with vol_lock_ctx:
                for stale_sym in list(volume_stats_cache.keys()):
                    if stale_sym not in keep_monitored:
                        volume_stats_cache.pop(stale_sym, None)
            with lock_ctx:
                for stale_sym in list(htf_closes_cache.keys()):
                    if stale_sym not in keep_entry:
                        htf_closes_cache.pop(stale_sym, None)
                        if htf_last_open_ts is not None:
                            for k in [k for k in htf_last_open_ts if k[0] == stale_sym]:
                                htf_last_open_ts.pop(k, None)

            enable_ws_klines = bool(getattr(getattr(config, "exchange", None), "enable_ws_klines", True))
            if force_reload and supports_ws_kline_health and hasattr(depth_engine, "update_kline_intervals"):
                desired_ivs = _resolve_ws_kline_intervals(config) if enable_ws_klines else []
                await asyncio.to_thread(depth_engine.update_kline_intervals, desired_ivs)

            primary_iv = str(getattr(config.strategy, "kline_interval", "1m") or "1m").strip()

            if force_reload or (now_mono - last_kline_refresh) >= kline_refresh_sec:
                if enable_ws_klines and supports_ws_kline_health and not force_reload:
                    healthy_age = max(90.0, kline_refresh_sec * 3.0)
                    primary_needed: list[str] = []
                    for s in monitored_symbols:
                        candles_s = state.get_candles(s)
                        req_bars = _required_primary_bars(config.strategy, s)
                        has_gap = bool(
                            candles_s
                            and isinstance(candles_s[-1], dict)
                            and candles_s[-1].get("has_bar_gap")
                        )
                        if not (
                            len(candles_s) >= req_bars
                            and not has_gap
                            and depth_engine.is_kline_stream_healthy(s, primary_iv, max_age_seconds=healthy_age) is True
                        ):
                            primary_needed.append(s)
                else:
                    primary_needed = monitored_symbols
                if primary_needed:
                    await asyncio.to_thread(
                        _refresh_klines_for_symbols,
                        rest_client,
                        config,
                        state,
                        volume_stats_cache,
                        primary_needed,
                        volume_stats_lock,
                    )
                last_kline_refresh = now_mono

            htf_candidates: list[tuple[str, str]] = []
            for s in entry_symbols:
                eff_s = get_effective_strategy(config.strategy, s)
                if not bool(getattr(eff_s, "enable_mtf_regime", False)):
                    continue
                s_mtf_iv = str(
                    getattr(
                        eff_s,
                        "mtf_kline_interval",
                        getattr(config.strategy, "mtf_kline_interval", "15m"),
                    )
                    or "15m"
                ).strip()
                if s_mtf_iv and s_mtf_iv != primary_iv:
                    htf_candidates.append((s, s_mtf_iv))

            if htf_candidates and (force_reload or (now_mono - last_htf_refresh) >= htf_refresh_sec):
                if enable_ws_klines and supports_ws_kline_health and not force_reload:
                    htf_age = max(120.0, htf_refresh_sec * 3.0)
                    with lock_ctx:
                        cached_lens = {s: len(vals) for s, vals in htf_closes_cache.items() if vals}
                    htf_needed = [
                        s
                        for s, s_mtf_iv in htf_candidates
                        if not (
                            cached_lens.get(s, 0) >= _required_htf_bars(config.strategy, s)
                            and depth_engine.is_kline_stream_healthy(s, s_mtf_iv, max_age_seconds=htf_age) is True
                        )
                    ]
                else:
                    htf_needed = [s for s, _ in htf_candidates]
                if htf_needed:
                    await asyncio.to_thread(
                        _refresh_htf_closes,
                        rest_client,
                        config,
                        htf_closes_cache,
                        htf_needed,
                        htf_lock,
                        htf_last_open_ts,
                    )
                last_htf_refresh = now_mono
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Background kline refresh failed: %s", exc)


async def trading_engine_loop(
    config: AppConfig,
    depth_engine: DepthCacheEngine,
    rest_client: BinanceRestClient,
    scanner: VolatilityDetector,
    executor: OrderLifecycleManager,
    state: SystemState,
    shutdown_event: asyncio.Event,
    has_creds: bool = True,
    volume_stats_cache: dict[str, tuple[float, float]] | None = None,
    ws_client: Any = None,
    config_refresh_event: Optional[asyncio.Event] = None,
    external_kline_refresh: bool = False,
    htf_closes_cache: dict[str, list[Decimal]] | None = None,
    htf_lock: Optional[threading.Lock] = None,
    htf_last_open_ts: Optional[dict[tuple[str, str], int]] = None,
    volume_stats_lock: Optional[threading.Lock] = None,
) -> None:
    """Continuously poll depth cache, refresh klines, evaluate signals, and manage positions."""
    if volume_stats_cache is None:
        volume_stats_cache = {}
    last_kline_refresh = time.monotonic()
    last_htf_refresh = 0.0
    if htf_closes_cache is None:
        htf_closes_cache = {}
    htf_lock_ctx = htf_lock if htf_lock is not None else nullcontext()
    vol_lock_ctx = volume_stats_lock if volume_stats_lock is not None else nullcontext()
    last_depth_restart: Optional[float] = None
    last_symbol_recover: dict[str, float] = {}
    last_depth_stale_warning: dict[str, float] = {}
    last_user_stale_warn: Optional[float] = None
    last_user_heartbeat_probe: Optional[float] = None
    user_stream_was_stale = False
    last_depth_versions: dict[str, int] = {}
    last_diag_sent: dict[str, tuple[tuple[Any, ...], float]] = {}
    candle_metrics_cache: dict[
        str,
        tuple[
            tuple[Any, ...],
            tuple[Optional[list[Decimal]], Optional[Decimal], Optional[Decimal]],
        ],
    ] = {}

    while not shutdown_event.is_set():
        try:
            now_mono = time.monotonic()
            heartbeat_probe = (
                getattr(ws_client, "probe_heartbeat", None)
                if has_creds and ws_client is not None
                else None
            )
            if callable(heartbeat_probe):
                stale_after = float(getattr(config.exchange, "ws_stale_seconds", 20.0))
                heartbeat_interval = max(0.1, min(10.0, stale_after / 2.0))
                if (
                    last_user_heartbeat_probe is None
                    or now_mono - last_user_heartbeat_probe >= heartbeat_interval
                ):
                    await asyncio.to_thread(heartbeat_probe)
                    last_user_heartbeat_probe = time.monotonic()

            force_kline_reload = False
            if config_refresh_event is not None and config_refresh_event.is_set():
                config_refresh_event.clear()
                candle_metrics_cache.clear()
                if not external_kline_refresh:
                    with htf_lock_ctx:
                        htf_closes_cache.clear()
                        if htf_last_open_ts is not None:
                            htf_last_open_ts.clear()
                force_kline_reload = True

            raw_monitored = (
                state.get_monitored_symbols()
                if hasattr(state, "get_monitored_symbols")
                else None
            )
            monitored_symbols = (
                list(raw_monitored)
                if isinstance(raw_monitored, (list, tuple, set)) and raw_monitored
                else [s.upper() for s in config.exchange.symbols]
            )
            monitored_set = {s.upper() for s in monitored_symbols}
            for stale_sym in list(candle_metrics_cache.keys()):
                if stale_sym not in monitored_set:
                    candle_metrics_cache.pop(stale_sym, None)
            for stale_sym in list(last_diag_sent.keys()):
                if stale_sym not in monitored_set:
                    last_diag_sent.pop(stale_sym, None)
            for stale_sym in list(last_depth_versions.keys()):
                if stale_sym not in monitored_set:
                    last_depth_versions.pop(stale_sym, None)
            for stale_sym in list(last_symbol_recover.keys()):
                if stale_sym not in monitored_set:
                    last_symbol_recover.pop(stale_sym, None)
            for stale_sym in list(last_depth_stale_warning.keys()):
                if stale_sym not in monitored_set:
                    last_depth_stale_warning.pop(stale_sym, None)
            entry_symbols = _resolve_entry_symbols(state, config)
            entry_set = {s.upper() for s in entry_symbols}

            kline_refresh_sec = _resolve_loop_interval(
                config,
                "kline_refresh_interval_seconds",
                _KLINE_REFRESH_INTERVAL_SECONDS,
                30.0,
                minimum=5.0,
            )
            htf_refresh_sec = _resolve_loop_interval(
                config,
                "htf_refresh_interval_seconds",
                _HTF_REFRESH_INTERVAL_SECONDS,
                60.0,
                minimum=10.0,
            )

            if not external_kline_refresh:
                if force_kline_reload or (now_mono - last_kline_refresh) >= kline_refresh_sec:
                    await asyncio.to_thread(
                        _refresh_klines_for_symbols,
                        rest_client,
                        config,
                        state,
                        volume_stats_cache,
                        monitored_symbols,
                        volume_stats_lock,
                    )
                    last_kline_refresh = now_mono

                primary_iv = str(getattr(config.strategy, "kline_interval", "1m") or "1m").strip()
                htf_needed = [
                    s
                    for s in entry_symbols
                    if bool(getattr(get_effective_strategy(config.strategy, s), "enable_mtf_regime", False))
                    and str(
                        getattr(
                            get_effective_strategy(config.strategy, s),
                            "mtf_kline_interval",
                            getattr(config.strategy, "mtf_kline_interval", "15m"),
                        )
                        or "15m"
                    ).strip()
                    != primary_iv
                ]
                if htf_needed and (force_kline_reload or (now_mono - last_htf_refresh) >= htf_refresh_sec):
                    await asyncio.to_thread(
                        _refresh_htf_closes,
                        rest_client,
                        config,
                        htf_closes_cache,
                        htf_needed,
                        htf_lock,
                        htf_last_open_ts,
                    )
                    last_htf_refresh = now_mono

            if has_creds and ws_client is not None:
                if ws_client.is_user_stream_stale(config.exchange.ws_stale_seconds):
                    if last_user_stale_warn is None or (now_mono - last_user_stale_warn) >= 60.0:
                        logger.warning(
                            "User data stream is stale (>%ss)", config.exchange.ws_stale_seconds
                        )
                        last_user_stale_warn = now_mono
                        if not await asyncio.to_thread(executor.has_in_flight_orders):
                            await asyncio.to_thread(ws_client.rotate)
                    user_stream_was_stale = True
                elif user_stream_was_stale:
                    logger.info("User data stream recovered")
                    user_stream_was_stale = False
                    last_user_stale_warn = None

            strategy_cfg = getattr(config, "strategy", None)

            async def _process_symbol_tick(sym: str) -> None:
                nonlocal last_depth_restart
                if isinstance(DepthCacheEngine, type) and isinstance(depth_engine, DepthCacheEngine):
                    depth_ver, bids, asks = depth_engine.get_orderbook_with_version(sym)
                else:
                    depth_ver = -1
                    bids, asks = await asyncio.to_thread(depth_engine.get_orderbook, sym)
                has_book = bool(bids and asks)
                depth_changed = False
                depth_stale = depth_engine.is_stale(sym, config.exchange.ws_stale_seconds)
                if has_book:
                    if depth_ver < 0 or last_depth_versions.get(sym) != depth_ver:
                        depth_changed = True
                        state.update_depth(sym, bids, asks)
                        if depth_ver >= 0:
                            last_depth_versions[sym] = depth_ver
                    best_bid = float(bids[0][0])
                    best_ask = float(asks[0][0])
                    mid_price = (best_bid + best_ask) / 2.0

                    if (
                        sym.upper() == "BTCUSDT"
                        and not depth_stale
                        and hasattr(executor.risk_manager, "update_btc_price")
                    ):
                        executor.risk_manager.update_btc_price(mid_price)

                    if (
                        depth_changed
                        and getattr(ws_client, "is_paper_broker", False) is True
                        and ws_client.has_open_orders(sym)
                    ):
                        await asyncio.to_thread(ws_client.on_depth_tick, sym, bids, asks, int(time.time() * 1000))

                    # Always monitor open positions for TP/SL/trailing stop using sellable best_bid
                    has_pos = state.has_position(sym) if isinstance(state, SystemState) else True
                    if has_pos:
                        await asyncio.to_thread(executor.on_price_tick, sym, mid_price, best_bid)

                if depth_stale:
                    now_rec = time.monotonic()
                    previous_warning = last_depth_stale_warning.get(sym)
                    if previous_warning is None or now_rec - previous_warning >= 30.0:
                        logger.warning("Depth stream stale for %s; triggering recovery", sym)
                        last_depth_stale_warning[sym] = now_rec
                    supports_per_sym = (
                        (isinstance(DepthCacheEngine, type) and isinstance(depth_engine, DepthCacheEngine))
                        or "resubscribe_symbol" in getattr(depth_engine, "__dict__", {})
                    )
                    if not supports_per_sym:
                        if last_depth_restart is None or (now_rec - last_depth_restart) >= 60.0:
                            last_depth_restart = now_rec
                            try:
                                await asyncio.to_thread(depth_engine.force_restart)
                            except Exception as rec_exc:
                                logger.warning("Depth force_restart failed for %s: %s", sym, rec_exc)
                            last_depth_restart = time.monotonic()
                    else:
                        prev_sym_rec = last_symbol_recover.get(sym)
                        if prev_sym_rec is None or (now_rec - prev_sym_rec) >= 30.0:
                            last_symbol_recover[sym] = now_rec
                            ok: Any = False
                            try:
                                ok = await asyncio.to_thread(depth_engine.resubscribe_symbol, sym)
                            except Exception as rec_exc:
                                logger.warning("Depth resubscribe failed for %s: %s", sym, rec_exc)
                            last_symbol_recover[sym] = time.monotonic()
                            if ok is not True and (
                                last_depth_restart is None or (time.monotonic() - last_depth_restart) >= 60.0
                            ):
                                last_depth_restart = time.monotonic()
                                try:
                                    await asyncio.to_thread(depth_engine.force_restart)
                                except Exception as rec_exc:
                                    logger.warning("Depth force_restart failed for %s: %s", sym, rec_exc)
                                last_depth_restart = time.monotonic()

                if sym.upper() not in entry_set:
                    return

                if depth_stale or not has_book:
                    if isinstance(state, SystemState):
                        state.update_signal_diagnostic_feed_status(
                            sym,
                            "stale" if depth_stale else "waiting",
                        )
                    last_diag_sent.pop(sym, None)
                    return

                with vol_lock_ctx:
                    latest_vol, avg_vol = volume_stats_cache.get(sym, (0.0, 0.0))
                eff_strat = get_effective_strategy(strategy_cfg, sym)
                raw_knife_lb = getattr(eff_strat, "knife_guard_lookback_bars", 20)
                knife_lb = (
                    max(1, int(raw_knife_lb))
                    if isinstance(raw_knife_lb, (int, float)) and not isinstance(raw_knife_lb, bool)
                    else 20
                )
                if isinstance(state, SystemState):
                    c_ver, candles = state.get_candles_ref(sym)
                    fingerprint: tuple[Any, ...] = ("v", c_ver, knife_lb)
                else:
                    candles = state.get_candles(sym) if hasattr(state, "get_candles") else []
                    last_c = candles[-1] if candles and isinstance(candles[-1], dict) else {}
                    fingerprint = (
                        len(candles),
                        last_c.get("open_time"),
                        last_c.get("close"),
                        last_c.get("high"),
                        knife_lb,
                    )
                if candles:
                    cached = candle_metrics_cache.get(sym)
                    if cached is not None and cached[0] == fingerprint:
                        completed_closes, high_24h, recent_high = cached[1]
                    else:
                        completed_closes_list = [
                            Decimal(str(c.get("close")))
                            for c in candles[:-1]
                            if isinstance(c, dict) and c.get("close") is not None
                        ]
                        completed_closes = completed_closes_list if completed_closes_list else None
                        high_24h = _compute_candle_high_24h(candles)
                        recent_high = max(
                            (
                                Decimal(str(c.get("high")))
                                for c in candles[-knife_lb:]
                                if isinstance(c, dict) and c.get("high") is not None
                            ),
                            default=None,
                        )
                        candle_metrics_cache[sym] = (
                            fingerprint,
                            (completed_closes, high_24h, recent_high),
                        )
                else:
                    completed_closes = None
                    high_24h = None
                    recent_high = None
                screener_high_24h = _get_screener_high_24h(state, sym)
                if screener_high_24h is not None:
                    high_24h = max(high_24h, screener_high_24h) if high_24h is not None else screener_high_24h
                mtf_enabled = getattr(eff_strat, "enable_mtf_regime", False) is True
                mtf_iv = getattr(eff_strat, "mtf_kline_interval", getattr(strategy_cfg, "mtf_kline_interval", "15m"))
                kline_iv = getattr(strategy_cfg, "kline_interval", "1m")
                if (
                    mtf_enabled
                    and isinstance(mtf_iv, str)
                    and isinstance(kline_iv, str)
                    and mtf_iv != kline_iv
                ):
                    with htf_lock_ctx:
                        mtf_closes = list(htf_closes_cache[sym]) if sym in htf_closes_cache else None
                else:
                    mtf_closes = completed_closes
                rk_cfg = getattr(config, "risk", None)
                raw_tp = getattr(rk_cfg, "take_profit_pct", None)
                raw_est_fee = getattr(rk_cfg, "estimated_fee_rate_pct", None)
                raw_buf_fee = getattr(rk_cfg, "breakeven_fee_buffer_pct", None)
                target_profit_pct = (
                    Decimal(str(raw_tp))
                    if isinstance(raw_tp, (int, float, Decimal)) and not isinstance(raw_tp, bool)
                    else None
                )
                sl_mode = str(getattr(rk_cfg, "sl_mode", "fixed_pct") or "fixed_pct").strip().lower()
                if sl_mode == "atr" and candles and mid_price > 0:
                    mid_dec = Decimal(str(mid_price))
                    closed_c = candles[:-1] if len(candles) > 1 else candles
                    atr_p = max(2, int(getattr(eff_strat, "atr_period", getattr(strategy_cfg, "atr_period", 14)) or 14))
                    if len(closed_c) >= atr_p:
                        h_list = [Decimal(str(c["high"])) for c in closed_c if isinstance(c, dict) and c.get("high") is not None]
                        l_list = [Decimal(str(c["low"])) for c in closed_c if isinstance(c, dict) and c.get("low") is not None]
                        c_list = [Decimal(str(c["close"])) for c in closed_c if isinstance(c, dict) and c.get("close") is not None]
                        if len(h_list) == len(l_list) == len(c_list) and len(c_list) >= atr_p:
                            atrs = atr(h_list, l_list, c_list, period=atr_p)
                            if atrs and atrs[-1] > Decimal("0"):
                                atr_sl_mult = Decimal(str(getattr(rk_cfg, "atr_sl_multiplier", 1.5)))
                                atr_tp_mult = Decimal(str(getattr(rk_cfg, "atr_tp_multiplier", 3.0)))
                                atr_b = compute_atr_bracket(mid_dec, atrs[-1], atr_sl_mult, atr_tp_mult)
                                target_profit_pct = ((atr_b.tp_price - mid_dec) / mid_dec) * Decimal("100")
                if isinstance(raw_est_fee, (int, float, Decimal)) and not isinstance(raw_est_fee, bool):
                    round_trip_fee_pct = Decimal(str(raw_est_fee)) * Decimal("2")
                elif isinstance(raw_buf_fee, (int, float, Decimal)) and not isinstance(raw_buf_fee, bool):
                    round_trip_fee_pct = Decimal(str(raw_buf_fee))
                else:
                    round_trip_fee_pct = None
                triggered, metrics = scanner.evaluate(
                    symbol=sym,
                    best_bid=best_bid,
                    best_ask=best_ask,
                    latest_volume=latest_vol,
                    avg_volume=avg_vol,
                    completed_closes=mtf_closes,
                    high_24h=high_24h,
                    recent_high=recent_high,
                    candles=candles or None,
                    target_profit_pct=target_profit_pct,
                    round_trip_fee_pct=round_trip_fee_pct,
                )
                reason = str(metrics.get("reason", ""))
                if triggered:
                    if not state.is_running:
                        reason = "paused"
                    elif not has_creds:
                        reason = "no_credentials"
                    else:
                        pending_cnt = (
                            executor.pending_entry_count()
                            if callable(getattr(type(executor), "pending_entry_count", None))
                            else 0
                        )
                        try:
                            allowed, risk_reason = await asyncio.to_thread(
                                executor.risk_manager.can_open_position,
                                sym,
                                pending_entry_count=pending_cnt,
                            )
                        except TypeError:
                            allowed, risk_reason = await asyncio.to_thread(
                                executor.risk_manager.can_open_position,
                                sym,
                            )
                        if not allowed:
                            reason = risk_reason
                        else:
                            corr_enabled = bool(
                                getattr(
                                    eff_strat,
                                    "correlation_guard_enabled",
                                    getattr(strategy_cfg, "correlation_guard_enabled", True),
                                )
                            )
                            corr_blocked = False
                            corr_detail = ""
                            open_positions = executor.state.get_positions()
                            pending_syms: set[str] = set()
                            get_pending_syms = getattr(executor, "get_pending_entry_symbols", None)
                            if callable(get_pending_syms):
                                raw_pending = get_pending_syms()
                                if isinstance(raw_pending, (set, list, tuple)):
                                    pending_syms = {str(s).strip().upper() for s in raw_pending if s}
                            exposure_syms = {
                                str(open_pos.get("symbol", "")).strip().upper()
                                for open_pos in (open_positions or ())
                                if isinstance(open_pos, dict) and open_pos.get("symbol")
                            } | pending_syms
                            exposure_syms.discard("")
                            exposure_syms.discard(sym)
                            if corr_enabled and exposure_syms and candles:
                                open_closes_map: dict[str, list[tuple[int, float]]] = {}
                                for open_sym in sorted(exposure_syms):
                                    open_c = state.get_candles(open_sym) or []
                                    closed_open = open_c[:-1] if len(open_c) > 1 else open_c
                                    if closed_open:
                                        open_closes_map[open_sym] = [
                                            (int(c.get("open_time") or int(c.get("time", 0)) * 1000), float(c["close"]))
                                            for c in closed_open
                                            if isinstance(c, dict) and c.get("close") is not None
                                        ]
                                if open_closes_map:
                                    closed_cand = candles[:-1] if len(candles) > 1 else candles
                                    cand_closes = [
                                        (int(c.get("open_time") or int(c.get("time", 0)) * 1000), float(c["close"]))
                                        for c in closed_cand
                                        if isinstance(c, dict) and c.get("close") is not None
                                    ]
                                    corr_res = evaluate_portfolio_correlation(
                                        sym,
                                        cand_closes,
                                        open_closes_map,
                                        max_correlation=float(
                                            getattr(
                                                eff_strat,
                                                "max_portfolio_correlation",
                                                getattr(strategy_cfg, "max_portfolio_correlation", 0.85),
                                            )
                                        ),
                                        lookback_bars=int(
                                            getattr(
                                                eff_strat,
                                                "correlation_lookback_bars",
                                                getattr(strategy_cfg, "correlation_lookback_bars", 36),
                                            )
                                        ),
                                    )
                                    if corr_res.blocked:
                                        corr_blocked = True
                                        corr_detail = (
                                            f"portfolio_correlation({corr_res.correlated_with}:"
                                            f"{corr_res.max_correlation:.2f})"
                                        )
                            if corr_blocked:
                                triggered = False
                                reason = corr_detail
                                if isinstance(metrics.get("checks"), list):
                                    metrics["checks"].append(
                                        {"label": "Correlation", "ok": False, "detail": corr_detail}
                                    )
                            else:
                                signal_price = float(mid_price)
                                decision_ts_ms = int(time.time() * 1000)
                                strategy_id = str(getattr(eff_strat, "strategy_id", "volatility_v1") or "volatility_v1")
                                regime_tag = str(metrics.get("regime") or metrics.get("mtf_regime") or "") or None
                                try:
                                    opened = await asyncio.to_thread(
                                        executor.open_position,
                                        sym,
                                        mid_price,
                                        signal_price=signal_price,
                                        decision_ts_ms=decision_ts_ms,
                                        strategy_id=strategy_id,
                                        regime_tag=regime_tag,
                                    )
                                except TypeError:
                                    opened = await asyncio.to_thread(executor.open_position, sym, mid_price)
                                reason = "triggered" if opened is not None else "open_rejected"

                gain_val = metrics.get("gain_pct", 0.0)
                vol_val = metrics.get("volume_ratio", 0.0)
                spread_val = metrics.get("spread_pct", 0.0)
                checks_val = metrics.get("checks", [])
                diag_sig = (
                    bool(triggered),
                    reason,
                    round(float(gain_val), 3) if isinstance(gain_val, (int, float)) else 0.0,
                    round(float(vol_val), 3) if isinstance(vol_val, (int, float)) else 0.0,
                    round(float(spread_val), 4) if isinstance(spread_val, (int, float)) else 0.0,
                    tuple(
                        (c.get("label"), bool(c.get("ok"))) if isinstance(c, dict) else c
                        for c in checks_val
                    )
                    if isinstance(checks_val, list)
                    else str(checks_val),
                )
                prev_diag = last_diag_sent.get(sym)
                if prev_diag is None or prev_diag[0] != diag_sig or (now_mono - prev_diag[1]) >= 5.0:
                    last_diag_sent[sym] = (diag_sig, now_mono)
                    depth_state = state.get_depth(sym) if isinstance(state, SystemState) else None
                    diag_payload = {
                        "triggered": bool(triggered),
                        "reason": reason,
                        "gain_pct": gain_val,
                        "vol_ratio": vol_val,
                        "spread_pct": spread_val,
                        "checks": checks_val,
                        "feed_status": "fresh",
                        "market_data_updated_at": depth_state.get("updated_at") if depth_state else None,
                        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                    if isinstance(state, SystemState):
                        state.update_signal_diagnostic(sym, diag_payload, copy_data=False)
                    else:
                        state.update_signal_diagnostic(sym, diag_payload)

            for sym in monitored_symbols:
                if shutdown_event.is_set():
                    break
                try:
                    await _process_symbol_tick(sym)
                except asyncio.CancelledError:
                    raise
                except Exception as sym_exc:
                    logger.error("Error processing symbol %s in trading_engine_loop: %s", sym, sym_exc, exc_info=True)

            if has_creds and hasattr(executor, "has_pending_entries") and executor.has_pending_entries():
                await asyncio.to_thread(executor.check_pending_orders)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Error in trading_engine_loop: %s", exc, exc_info=True)

        poll_sec = _resolve_loop_interval(
            config,
            "engine_poll_interval_seconds",
            _ENGINE_POLL_INTERVAL_SECONDS,
            0.5,
            minimum=0.05,
        )
        await _wait_or_wake(shutdown_event, config_refresh_event, poll_sec)


async def reconcile_loop(
    config: AppConfig,
    executor: OrderLifecycleManager,
    shutdown_event: asyncio.Event,
    ws_client: Any = None,
    depth_engine: Optional[DepthCacheEngine] = None,
    rest_client: Any = None,
    state: Optional[SystemState] = None,
) -> None:
    """Periodically reconcile open orders and cancel stale timed-out orders."""
    while not shutdown_event.is_set():
        reconcile_sec = _resolve_loop_interval(
            config,
            "reconcile_interval_seconds",
            _RECONCILE_INTERVAL_SECONDS,
            30.0,
            minimum=5.0,
        )
        await _wait_or_shutdown(shutdown_event, reconcile_sec)
        if shutdown_event.is_set():
            break
        if not (_has_valid_credentials(config) or getattr(ws_client, "is_paper_broker", False) is True):
            continue
        try:
            if ws_client is not None and isinstance(SpeedExecutionEngine, type) and isinstance(ws_client, SpeedExecutionEngine):
                await asyncio.to_thread(ws_client.probe_heartbeat)
            await asyncio.to_thread(executor.reconcile_open_orders)
            pending_startup_sync = state is not None and state.reconcile_required
            if pending_startup_sync:
                await asyncio.to_thread(_load_initial_balances, rest_client, state)
            await asyncio.to_thread(executor.reconcile_positions_with_exchange)
            if pending_startup_sync:
                state.reconcile_required = False
                logger.warning("Startup reconciliation succeeded; entries stay paused until resumed")
            if ws_client is not None and ws_client.should_rotate():
                if not await asyncio.to_thread(executor.has_in_flight_orders):
                    await asyncio.to_thread(ws_client.rotate)
            if depth_engine is not None and depth_engine.should_rotate():
                if not await asyncio.to_thread(executor.has_in_flight_orders):
                    await asyncio.to_thread(depth_engine.force_restart)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Order reconciliation cycle failed: %s", exc)


async def screener_loop(
    config: AppConfig,
    run_screener_once: Any,
    shutdown_event: asyncio.Event,
    screener_wake_event: Optional[asyncio.Event] = None,
) -> None:
    """Periodically run the dynamic trend pair screener when enabled or config wakes it."""
    last_enabled = bool(getattr(getattr(config, "screener", None), "enabled", False))
    while not shutdown_event.is_set():
        screener_cfg = getattr(config, "screener", ScreenerConfig())
        interval_sec = max(60.0, float(screener_cfg.scan_interval_minutes) * 60.0)
        woke = await _wait_or_wake(shutdown_event, screener_wake_event, interval_sec)
        if shutdown_event.is_set():
            break
        if woke and screener_wake_event is not None:
            screener_wake_event.clear()
        current_enabled = bool(screener_cfg.enabled)
        if not current_enabled and not (woke and last_enabled):
            last_enabled = False
            continue
        last_enabled = current_enabled
        try:
            await run_screener_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Screener cycle failed: %s", exc)


async def run_bot() -> int:
    """Initialize all bot subsystems and run API server, trading loop, and reconciler."""
    configure_logging(system_state)
    config = load_config()
    if not (config.bot_admin_token or "").strip():
        token, generated = ensure_admin_token(Path(".env"))
        config.bot_admin_token = token
        if generated:
            logger.info("Generated new BOT_ADMIN_TOKEN and saved to .env")
    _register_config_secrets(config)
    validate_bind_safety(config.server.host, config.bot_admin_token)
    system_state.testnet = config.exchange.testnet

    db: DatabaseManager | None = None
    instance_lock: ModeScopedInstanceLock | None = None
    rest_client: Any = None
    raw_rest_client: BinanceRestClient | None = None
    depth_engine: DepthCacheEngine | None = None
    ws_client: Any = None
    executor: OrderLifecycleManager | None = None
    shutdown_event = asyncio.Event()
    restart_requested = False
    fatal_task_error = False

    def on_restart_requested() -> None:
        nonlocal restart_requested
        restart_requested = True
        shutdown_event.set()
    server: uvicorn.Server | None = None
    server_task: asyncio.Task[Any] | None = None
    engine_task: asyncio.Task[Any] | None = None
    kline_task: asyncio.Task[Any] | None = None
    reconciler_task: asyncio.Task[Any] | None = None
    screener_task: asyncio.Task[Any] | None = None
    telegram_task: asyncio.Task[Any] | None = None

    try:
        ex_testnet = bool(getattr(getattr(config, "exchange", None), "testnet", True))
        rk_cfg = getattr(config, "risk", None)
        rk_paper = getattr(rk_cfg, "paper_trading", True) is True
        rk_local_testnet = getattr(rk_cfg, "local_paper_broker_on_testnet", False) is True
        use_paper_broker = (not ex_testnet and rk_paper) or (ex_testnet and rk_paper and rk_local_testnet)

        db_path_raw = str(getattr(getattr(config, "database", None), "path", "data/bot_audit.db") or "data/bot_audit.db").strip()
        if use_paper_broker and db_path_raw != ":memory:":
            raw_shadow_db = getattr(rk_cfg, "shadow_db_path", "")
            if isinstance(raw_shadow_db, str) and raw_shadow_db.strip():
                cand_shadow = raw_shadow_db.strip()
                if ex_testnet and cand_shadow == "data/bot_shadow_mainnet.db":
                    db_path_raw = "data/bot_shadow_testnet.db"
                else:
                    db_path_raw = cand_shadow
            else:
                db_path_raw = "data/bot_shadow_testnet.db" if ex_testnet else "data/bot_shadow_mainnet.db"
        if db_path_raw != ":memory:":
            lock_dir = Path(db_path_raw).expanduser().resolve().parent
            instance_lock = ModeScopedInstanceLock(
                lock_dir,
                testnet=config.exchange.testnet,
                db_path=db_path_raw,
                scope="shadow" if use_paper_broker else None,
            )
            instance_lock.acquire()
        db = DatabaseManager(db_path_raw)
        raw_rest_client = BinanceRestClient(
            api_key="" if use_paper_broker else config.binance_api_key,
            api_secret="" if use_paper_broker else config.binance_api_secret,
            private_key_path=None if use_paper_broker else config.binance_private_key_path,
            testnet=config.exchange.testnet,
            recv_window_ms=config.exchange.recv_window_ms,
            timeout_ms=int(config.exchange.request_timeout_sec * 1000),
        )
        filters = SymbolFilterCache(rest_client=raw_rest_client)
        volume_stats_cache: dict[str, tuple[float, float]] = {}
        volume_stats_lock = threading.Lock()
        htf_closes_cache: dict[str, list[Decimal]] = {}
        htf_lock = threading.Lock()
        htf_last_open_ts: dict[tuple[str, str], int] = {}
        enable_ws_klines = bool(getattr(getattr(config, "exchange", None), "enable_ws_klines", True))
        on_ws_kline = (
            _make_ws_kline_handler(
                config,
                system_state,
                volume_stats_cache,
                htf_closes_cache,
                htf_lock=htf_lock,
                htf_last_open_ts=htf_last_open_ts,
                volume_stats_lock=volume_stats_lock,
            )
            if enable_ws_klines
            else None
        )
        ws_kline_ivs = _resolve_ws_kline_intervals(config) if enable_ws_klines else None
        try:
            depth_engine = DepthCacheEngine(
                symbols=config.exchange.symbols,
                testnet=config.exchange.testnet,
                kline_intervals=ws_kline_ivs,
                on_kline=on_ws_kline,
            )
        except TypeError:
            depth_engine = DepthCacheEngine(
                symbols=config.exchange.symbols,
                testnet=config.exchange.testnet,
            )
        if use_paper_broker:
            from core.paper_broker import PaperExecutionBroker, PaperRestProxy

            ws_client = PaperExecutionBroker(
                depth_engine=depth_engine,
                filters=filters,
                db=db,
                state=system_state,
                config=config.risk,
                testnet=config.exchange.testnet,
            )
            rest_client = PaperRestProxy(raw_rest_client, ws_client)
            logger.info(
                "Initialized local PaperExecutionBroker shadow mode (testnet=%s, db=%s)",
                config.exchange.testnet,
                db_path_raw,
            )
        else:
            rest_client = raw_rest_client
            ws_client = SpeedExecutionEngine(
                api_key=config.binance_api_key,
                api_secret=config.binance_api_secret,
                rest_client=rest_client,
                state=system_state,
                testnet=config.exchange.testnet,
                private_key_path=config.binance_private_key_path or "",
                recv_window_ms=config.exchange.recv_window_ms,
            )
        scanner = VolatilityDetector(config=config.strategy)
        risk_manager = RiskManager(config=config.risk, state=system_state, db=db)
        from core.notifier import (
            DiscordProvider,
            NotifierManager,
            TelegramProvider,
            WebhookProvider,
        )

        providers = []
        if config.notifications.telegram_bot_token and config.notifications.telegram_chat_id:
            providers.append(
                TelegramProvider(
                    bot_token=config.notifications.telegram_bot_token,
                    chat_id=config.notifications.telegram_chat_id,
                )
            )
        if config.notifications.discord_webhook_url:
            providers.append(DiscordProvider(webhook_url=config.notifications.discord_webhook_url))
        if config.notifications.alert_webhook_url:
            providers.append(WebhookProvider(webhook_url=config.notifications.alert_webhook_url))
        notifier = NotifierManager(
            providers=providers,
            cooldown_seconds=config.notifications.cooldown_seconds,
        )

        executor = OrderLifecycleManager(
            config=config,
            ws_client=ws_client,
            rest_client=rest_client,
            filters=filters,
            db=db,
            risk_manager=risk_manager,
            state=system_state,
            notifier=notifier,
        )
        ws_client._on_execution_report = executor.handle_execution_report

        screener_cfg = getattr(config, "screener", ScreenerConfig())
        screener = TrendPairScreener(
            rest_client=rest_client,
            config=screener_cfg,
            testnet=config.exchange.testnet,
            seed_symbols=list(config.exchange.symbols),
            filters=filters,
        )
        screener_lock = asyncio.Lock()
        config_refresh_event = asyncio.Event()
        kline_refresh_event = asyncio.Event()
        screener_wake_event = asyncio.Event()
        bot_loop = asyncio.get_running_loop()

        _kline_reload_keys = frozenset({
            "exchange.enable_ws_klines",
            "strategy.kline_interval",
            "strategy.kline_limit",
            "strategy.enable_mtf_regime",
            "strategy.mtf_kline_interval",
            "strategy.mtf_ema_period",
            "strategy.mtf_slope_bars",
            "strategy.volume_lookback_bars",
            "strategy.knife_guard_lookback_bars",
            "strategy.rsi_period",
            "strategy.atr_period",
            "strategy.anti_chase_ema_period",
            "strategy.atr_expansion_sma_period",
            "strategy.symbol_overrides",
        })

        def on_config_updated(changed_keys: set[str]) -> None:
            if changed_keys & _kline_reload_keys:
                bot_loop.call_soon_threadsafe(config_refresh_event.set)
                bot_loop.call_soon_threadsafe(kline_refresh_event.set)
            if any(k.startswith("screener.") for k in changed_keys):
                bot_loop.call_soon_threadsafe(screener_wake_event.set)

        async def run_screener_once() -> dict[str, Any]:
            async with screener_lock:
                prev_monitored = (
                    set(system_state.get_monitored_symbols())
                    if hasattr(system_state, "get_monitored_symbols")
                    else set()
                )
                active_screener_cfg = getattr(config, "screener", ScreenerConfig())
                if not active_screener_cfg.enabled:
                    entry, pinned, monitored = await asyncio.to_thread(
                        _apply_symbol_sets,
                        list(config.exchange.symbols),
                        system_state,
                        db,
                        executor,
                        depth_engine,
                        scanner,
                    )
                    if set(monitored) != prev_monitored:
                        kline_refresh_event.set()
                    snap = {
                        "enabled": False,
                        "scan_interval_minutes": int(getattr(config.screener, "scan_interval_minutes", 15) or 15),
                        "mode": "STATIC",
                        "scanned_at": time.time(),
                        "active_symbols": entry,
                        "pinned_symbols": pinned,
                        "monitored_symbols": monitored,
                        "candidates": [],
                        "total_evaluated": 0,
                        "fallback_used": False,
                        "error": None,
                    }
                    system_state.set_screener_snapshot(snap)
                    return snap

                current_active = (
                    system_state.get_entry_symbols()
                    if hasattr(system_state, "get_entry_symbols")
                    else []
                )
                quarantined = (
                    risk_manager.get_runtime_status().get("pair_quarantined", [])
                    if hasattr(risk_manager, "get_runtime_status")
                    else []
                )
                result = await asyncio.to_thread(
                    screener.scan,
                    current_active_symbols=current_active,
                    quarantined_symbols=quarantined,
                )
                entry_syms = (
                    list(result.active_symbols)
                    if result.mode != "ERROR"
                    else (list(result.active_symbols) or list(config.exchange.symbols))
                )
                entry, pinned, monitored = await asyncio.to_thread(
                    _apply_symbol_sets,
                    entry_syms,
                    system_state,
                    db,
                    executor,
                    depth_engine,
                    scanner,
                )
                if set(monitored) != prev_monitored:
                    kline_refresh_event.set()
                snap = {
                    "enabled": True,
                    "scan_interval_minutes": int(getattr(config.screener, "scan_interval_minutes", 15) or 15),
                    "mode": result.mode,
                    "scanned_at": result.scanned_at,
                    "active_symbols": entry,
                    "pinned_symbols": pinned,
                    "monitored_symbols": monitored,
                    "candidates": [asdict(c) for c in result.candidates],
                    "total_evaluated": result.total_evaluated,
                    "fallback_used": result.fallback_used,
                    "error": result.error,
                }
                system_state.set_screener_snapshot(snap)
                return snap

        create_app_kwargs: dict[str, Any] = {
            "config": config,
            "state": system_state,
            "executor": executor,
            "rest_client": rest_client,
            "db": db,
        }
        try:
            sig = inspect.signature(create_app)
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if accepts_var_kw or "config_path" in sig.parameters:
                create_app_kwargs["config_path"] = "config/config.yaml"
            if accepts_var_kw or "env_path" in sig.parameters:
                create_app_kwargs["env_path"] = ".env"
            if accepts_var_kw or "on_restart_requested" in sig.parameters:
                create_app_kwargs["on_restart_requested"] = on_restart_requested
            if accepts_var_kw or "on_screener_refresh" in sig.parameters:
                create_app_kwargs["on_screener_refresh"] = run_screener_once
            if accepts_var_kw or "on_config_updated" in sig.parameters:
                create_app_kwargs["on_config_updated"] = on_config_updated
        except (TypeError, ValueError):
            pass

        app = create_app(**create_app_kwargs)

        # Size blocking I/O pool safely for background REST/DB/reconcile concurrency
        bot_loop.set_default_executor(
            ThreadPoolExecutor(
                max_workers=max(8, (os.cpu_count() or 2) * 2 + 4),
                thread_name_prefix="bot-io",
            )
        )

        # Restore persisted open positions and daily PnL
        await asyncio.to_thread(executor.restore_state)

        # Initialize symbol sets (run initial screener scan if enabled)
        if screener_cfg.enabled:
            try:
                await run_screener_once()
            except Exception as exc:
                logger.warning("Initial screener scan failed: %s", exc)
                await asyncio.to_thread(
                    _apply_symbol_sets,
                    list(config.exchange.symbols),
                    system_state,
                    db,
                    executor,
                    depth_engine,
                    scanner,
                )
        else:
            await asyncio.to_thread(
                _apply_symbol_sets,
                list(config.exchange.symbols),
                system_state,
                db,
                executor,
                depth_engine,
                scanner,
            )

        # Load exchange info (symbol filters)
        initial_monitored = system_state.get_monitored_symbols() or list(config.exchange.symbols)
        try:
            await asyncio.to_thread(filters.load, initial_monitored)
        except Exception as exc:
            logger.warning("Failed to load exchange info on startup: %s", exc)

        # Hard Readiness Arming Gate for Live Mainnet
        enforce_gate = bool(getattr(config.risk, "enforce_readiness_arming_gate", True))
        if (
            not config.exchange.testnet
            and not getattr(config.risk, "paper_trading", True)
            and getattr(config.risk, "armed_for_live_orders", False)
            and enforce_gate
        ):
            from core.readiness import evaluate_production_readiness

            readiness = await asyncio.to_thread(
                evaluate_production_readiness,
                config=config,
                state=system_state,
                db=db,
                executor=executor,
                rest_client=rest_client,
            )
            if readiness.get("status") == "BLOCKED":
                config.risk.armed_for_live_orders = False
                reasons = "; ".join(
                    f"{c['id']}: {c['detail']}"
                    for c in readiness.get("checks", [])
                    if c.get("status") == "FAIL"
                )
                logger.critical(
                    "HARD READINESS GATE BLOCKED Live Mainnet arming (disarmed): %s",
                    reasons or "BLOCKED",
                )
                if notifier is not None:
                    notifier.notify(
                        "readiness_arming_blocked",
                        "CRITICAL: Live Mainnet Disarmed",
                        f"Hard readiness gate blocked live arming: {reasons or 'BLOCKED'}",
                        level="CRITICAL",
                    )

        # Load initial account balances (requires valid API credentials or local shadow broker)
        has_creds = _has_valid_credentials(config) or use_paper_broker
        if has_creds:
            try:
                await asyncio.to_thread(_load_initial_balances, rest_client, system_state)
                await asyncio.to_thread(executor.reconcile_positions_with_exchange)
            except Exception as exc:
                system_state.is_running = False
                system_state.reconcile_required = True
                logger.error(
                    "Startup balance sync / position reconciliation failed; entries paused (is_running=False): %s",
                    exc,
                )
        else:
            logger.warning(
                "Binance API key is missing or placeholder; skipping authenticated balance sync."
            )

        # Load initial klines for monitored symbols
        try:
            await asyncio.to_thread(
                _refresh_klines_for_symbols,
                rest_client,
                config,
                system_state,
                volume_stats_cache,
                initial_monitored,
                volume_stats_lock,
            )
        except Exception as exc:
            logger.warning("Failed to load initial klines: %s", exc)

        # Preload HTF closes for symbols with MTF regime enabled before starting trading loop
        try:
            initial_entry = _resolve_entry_symbols(system_state, config)
            primary_iv = str(getattr(config.strategy, "kline_interval", "1m") or "1m").strip()
            htf_preload_syms = [
                s
                for s in initial_entry
                if bool(getattr(get_effective_strategy(config.strategy, s), "enable_mtf_regime", False))
                and str(
                    getattr(
                        get_effective_strategy(config.strategy, s),
                        "mtf_kline_interval",
                        getattr(config.strategy, "mtf_kline_interval", "15m"),
                    )
                    or "15m"
                ).strip()
                != primary_iv
            ]
            if htf_preload_syms:
                await asyncio.to_thread(
                    _refresh_htf_closes,
                    rest_client,
                    config,
                    htf_closes_cache,
                    htf_preload_syms,
                    htf_lock,
                    htf_last_open_ts,
                )
        except Exception as exc:
            logger.warning("Failed to preload initial HTF klines: %s", exc)

        if isinstance(BinanceRestClient, type) and isinstance(raw_rest_client, BinanceRestClient):
            try:
                await asyncio.to_thread(raw_rest_client.check_clock_offset)
            except Exception as exc:
                logger.warning("Initial exchange clock offset check failed: %s", exc)

        # Start DepthCacheEngine (public market data)
        try:
            await asyncio.to_thread(depth_engine.start)
        except Exception as exc:
            logger.warning("Failed to start DepthCacheEngine: %s", exc)

        # Start SpeedExecutionEngine (authenticated WS API & User Data streams)
        if has_creds:
            try:
                await asyncio.to_thread(ws_client.start)
            except Exception as exc:
                logger.warning("Failed to start SpeedExecutionEngine: %s", exc)
        else:
            system_state.is_running = False
            logger.warning(
                "Skipping SpeedExecutionEngine WS user-data/API auth streams because API key is empty or placeholder."
            )

        try:
            uv_kwargs: dict[str, Any] = {
                "host": config.server.host,
                "port": config.server.port,
                "log_level": "info",
                "access_log": False,
            }
            for opt_mod, opt_key, opt_val in (
                ("httptools", "http", "httptools"),
                ("websockets", "ws", "websockets"),
            ):
                try:
                    __import__(opt_mod)
                    uv_kwargs[opt_key] = opt_val
                except ImportError:
                    pass
            uv_config = uvicorn.Config(app, **uv_kwargs)
        except TypeError:
            uv_config = uvicorn.Config(
                app,
                host=config.server.host,
                port=config.server.port,
                log_level="info",
            )
        server = uvicorn.Server(uv_config)

        def _trigger_shutdown(sig_name: str) -> None:
            logger.info("Received %s; initiating graceful shutdown...", sig_name)
            shutdown_event.set()
            server.should_exit = True

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _trigger_shutdown, sig.name)
            except NotImplementedError:
                pass

        server_task = asyncio.create_task(server.serve(), name="uvicorn_server")
        kline_task = asyncio.create_task(
            kline_refresh_loop(
                config=config,
                rest_client=rest_client,
                state=system_state,
                shutdown_event=shutdown_event,
                volume_stats_cache=volume_stats_cache,
                htf_closes_cache=htf_closes_cache,
                kline_refresh_event=kline_refresh_event,
                depth_engine=depth_engine,
                htf_lock=htf_lock,
                htf_last_open_ts=htf_last_open_ts,
                volume_stats_lock=volume_stats_lock,
            ),
            name="kline_refresh_loop",
        )
        engine_task = asyncio.create_task(
            trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=rest_client,
                scanner=scanner,
                executor=executor,
                state=system_state,
                shutdown_event=shutdown_event,
                has_creds=has_creds,
                volume_stats_cache=volume_stats_cache,
                ws_client=ws_client,
                config_refresh_event=config_refresh_event,
                external_kline_refresh=True,
                htf_closes_cache=htf_closes_cache,
                htf_lock=htf_lock,
                htf_last_open_ts=htf_last_open_ts,
                volume_stats_lock=volume_stats_lock,
            ),
            name="trading_engine_loop",
        )
        reconciler_task = asyncio.create_task(
            reconcile_loop(
                config=config,
                executor=executor,
                shutdown_event=shutdown_event,
                ws_client=ws_client,
                depth_engine=depth_engine,
                rest_client=rest_client,
                state=system_state,
            ),
            name="reconcile_loop",
        )
        screener_task = asyncio.create_task(
            screener_loop(
                config=config,
                run_screener_once=run_screener_once,
                shutdown_event=shutdown_event,
                screener_wake_event=screener_wake_event,
            ),
            name="screener_loop",
        )
        run_tasks: set[asyncio.Task[Any]] = {server_task, kline_task, engine_task, reconciler_task, screener_task}
        if config.notifications.telegram_bot_token and config.notifications.telegram_chat_id:
            tg_handler = TelegramRpcHandler(
                bot_token=config.notifications.telegram_bot_token,
                allowed_chat_id=config.notifications.telegram_chat_id,
                allowed_user_ids=os.getenv("TELEGRAM_ALLOWED_USER_IDS", ""),
                config=config,
                state=system_state,
                db=db,
                executor=executor,
                risk_manager=risk_manager,
                rest_client=rest_client,
            )
            telegram_task = asyncio.create_task(
                TelegramRpcRunner(tg_handler, config.notifications.telegram_bot_token).run(shutdown_event),
                name="telegram_rpc",
            )

            def _on_telegram_done(t: asyncio.Task[Any]) -> None:
                if not t.cancelled() and t.exception() is not None:
                    logger.error("Telegram RPC auxiliary task stopped with error: %s", t.exception())

            telegram_task.add_done_callback(_on_telegram_done)

        done, pending = await asyncio.wait(
            run_tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                fatal_task_error = True
                logger.error(
                    "Task %s exited with error: %s",
                    task.get_name(),
                    task.exception(),
                )
    finally:
        shutdown_event.set()
        if server is not None:
            server.should_exit = True

        active_bg_tasks = [
            t for t in (engine_task, kline_task, reconciler_task, screener_task, telegram_task) if t is not None
        ]
        for task in active_bg_tasks:
            if not task.done():
                task.cancel()
        if active_bg_tasks:
            await asyncio.gather(*active_bg_tasks, return_exceptions=True)

        if server_task is not None:
            if not server_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(server_task), timeout=3.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                if not server_task.done():
                    server_task.cancel()
            await asyncio.gather(server_task, return_exceptions=True)

        if executor is not None and isinstance(OrderLifecycleManager, type) and isinstance(executor, OrderLifecycleManager):
            try:
                await asyncio.to_thread(executor.cancel_all_pending_entries)
            except Exception as exc:
                logger.warning("Failed to cancel pending entries during shutdown: %s", exc)
            try:
                await asyncio.to_thread(executor.wait_in_flight_drain, 10.0)
            except Exception as exc:
                logger.warning("Failed waiting for in-flight order drain during shutdown: %s", exc)

        for label, closer in (
            ("depth_engine.stop", getattr(depth_engine, "stop", None) if depth_engine is not None else None),
            ("ws_client.stop", getattr(ws_client, "stop", None) if ws_client is not None else None),
            ("rest_client.close", getattr(rest_client, "close", None) if rest_client is not None else None),
            ("db.close", getattr(db, "close", None) if db is not None else None),
        ):
            if closer is not None:
                try:
                    await asyncio.to_thread(closer)
                except Exception as exc:
                    logger.warning("Cleanup %s failed during shutdown: %s", label, exc)
        if instance_lock is not None:
            try:
                instance_lock.release()
            except Exception as exc:
                logger.warning("Failed releasing instance lock during shutdown: %s", exc)
        logger.info("Bot shutdown complete.")
    if restart_requested:
        return RESTART_EXIT_CODE
    return 1 if fatal_task_error else 0


def cli_main(argv: list[str] | None = None) -> int:
    """Unified CLI entrypoint. Defaults to run_bot() when no subcommand is given."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] == "run":
        import yaml

        try:
            try:
                import uvloop  # type: ignore[import-not-found]
            except ImportError:
                rc = asyncio.run(run_bot())
            else:
                rc = uvloop.run(run_bot())
        except (FileNotFoundError, ValueError, yaml.YAMLError) as exc:
            print(f"Startup configuration error: {exc}", file=sys.stderr)
            return 1
        if rc == RESTART_EXIT_CODE:
            if os.environ.get("INVOCATION_ID"):
                return RESTART_EXIT_CODE
            os.execv(sys.executable, [sys.executable, *sys.argv])
        return int(rc or 0)
    cmd, rest = args[0], args[1:]
    if cmd in ("-h", "--help"):
        print(
            "Usage: python main.py [SUBCOMMAND] [ARGS...]\n\n"
            "Subcommands:\n"
            "  (default)       run           Start the trading bot\n"
            "  setup                         Run interactive setup wizard\n"
            "  doctor                        Run environment and configuration diagnostics\n"
            "  preflight                     Run exchange REST/auth preflight probe\n"
            "  keygen                        Generate Ed25519 API keypair\n"
            "  download-data                 Download historical Binance klines to local SQLite cache\n"
        )
        return 0
    if cmd == "setup":
        from scripts.setup_wizard import main as setup_main

        return setup_main(rest)
    if cmd in ("doctor", "--doctor"):
        from scripts.doctor import main as doctor_main

        return doctor_main(rest)
    if cmd == "preflight":
        from scripts.preflight_probe import main as preflight_main

        return preflight_main(rest)
    if cmd in ("keygen", "--keygen"):
        from scripts.keygen import main as keygen_main

        return keygen_main(rest)
    if cmd == "download-data":
        from core.history_store import cli_download_main

        return cli_download_main(rest)
    print(
        f"Unknown subcommand: {cmd!r}. Expected 'setup', 'doctor', 'preflight', 'keygen', 'download-data', or no arguments.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(cli_main())
