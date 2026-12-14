from __future__ import annotations

from core.config import RiskConfig
from core.risk_manager import RiskManager
from core.state import SystemState


def test_runtime_status_defaults() -> None:
    rm = RiskManager(RiskConfig(), SystemState())
    status = rm.get_runtime_status(now=1_000_000.0)
    assert status == {
        "loss_streak": 0,
        "max_loss_streak": 0,
        "loss_streak_paused": False,
        "loss_streak_pause_remaining_s": 0.0,
        "daily_entries": 0,
        "max_trades_per_day": 0,
        "max_trades_reached": False,
        "daily_pnl": 0.0,
        "unrealized_pnl": 0.0,
        "effective_daily_pnl": 0.0,
        "daily_max_loss_usdt": 50.0,
        "daily_loss_breaker_active": False,
        "daily_profit_lock_usdt": 0.0,
        "daily_profit_lock_active": False,
        "mtm_equity_usdt": 0.0,
        "cusum": {
            "enabled": True,
            "action": "throttle",
            "status": "NORMAL",
            "stat": 0.0,
            "threshold_h": 4.0,
            "hard_threshold_h": 6.0,
            "slack_k": 0.5,
            "min_trades": 15,
            "trades_observed": 0,
            "multiplier": 1.0,
            "ref_mu": None,
            "ref_sigma": None,
            "last_updated_at": None,
            "last_reset_at": None,
        },
        "active_pair_locks": [],
        "rolling_drawdown_usdt": 0.0,
        "rolling_drawdown_limit_usdt": 0.0,
        "rolling_drawdown_active": False,
        "pair_quarantined": [],
        "active_cooldowns": {},
        "btc_crash_active": False,
        "btc_feed_stale": False,
        "btc_feed_reason": None,
        "in_utc_session": True,
        "circuit_breaker_active": False,
        "active_breakers": [],
    }


def test_runtime_status_active_guards() -> None:
    cfg = RiskConfig(
        max_trades_per_day=5,
        max_loss_streak=2,
        loss_streak_pause_seconds=120,
        symbol_cooldown_seconds=60,
        pair_daily_max_loss_usdt=10.0,
        btc_crash_drop_pct=3.0,
        btc_crash_window_seconds=300,
        btc_crash_stale_seconds=60,
        utc_session_windows=["00:00-23:59"],
    )
    rm = RiskManager(cfg, SystemState())
    base_ts = 1_700_000_000.0

    rm.update_btc_price(100.0, now=base_ts)
    rm.update_btc_price(96.0, now=base_ts + 10.0)

    rm.record_entry("ETHUSDT", now=base_ts)
    rm.record_trade_result("ETHUSDT", -6.0, now=base_ts + 5.0)
    rm.record_trade_result("BTCUSDT", -12.0, now=base_ts + 10.0)

    status = rm.get_runtime_status(now=base_ts + 20.0)
    assert status["loss_streak"] == 2
    assert status["max_loss_streak"] == 2
    assert status["loss_streak_paused"] is True
    assert status["loss_streak_pause_remaining_s"] == 110.0
    assert status["daily_entries"] == 1
    assert status["max_trades_per_day"] == 5
    assert status["max_trades_reached"] is False
    assert status["pair_quarantined"] == ["BTCUSDT"]
    assert status["active_cooldowns"] == {"ETHUSDT": 45.0, "BTCUSDT": 50.0}
    assert status["btc_crash_active"] is True
    assert status["in_utc_session"] is True
    assert status["circuit_breaker_active"] is True
    assert {b["code"] for b in status["active_breakers"]} == {
        "loss_streak_pause",
        "btc_crash_guard",
    }


def test_runtime_status_daily_loss_rolling_dd_and_max_trades_breakers() -> None:
    cfg = RiskConfig(
        daily_max_loss_usdt=1.0,
        rolling_drawdown_limit_usdt=2.0,
        rolling_drawdown_window_trades=50,
        rolling_drawdown_reset_daily=True,
        max_trades_per_day=2,
        symbol_cooldown_seconds=0,
    )
    state = SystemState()
    rm = RiskManager(cfg, state)
    base_ts = 1_700_000_000.0

    state.set_daily_pnl(-2.5)
    rm.record_entry("SOLUSDT", now=base_ts)
    rm.record_entry("XRPUSDT", now=base_ts + 1.0)
    rm.record_trade_result("SOLUSDT", 1.0, now=base_ts + 2.0)
    rm.record_trade_result("XRPUSDT", -2.5, now=base_ts + 3.0)

    status = rm.get_runtime_status(now=base_ts + 4.0)
    assert status["daily_pnl"] == -2.5
    assert status["daily_max_loss_usdt"] == 1.0
    assert status["daily_loss_breaker_active"] is True
    assert status["rolling_drawdown_usdt"] == 2.5
    assert status["rolling_drawdown_limit_usdt"] == 2.0
    assert status["rolling_drawdown_active"] is True
    assert status["max_trades_reached"] is True
    assert status["circuit_breaker_active"] is True

    by_code = {b["code"]: b for b in status["active_breakers"]}
    assert set(by_code) == {
        "daily_loss_circuit_breaker",
        "rolling_drawdown_limit",
        "max_trades_per_day",
    }
    assert by_code["daily_loss_circuit_breaker"]["severity"] == "critical"
    assert "-$2.50" in by_code["daily_loss_circuit_breaker"]["detail"]
    assert by_code["rolling_drawdown_limit"]["severity"] == "critical"
    assert by_code["max_trades_per_day"]["severity"] == "warning"

    # UTC rollover resets daily entries & rolling history; resetting daily_pnl clears breaker
    next_day_ts = base_ts + 86400.0
    state.set_daily_pnl(0.0)
    after = rm.get_runtime_status(now=next_day_ts)
    assert after["daily_loss_breaker_active"] is False
    assert after["rolling_drawdown_active"] is False
    assert after["max_trades_reached"] is False
    assert after["circuit_breaker_active"] is False
    assert after["active_breakers"] == []


def test_runtime_status_btc_feed_unavailable_and_stale_fail_closed() -> None:
    cfg = RiskConfig(
        btc_crash_drop_pct=2.5,
        btc_crash_window_seconds=300,
        btc_crash_stale_seconds=60,
    )
    rm = RiskManager(cfg, SystemState())
    base_ts = 1_700_000_000.0

    st_unavail = rm.get_runtime_status(now=base_ts)
    assert st_unavail["btc_crash_active"] is False
    assert st_unavail["btc_feed_stale"] is True
    assert st_unavail["btc_feed_reason"] == "btc_feed_unavailable"
    assert st_unavail["circuit_breaker_active"] is True
    assert {b["code"] for b in st_unavail["active_breakers"]} == {"btc_feed_unavailable"}

    rm.update_btc_price(60000.0, now=base_ts)
    st_fresh = rm.get_runtime_status(now=base_ts + 10.0)
    assert st_fresh["btc_crash_active"] is False
    assert st_fresh["btc_feed_stale"] is False
    assert st_fresh["btc_feed_reason"] is None
    assert st_fresh["circuit_breaker_active"] is False

    st_stale = rm.get_runtime_status(now=base_ts + 75.0)
    assert st_stale["btc_crash_active"] is False
    assert st_stale["btc_feed_stale"] is True
    assert st_stale["btc_feed_reason"] == "btc_feed_stale"
    assert st_stale["circuit_breaker_active"] is True
    assert {b["code"] for b in st_stale["active_breakers"]} == {"btc_feed_stale"}
