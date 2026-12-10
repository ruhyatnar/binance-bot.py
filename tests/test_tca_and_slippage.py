"""Tests for Post-Trade TCA analytics, slippage attribution, and reconciled exit fees."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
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
from core.paper_broker import PaperExecutionBroker, PaperRestProxy
from core.risk_manager import RiskManager
from core.state import SystemState


def _make_config(db_path: str, **risk_overrides) -> AppConfig:
    risk_defaults = dict(
        paper_trading=False,
        armed_for_live_orders=True,
        enable_order_test_preflight=False,
        enable_exchange_stop_loss=False,
        order_quote_usdt=100.0,
        max_order_notional_usdt=500.0,
        take_profit_pct=4.0,
        stop_loss_pct=2.0,
        max_slippage_pct=2.0,
        grid_tp_enabled=False,
    )
    risk_defaults.update(risk_overrides)
    return AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT", "ETHUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(**risk_defaults),
        server=ServerConfig(),
        database=DatabaseConfig(path=db_path),
    )


def _make_filters() -> SymbolFilterCache:
    cache = SymbolFilterCache(rest_client=MagicMock())
    cache._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal("5"),
        base_asset="BTC",
        quote_asset="USDT",
    )
    cache._filters["ETHUSDT"] = SymbolFilters(
        symbol="ETHUSDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("5"),
        base_asset="ETH",
        quote_asset="USDT",
    )
    return cache


def test_legacy_sqlite_migration_preserves_rows_and_coalesce_preserves_tca(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    raw_conn = sqlite3.connect(str(db_file))
    raw_conn.execute(
        """
        CREATE TABLE trade_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT,
            composite_key TEXT UNIQUE,
            client_order_id TEXT,
            symbol TEXT,
            side TEXT,
            order_type TEXT,
            price REAL,
            quantity REAL,
            executed_qty REAL,
            cummulative_quote_qty REAL DEFAULT 0,
            status TEXT,
            timestamp TEXT
        )
        """
    )
    raw_conn.execute(
        """
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT,
            entry_price REAL,
            quantity REAL,
            high_water_mark REAL,
            stop_loss_price REAL,
            take_profit_price REAL,
            status TEXT,
            realized_pnl REAL,
            opened_at TEXT,
            closed_at TEXT
        )
        """
    )
    raw_conn.execute(
        """
        INSERT INTO trade_audit (order_id, composite_key, symbol, side, order_type, price, quantity, executed_qty, status, timestamp)
        VALUES ('10', 'BTCUSDT:10', 'BTCUSDT', 'BUY', 'MARKET', 50000.0, 0.01, 0.01, 'FILLED', '2026-01-01T00:00:00+00:00')
        """
    )
    raw_conn.commit()
    raw_conn.close()

    # Re-opening twice verifies idempotent migration
    db = DatabaseManager(str(db_file))
    db.close()
    db = DatabaseManager(str(db_file))

    rows = db.get_recent_trades(limit=10)
    assert len(rows) == 1
    assert rows[0]["order_id"] == "10"

    # Initial submit sets signal_price, decision_ts_ms, submit_ts_ms, arrival_mid_price, strategy_id
    db.upsert_trade_audit(
        order_id="200",
        symbol="BTCUSDT",
        side="BUY",
        order_type="LIMIT",
        price=50000.0,
        quantity=0.01,
        executed_qty=0.0,
        status="NEW",
        signal_price=50020.0,
        arrival_mid_price=50010.0,
        decision_ts_ms=1_700_000_000_000,
        submit_ts_ms=1_700_000_000_050,
        spread_bps=1.99,
        strategy_id="momentum_v2",
    )
    # Subsequent WS executionReport updates fill_ts_ms/is_maker/fee_usdt without signal_price/decision_ts_ms
    db.upsert_trade_audit(
        order_id="200",
        symbol="BTCUSDT",
        side="BUY",
        order_type="LIMIT",
        price=50000.0,
        quantity=0.01,
        executed_qty=0.01,
        status="FILLED",
        fill_ts_ms=1_700_000_000_250,
        realized_slippage_bps=-2.0,
        is_maker=1,
        fee_usdt=0.5,
        fee_asset="USDT",
    )

    stored = [r for r in db.get_recent_trades(limit=10) if r["order_id"] == "200"][0]
    assert stored["signal_price"] == pytest.approx(50020.0)
    assert stored["arrival_mid_price"] == pytest.approx(50010.0)
    assert stored["decision_ts_ms"] == 1_700_000_000_000
    assert stored["submit_ts_ms"] == 1_700_000_000_050
    assert stored["spread_bps"] == pytest.approx(1.99)
    assert stored["strategy_id"] == "momentum_v2"
    assert stored["fill_ts_ms"] == 1_700_000_000_250
    assert stored["realized_slippage_bps"] == pytest.approx(-2.0)
    assert stored["is_maker"] == 1
    assert stored["fee_usdt"] == pytest.approx(0.5)
    db.close()


def test_signed_slippage_and_tca_summary_with_paper_broker(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "tca_paper.db"))
    state = SystemState()
    books = {
        "BTCUSDT": ([("100.00", "50.0")], [("100.02", "50.0")]),
        "ETHUSDT": ([("100.00", "50.0")], [("100.02", "50.0")]),
    }
    depth_engine = MagicMock()
    depth_engine.get_orderbook.side_effect = lambda sym: books[sym]
    filters = _make_filters()
    cfg = _make_config(
        str(tmp_path / "tca_paper.db"),
        paper_trading=True,
        armed_for_live_orders=False,
        order_quote_usdt=100.0,
    )
    broker = PaperExecutionBroker(
        depth_engine=depth_engine,
        filters=filters,
        state=state,
        db=db,
        config=cfg.risk,
        initial_usdt=1000.0,
        latency_ms=0,
        maker_fee_pct=0.1,
        taker_fee_pct=0.1,
    )
    proxy_rest = PaperRestProxy(MagicMock(), broker)
    risk = RiskManager(cfg.risk, state, db)
    executor = OrderLifecycleManager(cfg, broker, proxy_rest, filters, db, risk, state)

    state.update_depth("BTCUSDT", [["100.00", "50.0"]], [["100.02", "50.0"]])

    # 1) Signed slippage math:
    # BUY fill at 100.05 vs arrival_mid 100.00 -> +5.0 bps (adverse cost)
    buy_adv = executor._compute_tca_fields(
        "BTCUSDT", "BUY", "MARKET", Decimal("100.05"), Decimal("1.0"), arrival_mid_price=Decimal("100.00")
    )
    assert buy_adv["realized_slippage_bps"] == pytest.approx(5.0, abs=1e-4)
    # BUY fill at 99.95 vs arrival_mid 100.00 -> -5.0 bps (price improvement)
    buy_imp = executor._compute_tca_fields(
        "BTCUSDT", "BUY", "LIMIT", Decimal("99.95"), Decimal("1.0"), arrival_mid_price=Decimal("100.00")
    )
    assert buy_imp["realized_slippage_bps"] == pytest.approx(-5.0, abs=1e-4)
    # SELL fill at 99.90 vs arrival_mid 100.00 -> +10.0 bps (adverse cost)
    sell_adv = executor._compute_tca_fields(
        "BTCUSDT", "SELL", "MARKET", Decimal("99.90"), Decimal("1.0"), arrival_mid_price=Decimal("100.00")
    )
    assert sell_adv["realized_slippage_bps"] == pytest.approx(10.0, abs=1e-4)

    # 2) MARKET buy via PaperExecutionBroker -> is_maker == 0, adverse slippage > 0 (crosses spread)
    pos = executor.open_position(
        "BTCUSDT",
        100.01,
        signal_price=100.01,
        decision_ts_ms=int(__import__("time").time() * 1000) - 25,
    )
    assert pos is not None
    # Close via on_price_tick hitting TP (MARKET sell -> is_maker == 0)
    books["BTCUSDT"] = ([("105.00", "50.0")], [("105.02", "50.0")])
    state.update_depth("BTCUSDT", [["105.00", "50.0"]], [["105.02", "50.0"]])
    closed = executor.on_price_tick("BTCUSDT", 105.01)
    assert closed is not None

    # 3) Passive LIMIT BUY via PaperExecutionBroker + on_depth_tick -> is_maker == 1
    cfg.risk.entry_order_type = "LIMIT_MAKER"
    state.update_depth("ETHUSDT", [["100.00", "50.0"]], [["100.02", "50.0"]])
    res_lim = executor.open_position("ETHUSDT", 100.01)
    assert res_lim is None  # resting pending entry
    assert executor.has_pending_entries()
    reports = broker.on_depth_tick("ETHUSDT", [("100.00", "50.0")], [("99.99", "50.0")])
    assert reports and reports[0]["m"] is True
    executor.handle_execution_report(reports[0])
    assert state.get_position("ETHUSDT") is not None

    tca = db.get_tca_summary(limit=100)
    assert tca["sample_orders"] == 3
    assert tca["maker_orders"] == 1
    assert tca["taker_orders"] == 2
    assert tca["maker_fill_rate_pct"] == pytest.approx(33.33, abs=0.05)
    assert tca["total_fees_usdt"] > 0.0
    assert tca["latency_signal_to_fill_p50_ms"] >= 0.0
    assert tca["fee_drag_pct"] > 0.0
    assert {r["symbol"] for r in tca["by_symbol"]} == {"BTCUSDT", "ETHUSDT"}
    assert {r["order_type"] for r in tca["by_order_type"]} == {"MARKET", "LIMIT_MAKER"}
    db.close()


def test_reconcile_positions_fetches_my_trades_for_exit_fee_attribution(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "rec_fee.db"))
    state = SystemState()
    filters = _make_filters()
    cfg = _make_config(str(tmp_path / "rec_fee.db"))
    risk = RiskManager(cfg.risk, state, db)

    rest = MagicMock()
    # Account shows 0 BTC remaining (protective order filled offline)
    rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0", "locked": "0"}]}
    # Binance get_order NEVER includes `fills`!
    rest.get_order.return_value = {
        "orderId": 7771,
        "clientOrderId": "prot-7771",
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "STOP_LOSS_LIMIT",
        "status": "FILLED",
        "price": "51000.00",
        "origQty": "0.01",
        "executedQty": "0.01",
        "cummulativeQuoteQty": "510.00",
        "updateTime": 1_700_000_123_000,
    }
    # get_my_trades supplies the true commission (e.g. 0.51 USDT)
    rest.get_my_trades.return_value = [
        {
            "id": 9001,
            "orderId": 7771,
            "price": "51000.00",
            "qty": "0.01",
            "commission": "0.51",
            "commissionAsset": "USDT",
            "isMaker": False,
            "time": 1_700_000_123_000,
        }
    ]

    pos_id = db.create_position(
        symbol="BTCUSDT",
        entry_price=50000.0,
        quantity=0.01,
        high_water_mark=51500.0,
        stop_loss_price=51000.0,
        take_profit_price=54000.0,
        entry_fee_usdt=0.50,
    )
    db.update_position(pos_id, protective_order_id=7771)

    executor = OrderLifecycleManager(cfg, MagicMock(), rest, filters, db, risk, state)
    executor.restore_state()

    res = executor.reconcile_positions_with_exchange()
    assert res["closed_stale"] == 1
    rest.get_my_trades.assert_called_once_with("BTCUSDT", order_id=7771)

    closed = db.get_closed_positions(limit=5)[0]
    # Gross PnL = (51000 - 50000) * 0.01 = +10.00 USDT
    # Entry fee = 0.50 USDT + Exit fee = 0.51 USDT => Total fee = 1.01, Net PnL = 8.99
    assert closed["exit_reason"] == "protective_stop_reconciled"
    assert closed["fee_usdt"] == pytest.approx(1.01, abs=1e-6)
    assert closed["realized_pnl"] == pytest.approx(8.99, abs=1e-6)

    audits = [r for r in db.get_recent_trades(limit=10) if r["order_id"] == "7771"]
    assert len(audits) == 1
    assert audits[0]["fee_usdt"] == pytest.approx(0.51, abs=1e-6)
    assert audits[0]["fee_asset"] == "USDT"
    assert audits[0]["is_maker"] == 0
    db.close()


def test_tca_api_endpoint_and_telegram_command(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from core.telegram_rpc import TelegramRpcHandler
    from server.app import create_app

    db = DatabaseManager(str(tmp_path / "tca_api.db"))
    state = SystemState()
    cfg = _make_config(str(tmp_path / "tca_api.db"))
    cfg.bot_admin_token = "tca-secret-token"

    db.upsert_trade_audit(
        order_id="101",
        symbol="BTCUSDT",
        side="BUY",
        order_type="LIMIT_MAKER",
        price=50000.0,
        quantity=0.01,
        executed_qty=0.01,
        status="FILLED",
        decision_ts_ms=1000,
        submit_ts_ms=1010,
        fill_ts_ms=1110,
        realized_slippage_bps=-1.5,
        spread_bps=2.0,
        is_maker=1,
        fee_usdt=0.50,
        fee_asset="USDT",
    )
    pid = db.create_position("BTCUSDT", 50000.0, 0.01, 50500.0, 49000.0, 52000.0, entry_fee_usdt=0.50)
    db.close_position(pid, realized_pnl=4.50, fee_usdt=1.00, exit_reason="take_profit")

    app = create_app(config=cfg, state=state, db=db)
    with TestClient(app) as client:
        assert client.get("/api/v1/tca").status_code == 401
        r = client.get("/api/v1/tca?limit=100", headers={"Authorization": "Bearer tca-secret-token"})
        assert r.status_code == 200
        body = r.json()
        assert body["sample_orders"] == 1
        assert body["maker_fill_rate_pct"] == pytest.approx(100.0)
        assert body["mean_slippage_bps"] == pytest.approx(-1.5)
        assert body["latency_signal_to_fill_p50_ms"] == pytest.approx(110.0)

    rpc = TelegramRpcHandler(
        bot_token="12345:TG_SECRET",
        allowed_chat_id="777",
        config=cfg,
        state=state,
        db=db,
    )
    reply = rpc.dispatch_command("777", "/tca", user_id="777")
    assert "TCA (1 filled orders)" in reply
    assert "Maker Rate: 100.0%" in reply
    assert "/tca" in rpc.dispatch_command("777", "/help", user_id="777")
    db.close()

