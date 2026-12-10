"""Unit tests for persisted risk state, fixed-fractional sizing, and rolling drawdown breaker."""
from __future__ import annotations

import time
from types import SimpleNamespace
from decimal import Decimal

import pytest

from core.config import RiskConfig
from core.database import DatabaseManager
from core.risk_manager import RiskManager


def _running_state() -> SimpleNamespace:
    return SimpleNamespace(
        is_running=True,
        active_positions={},
        get_daily_pnl=lambda: 0.0,
        get_position=lambda s: None,
        get_positions=lambda: {},
    )


def test_cooldown_and_loss_streak_survive_restart(tmp_path):
    db_path = tmp_path / "risk_persist.db"
    db1 = DatabaseManager(str(db_path))
    state1 = _running_state()
    config = RiskConfig(
        symbol_cooldown_seconds=300,
        max_loss_streak=2,
        loss_streak_pause_seconds=3600,
    )
    rm1 = RiskManager(config, state1, db=db1)

    now = time.time()
    rm1.record_entry("BTCUSDT", now=now)
    rm1.record_trade_result("BTCUSDT", Decimal("-5"), now=now + 1)
    rm1.record_trade_result("ETHUSDT", Decimal("-5"), now=now + 2)
    db1.close()

    # Simulate restart with a fresh DatabaseManager and RiskManager
    db2 = DatabaseManager(str(db_path))
    state2 = _running_state()
    rm2 = RiskManager(config, state2, db=db2)

    allowed_btc, reason_btc = rm2.can_open_position("BTCUSDT", now=now + 10)
    assert not allowed_btc
    assert reason_btc in ("cooldown", "loss_streak_pause")

    # Even a different symbol should be blocked by loss_streak_pause
    allowed_sol, reason_sol = rm2.can_open_position("SOLUSDT", now=now + 10)
    assert not allowed_sol
    assert reason_sol == "loss_streak_pause"
    db2.close()


def test_fixed_fractional_sizing_respects_risk_and_allocation_cap():
    config = RiskConfig(
        order_quote_usdt=50.0,
        sizing_mode="fixed_fractional",
        risk_per_trade_pct=1.0,
        max_symbol_allocation_pct=25.0,
    )
    rm = RiskManager(config, _running_state())

    # 1% of 1000 = 10 USDT risk; 2% stop distance -> 10 / 0.02 = 500 USDT
    # Clamped by 25% max_symbol_allocation_pct = 250 USDT
    quote = rm.calculate_order_quote_usdt(
        entry_price=Decimal("100"),
        stop_price=Decimal("98"),
        available_usdt=Decimal("1000"),
    )
    assert quote == Decimal("250")

    # Wider stop (10%): 10 / 0.10 = 100 USDT (< 250 cap)
    quote_wide = rm.calculate_order_quote_usdt(
        entry_price=Decimal("100"),
        stop_price=Decimal("90"),
        available_usdt=Decimal("1000"),
    )
    assert quote_wide == Decimal("100")


def test_rolling_drawdown_breaker_blocks_new_entries(tmp_path):
    db_path = tmp_path / "dd_breaker.db"
    db = DatabaseManager(str(db_path))
    config = RiskConfig(rolling_drawdown_limit_usdt=20.0)
    rm = RiskManager(config, _running_state(), db=db)

    now = time.time()
    rm.record_trade_result("BTCUSDT", Decimal("-12"), now=now)
    rm.record_trade_result("ETHUSDT", Decimal("-10"), now=now + 1)

    allowed, reason = rm.can_open_position("SOLUSDT", now=now + 2)
    assert not allowed
    assert reason == "rolling_drawdown_limit"
    db.close()


def test_rolling_drawdown_respects_custom_window_trades(tmp_path):
    db = DatabaseManager(str(tmp_path / "dd_window.db"))
    config = RiskConfig(rolling_drawdown_limit_usdt=20.0, rolling_drawdown_window_trades=3)
    rm = RiskManager(config, _running_state(), db=db)

    now = time.time()
    rm.record_trade_result("BTCUSDT", Decimal("-15"), now=now)
    # 3 subsequent winning/small-loss trades evict the initial -15 from window of 3
    rm.record_trade_result("ETHUSDT", Decimal("5"), now=now + 1)
    rm.record_trade_result("SOLUSDT", Decimal("5"), now=now + 2)
    rm.record_trade_result("XRPUSDT", Decimal("-10"), now=now + 3)

    assert len(rm._rolling_pnl_history) == 3
    allowed, _ = rm.can_open_position("DOGEUSDT", now=now + 4)
    assert allowed
    db.close()
