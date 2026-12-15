"""Historical backtest engine and CLI using strategy trade policy and filters."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import sys
from collections import deque
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
    load_config,
)
from core.history_store import INTERVAL_MS, HistoricalKlineStore, fetch_public_klines, interval_to_ms
from core.json_fast import loads as _json_loads
from strategy.filters import (
    check_anti_chase_ema_atr,
    check_candle_quality,
    check_chase_guard,
    check_fee_to_target,
    check_knife_guard,
)
from strategy.indicators import atr, ema, sma, wilder_rsi
from strategy.scanner import get_effective_strategy
from strategy.trade_policy import (
    GridTpStep,
    compute_atr_bracket,
    compute_bracket,
    evaluate_exit,
    evaluate_grid_take_profit,
)

logger = logging.getLogger(__name__)

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")


def _to_decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _load_candles(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    data = _json_loads(path.read_bytes())
    if not isinstance(data, list):
        raise ValueError(f"Expected list of candles in {path}")
    return data


def _evaluate_bar_exit(
    *,
    entry_price: Decimal,
    low_price: Decimal,
    high_price: Decimal,
    close_price: Decimal,
    open_price: Decimal | None = None,
    hwm: Decimal,
    sl_price: Decimal,
    tp_price: Decimal,
    trailing_pct: Decimal,
    trailing_act_pct: Decimal,
    be_trigger: Decimal,
    be_buffer: Decimal,
    entry_ts_ms: int,
    bar_ts_ms: int,
    time_stop_seconds: int,
    curr_rsi: Decimal | None,
    prev_rsi: Decimal | None,
    initial_sl_price: Decimal,
    sl_pct: Decimal,
    rsi_exhaustion_threshold: Decimal = Decimal("70"),
    tighten_factor: Decimal = Decimal("0.55"),
    exact_trigger_fills: bool = True,
    grid_tp_cb: Callable[[Decimal, Decimal | None, int], bool] | None = None,
    trailing_amend_step_pct: Decimal = Decimal("0"),
    close_ts_ms: int | None = None,
) -> tuple[bool, str, Decimal, Decimal, Decimal]:
    """Evaluate intrabar low -> grid_tp -> high -> close consistently.

    Returns ``(should_exit, reason, exit_price, updated_hwm, updated_sl)``.
    """
    common: dict[str, Any] = {
        "entry_price": entry_price,
        "tp_price": tp_price,
        "trailing_stop_pct": trailing_pct,
        "breakeven_trigger_pct": be_trigger,
        "breakeven_fee_buffer_pct": be_buffer,
        "rsi": curr_rsi,
        "prev_rsi": prev_rsi,
        "rsi_exhaustion_threshold": rsi_exhaustion_threshold,
        "tighten_factor": tighten_factor,
        "initial_sl_price": initial_sl_price,
        "stop_loss_pct": sl_pct,
        "trailing_activation_pct": trailing_act_pct,
        "trailing_amend_step_pct": trailing_amend_step_pct,
    }
    decision = evaluate_exit(
        current_price=low_price,
        high_water_mark=hwm,
        sl_price=sl_price,
        **common,
    )
    if decision.should_exit:
        if exact_trigger_fills and decision.trigger_price is not None:
            fill_px = min(open_price, decision.trigger_price) if open_price is not None else decision.trigger_price
        else:
            fill_px = low_price
        return True, decision.reason or "EXIT", fill_px, decision.updated_hwm, decision.updated_sl

    grid_cap_high = min(high_price, tp_price) if tp_price > _ZERO else high_price
    if grid_tp_cb is not None and grid_tp_cb(grid_cap_high, open_price, bar_ts_ms):
        return True, "__GRID_FINAL__", high_price, decision.updated_hwm, decision.updated_sl

    hwm = decision.updated_hwm
    sl_price = decision.updated_sl
    decision = evaluate_exit(
        current_price=high_price,
        high_water_mark=hwm,
        sl_price=sl_price,
        **common,
    )
    hwm = decision.updated_hwm
    sl_price = decision.updated_sl
    if decision.should_exit:
        if exact_trigger_fills and decision.trigger_price is not None:
            fill_px = max(open_price, decision.trigger_price) if open_price is not None else decision.trigger_price
        else:
            fill_px = high_price
        return True, decision.reason or "EXIT", fill_px, hwm, sl_price

    decision = evaluate_exit(
        current_price=close_price,
        high_water_mark=hwm,
        sl_price=sl_price,
        opened_at_ts=entry_ts_ms / 1000.0,
        now_ts=(close_ts_ms if close_ts_ms is not None else bar_ts_ms) / 1000.0,
        time_stop_seconds=time_stop_seconds,
        **common,
    )
    if decision.should_exit and exact_trigger_fills and decision.trigger_price is not None and decision.reason != "time_stop":
        exit_px = min(high_price, decision.trigger_price)
    else:
        exit_px = close_price
    return (
        decision.should_exit,
        decision.reason or "EXIT",
        exit_px,
        decision.updated_hwm,
        decision.updated_sl,
    )


def _slice_detail_candles(
    detail_candles: list[dict[str, Any]],
    start_ms: int,
    end_ms: int,
) -> list[dict[str, Any]]:
    """Return detail candles with start_ms <= open_time < end_ms."""
    return [c for c in detail_candles if start_ms <= int(c["open_time"]) < end_ms]


def run_backtest(
    candles: list[dict[str, Any]],
    config: AppConfig,
    fee_rate: Decimal | None = None,
    slippage_bps: Decimal = Decimal("0"),
    detail_candles: list[dict[str, Any]] | None = None,
    *,
    symbol: str | None = None,
    htf_candles: list[dict[str, Any]] | None = None,
    simulate_grid_tp: bool = False,
    exact_trigger_fills: bool = True,
    simulate_limit_entry: bool = False,
    entry_filter: Callable[[int], bool] | None = None,
    entry_start_ts_ms: int | None = None,
    initial_capital: float | Decimal | None = None,
) -> dict[str, Any]:
    """Replay historical candles deterministically and compute performance metrics."""
    if not candles:
        return {
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": _ZERO,
            "gross_pnl": _ZERO,
            "net_pnl": _ZERO,
            "return_pct": _ZERO,
            "max_drawdown": _ZERO,
            "max_drawdown_pct": _ZERO,
            "profit_factor": _ZERO,
            "recovery_factor": _ZERO,
            "expectancy": _ZERO,
            "sharpe_ratio": 0.0,
            "sortino_ratio": 0.0,
            "calmar_ratio": 0.0,
            "max_consecutive_losses": 0,
            "avg_hold_seconds": 0.0,
            "exposure_pct": 0.0,
            "total_fees_paid": _ZERO,
            "window_clamped": False,
            "effective_window_seconds": float(config.strategy.window_seconds),
            "equity_depleted": False,
            "trade_returns": [],
            "trades": [],
            "equity_curve": [],
        }

    strat = get_effective_strategy(config.strategy, symbol) if symbol else config.strategy
    risk = config.risk
    if fee_rate is None:
        raw_fee_pct = getattr(risk, "estimated_fee_rate_pct", 0.1)
        fee_rate = (
            _to_decimal(raw_fee_pct) / _HUNDRED
            if isinstance(raw_fee_pct, (int, float, Decimal)) and not isinstance(raw_fee_pct, bool)
            else Decimal("0.001")
        )
    gain_threshold = _to_decimal(strat.gain_threshold_pct)
    window_ms = int(strat.window_seconds) * 1000
    deltas = [
        int(candles[i]["open_time"]) - int(candles[i - 1]["open_time"])
        for i in range(1, len(candles))
    ]
    positive_deltas = [d for d in deltas if d > 0]
    bar_interval_ms = min(positive_deltas) if positive_deltas else 0
    effective_window_ms = max(window_ms, bar_interval_ms)
    window_clamped = bar_interval_ms > 0 and window_ms < bar_interval_ms
    if window_clamped:
        logger.debug(
            "Backtest window_ms (%d) < bar_interval_ms (%d); using effective_window_ms=%d",
            window_ms,
            bar_interval_ms,
            effective_window_ms,
        )
    quote_usdt = _to_decimal(risk.order_quote_usdt)
    tp_pct = _to_decimal(risk.take_profit_pct)
    sl_pct = _to_decimal(risk.stop_loss_pct)
    trailing_pct = _to_decimal(risk.trailing_stop_pct)
    trailing_act_pct = _to_decimal(getattr(risk, "trailing_activation_pct", 0.0) or 0.0)
    trailing_amend_step_pct = (
        _to_decimal(getattr(risk, "trailing_amend_step_pct", 0.0) or 0.0)
        if getattr(risk, "enable_exchange_stop_loss", False)
        else _ZERO
    )
    sl_mode = str(getattr(risk, "sl_mode", "fixed_pct") or "fixed_pct").strip().lower()
    atr_sl_mult = _to_decimal(getattr(risk, "atr_sl_multiplier", 1.5) or 1.5)
    atr_tp_mult = _to_decimal(getattr(risk, "atr_tp_multiplier", 3.0) or 3.0)
    be_trigger = _to_decimal(risk.breakeven_trigger_pct)
    be_buffer = _to_decimal(risk.breakeven_fee_buffer_pct)
    cooldown_ms = int(risk.symbol_cooldown_seconds) * 1000
    slippage_rate = slippage_bps / Decimal("10000")

    all_ts = [int(c["open_time"]) for c in candles]
    all_close_ts = [
        int(c["close_time"])
        if c.get("close_time") not in (None, "")
        else int(c["open_time"]) + (max(1, bar_interval_ms) - 1 if bar_interval_ms > 0 else 0)
        for c in candles
    ]
    all_closes = [_to_decimal(c["close"]) for c in candles]
    all_opens = [_to_decimal(c.get("open", c["close"])) for c in candles]
    all_highs = [_to_decimal(c.get("high", c["close"])) for c in candles]
    all_lows = [_to_decimal(c.get("low", c["close"])) for c in candles]
    all_volumes = [_to_decimal(c.get("volume", "0")) for c in candles]
    window_prices: deque[tuple[int, Decimal]] = deque()

    in_position = False
    entry_price = _ZERO
    entry_qty = _ZERO
    initial_entry_qty = _ZERO
    entry_fee = _ZERO
    entry_ts = 0
    hwm = _ZERO
    sl_price = _ZERO
    initial_sl_price = _ZERO
    tp_price = _ZERO
    executed_grid_steps: list[int] = []
    partial_realized_net = _ZERO
    partial_realized_gross = _ZERO
    partial_realized_fees = _ZERO
    last_exit_ts = -cooldown_ms
    pending_limit: dict[str, Any] | None = None
    entry_order_type = str(getattr(risk, "entry_order_type", "MARKET") or "MARKET").strip().upper()
    limit_offset_rate = _to_decimal(getattr(risk, "limit_entry_offset_bps", 0.0) or 0.0) / Decimal("10000")
    limit_max_reprices = max(0, int(getattr(risk, "limit_order_max_reprices", 2) or 0))
    limit_max_chase_pct = _to_decimal(getattr(risk, "limit_order_max_chase_pct", 0.3) or 0.3)
    limit_timeout_action = str(getattr(risk, "limit_order_timeout_action", "cancel") or "cancel").strip().lower()
    chase_allow_breakout = bool(getattr(strat, "chase_guard_allow_breakout", False))
    bars_in_position = 0
    hold_durations_sec: list[float] = []
    total_fees_paid = _ZERO
    grid_steps: list[GridTpStep] = []
    if simulate_grid_tp and getattr(risk, "grid_tp_enabled", False):
        for raw_step in getattr(risk, "grid_tp_steps", []) or []:
            grid_steps.append(
                GridTpStep(
                    target_pct=_to_decimal(raw_step.get("target_pct", 0)),
                    sell_share_pct=_to_decimal(raw_step.get("sell_share_pct", 0)),
                )
            )

    trades_net: list[Decimal] = []
    trades_gross: list[Decimal] = []
    trades: list[dict[str, Any]] = []
    current_equity = _ZERO
    equity_curve: list[dict[str, Any]] = [
        {"time": int(candles[0]["open_time"]) // 1000, "equity": 0.0}
    ]
    bar_period_returns: list[float] = []
    if initial_capital is not None:
        if isinstance(initial_capital, bool):
            raise ValueError(f"initial_capital must be > 0, got {initial_capital!r}")
        cap_dec = _to_decimal(initial_capital)
        if not cap_dec.is_finite() or cap_dec <= _ZERO:
            raise ValueError(f"initial_capital must be > 0, got {initial_capital!r}")
        equity_base = cap_dec
    else:
        equity_base = quote_usdt if quote_usdt > _ZERO else Decimal("100")
    equity_depleted = False

    max_bars_24h = max(1, int(86_400_000 // bar_interval_ms)) if bar_interval_ms > 0 else 1
    knife_lb = max(1, int(getattr(strat, "knife_guard_lookback_bars", 20) or 20))
    chase_high_dq: deque[tuple[int, Decimal]] = deque()
    knife_high_dq: deque[tuple[int, Decimal]] = deque()
    prior_24h_start = 0

    min_vol_mult = _to_decimal(getattr(strat, "min_volume_multiplier", 0.0))
    max_fee_pct = _to_decimal(getattr(strat, "max_fee_to_target_pct", 0.0))
    min_cs = _to_decimal(getattr(strat, "candle_min_close_strength", 0.0))
    min_br = _to_decimal(getattr(strat, "candle_min_body_ratio", 0.0))
    anti_chase_dist = _to_decimal(getattr(strat, "anti_chase_max_atr_dist", 0.0))
    atr_exp_ratio = _to_decimal(getattr(strat, "atr_expansion_min_ratio", 0.0))
    max_rsi_val = _to_decimal(getattr(strat, "max_rsi", 0.0))
    round_trip_fee_pct = fee_rate * Decimal("200")

    mtf_ema_p = max(2, int(getattr(strat, "mtf_ema_period", 50) or 50))
    mtf_slope = max(1, int(getattr(strat, "mtf_slope_bars", 2) or 2))
    rsi_p = max(2, int(getattr(strat, "rsi_period", 14) or 14))
    atr_p = max(2, int(getattr(strat, "atr_period", 14) or 14))
    anti_ema_p = max(2, int(getattr(strat, "anti_chase_ema_period", 20) or 20))
    atr_sma_p = max(2, int(getattr(strat, "atr_expansion_sma_period", 50) or 50))
    vol_lb = max(1, int(getattr(strat, "volume_lookback_bars", 20) or 20))
    raw_rsi_thresh = getattr(risk, "trailing_rsi_exhaustion_threshold", 70.0)
    rsi_exhaust_thresh = _to_decimal(70.0 if raw_rsi_thresh is None else raw_rsi_thresh)
    raw_tighten = getattr(risk, "trailing_rsi_tighten_factor", 0.55)
    rsi_tighten_factor = _to_decimal(0.55 if raw_tighten is None else raw_tighten)

    all_rsis = wilder_rsi(all_closes, period=rsi_p)
    htf_close_ts_list: list[int] = []
    htf_ema_series: list[Decimal] = []
    htf_closes_series: list[Decimal] = []
    h_ptr = -1
    if strat.enable_mtf_regime:
        if htf_candles:
            htf_deltas = [
                int(htf_candles[i]["open_time"]) - int(htf_candles[i - 1]["open_time"])
                for i in range(1, len(htf_candles))
                if int(htf_candles[i]["open_time"]) > int(htf_candles[i - 1]["open_time"])
            ]
            if htf_deltas:
                htf_step_ms = min(htf_deltas)
            else:
                try:
                    htf_step_ms = interval_to_ms(getattr(strat, "mtf_kline_interval", "15m"))
                except ValueError:
                    htf_step_ms = max(bar_interval_ms, 1)
            htf_close_ts_list = [
                int(c["close_time"])
                if c.get("close_time") not in (None, "")
                else int(c["open_time"]) + max(1, htf_step_ms) - 1
                for c in htf_candles
            ]
            htf_closes_series = [_to_decimal(c["close"]) for c in htf_candles]
            htf_ema_series = ema(htf_closes_series, mtf_ema_p)
            all_mtf_ema = []
        else:
            mtf_iv = str(getattr(strat, "mtf_kline_interval", "15m") or "15m").strip()
            try:
                htf_expected_ms = interval_to_ms(mtf_iv)
            except ValueError:
                htf_expected_ms = 0
            if bar_interval_ms > 0 and htf_expected_ms > bar_interval_ms:
                logger.warning(
                    "enable_mtf_regime=True (mtf_kline_interval=%s) without htf_candles; "
                    "falling back to base-timeframe closes",
                    mtf_iv,
                )
            all_mtf_ema = ema(all_closes, mtf_ema_p)
    else:
        all_mtf_ema = []
    need_atr = anti_chase_dist > _ZERO or atr_exp_ratio > _ZERO or sl_mode == "atr"
    all_atrs = atr(all_highs, all_lows, all_closes, period=atr_p) if need_atr else []
    all_ema_ac = ema(all_closes, anti_ema_p) if anti_chase_dist > _ZERO else []
    all_atr_smas = sma(all_atrs, atr_sma_p) if atr_exp_ratio > _ZERO else []

    def _open_simulated_position(
        fill_px: Decimal,
        fill_ts: int,
        fill_fee_rate: Decimal,
        atr_val: Decimal | None = None,
    ) -> None:
        nonlocal in_position, entry_price, entry_qty, initial_entry_qty, entry_fee, entry_ts
        nonlocal hwm, sl_price, initial_sl_price, tp_price, partial_realized_net, partial_realized_gross, partial_realized_fees
        entry_price = fill_px
        entry_qty = quote_usdt / entry_price
        initial_entry_qty = entry_qty
        entry_fee = quote_usdt * fill_fee_rate
        entry_ts = fill_ts
        hwm = entry_price
        if sl_mode == "atr" and atr_val is not None and atr_val > _ZERO:
            bracket = compute_atr_bracket(
                entry_price=entry_price,
                atr_value=atr_val,
                sl_mult=atr_sl_mult,
                tp_mult=atr_tp_mult,
            )
        else:
            bracket = compute_bracket(entry_price=entry_price, tp_pct=tp_pct, sl_pct=sl_pct)
        tp_price = bracket.tp_price
        sl_price = bracket.sl_price
        initial_sl_price = bracket.sl_price
        executed_grid_steps.clear()
        partial_realized_net = _ZERO
        partial_realized_gross = _ZERO
        partial_realized_fees = _ZERO
        in_position = True

    def _record_exit(exit_price: Decimal, exit_ts: int, reason: str) -> None:
        nonlocal current_equity, in_position, last_exit_ts, partial_realized_net, partial_realized_gross, partial_realized_fees, total_fees_paid
        effective_exit = exit_price * (Decimal("1") - slippage_rate)
        exit_notional = entry_qty * effective_exit
        exit_fee = exit_notional * fee_rate
        gross = (effective_exit - entry_price) * entry_qty + partial_realized_gross
        net = (effective_exit - entry_price) * entry_qty - entry_fee - exit_fee + partial_realized_net
        total_fees_paid += entry_fee + exit_fee + partial_realized_fees
        trades_gross.append(gross)
        trades_net.append(net)
        hold_durations_sec.append(max(0.0, (exit_ts - entry_ts) / 1000.0))
        current_equity += net - partial_realized_net
        equity_curve.append({"time": int(exit_ts // 1000), "equity": round(float(current_equity), 4)})
        trades.append({
            "entry_time": entry_ts,
            "exit_time": exit_ts,
            "side": "BUY",
            "entry_price": float(entry_price),
            "exit_price": float(exit_price),
            "quantity": float(initial_entry_qty or entry_qty),
            "pnl": float(net),
            "reason": reason,
        })
        in_position = False
        partial_realized_net = _ZERO
        partial_realized_gross = _ZERO
        partial_realized_fees = _ZERO
        executed_grid_steps.clear()
        last_exit_ts = exit_ts

    def _try_grid_tp(probe_high: Decimal, open_px: Decimal | None, probe_ts: int) -> bool:
        nonlocal entry_qty, entry_fee, current_equity, partial_realized_net, partial_realized_gross, partial_realized_fees
        if not grid_steps or entry_qty <= _ZERO:
            return False
        for _ in range(len(grid_steps)):
            if entry_qty <= _ZERO:
                return True
            g_dec = evaluate_grid_take_profit(
                entry_price=entry_price,
                current_price=probe_high,
                initial_qty=initial_entry_qty,
                remaining_qty=entry_qty,
                steps=grid_steps,
                executed_steps=executed_grid_steps,
                fee_rate_pct=fee_rate * _HUNDRED,
            )
            if not g_dec.should_sell or g_dec.sell_qty <= _ZERO:
                return False
            if exact_trigger_fills and g_dec.target_price is not None:
                fill_px = max(open_px, g_dec.target_price) if open_px is not None else g_dec.target_price
            else:
                fill_px = probe_high
            if g_dec.is_final_exit or g_dec.sell_qty >= entry_qty:
                _record_exit(fill_px, probe_ts, g_dec.reason)
                return True
            sold = g_dec.sell_qty
            prop_fee = entry_fee * (sold / entry_qty)
            effective_exit = fill_px * (Decimal("1") - slippage_rate)
            exit_fee = sold * effective_exit * fee_rate
            part_gross = (effective_exit - entry_price) * sold
            part_net = part_gross - prop_fee - exit_fee
            entry_fee -= prop_fee
            entry_qty -= sold
            partial_realized_fees += prop_fee + exit_fee
            partial_realized_gross += part_gross
            partial_realized_net += part_net
            current_equity += part_net
            executed_grid_steps.append(g_dec.step_index)
        return False

    use_detail = detail_candles is not None
    sorted_detail: list[dict[str, Any]] = []
    d_ts: list[int] = []
    d_opens: list[Decimal] = []
    d_highs: list[Decimal] = []
    d_lows: list[Decimal] = []
    d_closes: list[Decimal] = []
    if detail_candles:
        is_sorted = all(
            int(detail_candles[i]["open_time"]) >= int(detail_candles[i - 1]["open_time"])
            for i in range(1, len(detail_candles))
        )
        sorted_detail = detail_candles if is_sorted else sorted(detail_candles, key=lambda c: int(c["open_time"]))
        d_ts = [int(c["open_time"]) for c in sorted_detail]
        d_closes = [_to_decimal(c["close"]) for c in sorted_detail]
        d_opens = [_to_decimal(c.get("open", c["close"])) for c in sorted_detail]
        d_highs = [_to_decimal(c.get("high", c["close"])) for c in sorted_detail]
        d_lows = [_to_decimal(c.get("low", c["close"])) for c in sorted_detail]
    d_len = len(d_ts)
    d_cursor = 0
    detail_bars_checked = 0
    detail_bars_matched = 0

    last_idx = len(candles) - 1
    for idx in range(len(candles)):
        ts = all_ts[idx]
        bar_close_ts = all_close_ts[idx]
        bar_eq_before = current_equity
        open_price = all_opens[idx]
        close_price = all_closes[idx]
        high_price = all_highs[idx]
        low_price = all_lows[idx]
        volume = all_volumes[idx]

        while h_ptr + 1 < len(htf_close_ts_list) and htf_close_ts_list[h_ptr + 1] <= bar_close_ts:
            h_ptr += 1

        d_start = d_end = 0
        if d_len > 0:
            bar_end_ms = all_ts[idx + 1] if idx < last_idx else (ts + bar_interval_ms if bar_interval_ms > 0 else ts + 1)
            while d_cursor < d_len and d_ts[d_cursor] < ts:
                d_cursor += 1
            d_start = d_cursor
            d_end = d_cursor
            while d_end < d_len and d_ts[d_end] < bar_end_ms:
                d_end += 1
            d_cursor = d_end

        if idx >= 1:
            prev_idx = idx - 1
            prev_high = all_highs[prev_idx]
            if strat.chase_guard_pct > 0:
                while chase_high_dq and chase_high_dq[-1][1] <= prev_high:
                    chase_high_dq.pop()
                chase_high_dq.append((prev_idx, prev_high))
                min_24h_idx = max(0, idx - max_bars_24h)
                if prior_24h_start < min_24h_idx:
                    prior_24h_start = min_24h_idx
                if bar_interval_ms > 0:
                    while prior_24h_start < prev_idx and (ts - all_ts[prior_24h_start]) > 86_400_000:
                        prior_24h_start += 1
                while chase_high_dq and chase_high_dq[0][0] < prior_24h_start:
                    chase_high_dq.popleft()
            if strat.knife_guard_pct > 0:
                while knife_high_dq and knife_high_dq[-1][1] <= prev_high:
                    knife_high_dq.pop()
                knife_high_dq.append((prev_idx, prev_high))
                min_knife_idx = max(0, idx - knife_lb)
                while knife_high_dq and knife_high_dq[0][0] < min_knife_idx:
                    knife_high_dq.popleft()

        window_prices.append((ts, close_price))
        cutoff = ts - effective_window_ms
        while window_prices and window_prices[0][0] < cutoff:
            window_prices.popleft()

        # Intrabar exit evaluation uses RSI completed BEFORE bar `idx` opens to avoid lookahead bias.
        intrabar_curr_rsi = all_rsis[idx - rsi_p - 1] if idx >= rsi_p + 1 else None
        intrabar_prev_rsi = all_rsis[idx - rsi_p - 2] if idx >= rsi_p + 2 else None
        curr_rsi = all_rsis[idx - rsi_p] if idx >= rsi_p else None
        prev_rsi = all_rsis[idx - rsi_p - 1] if idx >= rsi_p + 1 else None

        filled_at_close_this_bar = False
        filled_intrabar_this_bar = False
        if not in_position and pending_limit is not None:
            lim_px = pending_limit["limit_price"]
            sig_px = pending_limit["signal_price"]
            if low_price < lim_px:
                fill_px = min(open_price, lim_px)
                atr_idx_open = idx - atr_p - 1
                atr_val_open = all_atrs[atr_idx_open] if 0 <= atr_idx_open < len(all_atrs) else None
                _open_simulated_position(fill_px, ts, fee_rate, atr_val=atr_val_open)
                filled_intrabar_this_bar = open_price > lim_px
                pending_limit = None
            else:
                pending_limit["bars_left"] -= 1
                if pending_limit["bars_left"] <= 0:
                    if limit_timeout_action == "market_fallback" and idx < last_idx:
                        atr_idx_fb = idx - atr_p
                        atr_val_fb = all_atrs[atr_idx_fb] if 0 <= atr_idx_fb < len(all_atrs) else None
                        _open_simulated_position(
                            close_price * (Decimal("1") + slippage_rate),
                            bar_close_ts,
                            fee_rate,
                            atr_val=atr_val_fb,
                        )
                        filled_at_close_this_bar = True
                    pending_limit = None
                else:
                    reprice_px = close_price * (Decimal("1") - limit_offset_rate)
                    chase_pct = ((reprice_px - sig_px) / sig_px) * _HUNDRED if sig_px > _ZERO else _ZERO
                    if chase_pct > limit_max_chase_pct:
                        pending_limit = None
                    else:
                        pending_limit["limit_price"] = reprice_px

        def _append_bar_return() -> None:
            nonlocal equity_depleted
            total_eq_before = max(_ZERO, equity_base + bar_eq_before)
            total_eq_after = max(_ZERO, equity_base + current_equity)
            if total_eq_after <= _ZERO:
                equity_depleted = True
            if total_eq_before <= _ZERO:
                bar_period_returns.append(0.0)
            else:
                bar_period_returns.append(float((total_eq_after - total_eq_before) / total_eq_before))

        if in_position:
            bars_in_position += 1
            if filled_at_close_this_bar:
                _append_bar_return()
                continue
            if filled_intrabar_this_bar:
                if low_price <= sl_price and sl_price > _ZERO:
                    _record_exit(sl_price if exact_trigger_fills else low_price, ts, "stop_loss")
                _append_bar_return()
                continue
            if use_detail:
                detail_bars_checked += 1
            if d_start < d_end:
                detail_bars_matched += 1
                for j in range(d_start, d_end):
                    should_exit, reason, exit_price, hwm, sl_price = _evaluate_bar_exit(
                        entry_price=entry_price,
                        low_price=d_lows[j],
                        high_price=d_highs[j],
                        close_price=d_closes[j],
                        open_price=d_opens[j],
                        hwm=hwm,
                        sl_price=sl_price,
                        tp_price=tp_price,
                        trailing_pct=trailing_pct,
                        trailing_act_pct=trailing_act_pct,
                        be_trigger=be_trigger,
                        be_buffer=be_buffer,
                        entry_ts_ms=entry_ts,
                        bar_ts_ms=d_ts[j],
                        time_stop_seconds=int(risk.time_stop_seconds),
                        curr_rsi=intrabar_curr_rsi,
                        prev_rsi=intrabar_prev_rsi,
                        initial_sl_price=initial_sl_price,
                        sl_pct=sl_pct,
                        rsi_exhaustion_threshold=rsi_exhaust_thresh,
                        tighten_factor=rsi_tighten_factor,
                        exact_trigger_fills=exact_trigger_fills,
                        grid_tp_cb=_try_grid_tp if grid_steps else None,
                        trailing_amend_step_pct=trailing_amend_step_pct,
                    )
                    if should_exit:
                        if reason != "__GRID_FINAL__":
                            _record_exit(exit_price, d_ts[j], reason)
                        break
            else:
                should_exit, reason, exit_price, hwm, sl_price = _evaluate_bar_exit(
                    entry_price=entry_price,
                    low_price=low_price,
                    high_price=high_price,
                    close_price=close_price,
                    open_price=open_price,
                    hwm=hwm,
                    sl_price=sl_price,
                    tp_price=tp_price,
                    trailing_pct=trailing_pct,
                    trailing_act_pct=trailing_act_pct,
                    be_trigger=be_trigger,
                    be_buffer=be_buffer,
                    entry_ts_ms=entry_ts,
                    bar_ts_ms=ts,
                    time_stop_seconds=int(risk.time_stop_seconds),
                    curr_rsi=intrabar_curr_rsi,
                    prev_rsi=intrabar_prev_rsi,
                    initial_sl_price=initial_sl_price,
                    sl_pct=sl_pct,
                    rsi_exhaustion_threshold=rsi_exhaust_thresh,
                    tighten_factor=rsi_tighten_factor,
                    exact_trigger_fills=exact_trigger_fills,
                    grid_tp_cb=_try_grid_tp if grid_steps else None,
                    trailing_amend_step_pct=trailing_amend_step_pct,
                    close_ts_ms=bar_close_ts,
                )
                if should_exit and reason != "__GRID_FINAL__":
                    _record_exit(exit_price, bar_close_ts if reason == "time_stop" else ts, reason)
            _append_bar_return()
            continue

        if (
            pending_limit is not None
            or idx == last_idx
            or (cooldown_ms > 0 and (bar_close_ts - last_exit_ts) < cooldown_ms)
            or len(window_prices) < 2
        ):
            _append_bar_return()
            continue

        if min_vol_mult > _ZERO and idx >= 1:
            # At bar `idx` close, `volume` is the latest closed bar (aligned with live
            # `main._compute_volume_stats` comparing latest closed bar against prior `vol_lb` closed bars).
            prev_vols = all_volumes[max(0, idx - vol_lb):idx]
            avg_vol = sum(prev_vols, _ZERO) / Decimal(len(prev_vols))
            if avg_vol <= _ZERO or (volume / avg_vol) < min_vol_mult:
                _append_bar_return()
                continue

        base_price = window_prices[0][1]
        if base_price <= _ZERO:
            _append_bar_return()
            continue
        gain_pct = ((close_price - base_price) / base_price) * _HUNDRED
        if gain_pct < gain_threshold:
            _append_bar_return()
            continue

        if strat.enable_mtf_regime:
            if htf_candles:
                h_idx = h_ptr
                h_ema_idx = h_idx - (mtf_ema_p - 1)
                h_prev_idx = h_ema_idx - mtf_slope
                if (
                    h_idx < 0
                    or h_prev_idx < 0
                    or h_ema_idx >= len(htf_ema_series)
                    or htf_closes_series[h_idx] <= htf_ema_series[h_ema_idx]
                    or htf_ema_series[h_ema_idx] <= htf_ema_series[h_prev_idx]
                ):
                    _append_bar_return()
                    continue
            else:
                ema_idx = idx - mtf_ema_p
                prev_ema_idx = ema_idx - mtf_slope
                if prev_ema_idx < 0 or all_closes[idx - 1] <= all_mtf_ema[ema_idx] or all_mtf_ema[ema_idx] <= all_mtf_ema[prev_ema_idx]:
                    _append_bar_return()
                    continue

        if strat.chase_guard_pct > 0:
            prior_span_ms = (all_ts[idx - 1] - all_ts[prior_24h_start]) if (idx - 1) > prior_24h_start else 0
            high_24h = chase_high_dq[0][1] if (chase_high_dq and prior_span_ms >= 12 * 3_600_000) else None
            if high_24h is None:
                _append_bar_return()
                continue
            ok, _ = check_chase_guard(
                close_price,
                high_24h,
                _to_decimal(strat.chase_guard_pct),
                allow_breakout=chase_allow_breakout,
            )
            if not ok:
                _append_bar_return()
                continue

        if strat.knife_guard_pct > 0:
            if not knife_high_dq:
                _append_bar_return()
                continue
            recent_high = knife_high_dq[0][1]
            ok, _ = check_knife_guard(close_price, recent_high, _to_decimal(strat.knife_guard_pct))
            if not ok:
                _append_bar_return()
                continue

        if max_fee_pct > _ZERO:
            eff_target_pct = tp_pct
            if sl_mode == "atr":
                atr_idx_f = idx - atr_p
                if 0 <= atr_idx_f < len(all_atrs) and all_atrs[atr_idx_f] > _ZERO and close_price > _ZERO:
                    atr_b = compute_atr_bracket(close_price, all_atrs[atr_idx_f], atr_sl_mult, atr_tp_mult)
                    eff_target_pct = ((atr_b.tp_price - close_price) / close_price) * _HUNDRED
            ok, _ = check_fee_to_target(eff_target_pct, round_trip_fee_pct, max_fee_to_target_pct=max_fee_pct)
            if not ok:
                _append_bar_return()
                continue

        if min_cs > _ZERO or min_br > _ZERO:
            ok, _ = check_candle_quality(
                open_price, high_price, low_price, close_price,
                min_close_strength=min_cs, min_body_ratio=min_br,
            )
            if not ok:
                _append_bar_return()
                continue

        if anti_chase_dist > _ZERO:
            ema_ac_idx = idx - (anti_ema_p - 1)
            atr_idx = idx - atr_p
            if ema_ac_idx < 0 or atr_idx < 0:
                _append_bar_return()
                continue
            ok, _ = check_anti_chase_ema_atr(close_price, all_ema_ac[ema_ac_idx], all_atrs[atr_idx], max_atr_distance=anti_chase_dist)
            if not ok:
                _append_bar_return()
                continue

        if atr_exp_ratio > _ZERO:
            atr_idx = idx - atr_p
            sma_idx = idx - (atr_p + atr_sma_p - 1)
            if atr_idx < 0 or sma_idx < 0 or all_atr_smas[sma_idx] <= _ZERO or (all_atrs[atr_idx] / all_atr_smas[sma_idx]) < atr_exp_ratio:
                _append_bar_return()
                continue

        if max_rsi_val > _ZERO:
            if curr_rsi is None or curr_rsi > max_rsi_val:
                _append_bar_return()
                continue

        if entry_start_ts_ms is not None and bar_close_ts < entry_start_ts_ms:
            _append_bar_return()
            continue

        if entry_filter is not None and not entry_filter(bar_close_ts):
            _append_bar_return()
            continue

        if simulate_limit_entry and entry_order_type in ("LIMIT", "LIMIT_MAKER"):
            pending_limit = {
                "signal_price": close_price,
                "limit_price": close_price * (Decimal("1") - limit_offset_rate),
                "bars_left": max(1, limit_max_reprices + 1),
            }
        else:
            atr_idx_cur = idx - atr_p
            atr_val_cur = all_atrs[atr_idx_cur] if 0 <= atr_idx_cur < len(all_atrs) else None
            _open_simulated_position(
                close_price * (Decimal("1") + slippage_rate),
                bar_close_ts,
                fee_rate,
                atr_val=atr_val_cur,
            )
        _append_bar_return()

    if in_position:
        eq_before_eod = current_equity
        _record_exit(all_closes[-1], all_close_ts[-1], "end_of_data")
        if bar_period_returns:
            eod_before = max(_ZERO, equity_base + eq_before_eod)
            eod_after = max(_ZERO, equity_base + current_equity)
            if eod_after <= _ZERO:
                equity_depleted = True
            if eod_before > _ZERO:
                bar_period_returns[-1] += float((eod_after - eod_before) / eod_before)

    total_trades = len(trades_net)
    wins = sum(1 for pnl in trades_net if pnl > _ZERO)
    losses = total_trades - wins
    win_rate_pct = (Decimal(wins) / Decimal(total_trades) * _HUNDRED) if total_trades > 0 else _ZERO
    gross_pnl = sum(trades_gross, _ZERO)
    net_pnl = sum(trades_net, _ZERO)
    return_pct = (net_pnl / equity_base * _HUNDRED) if equity_base > _ZERO else _ZERO

    equity = _ZERO
    peak = _ZERO
    max_drawdown = _ZERO
    max_drawdown_pct = _ZERO
    cur_loss_streak = 0
    max_consecutive_losses = 0
    for pnl in trades_net:
        equity += pnl
        clamped_total = max(_ZERO, equity_base + equity)
        if clamped_total <= _ZERO:
            equity_depleted = True
        if equity > peak:
            peak = equity
        peak_eq = max(_ZERO, equity_base + peak)
        dd = peak_eq - clamped_total
        if dd > max_drawdown:
            max_drawdown = dd
        if peak_eq > _ZERO:
            dd_pct = min(_HUNDRED, (dd / peak_eq) * _HUNDRED)
            if dd_pct > max_drawdown_pct:
                max_drawdown_pct = dd_pct
        if pnl < _ZERO:
            cur_loss_streak += 1
            if cur_loss_streak > max_consecutive_losses:
                max_consecutive_losses = cur_loss_streak
        else:
            cur_loss_streak = 0

    sharpe_ratio = 0.0
    sortino_ratio = 0.0
    if len(bar_period_returns) >= 2 and bar_interval_ms > 0:
        n_bars = len(bar_period_returns)
        mean_r = sum(bar_period_returns) / n_bars
        var_r = sum((r - mean_r) ** 2 for r in bar_period_returns) / (n_bars - 1)
        std_r = math.sqrt(var_r) if var_r > 0.0 else 0.0
        ann_scale = math.sqrt((365.0 * 86_400_000.0) / float(bar_interval_ms))
        if std_r > 0.0:
            sharpe_ratio = round((mean_r / std_r) * ann_scale, 4)
        down_sq = sum((min(0.0, r) ** 2) for r in bar_period_returns) / n_bars
        down_dev = math.sqrt(down_sq) if down_sq > 0.0 else 0.0
        if down_dev > 0.0:
            sortino_ratio = round((mean_r / down_dev) * ann_scale, 4)

    calmar_ratio: float | None
    if max_drawdown_pct > _ZERO:
        calmar_ratio = round(float(return_pct / max_drawdown_pct), 4)
    elif net_pnl > _ZERO:
        calmar_ratio = None
    else:
        calmar_ratio = 0.0

    trade_returns = [
        float(pnl / equity_base) if equity_base > _ZERO else 0.0
        for pnl in trades_net
    ]
    avg_hold_seconds = round(sum(hold_durations_sec) / len(hold_durations_sec), 2) if hold_durations_sec else 0.0
    exposure_pct = round((bars_in_position / len(candles)) * 100.0, 2) if candles else 0.0

    gross_wins = sum((p for p in trades_net if p > _ZERO), _ZERO)
    gross_losses = abs(sum((p for p in trades_net if p < _ZERO), _ZERO))
    if gross_losses > _ZERO:
        profit_factor: Decimal | None = gross_wins / gross_losses
    elif gross_wins > _ZERO:
        profit_factor = None
    else:
        profit_factor = _ZERO

    recovery_factor = (
        (net_pnl / max_drawdown) if max_drawdown > _ZERO else (_ZERO if net_pnl <= _ZERO else None)
    )
    expectancy = (net_pnl / Decimal(total_trades)) if total_trades > 0 else _ZERO

    last_time = int(candles[-1]["open_time"]) // 1000
    if equity_curve[-1]["time"] != last_time:
        equity_curve.append({"time": last_time, "equity": round(float(current_equity), 4)})

    result: dict[str, Any] = {
        "total_trades": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate_pct,
        "gross_pnl": gross_pnl,
        "net_pnl": net_pnl,
        "return_pct": return_pct,
        "max_drawdown": max_drawdown,
        "max_drawdown_pct": max_drawdown_pct,
        "profit_factor": profit_factor,
        "recovery_factor": recovery_factor,
        "expectancy": expectancy,
        "sharpe_ratio": sharpe_ratio,
        "sortino_ratio": sortino_ratio,
        "calmar_ratio": calmar_ratio,
        "max_consecutive_losses": max_consecutive_losses,
        "avg_hold_seconds": avg_hold_seconds,
        "exposure_pct": exposure_pct,
        "total_fees_paid": total_fees_paid,
        "window_clamped": window_clamped,
        "effective_window_seconds": effective_window_ms / 1000.0,
        "equity_depleted": equity_depleted,
        "trade_returns": trade_returns,
        "trades": trades,
        "equity_curve": equity_curve,
    }
    if use_detail:
        result["detail_candles_count"] = d_len
        result["detail_coverage_pct"] = (
            round(detail_bars_matched / detail_bars_checked * 100.0, 2)
            if detail_bars_checked > 0
            else 100.0
        )
    return result


def fetch_binance_klines(
    symbol: str,
    interval: str = "5m",
    days: int = 180,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Fetch public historical klines from Binance Mainnet REST API."""
    return fetch_public_klines(
        symbol=symbol,
        interval=interval,
        days=days,
        start_ms=start_ms,
        end_ms=end_ms,
        testnet=False,
        sleep_sec=0.0,
    )


def _emit_json(payload: dict[str, Any], output_path: str | Path | None) -> None:
    text = json.dumps(payload, indent=2)
    if output_path:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    print(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Historical Backtest CLI")
    parser.add_argument("--symbol", default="BTCUSDT", help="Trading symbol (default: BTCUSDT)")
    parser.add_argument("--input", default=None, help="Path to klines JSON or CSV file")
    parser.add_argument("--detail-input", default=None, help="Optional lower-timeframe klines JSON or CSV file")
    parser.add_argument("--htf-input", default=None, help="Optional higher-timeframe klines JSON or CSV file")
    parser.add_argument("--fetch-days", type=int, default=0, help="Fetch N days of public Binance klines")
    parser.add_argument("--use-cache", action="store_true", help="Load klines from local SQLite history cache")
    parser.add_argument("--cache-db", default="data/market_history.db", help="Local SQLite history cache path")
    parser.add_argument("--days", type=int, default=30, help="Days window when loading from cache (default: 30)")
    parser.add_argument("--interval", default="5m", help="Kline interval for --fetch-days/--use-cache (default: 5m)")
    parser.add_argument(
        "--timeframe-detail",
        default=None,
        help="Optional lower-timeframe interval for intra-candle exit simulation (e.g. 1m)",
    )
    parser.add_argument("--slippage-bps", type=float, default=0.0, help="Slippage in bps per side (default: 0)")
    parser.add_argument(
        "--fee-rate",
        type=float,
        default=None,
        help="Fee rate per side as decimal, e.g. 0.001 for 0.1%% (default: risk.estimated_fee_rate_pct / 100)",
    )
    parser.add_argument("--simulate-limit", action="store_true", help="Simulate LIMIT/LIMIT_MAKER entry fills and reprices")
    parser.add_argument("--wfo", type=int, default=0, help="Run true rolling Walk-Forward Optimization across N windows")
    parser.add_argument("--embargo-bars", type=int, default=0, help="Purge/embargo bars around WFO IS/OOS fold boundaries")
    parser.add_argument(
        "--objective",
        choices=("calmar", "sharpe", "net_pnl"),
        default="calmar",
        help="WFO in-sample selection objective (default: calmar)",
    )
    parser.add_argument("--dsr-trials", type=int, default=None, help="Override trial count passed to Deflated Sharpe Ratio")
    parser.add_argument("--output", default=None, help="Optional file path to write JSON report")
    parser.add_argument("--monte-carlo", type=int, default=0, help="Run N Monte Carlo block-bootstrap simulations on trade returns")
    parser.add_argument("--walk-forward", type=int, default=0, help="Split into N disjoint fixed-config windows")
    parser.add_argument("--config", default=None, help="Optional path to config.yaml")
    args = parser.parse_args(argv)

    if args.embargo_bars < 0:
        parser.error("--embargo-bars must be >= 0")
    if args.dsr_trials is not None and args.dsr_trials < 1:
        parser.error("--dsr-trials must be >= 1")

    embargo_ms = 0
    if args.embargo_bars > 0:
        try:
            embargo_ms = int(args.embargo_bars) * interval_to_ms(args.interval)
        except ValueError as exc:
            parser.error(str(exc))

    if args.config:
        config = load_config(args.config)
    elif Path("config/config.yaml").exists():
        config = load_config("config/config.yaml")
    else:
        config = AppConfig(
            exchange=ExchangeConfig(),
            strategy=StrategyConfig(),
            risk=RiskConfig(),
            server=ServerConfig(),
            database=DatabaseConfig(),
        )

    eff_strat = get_effective_strategy(config.strategy, args.symbol)
    mtf_enabled = bool(getattr(eff_strat, "enable_mtf_regime", False))
    mtf_iv = str(getattr(eff_strat, "mtf_kline_interval", "15m") or "15m").strip()
    need_separate_htf = mtf_enabled and mtf_iv != args.interval

    detail_candles: list[dict[str, Any]] | None = None
    htf_candles: list[dict[str, Any]] | None = None
    if args.use_cache:
        import time as _time
        end_ms = int(_time.time() * 1000)
        start_ms = end_ms - max(1, int(args.days)) * 86_400_000
        with HistoricalKlineStore(args.cache_db) as store:
            candles = store.load_klines(args.symbol, args.interval, start_ms=start_ms, end_ms=end_ms)
            if args.timeframe_detail and candles:
                main_ms = interval_to_ms(args.interval)
                detail_candles = store.load_klines(
                    args.symbol,
                    args.timeframe_detail,
                    start_ms=int(candles[0]["open_time"]),
                    end_ms=int(candles[-1]["open_time"]) + main_ms,
                )
            if need_separate_htf and candles:
                htf_ms = interval_to_ms(mtf_iv)
                warmup_ms = max(2, int(getattr(eff_strat, "mtf_ema_period", 50))) * htf_ms
                htf_candles = store.load_klines(
                    args.symbol,
                    mtf_iv,
                    start_ms=int(candles[0]["open_time"]) - warmup_ms,
                    end_ms=int(candles[-1]["open_time"]) + htf_ms,
                )
        if not candles:
            parser.error(f"No cached klines found for {args.symbol} ({args.interval}) in {args.cache_db}; run `main.py download-data` first.")
    elif args.fetch_days > 0:
        if args.timeframe_detail:
            try:
                main_ms = interval_to_ms(args.interval)
                detail_ms = interval_to_ms(args.timeframe_detail)
            except ValueError as exc:
                parser.error(str(exc))
            if detail_ms >= main_ms:
                parser.error(
                    f"--timeframe-detail ({args.timeframe_detail}) must be smaller than --interval ({args.interval})"
                )
        candles = fetch_binance_klines(args.symbol, interval=args.interval, days=args.fetch_days)
        if args.timeframe_detail and candles:
            main_ms = interval_to_ms(args.interval)
            detail_candles = fetch_binance_klines(
                args.symbol,
                interval=args.timeframe_detail,
                start_ms=int(candles[0]["open_time"]),
                end_ms=int(candles[-1]["open_time"]) + main_ms,
            )
        if need_separate_htf and candles:
            htf_ms = interval_to_ms(mtf_iv)
            warmup_ms = max(2, int(getattr(eff_strat, "mtf_ema_period", 50))) * htf_ms
            htf_candles = fetch_binance_klines(
                args.symbol,
                interval=mtf_iv,
                start_ms=int(candles[0]["open_time"]) - warmup_ms,
                end_ms=int(candles[-1]["open_time"]) + htf_ms,
            )
    elif args.input:
        candles = _load_candles(Path(args.input))
        if args.detail_input:
            detail_candles = _load_candles(Path(args.detail_input))
        if args.htf_input:
            htf_candles = _load_candles(Path(args.htf_input))
        elif need_separate_htf and candles:
            htf_ms = interval_to_ms(mtf_iv)
            buckets: dict[int, dict[str, Any]] = {}
            for c in candles:
                o_ms = int(c["open_time"])
                b_start = (o_ms // htf_ms) * htf_ms
                prev = buckets.get(b_start)
                if prev is None:
                    buckets[b_start] = {
                        "open_time": b_start,
                        "close_time": b_start + htf_ms - 1,
                        "open": str(c.get("open", c["close"])),
                        "high": str(c.get("high", c["close"])),
                        "low": str(c.get("low", c["close"])),
                        "close": str(c["close"]),
                        "volume": str(c.get("volume", "0")),
                    }
                else:
                    prev["high"] = str(max(_to_decimal(prev["high"]), _to_decimal(c.get("high", c["close"]))))
                    prev["low"] = str(min(_to_decimal(prev["low"]), _to_decimal(c.get("low", c["close"]))))
                    prev["close"] = str(c["close"])
                    prev["volume"] = str(_to_decimal(prev["volume"]) + _to_decimal(c.get("volume", "0")))
            htf_candles = [buckets[k] for k in sorted(buckets)]
    else:
        parser.error("One of --input, --fetch-days, or --use-cache must be provided")

    slip = Decimal(str(args.slippage_bps))
    fee_override = Decimal(str(args.fee_rate)) if args.fee_rate is not None else None
    sim_grid = bool(getattr(config.risk, "grid_tp_enabled", False))
    sim_limit = bool(args.simulate_limit)
    if args.wfo > 1:
        from strategy.validation import evaluate_validation_gate, run_walk_forward_optimization

        wfo_out = run_walk_forward_optimization(
            candles,
            config,
            n_windows=int(args.wfo),
            objective=args.objective,
            symbol=args.symbol,
            htf_candles=htf_candles,
            detail_candles=detail_candles,
            fee_rate=fee_override,
            slippage_bps=slip,
            simulate_grid_tp=sim_grid,
            simulate_limit_entry=sim_limit,
            monte_carlo_runs=max(100, int(args.monte_carlo or 500)),
            dsr_num_trials=args.dsr_trials,
            embargo_ms=embargo_ms,
        )
        wfo_out["symbol"] = args.symbol
        if args.timeframe_detail:
            wfo_out["timeframe_detail"] = args.timeframe_detail
        wfo_out["validation_gate"] = evaluate_validation_gate(wfo_out)
        _emit_json(wfo_out, args.output)
        return 0

    if args.walk_forward > 1 and len(candles) >= args.walk_forward:
        chunk = len(candles) // args.walk_forward
        main_step_ms = (
            min(
                (int(candles[i]["open_time"]) - int(candles[i - 1]["open_time"]) for i in range(1, len(candles)) if int(candles[i]["open_time"]) > int(candles[i - 1]["open_time"])),
                default=0,
            )
        )
        windows = []
        for i in range(args.walk_forward):
            sub = candles[i * chunk : (i + 1) * chunk if i < args.walk_forward - 1 else len(candles)]
            sub_detail = (
                _slice_detail_candles(
                    detail_candles,
                    int(sub[0]["open_time"]),
                    int(sub[-1]["open_time"]) + max(main_step_ms, 1),
                )
                if detail_candles is not None and sub
                else None
            )
            res = run_backtest(
                sub,
                config,
                fee_rate=fee_override,
                slippage_bps=slip,
                detail_candles=sub_detail,
                symbol=args.symbol,
                htf_candles=htf_candles,
                simulate_grid_tp=sim_grid,
                simulate_limit_entry=sim_limit,
            )
            windows.append({
                "window": i + 1,
                "trades": res["total_trades"],
                "win_rate_pct": str(round(res["win_rate_pct"], 2)),
                "net_pnl": str(round(res["net_pnl"], 4)),
                "max_drawdown": str(round(res["max_drawdown"], 4)),
                "profit_factor": str(round(res["profit_factor"], 3)) if res["profit_factor"] is not None else "inf",
            })
        out_wf: dict[str, Any] = {"symbol": args.symbol, "walk_forward_windows": windows}
        if args.timeframe_detail:
            out_wf["timeframe_detail"] = args.timeframe_detail
        _emit_json(out_wf, args.output)
        return 0

    summary = run_backtest(
        candles,
        config,
        fee_rate=fee_override,
        slippage_bps=slip,
        detail_candles=detail_candles,
        symbol=args.symbol,
        htf_candles=htf_candles,
        simulate_grid_tp=sim_grid,
        simulate_limit_entry=sim_limit,
    )
    serializable = {
        k: (str(v) if isinstance(v, Decimal) else v)
        for k, v in summary.items()
        if k != "trade_returns" and (k not in ("trades", "equity_curve") or (args.fetch_days == 0 and not args.use_cache))
    }
    if args.monte_carlo > 0:
        from strategy.validation import deflated_sharpe_ratio, monte_carlo_bootstrap

        trade_pnls = [float(t["pnl"]) for t in summary.get("trades", [])]
        serializable["monte_carlo"] = monte_carlo_bootstrap(
            trade_pnls,
            initial_capital=float(config.risk.order_quote_usdt),
            n_simulations=int(args.monte_carlo),
        )
        serializable["dsr"] = deflated_sharpe_ratio(summary.get("trade_returns", []), num_trials=1)
    serializable["symbol"] = args.symbol
    if args.timeframe_detail:
        serializable["timeframe_detail"] = args.timeframe_detail
    _emit_json(serializable, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
