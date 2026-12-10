from decimal import Decimal

from strategy.trade_policy import (
    BracketLevels,
    ExitDecision,
    compute_bracket,
    evaluate_exit,
    ratchet_stop_loss,
)


def test_compute_bracket_exact_decimal() -> None:
    bracket = compute_bracket(
        entry_price=Decimal("100"),
        tp_pct=Decimal("2.5"),
        sl_pct=Decimal("1.5"),
    )
    assert isinstance(bracket, BracketLevels)
    assert bracket.tp_price == Decimal("102.500")
    assert bracket.sl_price == Decimal("98.500")


def test_ratchet_stop_loss_locks_breakeven_plus_fee_buffer() -> None:
    # Entry 100, current SL 98, HWM 102 (+2% >= 1.5% trigger)
    # Breakeven + 0.2% fee buffer => 100.2
    new_sl = ratchet_stop_loss(
        entry_price=Decimal("100"),
        current_sl=Decimal("98"),
        high_water_mark=Decimal("102"),
        breakeven_trigger_pct=Decimal("1.5"),
        breakeven_fee_buffer_pct=Decimal("0.2"),
    )
    assert new_sl == Decimal("100.200")

    # Never ratchets down if current_sl is already higher
    kept_sl = ratchet_stop_loss(
        entry_price=Decimal("100"),
        current_sl=Decimal("101"),
        high_water_mark=Decimal("102"),
        breakeven_trigger_pct=Decimal("1.5"),
        breakeven_fee_buffer_pct=Decimal("0.2"),
    )
    assert kept_sl == Decimal("101")


def test_evaluate_exit_precedence_sl_over_tp_and_time_stop() -> None:
    # Edge case where SL >= current_price AND TP <= current_price AND time_stop expired:
    # stop_loss must win over trailing_stop, take_profit, and time_stop.
    decision = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("99"),
        high_water_mark=Decimal("105"),
        sl_price=Decimal("99.5"),
        tp_price=Decimal("98"),
        trailing_stop_pct=Decimal("2"),
        opened_at_ts=1000.0,
        now_ts=2000.0,
        time_stop_seconds=600,
    )
    assert isinstance(decision, ExitDecision)
    assert decision.should_exit is True
    assert decision.reason == "stop_loss"


def test_evaluate_exit_time_stop_triggers_when_expired() -> None:
    decision = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("100.5"),
        high_water_mark=Decimal("100.5"),
        sl_price=Decimal("98"),
        tp_price=Decimal("105"),
        trailing_stop_pct=Decimal("0"),
        opened_at_ts=1000.0,
        now_ts=1600.0,
        time_stop_seconds=600,
    )
    assert decision.should_exit is True
    assert decision.reason == "time_stop"
    assert decision.updated_hwm == Decimal("100.5")


def test_trailing_stop_inactive_when_not_in_profit() -> None:
    # HWM equals entry_price (breakeven), current_price dropped 3% (above SL 95)
    # Trailing stop 2% must NOT trigger because updated_hwm <= entry_price.
    decision = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("97"),
        high_water_mark=Decimal("100"),
        sl_price=Decimal("95"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
    )
    assert decision.should_exit is False
    assert decision.reason == ""


def test_trailing_tightening_triggers_on_1r_and_rsi_exhaustion() -> None:
    # entry=100, sl=98 -> 1R = 2. HWM=103 (>= 1R profit).
    # Normal trailing 2% -> trigger = 103 * 0.98 = 100.94.
    # Tightened (0.55 * 2% = 1.1%) -> trigger = 103 * 0.989 = 101.867.
    # At current_price=101.5: normal trailing wouldn't trigger, tightened DOES trigger.
    decision_no_tighten = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("98"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("75"),
        prev_rsi=Decimal("72"),  # still rising -> no tighten
    )
    assert decision_no_tighten.should_exit is False

    decision_tightened = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("98"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("75"),  # exhausted & turning down -> tighten
    )
    assert decision_tightened.should_exit is True
    assert decision_tightened.reason == "trailing_stop"


def test_trailing_tightening_works_after_breakeven_sl_ratchet() -> None:
    # SL has already been ratcheted to breakeven+buffer (100.2 > entry 100).
    # Passing initial_sl_price=98 or stop_loss_pct=2 preserves 1R=2 calculation.
    decision_initial_sl = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("100.2"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("75"),
        initial_sl_price=Decimal("98"),
    )
    assert decision_initial_sl.should_exit is True
    assert decision_initial_sl.reason == "trailing_stop"

    decision_sl_pct_fallback = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("100.2"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("75"),
        stop_loss_pct=Decimal("2"),
    )
    assert decision_sl_pct_fallback.should_exit is True
    assert decision_sl_pct_fallback.reason == "trailing_stop"


def test_trailing_tightening_can_be_disabled_via_threshold_or_factor() -> None:
    kwargs = dict(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("98"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("75"),
    )
    # Disabling threshold (= 0) skips tightening -> 101.5 > 100.94 normal trail -> hold
    d_zero = evaluate_exit(**kwargs, rsi_exhaustion_threshold=Decimal("0"))
    assert d_zero.should_exit is False

    # Setting tighten_factor=1.0 preserves full trailing distance -> hold
    d_one = evaluate_exit(**kwargs, tighten_factor=Decimal("1.0"))
    assert d_one.should_exit is False
