from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal


def ema(values: list[Decimal], period: int) -> list[Decimal]:
    """Compute Exponential Moving Average using pure Decimal."""
    if period <= 0:
        raise ValueError("period must be positive")
    if len(values) < period:
        return []

    k = Decimal("2") / Decimal(period + 1)
    one_minus_k = Decimal("1") - k

    seed = sum(values[:period], Decimal("0")) / Decimal(period)
    result = [seed]
    prev = seed
    for val in values[period:]:
        curr = val * k + prev * one_minus_k
        result.append(curr)
        prev = curr
    return result


def sma(values: list[Decimal], period: int) -> list[Decimal]:
    """Compute Simple Moving Average using pure Decimal."""
    if period <= 0:
        raise ValueError("period must be positive")
    if len(values) < period:
        return []

    window_sum = sum(values[:period], Decimal("0"))
    p_dec = Decimal(period)
    result = [window_sum / p_dec]
    for i in range(period, len(values)):
        window_sum += values[i] - values[i - period]
        result.append(window_sum / p_dec)
    return result


def _compute_rsi(avg_gain: Decimal, avg_loss: Decimal) -> Decimal:
    if avg_loss == Decimal("0"):
        return Decimal("100") if avg_gain > Decimal("0") else Decimal("50")
    if avg_gain == Decimal("0"):
        return Decimal("0")
    rs = avg_gain / avg_loss
    return Decimal("100") - (Decimal("100") / (Decimal("1") + rs))


def wilder_rsi(closes: list[Decimal], period: int = 14) -> list[Decimal]:
    """Compute Wilder's RSI using pure Decimal in a single pass."""
    if period <= 0:
        raise ValueError("period must be positive")
    if len(closes) <= period:
        return []

    zero = Decimal("0")
    p_dec = Decimal(period)
    p_minus_1 = Decimal(period - 1)
    sum_gain = zero
    sum_loss = zero
    avg_gain = zero
    avg_loss = zero
    result: list[Decimal] = []

    for i in range(1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = delta if delta > zero else zero
        loss = -delta if delta < zero else zero
        if i <= period:
            sum_gain += gain
            sum_loss += loss
            if i == period:
                avg_gain = sum_gain / p_dec
                avg_loss = sum_loss / p_dec
                result.append(_compute_rsi(avg_gain, avg_loss))
        else:
            avg_gain = (avg_gain * p_minus_1 + gain) / p_dec
            avg_loss = (avg_loss * p_minus_1 + loss) / p_dec
            result.append(_compute_rsi(avg_gain, avg_loss))
    return result


def atr(
    highs: list[Decimal],
    lows: list[Decimal],
    closes: list[Decimal],
    period: int = 14,
) -> list[Decimal]:
    """Compute Wilder's Average True Range using pure Decimal in a single pass."""
    if period <= 0:
        raise ValueError("period must be positive")
    if not (len(highs) == len(lows) == len(closes)):
        raise ValueError("highs, lows, and closes must have the same length")
    if len(closes) <= period:
        return []

    p_dec = Decimal(period)
    p_minus_1 = Decimal(period - 1)
    sum_tr = Decimal("0")
    curr_atr = Decimal("0")
    result: list[Decimal] = []

    for i in range(1, len(closes)):
        prev_close = closes[i - 1]
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - prev_close),
            abs(lows[i] - prev_close),
        )
        if i <= period:
            sum_tr += tr
            if i == period:
                curr_atr = sum_tr / p_dec
                result.append(curr_atr)
        else:
            curr_atr = (curr_atr * p_minus_1 + tr) / p_dec
            result.append(curr_atr)
    return result


def adx(
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    closes: Sequence[Decimal],
    period: int = 14,
) -> tuple[Decimal, Decimal, Decimal] | None:
    """Compute Wilder's ADX, +DI, and -DI using pure Decimal.

    Returns ``(adx_val, plus_di, minus_di)`` or ``None`` if fewer than
    ``2 * period + 1`` data points are provided.
    """
    if period <= 0:
        raise ValueError("period must be positive")
    if not (len(highs) == len(lows) == len(closes)):
        raise ValueError("highs, lows, and closes must have the same length")
    if len(closes) < 2 * period + 1:
        return None

    zero = Decimal("0")
    hundred = Decimal("100")
    p_dec = Decimal(period)
    p_minus_1 = Decimal(period - 1)

    sum_tr = zero
    sum_plus_dm = zero
    sum_minus_dm = zero
    smooth_tr = zero
    smooth_plus_dm = zero
    smooth_minus_dm = zero

    dx_count = 0
    sum_dx = zero
    curr_adx = zero
    plus_di = zero
    minus_di = zero

    for i in range(1, len(closes)):
        prev_close = closes[i - 1]
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - prev_close),
            abs(lows[i] - prev_close),
        )
        up_move = highs[i] - highs[i - 1]
        down_move = lows[i - 1] - lows[i]
        plus_dm = up_move if (up_move > down_move and up_move > zero) else zero
        minus_dm = down_move if (down_move > up_move and down_move > zero) else zero

        if i < period:
            sum_tr += tr
            sum_plus_dm += plus_dm
            sum_minus_dm += minus_dm
            continue

        if i == period:
            smooth_tr = sum_tr + tr
            smooth_plus_dm = sum_plus_dm + plus_dm
            smooth_minus_dm = sum_minus_dm + minus_dm
        else:
            smooth_tr = smooth_tr - (smooth_tr / p_dec) + tr
            smooth_plus_dm = smooth_plus_dm - (smooth_plus_dm / p_dec) + plus_dm
            smooth_minus_dm = smooth_minus_dm - (smooth_minus_dm / p_dec) + minus_dm

        if smooth_tr > zero:
            plus_di = (hundred * smooth_plus_dm) / smooth_tr
            minus_di = (hundred * smooth_minus_dm) / smooth_tr
        else:
            plus_di = zero
            minus_di = zero

        di_sum = plus_di + minus_di
        dx = (hundred * abs(plus_di - minus_di) / di_sum) if di_sum > zero else zero

        dx_count += 1
        if dx_count < period:
            sum_dx += dx
        elif dx_count == period:
            sum_dx += dx
            curr_adx = sum_dx / p_dec
        else:
            curr_adx = (curr_adx * p_minus_1 + dx) / p_dec

    return (curr_adx, plus_di, minus_di)
