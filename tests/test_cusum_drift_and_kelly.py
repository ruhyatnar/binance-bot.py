"""Tests for CUSUM alpha-decay breaker, MTM/ATR/Vol/Kelly sizing, MTM daily loss, and Hard Readiness Gate."""

from __future__ import annotations

from decimal import Decimal
from datetime import datetime, timezone
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from core.database import DatabaseManager
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.readiness import evaluate_production_readiness
from core.validation_report import strategy_fingerprint
from core.risk_manager import RiskManager
from core.state import SystemState
from strategy.drift_monitor import CusumDriftMonitor


def test_cusum_drift_monitor_transitions_persistence_and_executor_alert(tmp_path: Path) -> None:
    db_path = str(tmp_path / "cusum.db")
    db = DatabaseManager(db_path)
    state = SystemState()
    state.is_running = True
    state.update_balance("USDT", 1000.0)

    cfg = RiskConfig(
        order_quote_usdt=100.0,
        daily_max_loss_usdt=500.0,
        symbol_cooldown_seconds=0,
        max_loss_streak=0,
        rolling_drawdown_limit_usdt=0.0,
        cusum_enabled=True,
        cusum_min_trades=15,
        cusum_slack_k=0.5,
        cusum_threshold_h=4.0,
        cusum_hard_threshold_h=6.0,
        cusum_action="throttle",
    )
    rm = RiskManager(cfg, state, db=db)

    # 1) Normal alternating warm-up stays NORMAL (multiplier == 1.0)
    t0 = 1_700_000_000.0
    for i in range(15):
        pnl = Decimal("1.5") if i % 2 == 0 else Decimal("-0.7")
        tr = rm.record_trade_result("BTCUSDT", pnl, now=t0 + i * 10)
        assert tr is None
    assert rm.cusum_monitor.get_status()["status"] == "NORMAL"
    assert rm.cusum_monitor.get_size_multiplier() == 1.0

    # 2) Consecutive losses push CUSUM S_t >= h (4.0) -> THROTTLED (0.5x)
    transitions = []
    for i in range(10):
        tr = rm.record_trade_result("BTCUSDT", Decimal("-2.0"), now=t0 + 200 + i * 10, notional_usdt=100.0)
        if tr is not None:
            transitions.append(tr["status"])
        if rm.cusum_monitor.get_status()["status"] == "THROTTLED":
            break
    assert "THROTTLED" in transitions
    assert rm.cusum_monitor.get_size_multiplier() == 0.5
    assert rm.calculate_order_quote_usdt(Decimal("100"), Decimal("98"), Decimal("1000")) == Decimal("50.0")
    assert rm.can_open_position("ETHUSDT", now=t0 + 400) == (True, "ok")

    # Persisted across restart
    db.close()
    db2 = DatabaseManager(db_path)
    rm2 = RiskManager(cfg, state, db=db2)
    assert rm2.cusum_monitor.get_status()["status"] == "THROTTLED"
    assert rm2.cusum_monitor.get_size_multiplier() == 0.5

    # 3) Further losses push past hard threshold -> PAUSED -> blocks new entries + fires executor alert
    notifier = MagicMock()
    filters = SymbolFilterCache()
    filters._filters["BTCUSDT"] = SymbolFilters("BTCUSDT", Decimal("0.01"), Decimal("0.0001"), Decimal("0.0001"), Decimal("5"), "BTC", "USDT")
    app_cfg = AppConfig(exchange=ExchangeConfig(symbols=["BTCUSDT"]), strategy=StrategyConfig(), risk=cfg, server=ServerConfig(), database=DatabaseConfig(path=db_path))
    executor = OrderLifecycleManager(app_cfg, MagicMock(), MagicMock(), filters, db2, rm2, state, notifier=notifier)

    for j in range(10):
        executor._record_trade_result("BTCUSDT", Decimal("-2.5"), notional_usdt=100.0)
        if rm2.cusum_monitor.is_paused():
            break

    assert rm2.cusum_monitor.is_paused() is True
    assert rm2.cusum_monitor.get_size_multiplier() == 0.0
    assert rm2.can_open_position("ETHUSDT", now=t0 + 500) == (False, "cusum_alpha_decay_pause")
    assert notifier.notify.called
    assert "CUSUM" in notifier.notify.call_args.args[1]

    # 4) Manual reset restores NORMAL & 1.0x multiplier
    reset_st = rm2.reset_cusum(now=t0 + 600)
    assert reset_st["status"] == "NORMAL"
    assert rm2.cusum_monitor.get_size_multiplier() == 1.0
    assert rm2.can_open_position("ETHUSDT", now=t0 + 605) == (True, "ok")
    db2.close()


def test_mtm_equity_atr_volatility_targeted_and_fractional_kelly_sizing(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "sizing.db"))
    state = SystemState()
    state.update_balance("USDT", 600.0)
    state.set_position("BTCUSDT", {"symbol": "BTCUSDT", "entry_price": 100.0, "quantity": 4.0, "status": "OPEN"})
    state.update_depth("BTCUSDT", [["125.00", "5.0"]], [["125.02", "5.0"]])  # 4 * 125.01 = 500.04 spot -> 1100.04 MTM!

    cfg = RiskConfig(
        order_quote_usdt=50.0,
        sl_mode="atr",
        atr_sl_multiplier=1.5,
        atr_tp_multiplier=3.0,
        sizing_mode="volatility_targeted",
        target_volatility_pct=1.0,
        max_symbol_allocation_pct=50.0,
        kelly_fraction=0.25,
        kelly_min_trades=10,
    )
    rm = RiskManager(cfg, state, db=db)

    # 1) MTM Equity uses SystemState.get_asset_balance("USDT") + live mid_price spot value
    mtm = rm.compute_mtm_equity()
    assert mtm == pytest.approx(1100.04, abs=0.05)

    # 2) ATR bracket computation
    tp, sl = rm.compute_protection_levels(Decimal("100"), atr_value=Decimal("2.0"))
    assert sl == Decimal("97.0")
    assert tp == Decimal("106.0")

    # 3) Volatility-targeted sizing:
    # MTM NAV = 1100.04, target_vol = 1% -> target dollar risk = 11.0004
    # ATR = 2.0 on entry=100 -> vol_pct = 0.02 -> quote = 11.0004 / 0.02 = 550.02 -> capped by 50% of 1100.04 = 550.02 & 0.99*600 = 594
    q_vol = rm.calculate_order_quote_usdt(Decimal("100"), sl, Decimal("600"), atr_value=Decimal("2.0"))
    assert float(q_vol) == pytest.approx(550.02, rel=1e-3)

    # 4) Fractional Kelly:
    # Cold start (< 10 trades) falls back safely to fixed_fractional
    cfg.sizing_mode = "fractional_kelly"
    q_cold = rm.calculate_order_quote_usdt(Decimal("100"), Decimal("98"), Decimal("600"))
    # fixed_fractional: 1% * 1100.04 / 0.02 = 550.02 -> capped at max_symbol_allocation (50%) = 550.02
    assert q_cold > Decimal("0")

    # Seed 12 losing trades -> negative Kelly f* <= 0 -> returns 0!
    for i in range(12):
        pid = db.create_position("ETHUSDT", 100.0, 1.0, 100.0, 98.0, 104.0)
        db.close_position(pid, realized_pnl=-5.0 if i < 9 else 2.0, exit_reason="test")
    assert rm.calculate_order_quote_usdt(Decimal("100"), Decimal("98"), Decimal("600")) == Decimal("0")

    # Seed 30 winning edge trades in fresh DB: 70% WR, avg_win=2.0, avg_loss=1.0 -> b=2.0 -> f* = 0.7 - 0.3/2 = 0.55
    # Applied 0.25x Kelly fraction -> f_eff = 0.55 * 0.25 = 0.1375 -> 1100.04 * 0.1375 = 151.2555 USDT
    db_win = DatabaseManager(str(tmp_path / "kelly_win.db"))
    for i in range(30):
        pid = db_win.create_position("ETHUSDT", 100.0, 1.0, 100.0, 98.0, 104.0)
        db_win.close_position(pid, realized_pnl=2.0 if i < 21 else -1.0, exit_reason="test")
    rm_win = RiskManager(cfg, state, db=db_win)
    q_kelly = rm_win.calculate_order_quote_usdt(Decimal("100"), Decimal("98"), Decimal("600"))
    assert float(q_kelly) == pytest.approx(1100.04 * 0.1375, rel=1e-3)
    db.close()
    db_win.close()


def test_mtm_daily_loss_triggers_on_unrealized_drawdown_while_profit_lock_stays_realized() -> None:
    state = SystemState()
    state.is_running = True
    state.set_daily_pnl(0.0)
    state.set_position("BTCUSDT", {"symbol": "BTCUSDT", "entry_price": 100.0, "quantity": 10.0, "status": "OPEN"})
    # Unrealized PnL = (94.00 - 100.0) * 10 = -60.0 USD < -50.0 limit
    state.update_depth("BTCUSDT", [["93.99", "5.0"]], [["94.01", "5.0"]])

    cfg = RiskConfig(
        daily_max_loss_usdt=50.0,
        daily_profit_lock_usdt=40.0,
        include_unrealized_in_daily_loss=True,
    )
    rm = RiskManager(cfg, state)
    allowed, reason = rm.can_open_position("ETHUSDT")
    assert allowed is False
    assert reason == "daily_loss_circuit_breaker"
    status = rm.get_runtime_status()
    assert status["unrealized_pnl"] == pytest.approx(-60.0)
    assert status["effective_daily_pnl"] == pytest.approx(-60.0)
    assert status["daily_loss_breaker_active"] is True

    # Large unrealized profit (+100) must NOT lock realized daily_profit_lock_usdt (40)
    state.update_depth("BTCUSDT", [["109.99", "5.0"]], [["110.01", "5.0"]])
    allowed2, reason2 = rm.can_open_position("ETHUSDT")
    assert allowed2 is True and reason2 == "ok"
    assert rm.get_runtime_status()["daily_profit_lock_active"] is False


def test_hard_readiness_arming_gate_blocks_live_mainnet_only(tmp_path: Path) -> None:
    shadow_db_path = str(tmp_path / "shadow_soak.db")
    live_db_path = str(tmp_path / "live.db")
    db = DatabaseManager(live_db_path)
    bdir = tmp_path / "backups"
    db.create_backup(backup_dir=bdir)

    state = SystemState()
    state.is_running = True
    filters = SymbolFilterCache()
    filters._filters["BTCUSDT"] = SymbolFilters("BTCUSDT", Decimal("0.01"), Decimal("0.0001"), Decimal("0.0001"), Decimal("5"), "BTC", "USDT")

    # 1) Live Mainnet with Grid TP < $11 -> risk_guards FAIL & BLOCKED (whereas Testnet stays WARN)
    live_bad_cfg = AppConfig(
        exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            paper_trading=False,
            armed_for_live_orders=True,
            order_quote_usdt=9.0,
            grid_tp_enabled=True,
            enforce_readiness_arming_gate=True,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=live_db_path),
        binance_api_key="real-mainnet-key-value",
        binance_api_secret="real-mainnet-secret",
        bot_admin_token="A" * 40,
    )
    rm = RiskManager(live_bad_cfg.risk, state, db=db)
    ws = MagicMock()
    executor = OrderLifecycleManager(live_bad_cfg, ws, MagicMock(), filters, db, rm, state)

    rdy_bad = evaluate_production_readiness(config=live_bad_cfg, state=state, db=db, executor=executor, backup_dir=bdir)
    assert len(rdy_bad["checks"]) == 9
    assert rdy_bad["status"] == "BLOCKED"
    assert rdy_bad["live_arming_allowed"] is False
    # open_position refuses live execution even when armed_for_live_orders=True!
    assert executor.open_position("BTCUSDT", 50000.0) is None
    ws.market_buy.assert_not_called()

    # 2) Live Mainnet with min_shadow_soak_trades=30 when shadow DB has 0 trades -> BLOCKED
    live_soak_cfg = AppConfig(
        exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            paper_trading=False,
            armed_for_live_orders=True,
            order_quote_usdt=25.0,
            grid_tp_enabled=True,
            enforce_readiness_arming_gate=True,
            min_shadow_soak_trades=30,
            shadow_db_path=shadow_db_path,
            enable_exchange_stop_loss=True,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=live_db_path),
        binance_api_key="real-mainnet-key-value",
        binance_api_secret="real-mainnet-secret",
        bot_admin_token="A" * 40,
    )
    rdy_soak_fail = evaluate_production_readiness(config=live_soak_cfg, state=state, db=db, executor=executor, backup_dir=bdir)
    assert rdy_soak_fail["status"] == "BLOCKED"
    assert any(c["id"] == "credentials" and c["status"] == "FAIL" for c in rdy_soak_fail["checks"])

    # Populate 30 closed shadow trades -> readiness passes and allows arming
    sdb = DatabaseManager(shadow_db_path)
    for _ in range(30):
        pid = sdb.create_position(
            "BTCUSDT", 50000.0, 0.001, 50500.0, 49000.0, 52000.0,
            strategy_hash=strategy_fingerprint(live_soak_cfg),
        )
        sdb.close_position(pid, realized_pnl=1.0, exit_reason="take_profit")
    sdb.close()

    report = tmp_path / "validation.json"
    report.write_text(json.dumps({
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fingerprint": strategy_fingerprint(live_soak_cfg),
        "days": 365,
        "passed": True,
        "symbols": {"BTCUSDT": {"gate": {"passed": True}}},
    }))
    rdy_ok = evaluate_production_readiness(
        config=live_soak_cfg, state=state, db=db, executor=executor, backup_dir=bdir, validation_report=report
    )
    assert rdy_ok["status"] != "BLOCKED"
    assert rdy_ok["live_arming_allowed"] is True
    db.close()


def test_cusum_api_reset_and_telegram_rpc(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from core.telegram_rpc import TelegramRpcHandler
    from server.app import create_app

    db = DatabaseManager(str(tmp_path / "cusum_api.db"))
    state = SystemState()
    state.is_running = True
    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(cusum_enabled=True, cusum_min_trades=5),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "cusum_api.db")),
        bot_admin_token="cusum-secret-token",
    )
    rm = RiskManager(cfg.risk, state, db=db)
    executor = MagicMock()
    executor.risk_manager = rm
    for _ in range(10):
        rm.record_trade_result("BTCUSDT", Decimal("-3.0"), notional_usdt=100.0)
    assert rm.cusum_monitor.is_paused() is True

    rpc = TelegramRpcHandler(
        bot_token="12345:TG_SECRET",
        allowed_chat_id="888",
        config=cfg,
        state=state,
        db=db,
        executor=executor,
        risk_manager=rm,
    )
    cusum_msg = rpc.dispatch_command("888", "/cusum", user_id="888")
    assert "CUSUM Drift: PAUSED" in cusum_msg

    app = create_app(config=cfg, state=state, db=db, executor=executor)
    with TestClient(app) as client:
        assert client.post("/api/v1/risk/cusum/reset").status_code == 401
        resp = client.post(
            "/api/v1/risk/cusum/reset",
            headers={"Authorization": "Bearer cusum-secret-token"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "reset"
        assert body["cusum"]["status"] == "NORMAL"
        assert rm.cusum_monitor.is_paused() is False

    # Re-trigger and test Telegram /cusum_reset
    for _ in range(10):
        rm.record_trade_result("BTCUSDT", Decimal("-3.0"), notional_usdt=100.0)
    assert rm.cusum_monitor.is_paused() is True
    rst_msg = rpc.dispatch_command("888", "/cusum_reset", user_id="888")
    assert "CUSUM reset -> NORMAL" in rst_msg
    assert rm.cusum_monitor.is_paused() is False
    db.close()


def test_cusum_hot_switch_to_alert_only_clears_paused_latch() -> None:
    mon = CusumDriftMonitor(
        enabled=True,
        min_trades=5,
        slack_k=0.5,
        threshold_h=2.0,
        hard_threshold_h=3.5,
        action="pause",
    )
    for _ in range(10):
        mon.record_trade(-0.04)
    assert mon.is_paused() is True
    assert mon.get_status()["status"] == "PAUSED"
    assert mon.get_size_multiplier() == 0.0

    # Hot-switching to alert_only MUST clear latch and unblock trading immediately
    mon.sync_config(
        enabled=True,
        min_trades=5,
        slack_k=0.5,
        threshold_h=2.0,
        hard_threshold_h=3.5,
        action="alert_only",
    )
    assert mon.is_paused() is False
    assert mon.get_status()["status"] == "ALERT"
    assert mon.get_size_multiplier() == 1.0

    # Raising threshold above current stat transitions cleanly to NORMAL
    mon.sync_config(
        enabled=True,
        min_trades=5,
        slack_k=0.5,
        threshold_h=999.0,
        hard_threshold_h=1500.0,
        action="alert_only",
    )
    assert mon.is_paused() is False
    assert mon.get_status()["status"] == "NORMAL"


