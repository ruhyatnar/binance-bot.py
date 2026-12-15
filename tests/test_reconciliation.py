from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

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
from core.risk_manager import RiskManager
from core.state import SystemState


def _make_setup(tmp_path: Path, *, enable_orphan_adoption: bool = True):
    db = DatabaseManager(str(tmp_path / "test.db"))
    state = SystemState()
    config = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            enable_orphan_adoption=enable_orphan_adoption,
            orphan_adopt_window_hours=24,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "test.db")),
    )
    filters = SymbolFilterCache()
    filters._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal("10"),
    )
    risk_manager = RiskManager(config.risk, state)
    rest_client = MagicMock()
    ws_client = MagicMock()
    executor = OrderLifecycleManager(
        config=config,
        ws_client=ws_client,
        rest_client=rest_client,
        filters=filters,
        db=db,
        risk_manager=risk_manager,
        state=state,
    )
    return db, state, rest_client, executor


def test_reconcile_closes_db_position_when_exchange_balance_below_min_qty(tmp_path: Path) -> None:
    db, state, rest_client, executor = _make_setup(tmp_path, enable_orphan_adoption=False)
    with db:
        pos_id = db.create_position(
            symbol="BTCUSDT",
            entry_price=50000.0,
            quantity=0.01,
            high_water_mark=50000.0,
            stop_loss_price=49000.0,
            take_profit_price=52000.0,
        )
        state.set_position(
            "BTCUSDT",
            {
                "id": pos_id,
                "symbol": "BTCUSDT",
                "side": "BUY",
                "qty": 0.01,
                "entry_price": 50000.0,
                "stop_loss": 49000.0,
                "take_profit": 52000.0,
                "highest_price": 50000.0,
                "status": "OPEN",
            },
        )

        rest_client.get_account.return_value = {
            "balances": [
                {"asset": "BTC", "free": "0.00005", "locked": "0.0"},
                {"asset": "USDT", "free": "1000.0", "locked": "0.0"},
            ]
        }

        summary = executor.reconcile_positions_with_exchange()

        assert summary["closed_stale"] == 1
        assert db.get_open_positions() == []
        assert state.get_position("BTCUSDT") is None


def test_reconcile_adopts_orphan_only_with_recent_bot_buy_proof(tmp_path: Path) -> None:
    db, state, rest_client, executor = _make_setup(tmp_path, enable_orphan_adoption=True)
    with db:
        now_iso = datetime.now(timezone.utc).isoformat()
        db.upsert_trade_audit(
            order_id="1001",
            client_order_id="bot-buy-1001",
            symbol="BTCUSDT",
            side="BUY",
            order_type="MARKET",
            status="FILLED",
            quantity=0.01,
            executed_qty=0.01,
            price=50000.0,
            timestamp=now_iso,
        )

        rest_client.get_account.return_value = {
            "balances": [
                {"asset": "BTC", "free": "0.00999", "locked": "0.0"},
                {"asset": "USDT", "free": "500.0", "locked": "0.0"},
            ]
        }

        summary = executor.reconcile_positions_with_exchange()

        assert summary["adopted_orphans"] == 1
        assert summary["ignored_manual"] == 0
        open_positions = db.get_open_positions()
        assert len(open_positions) == 1
        assert open_positions[0]["symbol"] == "BTCUSDT"
        assert state.get_position("BTCUSDT") is not None
        pos = state.get_position("BTCUSDT")
        assert pos is not None
        assert "quantity" in pos
        assert "high_water_mark" in pos
        assert "stop_loss_price" in pos
        assert "take_profit_price" in pos
        assert pos["status"] == "OPEN"
        executor.on_price_tick("BTCUSDT", 50100.0)


def test_reconcile_ignores_manual_deposit_without_bot_buy_proof(tmp_path: Path) -> None:
    db, state, rest_client, executor = _make_setup(tmp_path, enable_orphan_adoption=True)
    with db:
        rest_client.get_account.return_value = {
            "balances": [
                {"asset": "BTC", "free": "0.05", "locked": "0.0"},
                {"asset": "USDT", "free": "500.0", "locked": "0.0"},
            ]
        }

        summary = executor.reconcile_positions_with_exchange()

        assert summary["adopted_orphans"] == 0
        assert summary["ignored_manual"] == 1
        assert db.get_open_positions() == []
        assert state.get_position("BTCUSDT") is None


def test_reconcile_adopts_orphan_computes_entry_price_from_cummulative_quote_qty(tmp_path: Path) -> None:
    db, state, rest_client, executor = _make_setup(tmp_path, enable_orphan_adoption=True)
    with db:
        now_iso = datetime.now(timezone.utc).isoformat()
        db.upsert_trade_audit(
            order_id="1002",
            client_order_id="bot-buy-1002",
            symbol="BTCUSDT",
            side="BUY",
            order_type="MARKET",
            status="FILLED",
            quantity=0.01,
            executed_qty=0.01,
            price=0.0,
            cummulative_quote_qty=500.0,
            timestamp=now_iso,
        )

        rest_client.get_account.return_value = {
            "balances": [
                {"asset": "BTC", "free": "0.01", "locked": "0.0"},
                {"asset": "USDT", "free": "500.0", "locked": "0.0"},
            ]
        }

        summary = executor.reconcile_positions_with_exchange()

        assert summary["adopted_orphans"] == 1
        open_positions = db.get_open_positions()
        assert len(open_positions) == 1
        assert open_positions[0]["entry_price"] == 50000.0
        pos = state.get_position("BTCUSDT")
        assert pos is not None
        assert pos["entry_price"] == 50000.0


def test_reconcile_records_pnl_when_protective_stop_filled(tmp_path) -> None:
    db, state, rest, executor = _make_setup(tmp_path, enable_orphan_adoption=False)
    with db:
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.0", "locked": "0.0"}]}
        rest.get_order.return_value = {
            "orderId": 777,
            "status": "FILLED",
            "executedQty": "0.001",
            "cummulativeQuoteQty": "49.0",
            "fills": [{"price": "49000.0", "qty": "0.001", "commission": "0.05", "commissionAsset": "USDT"}],
        }

        pos_id = db.create_position(
            symbol="BTCUSDT",
            entry_price=50000.0,
            quantity=0.001,
            high_water_mark=50000.0,
            stop_loss_price=49000.0,
            take_profit_price=51500.0,
            entry_fee_usdt=0.05,
        )
        db.update_position(pos_id, protective_order_id=777)
        executor.restore_state()

        summary = executor.reconcile_positions_with_exchange()
        assert summary["closed_stale"] == 1
        assert state.get_position("BTCUSDT") is None
        assert abs(state.get_daily_pnl() - (-1.10)) < 1e-6


def test_reconcile_keeps_non_usdt_position_using_filter_base_asset(tmp_path) -> None:
    from decimal import Decimal
    from core.filters import SymbolFilters

    db, state, rest, executor = _make_setup(tmp_path, enable_orphan_adoption=False)
    with db:
        executor.filters._filters["BTCFDUSD"] = SymbolFilters(
            symbol="BTCFDUSD",
            base_asset="BTC",
            quote_asset="FDUSD",
            tick_size=Decimal("0.01"),
            step_size=Decimal("0.0001"),
            min_qty=Decimal("0.0001"),
            min_notional=Decimal("10"),
        )
        pos_id = db.create_position(
            symbol="BTCFDUSD",
            entry_price=50000.0,
            quantity=0.01,
            high_water_mark=50000.0,
            stop_loss_price=49000.0,
            take_profit_price=51500.0,
        )
        state.set_position(
            "BTCFDUSD",
            {
                "id": pos_id,
                "symbol": "BTCFDUSD",
                "entry_price": 50000.0,
                "quantity": 0.01,
                "high_water_mark": 50000.0,
                "stop_loss_price": 49000.0,
                "take_profit_price": 51500.0,
                "status": "OPEN",
            },
        )
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.01", "locked": "0.0"}]}

        summary = executor.reconcile_positions_with_exchange()
        assert summary["closed_stale"] == 0
        assert len(db.get_open_positions()) == 1
        assert state.get_position("BTCFDUSD") is not None
