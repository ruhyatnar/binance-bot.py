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


def _make_executor(
    tmp_path: Path,
    *,
    symbols: list[str] | None = None,
    sizing_mode: str = "fixed_notional",
    enable_orphan_adoption: bool = True,
) -> tuple[DatabaseManager, SystemState, MagicMock, MagicMock, OrderLifecycleManager, SymbolFilterCache]:
    sym_list = symbols or ["BTCUSDT"]
    db = DatabaseManager(str(tmp_path / "test.db"))
    state = SystemState()
    config = AppConfig(
        exchange=ExchangeConfig(symbols=sym_list),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            sizing_mode=sizing_mode,
            risk_per_trade_pct=Decimal("0.01"),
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
    filters._filters["BTCFDUSD"] = SymbolFilters(
        symbol="BTCFDUSD",
        base_asset="BTC",
        quote_asset="FDUSD",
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
    return db, state, rest_client, ws_client, executor, filters


def test_orphan_adoption_sets_tp_above_entry_and_sl_below_entry(tmp_path: Path) -> None:
    db, state, rest_client, _, executor, _ = _make_executor(tmp_path)
    db.upsert_trade_audit(
        order_id="1001",
        symbol="BTCUSDT",
        side="BUY",
        order_type="MARKET",
        price=50000.0,
        quantity=0.01,
        executed_qty=0.01,
        status="FILLED",
        client_order_id="bot-buy-1001",
    )
    rest_client.get_account.return_value = {
        "balances": [
            {"asset": "BTC", "free": "0.01", "locked": "0.0"},
        ]
    }

    result = executor.reconcile_positions_with_exchange()

    assert result["adopted_orphans"] == 1
    pos = state.get_position("BTCUSDT")
    assert pos is not None
    assert pos["take_profit_price"] > pos["entry_price"] > pos["stop_loss_price"]


def test_open_position_fixed_fractional_reads_balance_usdt(tmp_path: Path) -> None:
    _, state, _, ws_client, executor, _ = _make_executor(
        tmp_path,
        sizing_mode="fixed_fractional",
    )
    state.update_balance("USDT", 10000.0)
    state.update_depth(
        "BTCUSDT",
        bids=[[49999.0, 1.0]],
        asks=[[50000.0, 1.0]],
    )
    ws_client.market_buy.return_value = {
        "orderId": 2001,
        "clientOrderId": "bot-buy-2001",
        "status": "FILLED",
        "type": "MARKET",
        "executedQty": "0.0100",
        "cummulativeQuoteQty": "500.0",
        "fills": [{"price": "50000.0", "qty": "0.0100"}],
    }

    result = executor.open_position("BTCUSDT", Decimal("50000"))

    assert result is not None
    ws_client.market_buy.assert_called_once()


def test_panic_exit_all_marks_and_releases_in_flight_symbols(tmp_path: Path) -> None:
    db, state, rest_client, ws_client, executor, _ = _make_executor(tmp_path)
    db.create_position(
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
            "symbol": "BTCUSDT",
            "entry_price": 50000.0,
            "quantity": 0.01,
            "high_water_mark": 50000.0,
            "stop_loss_price": 49000.0,
            "take_profit_price": 52000.0,
        },
    )
    rest_client.get_open_orders.return_value = []
    rest_client.get_account.return_value = {
        "balances": [{"asset": "BTC", "free": "0.01", "locked": "0.0"}]
    }

    in_flight_during_sell: list[bool] = []

    def _market_sell(symbol: str, qty: str) -> dict:
        in_flight_during_sell.append(symbol in executor._in_flight_symbols)
        return {
            "orderId": 3001,
            "clientOrderId": "panic-sell-3001",
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": qty,
            "cummulativeQuoteQty": "500.0",
        }

    ws_client.market_sell.side_effect = _market_sell

    res = executor.panic_exit_all()

    assert res["closed_positions"] == 1
    assert in_flight_during_sell == [True]
    assert "BTCUSDT" not in executor._in_flight_symbols


def test_reconcile_resolves_non_usdt_base_asset_via_filters(tmp_path: Path) -> None:
    db, state, rest_client, _, executor, _ = _make_executor(
        tmp_path,
        symbols=["BTCFDUSD"],
    )
    db.upsert_trade_audit(
        order_id="4001",
        symbol="BTCFDUSD",
        side="BUY",
        order_type="MARKET",
        price=50000.0,
        quantity=0.01,
        executed_qty=0.01,
        status="FILLED",
        client_order_id="bot-buy-4001",
    )
    rest_client.get_account.return_value = {
        "balances": [
            {"asset": "BTC", "free": "0.01", "locked": "0.0"},
        ]
    }

    result = executor.reconcile_positions_with_exchange()

    assert result["adopted_orphans"] == 1
    assert state.get_position("BTCFDUSD") is not None
