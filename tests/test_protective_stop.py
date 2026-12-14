"""Tests for exchange-side protective stop (STOP_LOSS_LIMIT) and exit re-arm failsafe."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.config import RiskConfig, load_config
from core.database import DatabaseManager
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.state import SystemState


def _make_filters_manager(
    symbol: str = "BTCUSDT",
    tick_size: str = "0.01",
    step_size: str = "0.0001",
    multiplier_down: str = "0.2",
) -> SymbolFilterCache:
    fm = SymbolFilterCache()
    fm._filters[symbol] = SymbolFilters(
        symbol=symbol,
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal(tick_size),
        step_size=Decimal(step_size),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal("10"),
        multiplier_down=Decimal(multiplier_down),
    )
    return fm


def test_clamp_stop_limit_price_respects_percent_price_by_side() -> None:
    fm = _make_filters_manager(tick_size="0.01", multiplier_down="0.2")
    # ref_price = 100.00, min allowed = 100 * 0.2 = 20.00
    clamped = fm.clamp_stop_limit_price("BTCUSDT", Decimal("100.00"), Decimal("10.00"))
    assert clamped == Decimal("20.00")

    # limit_price above min allowed should be preserved (floored to tick_size)
    clamped_ok = fm.clamp_stop_limit_price("BTCUSDT", Decimal("100.00"), Decimal("95.129"))
    assert clamped_ok == Decimal("95.12")


def test_open_position_places_exchange_stop_loss_when_enabled(tmp_path) -> None:
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk.entry_order_type = "MARKET"
    cfg.risk.sizing_mode = "fixed"
    cfg.risk.enable_exchange_stop_loss = True
    cfg.risk.exchange_stop_limit_offset_pct = 0.3
    cfg.risk.stop_loss_pct = 2.0
    cfg.risk.take_profit_pct = 3.0
    cfg.risk.order_quote_usdt = 50.0
    cfg.risk.max_order_notional_usdt = 100.0
    cfg.risk.max_step_dust_pct = 0.0
    cfg.risk.armed_for_live_orders = True

    db = DatabaseManager(str(tmp_path / "test.db"))
    fm = _make_filters_manager()

    ws = MagicMock()
    ws.market_buy.return_value = {
        "orderId": 1001,
        "status": "FILLED",
        "executedQty": "0.0010",
        "cummulativeQuoteQty": "50.00",
        "fills": [{"price": "50000.00", "qty": "0.0010"}],
    }
    ws.stop_loss_limit_sell.return_value = {"orderId": 2002, "status": "NEW"}

    rest = MagicMock()
    risk_manager = MagicMock()
    risk_manager.can_open_position.return_value = (True, "")
    risk_manager.calculate_net_sell_qty.return_value = Decimal("0.0010")
    risk_manager.compute_protection_levels.return_value = (Decimal("51500.00"), Decimal("49000.00"))
    state = SystemState()
    executor = OrderLifecycleManager(cfg, ws, rest, fm, db, risk_manager, state)
    pos = executor.open_position("BTCUSDT", 50000.0)

    assert pos is not None
    ws.stop_loss_limit_sell.assert_called_once()
    assert pos["protective_order_id"] == 2002
    assert any(o.get("orderId") == 2002 and o.get("symbol") == "BTCUSDT" and o.get("type") == "STOP_LOSS_LIMIT" for o in state.get_open_orders())
    db_pos = db.get_open_positions()[0]
    assert db_pos["protective_order_id"] == 2002


def test_software_exit_skips_market_sell_if_protective_order_already_filled(tmp_path) -> None:
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk.enable_exchange_stop_loss = True
    cfg.risk.stop_loss_pct = 2.0
    cfg.risk.take_profit_pct = 3.0

    db = DatabaseManager(str(tmp_path / "test.db"))
    fm = _make_filters_manager()

    ws = MagicMock()
    rest = MagicMock()
    rest.cancel_order.side_effect = RuntimeError("-2011: Unknown order sent.")
    rest.get_order.return_value = {
        "orderId": 2002,
        "status": "FILLED",
        "executedQty": "0.0010",
        "cummulativeQuoteQty": "49.00",
        "price": "49000.00",
    }

    risk_manager = MagicMock()
    state = SystemState()
    executor = OrderLifecycleManager(cfg, ws, rest, fm, db, risk_manager, state)
    pos_id = db.create_position(
        symbol="BTCUSDT",
        entry_price=50000.0,
        quantity=0.001,
        high_water_mark=50000.0,
        stop_loss_price=49000.0,
        take_profit_price=51500.0,
    )
    db.update_position(pos_id, protective_order_id=2002)
    state.set_position(
        "BTCUSDT",
        {
            "id": pos_id,
            "symbol": "BTCUSDT",
            "entry_price": 50000.0,
            "quantity": 0.001,
            "high_water_mark": 50000.0,
            "stop_loss_price": 49000.0,
            "take_profit_price": 51500.0,
            "status": "OPEN",
            "protective_order_id": 2002,
        },
    )

    closed = executor.on_price_tick("BTCUSDT", 48900.0)
    assert closed is not None
    assert closed["order"]["orderId"] == 2002
    ws.market_sell.assert_not_called()
    assert db.get_open_positions() == []


def test_exit_exception_rearms_position_and_clears_in_flight(tmp_path) -> None:
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk.enable_exchange_stop_loss = False

    db = DatabaseManager(str(tmp_path / "test.db"))
    fm = _make_filters_manager()

    ws = MagicMock()
    ws.market_sell.side_effect = RuntimeError("transient network error")
    rest = MagicMock()

    risk_manager = MagicMock()
    state = SystemState()
    executor = OrderLifecycleManager(cfg, ws, rest, fm, db, risk_manager, state)
    pos_id = db.create_position(
        symbol="BTCUSDT",
        entry_price=50000.0,
        quantity=0.001,
        high_water_mark=50000.0,
        stop_loss_price=49000.0,
        take_profit_price=51500.0,
    )
    state.set_position(
        "BTCUSDT",
        {
            "id": pos_id,
            "symbol": "BTCUSDT",
            "entry_price": 50000.0,
            "quantity": 0.001,
            "high_water_mark": 50000.0,
            "stop_loss_price": 49000.0,
            "take_profit_price": 51500.0,
            "status": "OPEN",
        },
    )

    result = executor.on_price_tick("BTCUSDT", 48900.0)
    assert result is None
    assert "BTCUSDT" not in executor._in_flight_symbols
    assert state.get_position("BTCUSDT") is not None
    assert len(db.get_open_positions()) == 1



def test_amend_protective_stop_replaces_when_missing_and_enabled(tmp_path) -> None:
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk.enable_exchange_stop_loss = True
    db = DatabaseManager(str(tmp_path / "amend.db"))
    fm = _make_filters_manager()
    ws = MagicMock()
    ws.stop_loss_limit_sell.return_value = {"orderId": 3003, "status": "NEW"}
    rest = MagicMock()
    risk_manager = MagicMock()
    state = SystemState()
    executor = OrderLifecycleManager(cfg, ws, rest, fm, db, risk_manager, state)

    pos_id = db.create_position("BTCUSDT", 50000.0, 0.001, 50000.0, 49000.0, 51500.0)
    state.set_position(
        "BTCUSDT",
        {
            "id": pos_id,
            "symbol": "BTCUSDT",
            "entry_price": 50000.0,
            "quantity": 0.001,
            "high_water_mark": 50000.0,
            "stop_loss_price": 49500.0,
            "take_profit_price": 51500.0,
            "protective_order_id": None,
            "status": "OPEN",
        },
    )
    executor._amend_protective_stop("BTCUSDT", 49500.0)
    ws.stop_loss_limit_sell.assert_called_once()
    assert state.get_position("BTCUSDT")["protective_order_id"] == 3003
    assert db.get_open_positions()[0]["protective_order_id"] == 3003
    assert any(o.get("orderId") == 3003 for o in state.get_open_orders())


def test_amend_protective_stop_restores_old_sl_and_alerts_when_unprotected(tmp_path) -> None:
    from core.ws_client import WsApiError

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk.enable_exchange_stop_loss = True
    db = DatabaseManager(str(tmp_path / "amend_fallback.db"))
    fm = _make_filters_manager()
    ws = MagicMock()
    rest = MagicMock()
    risk_manager = MagicMock()
    state = SystemState()
    notifier = MagicMock()
    executor = OrderLifecycleManager(cfg, ws, rest, fm, db, risk_manager, state, notifier=notifier)

    pos_id = db.create_position("BTCUSDT", 50000.0, 0.001, 50000.0, 49000.0, 51500.0)
    db.update_position(pos_id, protective_order_id=2002)
    state.set_position(
        "BTCUSDT",
        {
            "id": pos_id,
            "symbol": "BTCUSDT",
            "entry_price": 50000.0,
            "quantity": 0.001,
            "high_water_mark": 50000.0,
            "stop_loss_price": 49000.0,
            "take_profit_price": 51500.0,
            "protective_order_id": 2002,
            "status": "OPEN",
        },
    )

    # Subcase A: atomic cancel_replace succeeds in a single exchange call
    ws.cancel_replace_order.return_value = {
        "cancelResult": "SUCCESS",
        "newOrderResult": "SUCCESS",
        "cancelResponse": {"orderId": 2002, "status": "CANCELED"},
        "newOrderResponse": {"orderId": 3500, "status": "NEW", "side": "SELL", "type": "STOP_LOSS_LIMIT"},
    }
    executor._amend_protective_stop("BTCUSDT", 49400.0, old_sl=49000.0)
    ws.cancel_replace_order.assert_called_once()
    assert state.get_position("BTCUSDT")["protective_order_id"] == 3500
    assert db.get_open_positions()[0]["protective_order_id"] == 3500

    # Subcase B: atomic partial failure (-2021: cancel succeeded, new order failed) -> fallback restore of old_sl succeeds
    ws.cancel_replace_order.side_effect = WsApiError(-2021, "Order cancel-replace partially failed.")
    ws.stop_loss_limit_sell.return_value = {"orderId": 4004, "status": "NEW"}
    executor._amend_protective_stop("BTCUSDT", 49500.0, old_sl=49000.0)
    ws.stop_loss_limit_sell.assert_called_once()
    assert state.get_position("BTCUSDT")["protective_order_id"] == 4004
    assert db.get_open_positions()[0]["protective_order_id"] == 4004

    # Subcase C: atomic partial failure AND fallback restore both fail -> unprotected + CRITICAL alert
    ws.cancel_replace_order.side_effect = WsApiError(-2021, "Order cancel-replace partially failed.")
    ws.stop_loss_limit_sell.side_effect = RuntimeError("err2")
    executor._amend_protective_stop("BTCUSDT", 49600.0, old_sl=49000.0)
    assert state.get_position("BTCUSDT")["protective_order_id"] is None
    assert notifier.notify.called
    assert notifier.notify.call_args.kwargs.get("level") == "CRITICAL"
