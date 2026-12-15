"""Unit tests for Task 2.1 RiskManager enhancements."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from core.config import RiskConfig
from core.database import DatabaseManager
from core.risk_manager import RiskManager
from strategy.trade_policy import evaluate_exit


def _make_state() -> MagicMock:
    state = MagicMock()
    state.is_running = True
    state.get_daily_pnl.return_value = 0.0
    state.get_position.return_value = None
    state.get_positions.return_value = {}
    return state


def test_btc_crash_guard_blocks_and_fails_closed_when_unavailable_or_stale() -> None:
    cfg = RiskConfig(
        btc_crash_drop_pct=3.0,
        btc_crash_window_seconds=900,
        btc_crash_stale_seconds=120,
    )
    rm = RiskManager(cfg, _make_state())
    t0 = 1_700_000_000.0

    # No BTC feed yet -> fail-closed while btc_crash_active stays truthful (False)
    allowed, reason = rm.can_open_position("ETHUSDT", now=t0)
    assert allowed is False
    assert reason == "btc_feed_unavailable"
    status_unavail = rm.get_runtime_status(now=t0)
    assert status_unavail["btc_crash_active"] is False
    assert status_unavail["btc_feed_stale"] is True
    assert status_unavail["btc_feed_reason"] == "btc_feed_unavailable"

    # Fresh healthy BTC feed -> allow
    rm.update_btc_price(50000.0, now=t0)
    allowed, reason = rm.can_open_position("ETHUSDT", now=t0 + 10.0)
    assert allowed is True
    assert reason == "ok"
    status_ok = rm.get_runtime_status(now=t0 + 10.0)
    assert status_ok["btc_crash_active"] is False
    assert status_ok["btc_feed_stale"] is False
    assert status_ok["btc_feed_reason"] is None

    # BTC drops 4% within 15m -> block with btc_crash_guard
    rm.update_btc_price(48000.0, now=t0 + 60.0)
    allowed, reason = rm.can_open_position("ETHUSDT", now=t0 + 70.0)
    assert allowed is False
    assert reason == "btc_crash_guard"
    status_crash = rm.get_runtime_status(now=t0 + 70.0)
    assert status_crash["btc_crash_active"] is True
    assert status_crash["btc_feed_stale"] is False

    # Feed becomes stale (> 120s since last update) -> fail-closed with btc_feed_stale
    allowed, reason = rm.can_open_position("ETHUSDT", now=t0 + 200.0)
    assert allowed is False
    assert reason == "btc_feed_stale"
    status_stale = rm.get_runtime_status(now=t0 + 200.0)
    assert status_stale["btc_crash_active"] is False
    assert status_stale["btc_feed_stale"] is True
    assert status_stale["btc_feed_reason"] == "btc_feed_stale"


def test_per_pair_daily_quarantine_persists_and_rolls_over_utc(tmp_path) -> None:
    with DatabaseManager(str(tmp_path / "risk_test.db")) as db:
        cfg = RiskConfig(pair_daily_max_loss_usdt=10.0, symbol_cooldown_seconds=0)
        state = _make_state()
        rm = RiskManager(cfg, state, db=db)

        day1_ts = datetime.now(timezone.utc).replace(hour=14, minute=0, second=0, microsecond=0).timestamp()
        rm.record_trade_result("BTCUSDT", Decimal("-10.5"), now=day1_ts)

        # BTCUSDT is quarantined, ETHUSDT is still allowed
        allowed_btc, reason_btc = rm.can_open_position("BTCUSDT", now=day1_ts + 60)
        allowed_eth, reason_eth = rm.can_open_position("ETHUSDT", now=day1_ts + 60)
        assert allowed_btc is False
        assert reason_btc == "pair_daily_quarantine"
        assert allowed_eth is True
        assert reason_eth == "ok"

        # Survives restart on same UTC day
        rm2 = RiskManager(cfg, state, db=db)
        allowed_btc2, reason_btc2 = rm2.can_open_position("BTCUSDT", now=day1_ts + 120)
        assert allowed_btc2 is False
        assert reason_btc2 == "pair_daily_quarantine"

        # Resets after 00:00 UTC rollover
        day2_ts = day1_ts + 86400.0
        allowed_btc3, reason_btc3 = rm2.can_open_position("BTCUSDT", now=day2_ts)
        assert allowed_btc3 is True
        assert reason_btc3 == "ok"


def test_utc_session_windows_overnight_wrap() -> None:
    cfg = RiskConfig(utc_session_windows=["22:00-02:00"])
    rm = RiskManager(cfg, _make_state())

    in_late = datetime(2026, 1, 10, 23, 30, tzinfo=timezone.utc).timestamp()
    in_early = datetime(2026, 1, 11, 1, 15, tzinfo=timezone.utc).timestamp()
    outside = datetime(2026, 1, 11, 12, 0, tzinfo=timezone.utc).timestamp()

    assert rm.can_open_position("BTCUSDT", now=in_late) == (True, "ok")
    assert rm.can_open_position("BTCUSDT", now=in_early) == (True, "ok")
    assert rm.can_open_position("BTCUSDT", now=outside) == (False, "outside_utc_session_window")

    # Exits remain 24/7 (evaluate_exit is unaffected by session windows)
    decision = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("103"),
        high_water_mark=Decimal("105"),
        sl_price=Decimal("0"),
        tp_price=Decimal("0"),
        trailing_stop_pct=Decimal(str(cfg.trailing_stop_pct)),
    )
    assert decision.should_exit is True
    assert decision.reason == "trailing_stop"


def test_btc_price_history_deque_pruning_and_unbounded_cap() -> None:
    cfg_window = RiskConfig(btc_crash_window_seconds=60)
    rm_window = RiskManager(cfg_window, _make_state())
    rm_window.update_btc_price(50000.0, now=100.0)
    rm_window.update_btc_price(49500.0, now=130.0)
    rm_window.update_btc_price(49000.0, now=170.0)
    assert list(rm_window._btc_price_history) == [(130.0, 49500.0), (170.0, 49000.0)]

    cfg_zero = RiskConfig(btc_crash_window_seconds=0)
    rm_zero = RiskManager(cfg_zero, _make_state())
    for i in range(1050):
        rm_zero.update_btc_price(50000.0 + i, now=1000.0 + i)
    assert len(rm_zero._btc_price_history) == 1000
    assert rm_zero._btc_price_history[0] == (1050.0, 50050.0)



def test_rolling_drawdown_recovers_and_resets_on_utc_rollover() -> None:
    from core.state import SystemState

    # Default Phase 2 behavior: multi-day rolling drawdown (persists across 00:00 UTC)
    cfg = RiskConfig(
        rolling_drawdown_limit_usdt=10.0,
        symbol_cooldown_seconds=0,
        max_loss_streak=0,
        rolling_drawdown_reset_daily=False,
    )
    state = SystemState()
    rm = RiskManager(cfg, state)
    day1 = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc).timestamp()
    day2 = datetime(2026, 1, 11, 0, 5, tzinfo=timezone.utc).timestamp()

    rm.record_trade_result("BTCUSDT", Decimal("-10.0"), now=day1)
    allowed, reason = rm.can_open_position("BTCUSDT", now=day1 + 1)
    assert not allowed and reason == "rolling_drawdown_limit"

    # Recovery brings current drawdown below limit
    rm.record_trade_result("BTCUSDT", Decimal("6.0"), now=day1 + 2)
    allowed, reason = rm.can_open_position("BTCUSDT", now=day1 + 3)
    assert allowed and reason == "ok"

    # Re-trigger drawdown: UTC rollover preserves rolling DD when rolling_drawdown_reset_daily=False
    rm.record_trade_result("BTCUSDT", Decimal("-8.0"), now=day1 + 4)
    allowed, reason = rm.can_open_position("BTCUSDT", now=day1 + 5)
    assert not allowed and reason == "rolling_drawdown_limit"

    allowed, reason = rm.can_open_position("BTCUSDT", now=day2)
    assert not allowed and reason == "rolling_drawdown_limit"
    assert len(rm._rolling_pnl_history) == 3

    # Opt-in daily reset mode clears history at UTC midnight
    cfg_reset = RiskConfig(
        rolling_drawdown_limit_usdt=10.0,
        symbol_cooldown_seconds=0,
        max_loss_streak=0,
        rolling_drawdown_reset_daily=True,
    )
    rm_reset = RiskManager(cfg_reset, state)
    rm_reset.record_trade_result("BTCUSDT", Decimal("-12.0"), now=day1)
    assert rm_reset.can_open_position("BTCUSDT", now=day1 + 1) == (False, "rolling_drawdown_limit")
    assert rm_reset.can_open_position("BTCUSDT", now=day2) == (True, "ok")
    assert rm_reset._rolling_pnl_history == []
