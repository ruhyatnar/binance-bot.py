"""Configuration loading and validation for the Binance Spot Trading Bot."""

from __future__ import annotations

import logging
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Optional

import yaml
from dotenv import load_dotenv

logger = logging.getLogger(__name__)


def _parse_bool(raw_val: Any, default: bool, field_name: str = "") -> bool:
    """Strictly parse YAML/env booleans without treating 'false' strings as True."""
    if raw_val is None:
        return default
    if isinstance(raw_val, bool):
        return raw_val
    if isinstance(raw_val, str):
        norm = raw_val.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True
        if norm in {"false", "0", "no", "off"}:
            return False
    prefix = f"Config '{field_name}'" if field_name else "Boolean config value"
    raise ValueError(f"{prefix} must be a boolean, got {raw_val!r}")


def _parse_int(raw_val: Any, default: int, field_name: str = "") -> int:
    """Strictly parse integer config values without accepting booleans or fractional floats."""
    if raw_val is None:
        return default
    prefix = f"Config '{field_name}'" if field_name else "Integer config value"
    if isinstance(raw_val, bool):
        raise ValueError(f"{prefix} must be an integer, got boolean {raw_val!r}")
    if isinstance(raw_val, int):
        return raw_val
    if isinstance(raw_val, float):
        if not math.isfinite(raw_val) or not raw_val.is_integer():
            raise ValueError(f"{prefix} must be an integer, got {raw_val!r}")
        return int(raw_val)
    if isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if cleaned:
            try:
                return int(cleaned)
            except ValueError:
                pass
    raise ValueError(f"{prefix} must be an integer, got {raw_val!r}")


def _parse_float(raw_val: Any, default: float, field_name: str = "") -> float:
    """Strictly parse finite numeric config values without accepting booleans."""
    if raw_val is None:
        return default
    prefix = f"Config '{field_name}'" if field_name else "Float config value"
    if isinstance(raw_val, bool):
        raise ValueError(f"{prefix} must be a number, got boolean {raw_val!r}")
    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
        if not math.isfinite(val):
            raise ValueError(f"{prefix} must be a finite number, got {raw_val!r}")
        return val
    if isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if cleaned:
            try:
                val = float(cleaned)
                if math.isfinite(val):
                    return val
            except ValueError:
                pass
    raise ValueError(f"{prefix} must be a number, got {raw_val!r}")


def _normalize_utc_session_windows(raw_windows: Any) -> list[str]:
    """Validate list of 'HH:MM-HH:MM' UTC windows (00<=HH<=23, 00<=MM<=59, non-zero length)."""
    if not isinstance(raw_windows, list):
        raise ValueError("Config 'risk.utc_session_windows' must be a list of 'HH:MM-HH:MM' strings")
    validated: list[str] = []
    for item in raw_windows:
        if not isinstance(item, str):
            raise ValueError("Config 'risk.utc_session_windows' items must be strings")
        cleaned = item.strip()
        if not cleaned:
            continue
        parts = cleaned.split("-")
        if len(parts) != 2:
            raise ValueError(f"Invalid session window '{item}'; expected 'HH:MM-HH:MM'")
        parsed_mins: list[int] = []
        for part in parts:
            hh_mm = part.strip().split(":")
            if len(hh_mm) != 2 or not (hh_mm[0].isdigit() and hh_mm[1].isdigit()):
                raise ValueError(f"Invalid session window '{item}'; expected 'HH:MM-HH:MM'")
            hh, mm = int(hh_mm[0]), int(hh_mm[1])
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError(f"Invalid session window '{item}'; hour/minute out of range")
            parsed_mins.append(hh * 60 + mm)
        if parsed_mins[0] == parsed_mins[1]:
            raise ValueError(f"Invalid session window '{item}'; start and end cannot be identical")
        validated.append(cleaned)
    return validated


@dataclass
class ExchangeConfig:
    testnet: bool = True
    symbols: list[str] = field(default_factory=lambda: ["BTCUSDT"])
    recv_window_ms: int = 5000
    ws_stale_seconds: float = 20.0
    request_timeout_sec: float = 3.0
    engine_poll_interval_seconds: float = 0.5
    kline_refresh_interval_seconds: float = 30.0
    htf_refresh_interval_seconds: float = 60.0
    reconcile_interval_seconds: float = 30.0
    enable_ws_klines: bool = True


@dataclass
class StrategyConfig:
    gain_threshold_pct: float = 2.5
    window_seconds: int = 300
    min_volume_multiplier: float = 1.5
    max_spread_pct: float = 0.25
    kline_interval: str = "1m"
    kline_limit: int = 100
    enable_mtf_regime: bool = False
    mtf_ema_period: int = 50
    mtf_kline_interval: str = "15m"
    mtf_slope_bars: int = 2
    chase_guard_pct: float = 0.0
    knife_guard_pct: float = 0.0
    knife_guard_lookback_bars: int = 20
    anti_chase_max_atr_dist: float = 0.0
    anti_chase_ema_period: int = 20
    candle_min_close_strength: float = 0.0
    candle_min_body_ratio: float = 0.0
    atr_expansion_min_ratio: float = 0.0
    atr_expansion_sma_period: int = 50
    max_bar_gap_multiplier: float = 0.0
    max_fee_to_target_pct: float = 0.0
    max_rsi: float = 0.0
    rsi_period: int = 14
    atr_period: int = 14
    volume_lookback_bars: int = 20
    correlation_guard_enabled: bool = True
    max_portfolio_correlation: float = 0.85
    correlation_lookback_bars: int = 36
    min_window_coverage_ratio: float = 0.0
    chase_guard_allow_breakout: bool = False
    symbol_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class RiskConfig:
    order_quote_usdt: float = 25.0
    max_open_positions: int = 2
    take_profit_pct: float = 5.0
    stop_loss_pct: float = 1.5
    trailing_stop_pct: float = 1.0
    trailing_activation_pct: float = 1.2
    trailing_rsi_exhaustion_threshold: float = 70.0
    trailing_rsi_tighten_factor: float = 0.55
    trailing_amend_step_pct: float = 0.3
    sl_mode: str = "fixed_pct"
    atr_sl_multiplier: float = 1.5
    atr_tp_multiplier: float = 3.0
    target_volatility_pct: float = 1.0
    kelly_fraction: float = 0.25
    kelly_min_trades: int = 30
    include_unrealized_in_daily_loss: bool = True
    rolling_drawdown_reset_daily: bool = False
    enforce_readiness_arming_gate: bool = True
    min_shadow_soak_trades: int = 30
    cusum_enabled: bool = True
    cusum_min_trades: int = 15
    cusum_slack_k: float = 0.5
    cusum_threshold_h: float = 4.0
    cusum_hard_threshold_h: float = 6.0
    cusum_action: str = "throttle"
    max_step_dust_pct: float = 0.0
    order_timeout_seconds: int = 90
    symbol_cooldown_seconds: int = 600
    daily_max_loss_usdt: float = 50.0
    breakeven_trigger_pct: float = 0.0
    breakeven_fee_buffer_pct: float = 0.2
    estimated_fee_rate_pct: float = 0.1
    time_stop_seconds: int = 0
    enable_exchange_stop_loss: bool = False
    exchange_stop_limit_offset_pct: float = 0.3
    enable_orphan_adoption: bool = False
    orphan_adopt_window_hours: int = 24
    max_slippage_pct: float = 0.5
    sizing_mode: str = "fixed"
    risk_per_trade_pct: float = 1.0
    max_symbol_allocation_pct: float = 25.0
    max_trades_per_day: int = 0
    max_loss_streak: int = 0
    loss_streak_pause_seconds: int = 3600
    rolling_drawdown_limit_usdt: float = 0.0
    rolling_drawdown_window_trades: int = 50
    paper_trading: bool = True
    armed_for_live_orders: bool = False
    max_order_notional_usdt: float = 100.0
    max_total_exposure_usdt: float = 0.0
    max_total_open_risk_usdt: float = 0.0
    enable_order_test_preflight: bool = True
    btc_crash_drop_pct: float = 0.0
    btc_crash_window_seconds: int = 900
    btc_crash_stale_seconds: int = 120
    pair_daily_max_loss_usdt: float = 0.0
    utc_session_windows: list[str] = field(default_factory=list)
    entry_order_type: str = "MARKET"
    limit_entry_offset_bps: float = 0.0
    limit_order_timeout_seconds: int = 15
    limit_order_max_reprices: int = 2
    limit_order_max_chase_pct: float = 0.3
    limit_order_timeout_action: str = "cancel"
    grid_tp_enabled: bool = True
    grid_tp_steps: list[dict[str, float]] = field(
        default_factory=lambda: [
            {"target_pct": 2.2, "sell_share_pct": 50.0},
            {"target_pct": 4.5, "sell_share_pct": 50.0},
        ]
    )
    pending_smart_cancel_enabled: bool = True
    pending_max_runaway_atr: float = 1.8
    pending_max_bars_ttl: int = 6
    daily_profit_lock_usdt: float = 0.0
    shadow_initial_usdt: float = 1000.0
    shadow_latency_ms: int = 120
    shadow_maker_fee_pct: float = 0.1
    shadow_taker_fee_pct: float = 0.1
    shadow_db_path: str = "data/bot_shadow_mainnet.db"
    local_paper_broker_on_testnet: bool = False


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8000
    ws_push_interval_seconds: float = 0.5
    max_ws_clients: int = 10


@dataclass
class DatabaseConfig:
    path: str = "data/bot_audit.db"


@dataclass
class NotificationConfig:
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    discord_webhook_url: str = ""
    alert_webhook_url: str = ""
    cooldown_seconds: float = 30.0


@dataclass
class ScreenerConfig:
    enabled: bool = False
    scan_interval_minutes: int = 15
    top_n_symbols: int = 5
    candidate_pool_size: int = 25
    trend_kline_interval: str = "15m"
    trend_kline_limit: int = 100
    min_quote_volume_usdt: float = 5000000.0
    testnet_min_quote_volume_usdt: float = 1000.0
    max_spread_pct: float = 0.25
    testnet_max_spread_pct: float = 1.50
    min_adx: float = 18.0
    min_rsi: float = 45.0
    max_rsi: float = 75.0
    ema_fast_period: int = 20
    ema_slow_period: int = 50
    adx_period: int = 14
    rsi_period: int = 14
    atr_period: int = 14
    atr_score_min_pct: float = 0.2
    atr_score_max_pct: float = 5.0
    retain_score_bonus: float = 5.0
    denylist_symbols: list[str] = field(
        default_factory=lambda: [
            "USDCUSDT",
            "FDUSDUSDT",
            "TUSDUSDT",
            "USDPUSDT",
            "DAIUSDT",
            "EURUSDT",
            "PAXGUSDT",
        ]
    )


@dataclass
class MLConfig:
    """ML decision engine flags. Off, shadow-only and fail-closed by default."""

    enabled: bool = False
    shadow_only: bool = True
    model_id: str = ""
    model_path: str = "models"
    timeframe: str = "1m"
    prediction_max_age_seconds: int = 600
    fail_closed: bool = True
    log_predictions: bool = True
    min_probability_up: float = 0.60
    min_expected_return_bps: float = 0.0
    min_probability_margin: float = 0.10
    allow_entry_signals: bool = False
    symbols: list[str] = field(default_factory=list)


@dataclass
class AppConfig:
    exchange: ExchangeConfig
    strategy: StrategyConfig
    risk: RiskConfig
    server: ServerConfig
    database: DatabaseConfig
    notifications: NotificationConfig = field(default_factory=NotificationConfig)
    screener: ScreenerConfig = field(default_factory=ScreenerConfig)
    ml: MLConfig = field(default_factory=MLConfig)
    binance_api_key: str = ""
    binance_api_secret: str = ""
    binance_private_key_path: Optional[str] = None
    bot_admin_token: str = ""


def _require_positive(name: str, value: float | int) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"Config '{name}' must be > 0, got {value!r}")


def _require_non_negative(name: str, value: float | int) -> None:
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"Config '{name}' must be >= 0, got {value!r}")


def _parse_str(raw_val: Any, default: str, field_name: str, *, allow_empty: bool = False) -> str:
    """Strictly parse string config values without coercing numbers/booleans or masking ''."""
    if raw_val is None:
        return default
    if not isinstance(raw_val, str):
        raise ValueError(f"Config '{field_name}' must be a string, got {raw_val!r}")
    cleaned = raw_val.strip()
    if not cleaned and not allow_empty:
        raise ValueError(f"Config '{field_name}' must be a non-empty string")
    return cleaned


def _normalize_ml_symbols(raw_symbols: Any) -> list[str]:
    """Normalize optional ML symbols (may be empty, meaning none selected yet)."""
    if not isinstance(raw_symbols, list):
        raise ValueError("Config 'ml.symbols' must be a list of symbols")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_symbols:
        if not isinstance(item, str):
            raise ValueError(f"Invalid ml symbol entry: {item!r}")
        sym = item.strip().upper()
        if not sym:
            raise ValueError(f"Invalid ml symbol entry: {item!r}")
        if sym not in seen:
            seen.add(sym)
            normalized.append(sym)
    return normalized


def _normalize_symbols(raw_symbols: Any) -> list[str]:
    if not isinstance(raw_symbols, list):
        raise ValueError("Config 'exchange.symbols' must be a non-empty list of symbols")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_symbols:
        if not isinstance(item, str):
            raise ValueError(f"Invalid symbol entry: {item!r}")
        sym = item.strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            normalized.append(sym)
    if not normalized:
        raise ValueError("Config 'exchange.symbols' must contain at least one valid symbol")
    return normalized


def load_config(
    config_path: str = "config/config.yaml",
    env_path: Optional[str] = ".env",
) -> AppConfig:
    """Load application configuration from YAML and environment variables."""
    if env_path is not None and Path(env_path).is_file():
        load_dotenv(env_path, override=False)

    cfg_file = Path(config_path)
    if not cfg_file.is_file():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    with cfg_file.open("r", encoding="utf-8") as fh:
        raw: dict[str, Any] = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise ValueError(f"Configuration root in {config_path} must be a mapping")

    ex_raw = raw.get("exchange") or {}
    st_raw = raw.get("strategy") or {}
    rk_raw = raw.get("risk") or {}
    sv_raw = raw.get("server") or {}
    db_raw = raw.get("database") or {}
    nt_raw = raw.get("notifications") or {}
    sc_raw = raw.get("screener") or {}

    exchange = ExchangeConfig(
        testnet=_parse_bool(ex_raw.get("testnet"), True, "exchange.testnet"),
        symbols=_normalize_symbols(ex_raw.get("symbols", [])),
        recv_window_ms=_parse_int(ex_raw.get("recv_window_ms"), 5000, "exchange.recv_window_ms"),
        ws_stale_seconds=_parse_float(ex_raw.get("ws_stale_seconds"), 20.0, "exchange.ws_stale_seconds"),
        request_timeout_sec=_parse_float(ex_raw.get("request_timeout_sec"), 3.0, "exchange.request_timeout_sec"),
        engine_poll_interval_seconds=_parse_float(
            ex_raw.get("engine_poll_interval_seconds"), 0.5, "exchange.engine_poll_interval_seconds"
        ),
        kline_refresh_interval_seconds=_parse_float(
            ex_raw.get("kline_refresh_interval_seconds"), 30.0, "exchange.kline_refresh_interval_seconds"
        ),
        htf_refresh_interval_seconds=_parse_float(
            ex_raw.get("htf_refresh_interval_seconds"), 60.0, "exchange.htf_refresh_interval_seconds"
        ),
        reconcile_interval_seconds=_parse_float(
            ex_raw.get("reconcile_interval_seconds"), 30.0, "exchange.reconcile_interval_seconds"
        ),
        enable_ws_klines=_parse_bool(ex_raw.get("enable_ws_klines"), True, "exchange.enable_ws_klines"),
    )

    strategy = StrategyConfig(
        gain_threshold_pct=_parse_float(st_raw.get("gain_threshold_pct"), 2.5, "strategy.gain_threshold_pct"),
        window_seconds=_parse_int(st_raw.get("window_seconds"), 300, "strategy.window_seconds"),
        min_volume_multiplier=_parse_float(
            st_raw.get("min_volume_multiplier"), 1.5, "strategy.min_volume_multiplier"
        ),
        max_spread_pct=_parse_float(st_raw.get("max_spread_pct"), 0.25, "strategy.max_spread_pct"),
        kline_interval=str(st_raw.get("kline_interval", "1m")).strip(),
        kline_limit=_parse_int(st_raw.get("kline_limit"), 100, "strategy.kline_limit"),
        enable_mtf_regime=_parse_bool(st_raw.get("enable_mtf_regime"), False, "strategy.enable_mtf_regime"),
        mtf_ema_period=_parse_int(st_raw.get("mtf_ema_period"), 50, "strategy.mtf_ema_period"),
        mtf_kline_interval=str(st_raw.get("mtf_kline_interval", "15m")).strip(),
        mtf_slope_bars=_parse_int(st_raw.get("mtf_slope_bars"), 2, "strategy.mtf_slope_bars"),
        chase_guard_pct=_parse_float(st_raw.get("chase_guard_pct"), 0.0, "strategy.chase_guard_pct"),
        knife_guard_pct=_parse_float(st_raw.get("knife_guard_pct"), 0.0, "strategy.knife_guard_pct"),
        knife_guard_lookback_bars=_parse_int(
            st_raw.get("knife_guard_lookback_bars"), 20, "strategy.knife_guard_lookback_bars"
        ),
        anti_chase_max_atr_dist=_parse_float(
            st_raw.get("anti_chase_max_atr_dist"), 0.0, "strategy.anti_chase_max_atr_dist"
        ),
        anti_chase_ema_period=_parse_int(
            st_raw.get("anti_chase_ema_period"), 20, "strategy.anti_chase_ema_period"
        ),
        candle_min_close_strength=_parse_float(
            st_raw.get("candle_min_close_strength"), 0.0, "strategy.candle_min_close_strength"
        ),
        candle_min_body_ratio=_parse_float(
            st_raw.get("candle_min_body_ratio"), 0.0, "strategy.candle_min_body_ratio"
        ),
        atr_expansion_min_ratio=_parse_float(
            st_raw.get("atr_expansion_min_ratio"), 0.0, "strategy.atr_expansion_min_ratio"
        ),
        atr_expansion_sma_period=_parse_int(
            st_raw.get("atr_expansion_sma_period"), 50, "strategy.atr_expansion_sma_period"
        ),
        max_bar_gap_multiplier=_parse_float(
            st_raw.get("max_bar_gap_multiplier"), 0.0, "strategy.max_bar_gap_multiplier"
        ),
        max_fee_to_target_pct=_parse_float(
            st_raw.get("max_fee_to_target_pct"), 0.0, "strategy.max_fee_to_target_pct"
        ),
        max_rsi=_parse_float(st_raw.get("max_rsi"), 0.0, "strategy.max_rsi"),
        rsi_period=_parse_int(st_raw.get("rsi_period"), 14, "strategy.rsi_period"),
        atr_period=_parse_int(st_raw.get("atr_period"), 14, "strategy.atr_period"),
        volume_lookback_bars=_parse_int(st_raw.get("volume_lookback_bars"), 20, "strategy.volume_lookback_bars"),
        correlation_guard_enabled=_parse_bool(st_raw.get("correlation_guard_enabled"), True, "strategy.correlation_guard_enabled"),
        max_portfolio_correlation=_parse_float(
            st_raw.get("max_portfolio_correlation"), 0.85, "strategy.max_portfolio_correlation"
        ),
        correlation_lookback_bars=_parse_int(
            st_raw.get("correlation_lookback_bars"), 36, "strategy.correlation_lookback_bars"
        ),
        min_window_coverage_ratio=_parse_float(
            st_raw.get("min_window_coverage_ratio"), 0.0, "strategy.min_window_coverage_ratio"
        ),
        chase_guard_allow_breakout=_parse_bool(
            st_raw.get("chase_guard_allow_breakout"), False, "strategy.chase_guard_allow_breakout"
        ),
        symbol_overrides=_normalize_symbol_overrides(st_raw.get("symbol_overrides") or {}),
    )

    risk = RiskConfig(
        order_quote_usdt=_parse_float(rk_raw.get("order_quote_usdt"), 25.0, "risk.order_quote_usdt"),
        max_open_positions=_parse_int(rk_raw.get("max_open_positions"), 2, "risk.max_open_positions"),
        take_profit_pct=_parse_float(rk_raw.get("take_profit_pct"), 5.0, "risk.take_profit_pct"),
        stop_loss_pct=_parse_float(rk_raw.get("stop_loss_pct"), 1.5, "risk.stop_loss_pct"),
        trailing_stop_pct=_parse_float(rk_raw.get("trailing_stop_pct"), 1.0, "risk.trailing_stop_pct"),
        trailing_activation_pct=_parse_float(
            rk_raw.get("trailing_activation_pct"), 1.2, "risk.trailing_activation_pct"
        ),
        trailing_rsi_exhaustion_threshold=_parse_float(
            rk_raw.get("trailing_rsi_exhaustion_threshold"), 70.0, "risk.trailing_rsi_exhaustion_threshold"
        ),
        trailing_rsi_tighten_factor=_parse_float(
            rk_raw.get("trailing_rsi_tighten_factor"), 0.55, "risk.trailing_rsi_tighten_factor"
        ),
        trailing_amend_step_pct=_parse_float(
            rk_raw.get("trailing_amend_step_pct"), 0.3, "risk.trailing_amend_step_pct"
        ),
        sl_mode=str(rk_raw.get("sl_mode", "fixed_pct")).strip().lower(),
        atr_sl_multiplier=_parse_float(rk_raw.get("atr_sl_multiplier"), 1.5, "risk.atr_sl_multiplier"),
        atr_tp_multiplier=_parse_float(rk_raw.get("atr_tp_multiplier"), 3.0, "risk.atr_tp_multiplier"),
        target_volatility_pct=_parse_float(rk_raw.get("target_volatility_pct"), 1.0, "risk.target_volatility_pct"),
        kelly_fraction=_parse_float(rk_raw.get("kelly_fraction"), 0.25, "risk.kelly_fraction"),
        kelly_min_trades=_parse_int(rk_raw.get("kelly_min_trades"), 30, "risk.kelly_min_trades"),
        include_unrealized_in_daily_loss=_parse_bool(
            rk_raw.get("include_unrealized_in_daily_loss"), True, "risk.include_unrealized_in_daily_loss"
        ),
        rolling_drawdown_reset_daily=_parse_bool(
            rk_raw.get("rolling_drawdown_reset_daily"), False, "risk.rolling_drawdown_reset_daily"
        ),
        enforce_readiness_arming_gate=_parse_bool(
            rk_raw.get("enforce_readiness_arming_gate"), True, "risk.enforce_readiness_arming_gate"
        ),
        min_shadow_soak_trades=_parse_int(
            rk_raw.get("min_shadow_soak_trades"), 30, "risk.min_shadow_soak_trades"
        ),
        cusum_enabled=_parse_bool(rk_raw.get("cusum_enabled"), True, "risk.cusum_enabled"),
        cusum_min_trades=_parse_int(rk_raw.get("cusum_min_trades"), 15, "risk.cusum_min_trades"),
        cusum_slack_k=_parse_float(rk_raw.get("cusum_slack_k"), 0.5, "risk.cusum_slack_k"),
        cusum_threshold_h=_parse_float(rk_raw.get("cusum_threshold_h"), 4.0, "risk.cusum_threshold_h"),
        cusum_hard_threshold_h=_parse_float(
            rk_raw.get("cusum_hard_threshold_h"), 6.0, "risk.cusum_hard_threshold_h"
        ),
        cusum_action=str(rk_raw.get("cusum_action", "throttle")).strip().lower(),
        max_step_dust_pct=_parse_float(rk_raw.get("max_step_dust_pct"), 0.0, "risk.max_step_dust_pct"),
        order_timeout_seconds=_parse_int(rk_raw.get("order_timeout_seconds"), 90, "risk.order_timeout_seconds"),
        symbol_cooldown_seconds=_parse_int(
            rk_raw.get("symbol_cooldown_seconds"), 600, "risk.symbol_cooldown_seconds"
        ),
        daily_max_loss_usdt=_parse_float(rk_raw.get("daily_max_loss_usdt"), 50.0, "risk.daily_max_loss_usdt"),
        breakeven_trigger_pct=_parse_float(
            rk_raw.get("breakeven_trigger_pct"), 0.0, "risk.breakeven_trigger_pct"
        ),
        breakeven_fee_buffer_pct=_parse_float(
            rk_raw.get("breakeven_fee_buffer_pct"), 0.2, "risk.breakeven_fee_buffer_pct"
        ),
        estimated_fee_rate_pct=_parse_float(
            rk_raw.get("estimated_fee_rate_pct"), 0.1, "risk.estimated_fee_rate_pct"
        ),
        time_stop_seconds=_parse_int(rk_raw.get("time_stop_seconds"), 0, "risk.time_stop_seconds"),
        enable_exchange_stop_loss=_parse_bool(rk_raw.get("enable_exchange_stop_loss"), False, "risk.enable_exchange_stop_loss"),
        exchange_stop_limit_offset_pct=_parse_float(
            rk_raw.get("exchange_stop_limit_offset_pct"), 0.3, "risk.exchange_stop_limit_offset_pct"
        ),
        enable_orphan_adoption=_parse_bool(rk_raw.get("enable_orphan_adoption"), False, "risk.enable_orphan_adoption"),
        orphan_adopt_window_hours=_parse_int(
            rk_raw.get("orphan_adopt_window_hours"), 24, "risk.orphan_adopt_window_hours"
        ),
        max_slippage_pct=_parse_float(rk_raw.get("max_slippage_pct"), 0.5, "risk.max_slippage_pct"),
        sizing_mode=str(rk_raw.get("sizing_mode", "fixed")).strip(),
        risk_per_trade_pct=_parse_float(rk_raw.get("risk_per_trade_pct"), 1.0, "risk.risk_per_trade_pct"),
        max_symbol_allocation_pct=_parse_float(
            rk_raw.get("max_symbol_allocation_pct"), 25.0, "risk.max_symbol_allocation_pct"
        ),
        max_trades_per_day=_parse_int(rk_raw.get("max_trades_per_day"), 0, "risk.max_trades_per_day"),
        max_loss_streak=_parse_int(rk_raw.get("max_loss_streak"), 0, "risk.max_loss_streak"),
        loss_streak_pause_seconds=_parse_int(
            rk_raw.get("loss_streak_pause_seconds"), 3600, "risk.loss_streak_pause_seconds"
        ),
        rolling_drawdown_limit_usdt=_parse_float(
            rk_raw.get("rolling_drawdown_limit_usdt"), 0.0, "risk.rolling_drawdown_limit_usdt"
        ),
        rolling_drawdown_window_trades=_parse_int(
            rk_raw.get("rolling_drawdown_window_trades"), 50, "risk.rolling_drawdown_window_trades"
        ),
        paper_trading=_parse_bool(rk_raw.get("paper_trading"), True, "risk.paper_trading"),
        armed_for_live_orders=_parse_bool(rk_raw.get("armed_for_live_orders"), False, "risk.armed_for_live_orders"),
        max_order_notional_usdt=_parse_float(
            rk_raw.get("max_order_notional_usdt"), 100.0, "risk.max_order_notional_usdt"
        ),
        max_total_exposure_usdt=_parse_float(
            rk_raw.get("max_total_exposure_usdt"), 0.0, "risk.max_total_exposure_usdt"
        ),
        max_total_open_risk_usdt=_parse_float(
            rk_raw.get("max_total_open_risk_usdt"), 0.0, "risk.max_total_open_risk_usdt"
        ),
        enable_order_test_preflight=_parse_bool(rk_raw.get("enable_order_test_preflight"), True, "risk.enable_order_test_preflight"),
        btc_crash_drop_pct=_parse_float(rk_raw.get("btc_crash_drop_pct"), 0.0, "risk.btc_crash_drop_pct"),
        btc_crash_window_seconds=_parse_int(
            rk_raw.get("btc_crash_window_seconds"), 900, "risk.btc_crash_window_seconds"
        ),
        btc_crash_stale_seconds=_parse_int(
            rk_raw.get("btc_crash_stale_seconds"), 120, "risk.btc_crash_stale_seconds"
        ),
        pair_daily_max_loss_usdt=_parse_float(
            rk_raw.get("pair_daily_max_loss_usdt"), 0.0, "risk.pair_daily_max_loss_usdt"
        ),
        utc_session_windows=_normalize_utc_session_windows(rk_raw.get("utc_session_windows", [])),
        entry_order_type=str(rk_raw.get("entry_order_type", "MARKET")).strip().upper(),
        limit_entry_offset_bps=_parse_float(
            rk_raw.get("limit_entry_offset_bps"), 0.0, "risk.limit_entry_offset_bps"
        ),
        limit_order_timeout_seconds=_parse_int(
            rk_raw.get("limit_order_timeout_seconds"), 15, "risk.limit_order_timeout_seconds"
        ),
        limit_order_max_reprices=_parse_int(
            rk_raw.get("limit_order_max_reprices"), 2, "risk.limit_order_max_reprices"
        ),
        limit_order_max_chase_pct=_parse_float(
            rk_raw.get("limit_order_max_chase_pct"), 0.3, "risk.limit_order_max_chase_pct"
        ),
        limit_order_timeout_action=str(rk_raw.get("limit_order_timeout_action", "cancel")).strip().lower(),
        grid_tp_enabled=_parse_bool(rk_raw.get("grid_tp_enabled"), True, "risk.grid_tp_enabled"),
        grid_tp_steps=_normalize_grid_tp_steps(
            rk_raw.get(
                "grid_tp_steps",
                [
                    {"target_pct": 2.2, "sell_share_pct": 50.0},
                    {"target_pct": 4.5, "sell_share_pct": 50.0},
                ],
            )
        ),
        pending_smart_cancel_enabled=_parse_bool(rk_raw.get("pending_smart_cancel_enabled"), True, "risk.pending_smart_cancel_enabled"),
        pending_max_runaway_atr=_parse_float(
            rk_raw.get("pending_max_runaway_atr"), 1.8, "risk.pending_max_runaway_atr"
        ),
        pending_max_bars_ttl=_parse_int(rk_raw.get("pending_max_bars_ttl"), 6, "risk.pending_max_bars_ttl"),
        daily_profit_lock_usdt=_parse_float(
            rk_raw.get("daily_profit_lock_usdt"), 0.0, "risk.daily_profit_lock_usdt"
        ),
        shadow_initial_usdt=_parse_float(rk_raw.get("shadow_initial_usdt"), 1000.0, "risk.shadow_initial_usdt"),
        shadow_latency_ms=_parse_int(rk_raw.get("shadow_latency_ms"), 120, "risk.shadow_latency_ms"),
        shadow_maker_fee_pct=_parse_float(
            rk_raw.get("shadow_maker_fee_pct"), 0.1, "risk.shadow_maker_fee_pct"
        ),
        shadow_taker_fee_pct=_parse_float(
            rk_raw.get("shadow_taker_fee_pct"), 0.1, "risk.shadow_taker_fee_pct"
        ),
        shadow_db_path=str(rk_raw.get("shadow_db_path", "data/bot_shadow_mainnet.db")).strip(),
        local_paper_broker_on_testnet=_parse_bool(
            rk_raw.get("local_paper_broker_on_testnet"), False, "risk.local_paper_broker_on_testnet"
        ),
    )

    server = ServerConfig(
        host=str(sv_raw.get("host", "127.0.0.1")).strip(),
        port=_parse_int(sv_raw.get("port"), 8000, "server.port"),
        ws_push_interval_seconds=_parse_float(
            sv_raw.get("ws_push_interval_seconds"), 0.5, "server.ws_push_interval_seconds"
        ),
        max_ws_clients=_parse_int(sv_raw.get("max_ws_clients"), 10, "server.max_ws_clients"),
    )

    database = DatabaseConfig(
        path=str(db_raw.get("path", "data/bot_audit.db")).strip(),
    )

    default_denylist = ScreenerConfig().denylist_symbols
    raw_denylist = sc_raw.get("denylist_symbols", default_denylist)
    if not isinstance(raw_denylist, list):
        raise ValueError("Config 'screener.denylist_symbols' must be a list of symbols")
    denylist_symbols: list[str] = []
    seen_deny: set[str] = set()
    for item in raw_denylist:
        if not isinstance(item, str):
            raise ValueError(f"Invalid screener denylist entry: {item!r}")
        sym = item.strip().upper()
        if sym and sym not in seen_deny:
            seen_deny.add(sym)
            denylist_symbols.append(sym)

    screener = ScreenerConfig(
        enabled=_parse_bool(sc_raw.get("enabled"), False, "screener.enabled"),
        scan_interval_minutes=_parse_int(
            sc_raw.get("scan_interval_minutes"), 15, "screener.scan_interval_minutes"
        ),
        top_n_symbols=_parse_int(sc_raw.get("top_n_symbols"), 5, "screener.top_n_symbols"),
        candidate_pool_size=_parse_int(sc_raw.get("candidate_pool_size"), 25, "screener.candidate_pool_size"),
        trend_kline_interval=str(sc_raw.get("trend_kline_interval", "15m")).strip(),
        trend_kline_limit=_parse_int(sc_raw.get("trend_kline_limit"), 100, "screener.trend_kline_limit"),
        min_quote_volume_usdt=_parse_float(
            sc_raw.get("min_quote_volume_usdt"), 5000000.0, "screener.min_quote_volume_usdt"
        ),
        testnet_min_quote_volume_usdt=_parse_float(
            sc_raw.get("testnet_min_quote_volume_usdt"), 1000.0, "screener.testnet_min_quote_volume_usdt"
        ),
        max_spread_pct=_parse_float(sc_raw.get("max_spread_pct"), 0.25, "screener.max_spread_pct"),
        testnet_max_spread_pct=_parse_float(
            sc_raw.get("testnet_max_spread_pct"), 1.50, "screener.testnet_max_spread_pct"
        ),
        min_adx=_parse_float(sc_raw.get("min_adx"), 18.0, "screener.min_adx"),
        min_rsi=_parse_float(sc_raw.get("min_rsi"), 45.0, "screener.min_rsi"),
        max_rsi=_parse_float(sc_raw.get("max_rsi"), 75.0, "screener.max_rsi"),
        ema_fast_period=_parse_int(sc_raw.get("ema_fast_period"), 20, "screener.ema_fast_period"),
        ema_slow_period=_parse_int(sc_raw.get("ema_slow_period"), 50, "screener.ema_slow_period"),
        adx_period=_parse_int(sc_raw.get("adx_period"), 14, "screener.adx_period"),
        rsi_period=_parse_int(sc_raw.get("rsi_period"), 14, "screener.rsi_period"),
        atr_period=_parse_int(sc_raw.get("atr_period"), 14, "screener.atr_period"),
        atr_score_min_pct=_parse_float(sc_raw.get("atr_score_min_pct"), 0.2, "screener.atr_score_min_pct"),
        atr_score_max_pct=_parse_float(sc_raw.get("atr_score_max_pct"), 5.0, "screener.atr_score_max_pct"),
        retain_score_bonus=_parse_float(sc_raw.get("retain_score_bonus"), 5.0, "screener.retain_score_bonus"),
        denylist_symbols=denylist_symbols,
    )

    # Validate numeric thresholds and domain invariants
    _require_positive("exchange.recv_window_ms", exchange.recv_window_ms)
    _require_positive("exchange.ws_stale_seconds", exchange.ws_stale_seconds)
    _require_positive("exchange.request_timeout_sec", exchange.request_timeout_sec)
    if not math.isfinite(exchange.engine_poll_interval_seconds) or not (0.05 <= exchange.engine_poll_interval_seconds <= 60.0):
        raise ValueError(
            f"Config 'exchange.engine_poll_interval_seconds' must be between 0.05 and 60.0, got {exchange.engine_poll_interval_seconds!r}"
        )
    if not math.isfinite(exchange.kline_refresh_interval_seconds) or exchange.kline_refresh_interval_seconds < 5.0:
        raise ValueError(
            f"Config 'exchange.kline_refresh_interval_seconds' must be >= 5.0, got {exchange.kline_refresh_interval_seconds!r}"
        )
    if not math.isfinite(exchange.htf_refresh_interval_seconds) or exchange.htf_refresh_interval_seconds < 10.0:
        raise ValueError(
            f"Config 'exchange.htf_refresh_interval_seconds' must be >= 10.0, got {exchange.htf_refresh_interval_seconds!r}"
        )
    if not math.isfinite(exchange.reconcile_interval_seconds) or exchange.reconcile_interval_seconds < 5.0:
        raise ValueError(
            f"Config 'exchange.reconcile_interval_seconds' must be >= 5.0, got {exchange.reconcile_interval_seconds!r}"
        )

    _validate_strategy_config(strategy)
    _validate_risk_config(risk)
    _validate_screener_config(screener)

    ml_raw = raw.get("ml")
    if ml_raw is None:
        ml_raw = {}
    if not isinstance(ml_raw, dict):
        raise ValueError("Config 'ml' must be a mapping")
    ml_defaults = MLConfig()
    ml_symbols_raw = ml_raw.get("symbols")
    ml = MLConfig(
        enabled=_parse_bool(ml_raw.get("enabled"), ml_defaults.enabled, "ml.enabled"),
        shadow_only=_parse_bool(ml_raw.get("shadow_only"), ml_defaults.shadow_only, "ml.shadow_only"),
        model_id=_parse_str(ml_raw.get("model_id"), "", "ml.model_id", allow_empty=True),
        model_path=_parse_str(ml_raw.get("model_path"), ml_defaults.model_path, "ml.model_path"),
        timeframe=_parse_str(ml_raw.get("timeframe"), ml_defaults.timeframe, "ml.timeframe"),
        prediction_max_age_seconds=_parse_int(
            ml_raw.get("prediction_max_age_seconds"),
            ml_defaults.prediction_max_age_seconds,
            "ml.prediction_max_age_seconds",
        ),
        fail_closed=_parse_bool(ml_raw.get("fail_closed"), ml_defaults.fail_closed, "ml.fail_closed"),
        log_predictions=_parse_bool(
            ml_raw.get("log_predictions"), ml_defaults.log_predictions, "ml.log_predictions"
        ),
        min_probability_up=_parse_float(
            ml_raw.get("min_probability_up"), ml_defaults.min_probability_up, "ml.min_probability_up"
        ),
        min_expected_return_bps=_parse_float(
            ml_raw.get("min_expected_return_bps"),
            ml_defaults.min_expected_return_bps,
            "ml.min_expected_return_bps",
        ),
        min_probability_margin=_parse_float(
            ml_raw.get("min_probability_margin"),
            ml_defaults.min_probability_margin,
            "ml.min_probability_margin",
        ),
        allow_entry_signals=_parse_bool(
            ml_raw.get("allow_entry_signals"), ml_defaults.allow_entry_signals, "ml.allow_entry_signals"
        ),
        symbols=_normalize_ml_symbols([] if ml_symbols_raw is None else ml_symbols_raw),
    )
    _validate_ml_config(ml)

    if not (1 <= server.port <= 65535):
        raise ValueError(f"Config 'server.port' must be between 1 and 65535, got {server.port!r}")
    _require_positive("server.ws_push_interval_seconds", server.ws_push_interval_seconds)
    if server.max_ws_clients < 1:
        raise ValueError(f"Config 'server.max_ws_clients' must be >= 1, got {server.max_ws_clients!r}")

    if not database.path:
        raise ValueError("Config 'database.path' must be non-empty")

    private_key_env = os.environ.get("BINANCE_PRIVATE_KEY_PATH", "").strip()
    binance_private_key_path = private_key_env if private_key_env else None

    notify_cooldown = _parse_float(nt_raw.get("cooldown_seconds"), 30.0, "notifications.cooldown_seconds")
    _require_non_negative("notifications.cooldown_seconds", notify_cooldown)

    notifications = NotificationConfig(
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        discord_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
        alert_webhook_url=os.environ.get("ALERT_WEBHOOK_URL", "").strip(),
        cooldown_seconds=notify_cooldown,
    )

    config = AppConfig(
        exchange=exchange,
        strategy=strategy,
        risk=risk,
        server=server,
        database=database,
        notifications=notifications,
        screener=screener,
        ml=ml,
        binance_api_key=os.environ.get("BINANCE_API_KEY", "").strip(),
        binance_api_secret=os.environ.get("BINANCE_API_SECRET", "").strip(),
        binance_private_key_path=binance_private_key_path,
        bot_admin_token=os.environ.get("BOT_ADMIN_TOKEN", "").strip(),
    )

    # Keys look alike, so the operator declares which environment issued them.
    declared = os.environ.get("BINANCE_KEY_ENVIRONMENT", "").strip().lower()
    expected = "testnet" if config.exchange.testnet else "mainnet"
    if declared and declared != expected:
        logger.error(
            "BINANCE_KEY_ENVIRONMENT=%r does not match exchange.testnet (%s expected); ignoring API credentials",
            declared,
            expected,
        )
        config.binance_api_key = config.binance_api_secret = ""
        config.binance_private_key_path = None

    logger.info(
        "Loaded config (testnet=%s, symbols=%s, db=%s)",
        config.exchange.testnet,
        config.exchange.symbols,
        config.database.path,
    )
    return config


_VALID_KLINE_INTERVALS = frozenset(
    {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w", "1M"}
)
_STRATEGY_PERIOD_MIN_2 = frozenset(
    {"rsi_period", "atr_period", "anti_chase_ema_period", "atr_expansion_sma_period"}
)
_NON_OVERRIDABLE_STRATEGY_FIELDS = frozenset(
    {
        "symbol_overrides",
        "kline_interval",
        "kline_limit",
        "correlation_guard_enabled",
        "max_portfolio_correlation",
        "correlation_lookback_bars",
    }
)
_POSITIVE_STRATEGY_FIELDS = {
    "gain_threshold_pct",
    "window_seconds",
    "min_volume_multiplier",
    "max_spread_pct",
    "kline_limit",
    "mtf_ema_period",
    "mtf_slope_bars",
    "knife_guard_lookback_bars",
    "anti_chase_ema_period",
    "atr_expansion_sma_period",
    "rsi_period",
    "atr_period",
    "volume_lookback_bars",
    "max_portfolio_correlation",
    "correlation_lookback_bars",
}
_NON_NEGATIVE_STRATEGY_FIELDS = {
    "chase_guard_pct",
    "knife_guard_pct",
    "anti_chase_max_atr_dist",
    "candle_min_close_strength",
    "candle_min_body_ratio",
    "atr_expansion_min_ratio",
    "max_bar_gap_multiplier",
    "max_fee_to_target_pct",
    "max_rsi",
    "min_window_coverage_ratio",
}
_POSITIVE_RISK_FIELDS = {
    "order_quote_usdt",
    "max_open_positions",
    "take_profit_pct",
    "stop_loss_pct",
    "order_timeout_seconds",
    "limit_order_timeout_seconds",
    "daily_max_loss_usdt",
    "max_slippage_pct",
    "risk_per_trade_pct",
    "max_symbol_allocation_pct",
    "trailing_rsi_tighten_factor",
    "atr_sl_multiplier",
    "atr_tp_multiplier",
    "target_volatility_pct",
    "kelly_fraction",
    "kelly_min_trades",
    "cusum_min_trades",
    "cusum_threshold_h",
    "rolling_drawdown_window_trades",
    "pending_max_runaway_atr",
    "pending_max_bars_ttl",
    "shadow_initial_usdt",
}
_NON_NEGATIVE_RISK_FIELDS = {
    "trailing_stop_pct",
    "trailing_activation_pct",
    "trailing_rsi_exhaustion_threshold",
    "trailing_amend_step_pct",
    "max_step_dust_pct",
    "symbol_cooldown_seconds",
    "breakeven_trigger_pct",
    "breakeven_fee_buffer_pct",
    "estimated_fee_rate_pct",
    "time_stop_seconds",
    "exchange_stop_limit_offset_pct",
    "orphan_adopt_window_hours",
    "max_trades_per_day",
    "max_loss_streak",
    "loss_streak_pause_seconds",
    "rolling_drawdown_limit_usdt",
    "max_order_notional_usdt",
    "max_total_exposure_usdt",
    "max_total_open_risk_usdt",
    "btc_crash_drop_pct",
    "btc_crash_window_seconds",
    "btc_crash_stale_seconds",
    "pair_daily_max_loss_usdt",
    "limit_order_max_reprices",
    "limit_order_max_chase_pct",
    "daily_profit_lock_usdt",
    "min_shadow_soak_trades",
    "cusum_slack_k",
    "cusum_hard_threshold_h",
    "shadow_latency_ms",
    "shadow_maker_fee_pct",
    "shadow_taker_fee_pct",
}
_VALID_SIZING_MODES = (
    "fixed",
    "fixed_usdt",
    "risk_based",
    "fixed_fractional",
    "volatility_targeted",
    "fractional_kelly",
)
_VALID_SL_MODES = ("fixed_pct", "atr")
_VALID_CUSUM_ACTIONS = ("throttle", "pause", "alert_only")
_VALID_ENTRY_ORDER_TYPES = ("MARKET", "LIMIT", "LIMIT_MAKER")
_VALID_LIMIT_TIMEOUT_ACTIONS = ("cancel", "market_fallback")
_POSITIVE_SCREENER_FIELDS = {
    "scan_interval_minutes",
    "top_n_symbols",
    "candidate_pool_size",
    "trend_kline_limit",
    "max_spread_pct",
    "testnet_max_spread_pct",
    "ema_fast_period",
    "ema_slow_period",
    "adx_period",
    "rsi_period",
    "atr_period",
    "atr_score_max_pct",
}
_NON_NEGATIVE_SCREENER_FIELDS = {
    "min_quote_volume_usdt",
    "testnet_min_quote_volume_usdt",
    "min_adx",
    "min_rsi",
    "max_rsi",
    "atr_score_min_pct",
    "retain_score_bonus",
}


def _normalize_grid_tp_steps(raw_steps: Any) -> list[dict[str, float]]:
    if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= 5):
        raise ValueError("Config 'risk.grid_tp_steps' must contain between 1 and 5 levels")
    normalized: list[dict[str, float]] = []
    prev_target = 0.0
    total_share = 0.0
    for idx, step in enumerate(raw_steps):
        if not isinstance(step, dict):
            raise ValueError(f"Config 'risk.grid_tp_steps[{idx}]' must be an object")
        raw_target = step.get("target_pct")
        raw_share = step.get("sell_share_pct")
        if isinstance(raw_target, bool) or not isinstance(raw_target, (int, float)):
            raise ValueError(f"Config 'risk.grid_tp_steps[{idx}].target_pct' must be a number")
        if isinstance(raw_share, bool) or not isinstance(raw_share, (int, float)):
            raise ValueError(f"Config 'risk.grid_tp_steps[{idx}].sell_share_pct' must be a number")
        target = float(raw_target)
        share = float(raw_share)
        if not math.isfinite(target) or target <= prev_target:
            raise ValueError(
                f"Config 'risk.grid_tp_steps[{idx}].target_pct' ({target}) must be strictly ascending and > {prev_target}"
            )
        if not math.isfinite(share) or not (0.0 < share <= 100.0):
            raise ValueError(
                f"Config 'risk.grid_tp_steps[{idx}].sell_share_pct' must be in (0, 100], got {share!r}"
            )
        prev_target = target
        total_share += share
        normalized.append({"target_pct": target, "sell_share_pct": share})
    if abs(total_share - 100.0) > 0.01:
        raise ValueError(
            f"Config 'risk.grid_tp_steps' sell_share_pct values must sum to 100.0, got {total_share:.2f}"
        )
    return normalized


def _validate_strategy_field_bounds(name: str, value: Any) -> None:
    if name in ("kline_interval", "mtf_kline_interval") and value not in _VALID_KLINE_INTERVALS:
        raise ValueError(f"Config 'strategy.{name}' has unsupported interval {value!r}")
    if name == "kline_limit" and not (1 <= value <= 500):
        raise ValueError(f"Config 'strategy.kline_limit' must be between 1 and 500, got {value!r}")
    if name in _STRATEGY_PERIOD_MIN_2 and value < 2:
        raise ValueError(f"Config 'strategy.{name}' must be >= 2, got {value!r}")
    if name == "max_portfolio_correlation" and not (0.0 < value <= 1.0):
        raise ValueError(
            f"Config 'strategy.max_portfolio_correlation' must be in (0.0, 1.0], got {value!r}"
        )
    if name == "correlation_lookback_bars" and value < 10:
        raise ValueError(
            f"Config 'strategy.correlation_lookback_bars' must be >= 10, got {value!r}"
        )
    if name == "min_window_coverage_ratio" and not (0.0 <= value <= 1.0):
        raise ValueError(
            f"Config 'strategy.min_window_coverage_ratio' must be in [0.0, 1.0], got {value!r}"
        )


def _validate_risk_field_bounds(name: str, value: Any) -> None:
    if name == "stop_loss_pct" and value >= 95.0:
        raise ValueError(f"Config 'risk.{name}' must be < 95.0, got {value!r}")
    if name == "trailing_stop_pct" and value >= 100.0:
        raise ValueError(f"Config 'risk.{name}' must be < 100.0, got {value!r}")
    if name == "exchange_stop_limit_offset_pct" and value >= 50.0:
        raise ValueError(f"Config 'risk.{name}' must be < 50.0, got {value!r}")
    if name == "limit_entry_offset_bps" and not (0.0 <= value < 5000.0):
        raise ValueError(f"Config 'risk.{name}' must be in [0.0, 5000.0), got {value!r}")
    if name == "max_open_positions" and not (1 <= value <= 100):
        raise ValueError(f"Config 'risk.{name}' must be between 1 and 100, got {value!r}")
    if name == "risk_per_trade_pct" and value > 50.0:
        raise ValueError(f"Config 'risk.{name}' must be <= 50.0, got {value!r}")
    if name == "max_symbol_allocation_pct" and value > 100.0:
        raise ValueError(f"Config 'risk.{name}' must be <= 100.0, got {value!r}")
    if name in ("symbol_cooldown_seconds", "loss_streak_pause_seconds") and value > 604800:
        raise ValueError(f"Config 'risk.{name}' must be <= 604800, got {value!r}")
    if name == "trailing_rsi_exhaustion_threshold" and value > 100.0:
        raise ValueError(
            f"Config 'risk.trailing_rsi_exhaustion_threshold' must be <= 100.0, got {value!r}"
        )
    if name == "trailing_rsi_tighten_factor" and not (0.0 < value <= 1.0):
        raise ValueError(
            f"Config 'risk.trailing_rsi_tighten_factor' must be in (0.0, 1.0], got {value!r}"
        )
    if name == "estimated_fee_rate_pct" and value >= 10.0:
        raise ValueError(f"Config 'risk.estimated_fee_rate_pct' must be < 10.0, got {value!r}")
    if name == "rolling_drawdown_window_trades" and not (1 <= value <= 1000):
        raise ValueError(
            f"Config 'risk.rolling_drawdown_window_trades' must be between 1 and 1000, got {value!r}"
        )
    if name == "shadow_latency_ms" and value > 5000:
        raise ValueError(
            f"Config 'risk.shadow_latency_ms' must be <= 5000, got {value!r}"
        )
    if name in ("shadow_maker_fee_pct", "shadow_taker_fee_pct") and value > 5.0:
        raise ValueError(
            f"Config 'risk.{name}' must be <= 5.0, got {value!r}"
        )
    if name == "shadow_db_path" and (not isinstance(value, str) or not value.strip()):
        raise ValueError("Config 'risk.shadow_db_path' must be a non-empty string")
    if name == "trailing_amend_step_pct" and value > 20.0:
        raise ValueError(f"Config 'risk.trailing_amend_step_pct' must be <= 20.0, got {value!r}")
    if name == "atr_sl_multiplier" and not (0.1 <= value <= 10.0):
        raise ValueError(f"Config 'risk.atr_sl_multiplier' must be between 0.1 and 10.0, got {value!r}")
    if name == "atr_tp_multiplier" and not (0.2 <= value <= 25.0):
        raise ValueError(f"Config 'risk.atr_tp_multiplier' must be between 0.2 and 25.0, got {value!r}")
    if name == "target_volatility_pct" and not (0.05 <= value <= 20.0):
        raise ValueError(f"Config 'risk.target_volatility_pct' must be between 0.05 and 20.0, got {value!r}")
    if name == "kelly_fraction" and value > 0.25:
        raise ValueError(f"Config 'risk.kelly_fraction' must be <= 0.25, got {value!r}")
    if name == "kelly_min_trades" and not (10 <= value <= 1000):
        raise ValueError(f"Config 'risk.kelly_min_trades' must be between 10 and 1000, got {value!r}")
    if name == "min_shadow_soak_trades" and value > 10000:
        raise ValueError(f"Config 'risk.min_shadow_soak_trades' must be <= 10000, got {value!r}")
    if name == "cusum_min_trades" and not (5 <= value <= 500):
        raise ValueError(f"Config 'risk.cusum_min_trades' must be between 5 and 500, got {value!r}")
    if name == "cusum_slack_k" and value > 5.0:
        raise ValueError(f"Config 'risk.cusum_slack_k' must be <= 5.0, got {value!r}")
    if name == "cusum_threshold_h" and not (0.5 <= value <= 50.0):
        raise ValueError(f"Config 'risk.cusum_threshold_h' must be between 0.5 and 50.0, got {value!r}")
    if name == "cusum_hard_threshold_h" and value > 50.0:
        raise ValueError(f"Config 'risk.cusum_hard_threshold_h' must be <= 50.0, got {value!r}")


def _validate_screener_field_bounds(name: str, value: Any) -> None:
    if name == "trend_kline_interval" and value not in _VALID_KLINE_INTERVALS:
        raise ValueError(f"Config 'screener.trend_kline_interval' has unsupported interval {value!r}")
    if name == "trend_kline_limit" and not (1 <= value <= 1000):
        raise ValueError(
            f"Config 'screener.trend_kline_limit' must be between 1 and 1000, got {value!r}"
        )
    if name in ("ema_fast_period", "adx_period", "rsi_period", "atr_period") and value < 2:
        raise ValueError(f"Config 'screener.{name}' must be >= 2, got {value!r}")
    if name == "ema_slow_period" and value < 3:
        raise ValueError(f"Config 'screener.ema_slow_period' must be >= 3, got {value!r}")


def _normalize_symbol_overrides(raw_overrides: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_overrides, dict):
        raise ValueError("Config 'strategy.symbol_overrides' must be a dict")
    defaults = StrategyConfig()
    overridable = {
        f.name: getattr(defaults, f.name)
        for f in fields(defaults)
        if f.name not in _NON_OVERRIDABLE_STRATEGY_FIELDS
    }
    normalized: dict[str, dict[str, Any]] = {}
    for sym_key, sym_cfg in raw_overrides.items():
        if not isinstance(sym_key, str) or not sym_key.strip() or not isinstance(sym_cfg, dict):
            raise ValueError("Config 'strategy.symbol_overrides' must map symbol names to objects")
        sym_upper = sym_key.strip().upper()
        cleaned_map: dict[str, Any] = {}
        for field_key, raw_val in sym_cfg.items():
            if field_key not in overridable:
                raise ValueError(
                    f"Config 'strategy.symbol_overrides.{sym_upper}.{field_key}' is not a valid overridable StrategyConfig field"
                )
            cleaned_map[field_key] = _coerce_and_validate_field(
                "strategy", field_key, raw_val, overridable[field_key]
            )
        normalized[sym_upper] = cleaned_map
    return normalized


def _validate_screener_config(screener: ScreenerConfig) -> None:
    """Validate screener thresholds and cross-field invariants."""
    if not screener.trend_kline_interval:
        raise ValueError("Config 'screener.trend_kline_interval' must be a non-empty string")
    for name in _POSITIVE_SCREENER_FIELDS:
        _require_positive(f"screener.{name}", getattr(screener, name))
    for name in _NON_NEGATIVE_SCREENER_FIELDS:
        _require_non_negative(f"screener.{name}", getattr(screener, name))
    for f in fields(screener):
        _validate_screener_field_bounds(f.name, getattr(screener, f.name))
    if screener.min_rsi >= screener.max_rsi:
        raise ValueError(
            f"Config 'screener.min_rsi' ({screener.min_rsi}) must be < 'screener.max_rsi' ({screener.max_rsi})"
        )
    if screener.ema_fast_period >= screener.ema_slow_period:
        raise ValueError(
            f"Config 'screener.ema_fast_period' ({screener.ema_fast_period}) must be < 'screener.ema_slow_period' ({screener.ema_slow_period})"
        )
    if screener.atr_score_min_pct >= screener.atr_score_max_pct:
        raise ValueError(
            f"Config 'screener.atr_score_min_pct' ({screener.atr_score_min_pct}) must be < 'screener.atr_score_max_pct' ({screener.atr_score_max_pct})"
        )


# Safety-critical ML fields (incl. the active model) are editable only in the YAML file,
# never via the runtime API.
_ML_YAML_ONLY_FIELDS = frozenset(
    {"enabled", "shadow_only", "fail_closed", "allow_entry_signals", "model_path", "model_id"}
)
# model_id becomes a directory name under model_path, so it must not contain separators or '..'.
_ML_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _validate_ml_model_path(value: str) -> None:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ValueError("Config 'ml.model_path' must be a safe relative path")
    path = Path(value)
    if path.is_absolute() or value.startswith("~") or ":" in value:
        raise ValueError("Config 'ml.model_path' must be a safe relative path")
    parts = value.split("/")
    if any(not p or p == "." or ".." in p or not _ML_MODEL_ID_RE.fullmatch(p) for p in parts):
        raise ValueError("Config 'ml.model_path' must be a safe relative path without '..', URLs, or '~'")


def _validate_ml_config(ml: MLConfig) -> None:
    """Validate ML flags and thresholds; unsafe combinations are rejected, not coerced."""
    _validate_ml_model_path(ml.model_path)
    if ml.timeframe not in _VALID_KLINE_INTERVALS:
        raise ValueError(f"Config 'ml.timeframe' has unsupported interval {ml.timeframe!r}")
    if ml.model_id and (not _ML_MODEL_ID_RE.fullmatch(ml.model_id) or ".." in ml.model_id):
        raise ValueError("Config 'ml.model_id' may only contain letters, digits, '.', '_' and '-'")
    _require_positive("ml.prediction_max_age_seconds", ml.prediction_max_age_seconds)
    if not 0.0 < ml.min_probability_up <= 1.0:
        raise ValueError(f"Config 'ml.min_probability_up' must be in (0, 1], got {ml.min_probability_up!r}")
    if not 0.0 <= ml.min_probability_margin < 1.0:
        raise ValueError(
            f"Config 'ml.min_probability_margin' must be in [0, 1), got {ml.min_probability_margin!r}"
        )
    if not math.isfinite(ml.min_expected_return_bps):
        raise ValueError("Config 'ml.min_expected_return_bps' must be finite")
    if not ml.fail_closed:
        raise ValueError("Config 'ml.fail_closed' must be true")
    if ml.allow_entry_signals and (ml.shadow_only or not ml.enabled):
        raise ValueError("Config 'ml.allow_entry_signals' requires ml.enabled=true and ml.shadow_only=false")
    if ml.enabled and not ml.model_id:
        raise ValueError("Config 'ml.model_id' must be set when ml.enabled is true")


def _validate_strategy_config(strategy: StrategyConfig) -> None:
    """Validate strategy thresholds using the same bounds as runtime patches."""
    if not strategy.kline_interval:
        raise ValueError("Config 'strategy.kline_interval' must be a non-empty string")
    if not strategy.mtf_kline_interval:
        raise ValueError("Config 'strategy.mtf_kline_interval' must be a non-empty string")
    for name in _POSITIVE_STRATEGY_FIELDS:
        _require_positive(f"strategy.{name}", getattr(strategy, name))
    for name in _NON_NEGATIVE_STRATEGY_FIELDS:
        _require_non_negative(f"strategy.{name}", getattr(strategy, name))
    for f in fields(strategy):
        _validate_strategy_field_bounds(f.name, getattr(strategy, f.name))


def _validate_risk_config(risk: RiskConfig) -> None:
    """Validate risk thresholds and cross-field invariants."""
    for name in _POSITIVE_RISK_FIELDS:
        _require_positive(f"risk.{name}", getattr(risk, name))
    for name in _NON_NEGATIVE_RISK_FIELDS:
        _require_non_negative(f"risk.{name}", getattr(risk, name))
    for f in fields(risk):
        _validate_risk_field_bounds(f.name, getattr(risk, f.name))
    if risk.sizing_mode not in _VALID_SIZING_MODES:
        raise ValueError(
            "Config 'risk.sizing_mode' must be one of "
            + ", ".join(repr(m) for m in _VALID_SIZING_MODES)
        )
    if risk.sl_mode not in _VALID_SL_MODES:
        raise ValueError(
            "Config 'risk.sl_mode' must be 'fixed_pct' or 'atr'"
        )
    if risk.sl_mode == "atr" and risk.atr_sl_multiplier >= risk.atr_tp_multiplier:
        raise ValueError(
            f"Config 'risk.atr_sl_multiplier' ({risk.atr_sl_multiplier}) must be < 'risk.atr_tp_multiplier' ({risk.atr_tp_multiplier})"
        )
    if risk.cusum_action not in _VALID_CUSUM_ACTIONS:
        raise ValueError(
            "Config 'risk.cusum_action' must be 'throttle', 'pause', or 'alert_only'"
        )
    if risk.cusum_hard_threshold_h > 0 and risk.cusum_hard_threshold_h < risk.cusum_threshold_h:
        raise ValueError(
            f"Config 'risk.cusum_hard_threshold_h' ({risk.cusum_hard_threshold_h}) must be >= 'risk.cusum_threshold_h' ({risk.cusum_threshold_h})"
        )
    if risk.entry_order_type not in _VALID_ENTRY_ORDER_TYPES:
        raise ValueError(
            "Config 'risk.entry_order_type' must be 'MARKET', 'LIMIT', or 'LIMIT_MAKER'"
        )
    if risk.limit_order_timeout_action not in _VALID_LIMIT_TIMEOUT_ACTIONS:
        raise ValueError(
            "Config 'risk.limit_order_timeout_action' must be 'cancel' or 'market_fallback'"
        )
    if not math.isfinite(risk.limit_entry_offset_bps):
        raise ValueError(
            f"Config 'risk.limit_entry_offset_bps' must be finite, got {risk.limit_entry_offset_bps!r}"
        )
    if risk.stop_loss_pct >= risk.take_profit_pct:
        raise ValueError(
            f"Config 'risk.stop_loss_pct' ({risk.stop_loss_pct}) must be < 'risk.take_profit_pct' ({risk.take_profit_pct})"
        )
    risk.grid_tp_steps = _normalize_grid_tp_steps(risk.grid_tp_steps)
    _validate_risk_exit_geometry(
        take_profit_pct=risk.take_profit_pct,
        stop_loss_pct=risk.stop_loss_pct,
        trailing_stop_pct=risk.trailing_stop_pct,
        trailing_activation_pct=risk.trailing_activation_pct,
        grid_tp_enabled=risk.grid_tp_enabled,
        grid_tp_steps=risk.grid_tp_steps,
        estimated_fee_rate_pct=risk.estimated_fee_rate_pct,
        sl_mode=risk.sl_mode,
        atr_tp_multiplier=risk.atr_tp_multiplier,
        strict=False,
    )


_EXIT_GEOMETRY_RISK_FIELDS = frozenset(
    {
        "take_profit_pct",
        "grid_tp_enabled",
        "grid_tp_steps",
        "estimated_fee_rate_pct",
    }
)


def _validate_risk_exit_geometry(
    *,
    take_profit_pct: float,
    stop_loss_pct: float,
    trailing_stop_pct: float,
    trailing_activation_pct: float,
    grid_tp_enabled: bool,
    grid_tp_steps: list[dict[str, float]],
    estimated_fee_rate_pct: float,
    sl_mode: str = "fixed_pct",
    atr_tp_multiplier: float = 0.0,
    strict: bool = False,
) -> None:
    """Validate coherence between Grid TP steps, outer Take Profit, and trailing stop activation."""
    uses_dynamic_atr_tp = (
        str(sl_mode or "fixed_pct").strip().lower() == "atr"
        and float(atr_tp_multiplier) > 0.0
    )
    if (not uses_dynamic_atr_tp) and grid_tp_enabled and grid_tp_steps and take_profit_pct > 0:
        max_step_target = max(float(s["target_pct"]) for s in grid_tp_steps)
        round_trip_fee = 2.0 * float(estimated_fee_rate_pct)
        max_gross_target = max_step_target + round_trip_fee
        if max_gross_target > float(take_profit_pct) + 1e-9:
            msg = (
                f"Config 'risk.grid_tp_steps' max target ({max_step_target:.2f}% net + "
                f"{round_trip_fee:.2f}% round-trip fee = {max_gross_target:.2f}% gross) exceeds "
                f"'risk.take_profit_pct' ({take_profit_pct:.2f}%), making the highest Grid TP step unreachable; "
                f"increase 'risk.take_profit_pct' to >= {max_gross_target:.2f} or adjust 'risk.grid_tp_steps'"
            )
            if strict:
                raise ValueError(msg)
            logger.warning("%s", msg)
    if (
        trailing_stop_pct > 0
        and trailing_activation_pct == 0.0
        and stop_loss_pct > 0
        and trailing_stop_pct < stop_loss_pct
    ):
        logger.warning(
            "Config 'risk.trailing_activation_pct' is 0.0 while 'risk.trailing_stop_pct' (%.2f%%) < "
            "'risk.stop_loss_pct' (%.2f%%); trailing stop will activate after +1 tick and tighten initial SL prematurely",
            trailing_stop_pct,
            stop_loss_pct,
        )


def _coerce_and_validate_field(
    section: str,
    name: str,
    value: Any,
    current: Any,
) -> Any:
    if section == "exchange" and name == "symbols":
        return _normalize_symbols(value)

    if section == "risk" and name == "utc_session_windows":
        return _normalize_utc_session_windows(value)

    if section == "screener" and name == "denylist_symbols":
        if not isinstance(value, list):
            raise ValueError("Config 'screener.denylist_symbols' must be a list of symbol strings")
        validated_deny: list[str] = []
        seen_deny: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Config 'screener.denylist_symbols' items must be strings")
            cleaned = item.strip().upper()
            if cleaned and cleaned not in seen_deny:
                seen_deny.add(cleaned)
                validated_deny.append(cleaned)
        return validated_deny

    if section == "ml":
        if name in _ML_YAML_ONLY_FIELDS:
            if type(value) is not type(current) or value != current:
                raise ValueError(f"Field 'ml.{name}' can only be changed in the YAML config file")
            return current
        if name == "symbols":
            return _normalize_ml_symbols(value)

    if section == "strategy" and name == "symbol_overrides":
        return _normalize_symbol_overrides(value)

    if section == "risk" and name == "grid_tp_steps":
        return _normalize_grid_tp_steps(value)

    if isinstance(current, bool):
        if not isinstance(value, bool):
            raise ValueError(f"Config '{section}.{name}' must be a boolean")
        return value
    if isinstance(current, int):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Config '{section}.{name}' must be an integer")
        if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
            raise ValueError(f"Config '{section}.{name}' must be a finite integer")
        coerced: Any = int(value)
    elif isinstance(current, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Config '{section}.{name}' must be a number")
        coerced = float(value)
        if not math.isfinite(coerced):
            raise ValueError(f"Config '{section}.{name}' must be finite")
    elif isinstance(current, str):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Config '{section}.{name}' must be a non-empty string")
        coerced = value.strip()
    else:
        raise ValueError(f"Config '{section}.{name}' is not editable at runtime")

    if section == "exchange":
        if name in {"recv_window_ms", "ws_stale_seconds", "request_timeout_sec"}:
            _require_positive(f"{section}.{name}", coerced)
        elif name == "engine_poll_interval_seconds" and not 0.05 <= coerced <= 60.0:
            raise ValueError(f"Config '{section}.{name}' must be between 0.05 and 60.0")
        elif name == "kline_refresh_interval_seconds" and coerced < 5.0:
            raise ValueError(f"Config '{section}.{name}' must be >= 5.0")
        elif name == "htf_refresh_interval_seconds" and coerced < 10.0:
            raise ValueError(f"Config '{section}.{name}' must be >= 10.0")
        elif name == "reconcile_interval_seconds" and coerced < 5.0:
            raise ValueError(f"Config '{section}.{name}' must be >= 5.0")
    elif section == "strategy":
        if name in _POSITIVE_STRATEGY_FIELDS:
            _require_positive(f"{section}.{name}", coerced)
        elif name in _NON_NEGATIVE_STRATEGY_FIELDS:
            _require_non_negative(f"{section}.{name}", coerced)
        _validate_strategy_field_bounds(name, coerced)
    elif section == "risk":
        if name in _POSITIVE_RISK_FIELDS:
            _require_positive(f"{section}.{name}", coerced)
        elif name in _NON_NEGATIVE_RISK_FIELDS:
            _require_non_negative(f"{section}.{name}", coerced)
        _validate_risk_field_bounds(name, coerced)
        if name == "sizing_mode" and coerced not in _VALID_SIZING_MODES:
            raise ValueError(
                "Config 'risk.sizing_mode' must be one of "
                + ", ".join(repr(m) for m in _VALID_SIZING_MODES)
            )
        if name == "sl_mode":
            coerced = coerced.lower()
            if coerced not in _VALID_SL_MODES:
                raise ValueError("Config 'risk.sl_mode' must be 'fixed_pct' or 'atr'")
        if name == "cusum_action":
            coerced = coerced.lower()
            if coerced not in _VALID_CUSUM_ACTIONS:
                raise ValueError("Config 'risk.cusum_action' must be 'throttle', 'pause', or 'alert_only'")
        if name == "entry_order_type":
            coerced = coerced.upper()
            if coerced not in _VALID_ENTRY_ORDER_TYPES:
                raise ValueError(
                    "Config 'risk.entry_order_type' must be 'MARKET', 'LIMIT', or 'LIMIT_MAKER'"
                )
        if name == "limit_order_timeout_action":
            coerced = coerced.lower()
            if coerced not in _VALID_LIMIT_TIMEOUT_ACTIONS:
                raise ValueError(
                    "Config 'risk.limit_order_timeout_action' must be 'cancel' or 'market_fallback'"
                )
    elif section == "screener":
        if name in _POSITIVE_SCREENER_FIELDS:
            _require_positive(f"{section}.{name}", coerced)
        elif name in _NON_NEGATIVE_SCREENER_FIELDS:
            _require_non_negative(f"{section}.{name}", coerced)
        _validate_screener_field_bounds(name, coerced)
    elif section == "server":
        if name == "port" and not 1 <= coerced <= 65535:
            raise ValueError("Config 'server.port' must be between 1 and 65535")
        if name == "ws_push_interval_seconds":
            _require_positive(f"{section}.{name}", coerced)
        if name == "max_ws_clients":
            _require_positive(f"{section}.{name}", coerced)
    elif section == "notifications" and name == "cooldown_seconds":
        _require_non_negative(f"{section}.{name}", coerced)
    return coerced


def validate_and_apply_runtime_patch(
    config: AppConfig,
    patch: dict[str, Any],
) -> dict[str, Any]:
    """Validate and apply an authenticated configuration patch."""
    if not isinstance(patch, dict) or not patch:
        raise ValueError("Patch payload must be a non-empty JSON object")

    allowed_sections = {
        "exchange": config.exchange,
        "strategy": config.strategy,
        "risk": config.risk,
        "server": config.server,
        "database": config.database,
        "notifications": config.notifications,
        "screener": config.screener,
        "ml": config.ml,
    }
    for section in patch:
        if section not in allowed_sections:
            raise ValueError(f"Section '{section}' is not editable at runtime")
        if not isinstance(patch[section], dict):
            raise ValueError(f"Section '{section}' must be an object")

    staged: dict[str, dict[str, Any]] = {section: {} for section in allowed_sections}
    for section, updates in patch.items():
        target = allowed_sections[section]
        valid_fields = {f.name for f in fields(target)}
        if section == "notifications":
            valid_fields = {"cooldown_seconds"}
        for key, raw_val in updates.items():
            if key not in valid_fields:
                raise ValueError(f"Field '{section}.{key}' is not editable at runtime")
            current_val = getattr(target, key)
            staged[section][key] = _coerce_and_validate_field(
                section, key, raw_val, current_val
            )

    new_sl = staged["risk"].get("stop_loss_pct", config.risk.stop_loss_pct)
    new_tp = staged["risk"].get("take_profit_pct", config.risk.take_profit_pct)
    if new_sl >= new_tp:
        raise ValueError(
            f"Config 'risk.stop_loss_pct' ({new_sl}) must be < 'risk.take_profit_pct' ({new_tp})"
        )
    new_sl_mode = staged["risk"].get("sl_mode", config.risk.sl_mode)
    new_atr_sl = staged["risk"].get("atr_sl_multiplier", config.risk.atr_sl_multiplier)
    new_atr_tp = staged["risk"].get("atr_tp_multiplier", config.risk.atr_tp_multiplier)
    if new_sl_mode == "atr" and new_atr_sl >= new_atr_tp:
        raise ValueError(
            f"Config 'risk.atr_sl_multiplier' ({new_atr_sl}) must be < 'risk.atr_tp_multiplier' ({new_atr_tp})"
        )
    new_cusum_h = staged["risk"].get("cusum_threshold_h", config.risk.cusum_threshold_h)
    new_cusum_hard = staged["risk"].get("cusum_hard_threshold_h", config.risk.cusum_hard_threshold_h)
    if new_cusum_hard > 0 and new_cusum_hard < new_cusum_h:
        raise ValueError(
            f"Config 'risk.cusum_hard_threshold_h' ({new_cusum_hard}) must be >= 'risk.cusum_threshold_h' ({new_cusum_h})"
        )
    if staged["risk"]:
        touches_exit_geometry = bool(set(staged["risk"]) & _EXIT_GEOMETRY_RISK_FIELDS)
        _validate_risk_exit_geometry(
            take_profit_pct=new_tp,
            stop_loss_pct=new_sl,
            trailing_stop_pct=staged["risk"].get("trailing_stop_pct", config.risk.trailing_stop_pct),
            trailing_activation_pct=staged["risk"].get(
                "trailing_activation_pct", config.risk.trailing_activation_pct
            ),
            grid_tp_enabled=staged["risk"].get("grid_tp_enabled", config.risk.grid_tp_enabled),
            grid_tp_steps=staged["risk"].get("grid_tp_steps", config.risk.grid_tp_steps),
            estimated_fee_rate_pct=staged["risk"].get(
                "estimated_fee_rate_pct", config.risk.estimated_fee_rate_pct
            ),
            sl_mode=new_sl_mode,
            atr_tp_multiplier=new_atr_tp,
            strict=touches_exit_geometry,
        )

    new_min_rsi = staged["screener"].get("min_rsi", config.screener.min_rsi)
    new_max_rsi = staged["screener"].get("max_rsi", config.screener.max_rsi)
    if new_min_rsi >= new_max_rsi:
        raise ValueError(
            f"Config 'screener.min_rsi' ({new_min_rsi}) must be < 'screener.max_rsi' ({new_max_rsi})"
        )

    new_ema_fast = staged["screener"].get("ema_fast_period", config.screener.ema_fast_period)
    new_ema_slow = staged["screener"].get("ema_slow_period", config.screener.ema_slow_period)
    if new_ema_fast >= new_ema_slow:
        raise ValueError(
            f"Config 'screener.ema_fast_period' ({new_ema_fast}) must be < 'screener.ema_slow_period' ({new_ema_slow})"
        )

    new_atr_min = staged["screener"].get("atr_score_min_pct", config.screener.atr_score_min_pct)
    new_atr_max = staged["screener"].get("atr_score_max_pct", config.screener.atr_score_max_pct)
    if new_atr_min >= new_atr_max:
        raise ValueError(
            f"Config 'screener.atr_score_min_pct' ({new_atr_min}) must be < 'screener.atr_score_max_pct' ({new_atr_max})"
        )

    if staged["ml"]:
        candidate_ml = replace(config.ml, **staged["ml"])
        _validate_ml_config(candidate_ml)

    for section, updates in staged.items():
        target = allowed_sections[section]
        for key, val in updates.items():
            setattr(target, key, val)

    return editable_config_payload(config)


def editable_config_payload(config: AppConfig) -> dict[str, Any]:
    """Return user-configurable values without exposing credentials."""
    return {
        "exchange": asdict(config.exchange),
        "strategy": asdict(config.strategy),
        "risk": asdict(config.risk),
        "server": asdict(config.server),
        "database": asdict(config.database),
        "notifications": {"cooldown_seconds": config.notifications.cooldown_seconds},
        "screener": asdict(config.screener),
        "ml": asdict(config.ml),
    }


def save_config_atomic(config: AppConfig, config_path: str) -> None:
    """Atomically persist non-credential configuration to YAML."""
    target = Path(config_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    existing: dict[str, Any] = {}
    if target.is_file():
        loaded = yaml.safe_load(target.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            existing = loaded

    existing.update(
        {
            "exchange": asdict(config.exchange),
            "strategy": asdict(config.strategy),
            "risk": asdict(config.risk),
            "server": asdict(config.server),
            "database": asdict(config.database),
            "notifications": {"cooldown_seconds": config.notifications.cooldown_seconds},
            "screener": asdict(config.screener),
            "ml": asdict(config.ml),
        }
    )

    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=str(target.parent),
            prefix=".config.",
            suffix=".tmp",
            delete=False,
            encoding="utf-8",
        ) as tmp_file:
            tmp_path = tmp_file.name
            yaml.safe_dump(existing, tmp_file, sort_keys=False, default_flow_style=False)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise
