"""Pure exit & bracket policy functions with exact Decimal arithmetic."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

_HUNDRED = Decimal("100")
_ZERO = Decimal("0")


@dataclass(frozen=True)
class BracketLevels:
    """Take-profit and stop-loss price levels computed from entry price."""

    tp_price: Decimal
    sl_price: Decimal


@dataclass(frozen=True)
class ExitDecision:
    """Result of evaluating exit conditions for an open position."""

    should_exit: bool
    reason: str
    updated_hwm: Decimal
    updated_sl: Decimal
    trigger_price: Optional[Decimal] = None


def compute_bracket(
    entry_price: Decimal,
    tp_pct: Decimal,
    sl_pct: Decimal,
) -> BracketLevels:
    """Compute exact take-profit and stop-loss prices from entry price."""
    tp_price = entry_price * (Decimal("1") + tp_pct / _HUNDRED)
    sl_price = entry_price * (Decimal("1") - sl_pct / _HUNDRED)
    return BracketLevels(tp_price=tp_price, sl_price=sl_price)


def compute_atr_bracket(
    entry_price: Decimal,
    atr_value: Decimal,
    sl_mult: Decimal,
    tp_mult: Decimal,
    *,
    min_sl_pct: Decimal = Decimal("0.3"),
    max_sl_pct: Decimal = Decimal("15.0"),
    min_tp_pct: Decimal = Decimal("0.5"),
    max_tp_pct: Decimal = Decimal("50.0"),
) -> BracketLevels:
    """Compute ATR-normalized TP/SL levels clamped safely between min/max percent bounds."""
    if entry_price <= _ZERO:
        return BracketLevels(tp_price=_ZERO, sl_price=_ZERO)
    eff_atr = max(_ZERO, atr_value)
    sl_dist = min(
        entry_price * max_sl_pct / _HUNDRED,
        max(entry_price * min_sl_pct / _HUNDRED, eff_atr * sl_mult),
    )
    tp_dist = min(
        entry_price * max_tp_pct / _HUNDRED,
        max(entry_price * min_tp_pct / _HUNDRED, eff_atr * tp_mult),
    )
    return BracketLevels(tp_price=entry_price + tp_dist, sl_price=entry_price - sl_dist)


def ratchet_stop_loss(
    entry_price: Decimal,
    current_sl: Decimal,
    high_water_mark: Decimal,
    breakeven_trigger_pct: Decimal,
    breakeven_fee_buffer_pct: Decimal,
) -> Decimal:
    """Ratchet stop-loss up to breakeven + fee buffer once HWM reaches trigger.

    Never lowers an existing stop-loss.
    """
    if breakeven_trigger_pct <= _ZERO or entry_price <= _ZERO:
        return current_sl

    trigger_price = entry_price * (Decimal("1") + breakeven_trigger_pct / _HUNDRED)
    if high_water_mark < trigger_price:
        return current_sl

    breakeven_sl = entry_price * (Decimal("1") + breakeven_fee_buffer_pct / _HUNDRED)
    return max(current_sl, breakeven_sl)


def evaluate_exit(
    entry_price: Decimal,
    current_price: Decimal,
    high_water_mark: Decimal,
    sl_price: Decimal,
    tp_price: Decimal,
    trailing_stop_pct: Decimal,
    breakeven_trigger_pct: Decimal = Decimal("0"),
    breakeven_fee_buffer_pct: Decimal = Decimal("0.2"),
    opened_at_ts: Optional[float] = None,
    now_ts: Optional[float] = None,
    time_stop_seconds: int = 0,
    rsi: Optional[Decimal] = None,
    prev_rsi: Optional[Decimal] = None,
    rsi_exhaustion_threshold: Decimal = Decimal("70"),
    tighten_factor: Decimal = Decimal("0.55"),
    initial_sl_price: Optional[Decimal] = None,
    stop_loss_pct: Optional[Decimal] = None,
    trailing_activation_pct: Decimal = Decimal("0"),
    trailing_amend_step_pct: Decimal = Decimal("0"),
) -> ExitDecision:
    """Evaluate exit conditions in strict precedence order.

    Precedence: stop_loss -> trailing_stop -> take_profit -> time_stop.
    """
    updated_hwm = max(high_water_mark, current_price)
    updated_sl = ratchet_stop_loss(
        entry_price=entry_price,
        current_sl=sl_price,
        high_water_mark=updated_hwm,
        breakeven_trigger_pct=breakeven_trigger_pct,
        breakeven_fee_buffer_pct=breakeven_fee_buffer_pct,
    )

    trailing_activated = (
        updated_hwm >= entry_price * (Decimal("1") + trailing_activation_pct / _HUNDRED)
        if trailing_activation_pct > _ZERO and entry_price > _ZERO
        else updated_hwm > entry_price
    )

    if updated_sl > _ZERO and current_price <= updated_sl:
        breakeven_sl_ref = (
            entry_price * (Decimal("1") + breakeven_fee_buffer_pct / _HUNDRED)
            if (breakeven_trigger_pct > _ZERO and entry_price > _ZERO)
            else _ZERO
        )
        if initial_sl_price is not None and initial_sl_price > _ZERO:
            initial_floor_ref = initial_sl_price
        elif stop_loss_pct is not None and stop_loss_pct > _ZERO and entry_price > _ZERO:
            initial_floor_ref = entry_price * (Decimal("1") - stop_loss_pct / _HUNDRED)
        else:
            initial_floor_ref = entry_price
        hit_reason = (
            "trailing_stop"
            if (
                trailing_stop_pct > _ZERO
                and trailing_activated
                and updated_sl > initial_floor_ref
                and updated_sl > breakeven_sl_ref
            )
            else "stop_loss"
        )
        return ExitDecision(
            should_exit=True,
            reason=hit_reason,
            updated_hwm=updated_hwm,
            updated_sl=updated_sl,
            trigger_price=updated_sl,
        )

    if trailing_stop_pct > _ZERO and updated_hwm > _ZERO and trailing_activated:
        effective_trailing_pct = trailing_stop_pct
        effective_initial_sl = initial_sl_price if initial_sl_price is not None else sl_price
        if effective_initial_sl > _ZERO and entry_price > effective_initial_sl:
            risk_per_unit = entry_price - effective_initial_sl
        elif stop_loss_pct is not None and stop_loss_pct > _ZERO and entry_price > _ZERO:
            risk_per_unit = entry_price * (stop_loss_pct / _HUNDRED)
        else:
            risk_per_unit = _ZERO
        in_one_r_profit = risk_per_unit > _ZERO and (updated_hwm - entry_price) >= risk_per_unit
        rsi_exhausted_turning_down = (
            rsi_exhaustion_threshold > _ZERO
            and rsi is not None
            and prev_rsi is not None
            and prev_rsi >= rsi_exhaustion_threshold
            and rsi < prev_rsi
        )
        rsi_tightened = (
            in_one_r_profit
            and rsi_exhausted_turning_down
            and _ZERO < tighten_factor < Decimal("1")
        )
        if rsi_tightened:
            effective_trailing_pct = trailing_stop_pct * tighten_factor

        trailing_trigger = updated_hwm * (Decimal("1") - effective_trailing_pct / _HUNDRED)
        if current_price <= trailing_trigger:
            if rsi_tightened and trailing_amend_step_pct == _ZERO and trailing_trigger > updated_sl:
                updated_sl = trailing_trigger
            return ExitDecision(
                should_exit=True,
                reason="trailing_stop",
                updated_hwm=updated_hwm,
                updated_sl=updated_sl,
                trigger_price=trailing_trigger,
            )
        if trailing_amend_step_pct > _ZERO:
            if trailing_trigger > updated_sl:
                step_pct = (
                    ((trailing_trigger - updated_sl) / updated_sl) * _HUNDRED
                    if updated_sl > _ZERO
                    else _HUNDRED
                )
                if step_pct >= trailing_amend_step_pct:
                    updated_sl = trailing_trigger
        elif rsi_tightened and trailing_trigger > updated_sl:
            updated_sl = trailing_trigger

    if tp_price > _ZERO and current_price >= tp_price:
        return ExitDecision(
            should_exit=True,
            reason="take_profit",
            updated_hwm=updated_hwm,
            updated_sl=updated_sl,
            trigger_price=tp_price,
        )

    if (
        time_stop_seconds > 0
        and opened_at_ts is not None
        and now_ts is not None
        and (now_ts - opened_at_ts) >= time_stop_seconds
    ):
        return ExitDecision(
            should_exit=True,
            reason="time_stop",
            updated_hwm=updated_hwm,
            updated_sl=updated_sl,
            trigger_price=current_price,
        )

    return ExitDecision(
        should_exit=False,
        reason="",
        updated_hwm=updated_hwm,
        updated_sl=updated_sl,
    )


@dataclass(frozen=True)
class GridTpStep:
    """Single partial take-profit rung."""

    target_pct: Decimal
    sell_share_pct: Decimal


@dataclass(frozen=True)
class GridTpDecision:
    """Outcome of evaluating multi-step Grid Take-Profit on an open position."""

    should_sell: bool
    step_index: int
    sell_qty: Decimal
    is_final_exit: bool
    reason: str
    target_price: Optional[Decimal] = None


def evaluate_grid_take_profit(
    *,
    entry_price: Decimal,
    current_price: Decimal,
    initial_qty: Decimal,
    remaining_qty: Decimal,
    steps: list[GridTpStep],
    executed_steps: list[int] | tuple[int, ...],
    min_notional: Decimal = Decimal("5.0"),
    fee_rate_pct: Decimal = Decimal("0.1"),
    dust_merge_multiplier: Decimal = Decimal("1.10"),
) -> GridTpDecision:
    """Evaluate Multi-Step Grid Take-Profit with MIN_NOTIONAL upsize & dust-merge guard."""
    if (
        entry_price <= _ZERO
        or current_price <= _ZERO
        or remaining_qty <= _ZERO
        or initial_qty <= _ZERO
        or not steps
    ):
        return GridTpDecision(False, -1, _ZERO, False, "")

    done = {int(s) for s in executed_steps}
    next_idx = -1
    next_step: Optional[GridTpStep] = None
    for idx, step in enumerate(steps):
        if idx not in done:
            next_idx = idx
            next_step = step
            break

    if next_idx < 0 or next_step is None:
        return GridTpDecision(False, -1, _ZERO, False, "")

    round_trip_fee_pct = max(_ZERO, fee_rate_pct) * Decimal("2")
    gross_gain_pct = ((current_price - entry_price) / entry_price) * _HUNDRED
    net_gain_pct = gross_gain_pct - round_trip_fee_pct
    if net_gain_pct < next_step.target_pct:
        return GridTpDecision(False, -1, _ZERO, False, "")

    target_price = entry_price * (Decimal("1") + (next_step.target_pct + round_trip_fee_pct) / _HUNDRED)

    raw_slice = initial_qty * (next_step.sell_share_pct / _HUNDRED)
    slice_qty = min(remaining_qty, max(_ZERO, raw_slice))

    if min_notional > _ZERO and (slice_qty * current_price) < min_notional:
        upsized = (min_notional * Decimal("1.02")) / current_price
        slice_qty = min(remaining_qty, upsized)

    rem_after = remaining_qty - slice_qty
    min_rem_notional = max(_ZERO, min_notional) * max(Decimal("1.0"), dust_merge_multiplier)
    is_last_step = all((i == next_idx or i in done) for i in range(len(steps)))

    if (
        is_last_step
        or slice_qty >= remaining_qty
        or rem_after <= _ZERO
        or (min_rem_notional > _ZERO and (rem_after * current_price) < min_rem_notional)
    ):
        return GridTpDecision(
            should_sell=True,
            step_index=next_idx,
            sell_qty=remaining_qty,
            is_final_exit=True,
            reason=f"grid_tp_{next_idx + 1}_final",
            target_price=target_price,
        )

    return GridTpDecision(
        should_sell=True,
        step_index=next_idx,
        sell_qty=slice_qty,
        is_final_exit=False,
        reason=f"grid_tp_{next_idx + 1}",
        target_price=target_price,
    )
