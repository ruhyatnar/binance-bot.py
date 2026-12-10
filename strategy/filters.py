from __future__ import annotations

from decimal import Decimal

from strategy.indicators import ema, sma


def check_mtf_regime(
    completed_closes: list[Decimal],
    ema_period: int = 50,
    slope_bars: int = 2,
) -> tuple[bool, str]:
    """Check higher-timeframe regime using only completed closes (no lookahead)."""
    if slope_bars < 1:
        raise ValueError("slope_bars must be >= 1")
    emas = ema(completed_closes, ema_period)
    if len(emas) <= slope_bars:
        return False, "mtf_regime: insufficient completed closes"

    latest_close = completed_closes[-1]
    latest_ema = emas[-1]
    prev_ema = emas[-1 - slope_bars]

    if latest_close <= latest_ema:
        return False, f"mtf_regime: price {latest_close} <= EMA({ema_period}) {latest_ema}"
    if latest_ema <= prev_ema:
        return False, f"mtf_regime: EMA({ema_period}) slope non-positive ({prev_ema} -> {latest_ema})"
    return True, "ok"


def check_chase_guard(
    current_price: Decimal,
    high_24h: Decimal,
    max_near_high_pct: Decimal,
    *,
    allow_breakout: bool = False,
) -> tuple[bool, str]:
    """Block entry if current_price is within max_near_high_pct of 24h high."""
    if max_near_high_pct <= Decimal("0") or high_24h <= Decimal("0"):
        return True, "ok"
    if allow_breakout and current_price >= high_24h:
        return True, "ok"
    distance_pct = ((high_24h - current_price) / high_24h) * Decimal("100")
    if distance_pct < max_near_high_pct:
        return (
            False,
            f"chase_guard: price {current_price} is {distance_pct:.2f}% below 24h high {high_24h} (< {max_near_high_pct}%)",
        )
    return True, "ok"


def check_knife_guard(
    current_price: Decimal,
    recent_high: Decimal,
    max_drop_pct: Decimal,
) -> tuple[bool, str]:
    """Block entry if current_price dropped more than max_drop_pct from recent_high."""
    if max_drop_pct <= Decimal("0") or recent_high <= Decimal("0"):
        return True, "ok"
    drop_pct = ((recent_high - current_price) / recent_high) * Decimal("100")
    if drop_pct > max_drop_pct:
        return (
            False,
            f"knife_guard: price {current_price} dropped {drop_pct:.2f}% from recent high {recent_high} (> {max_drop_pct}%)",
        )
    return True, "ok"


def check_anti_chase_ema_atr(
    close: Decimal,
    ema_value: Decimal,
    atr_value: Decimal,
    max_atr_distance: Decimal = Decimal("2.0"),
) -> tuple[bool, str]:
    """Block entry if close is more than max_atr_distance * ATR above EMA."""
    if max_atr_distance <= Decimal("0") or atr_value <= Decimal("0"):
        return True, "ok"
    distance = close - ema_value
    limit = max_atr_distance * atr_value
    if distance > limit:
        return (
            False,
            f"anti_chase_ema_atr: close-ema {distance} > {max_atr_distance}*ATR ({limit})",
        )
    return True, "ok"


def check_candle_quality(
    open_price: Decimal,
    high: Decimal,
    low: Decimal,
    close: Decimal,
    min_close_strength: Decimal = Decimal("0.5"),
    min_body_ratio: Decimal = Decimal("0.4"),
) -> tuple[bool, str]:
    """Require strong close within bar range and sufficient body-to-range ratio."""
    if high <= low:
        return False, "candle_quality: zero or negative range"
    if close < open_price:
        return False, "candle_quality: bearish candle"
    candle_range = high - low
    close_strength = (close - low) / candle_range
    body_ratio = abs(close - open_price) / candle_range
    if min_close_strength > Decimal("0") and close_strength < min_close_strength:
        return (
            False,
            f"candle_quality: close_strength {close_strength:.3f} < {min_close_strength}",
        )
    if min_body_ratio > Decimal("0") and body_ratio < min_body_ratio:
        return (
            False,
            f"candle_quality: body_ratio {body_ratio:.3f} < {min_body_ratio}",
        )
    return True, "ok"


def check_atr_expansion(
    atr_values: list[Decimal],
    sma_period: int = 50,
    min_ratio: Decimal = Decimal("1.0"),
) -> tuple[bool, str]:
    """Require current ATR to be at least min_ratio * SMA(ATR, sma_period)."""
    if min_ratio <= Decimal("0"):
        return True, "ok"
    atr_smas = sma(atr_values, sma_period)
    if not atr_smas or atr_smas[-1] <= Decimal("0"):
        return False, "atr_expansion: insufficient ATR history"
    ratio = atr_values[-1] / atr_smas[-1]
    if ratio < min_ratio:
        return False, f"atr_expansion: ratio {ratio:.3f} < {min_ratio}"
    return True, "ok"


def check_bar_gap(
    prev_timestamp: float,
    curr_timestamp: float,
    timeframe_seconds: float,
    max_gap_multiplier: float = 1.5,
) -> tuple[bool, str]:
    """Block entry if gap between consecutive bars exceeds max_gap_multiplier * timeframe."""
    if timeframe_seconds <= 0 or max_gap_multiplier <= 0:
        return True, "ok"
    gap = curr_timestamp - prev_timestamp
    if gap <= 0:
        return False, f"bar_gap: non-positive gap ({gap:.1f}s)"
    limit = timeframe_seconds * max_gap_multiplier
    if gap > limit:
        return (
            False,
            f"bar_gap: {gap:.1f}s > {max_gap_multiplier}x TF ({limit:.1f}s)",
        )
    return True, "ok"


def check_fee_to_target(
    target_profit_pct: Decimal,
    round_trip_fee_pct: Decimal,
    max_fee_to_target_pct: Decimal = Decimal("25"),
) -> tuple[bool, str]:
    """Block entry if round-trip fees exceed max_fee_to_target_pct of target profit."""
    if max_fee_to_target_pct <= Decimal("0"):
        return True, "ok"
    if target_profit_pct <= Decimal("0"):
        return False, "fee_to_target: target_profit_pct <= 0"
    ratio_pct = (round_trip_fee_pct / target_profit_pct) * Decimal("100")
    if ratio_pct > max_fee_to_target_pct:
        return (
            False,
            f"fee_to_target: {ratio_pct:.2f}% > {max_fee_to_target_pct}%",
        )
    return True, "ok"
