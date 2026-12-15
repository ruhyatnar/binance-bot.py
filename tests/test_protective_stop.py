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

    with DatabaseManager(str(tmp_path / "test.db")) as db:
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

    with DatabaseManager(str(tmp_path / "test.db")) as db:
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

    with DatabaseManager(str(tmp_path / "test.db")) as db:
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
    with DatabaseManager(str(tmp_path / "amend.db")) as db:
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
    with DatabaseManager(str(tmp_path / "amend_fallback.db")) as db:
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
        ws.cancel_replace_order.side_effect = WsApiError(
            -2021,
            "Order cancel-replace partially failed.",
            data={"cancelResult": "SUCCESS", "newOrderResult": "FAILURE"},
        )
        ws.stop_loss_limit_sell.return_value = {"orderId": 4004, "status": "NEW"}
        executor._amend_protective_stop("BTCUSDT", 49500.0, old_sl=49000.0)
        ws.stop_loss_limit_sell.assert_called_once()
        assert state.get_position("BTCUSDT")["protective_order_id"] == 4004
        assert db.get_open_positions()[0]["protective_order_id"] == 4004

        # Subcase C: atomic partial failure AND fallback restore both fail -> unprotected + CRITICAL alert
        ws.cancel_replace_order.side_effect = WsApiError(
            -2021,
            "Order cancel-replace partially failed.",
            data={"cancelResult": "SUCCESS", "newOrderResult": "FAILURE"},
        )
        ws.stop_loss_limit_sell.side_effect = RuntimeError("err2")
        executor._amend_protective_stop("BTCUSDT", 49600.0, old_sl=49000.0)
        assert state.get_position("BTCUSDT")["protective_order_id"] is None
        assert notifier.notify.called
        assert notifier.notify.call_args.kwargs.get("level") == "CRITICAL"


def test_amend_protective_stop_reconciles_partial_and_full_cancel_response(tmp_path) -> None:
    from core.ws_client import WsApiError

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk.enable_exchange_stop_loss = True
    with DatabaseManager(str(tmp_path / "amend_partial.db")) as db:
        fm = _make_filters_manager()

        # Subcase 1: cancelResult=SUCCESS & newOrderResult=SUCCESS, but old stop partially filled before cancel
        ws = MagicMock()
        rest = MagicMock()
        rest.get_my_trades.return_value = []
        risk_manager = MagicMock()
        state = SystemState()
        state.update_depth("BTCUSDT", [["50000.0", "1.0"]], [["50001.0", "1.0"]])
        executor = OrderLifecycleManager(cfg, ws, rest, fm, db, risk_manager, state)

        pos_id = db.create_position("BTCUSDT", 50000.0, 0.0020, 50000.0, 49000.0, 52000.0)
        db.update_position(pos_id, protective_order_id=2002)
        state.set_position(
            "BTCUSDT",
            {
                "id": pos_id,
                "symbol": "BTCUSDT",
                "entry_price": 50000.0,
                "quantity": 0.0020,
                "high_water_mark": 50000.0,
                "stop_loss_price": 49000.0,
                "take_profit_price": 52000.0,
                "protective_order_id": 2002,
                "status": "OPEN",
            },
        )
        ws.cancel_replace_order.return_value = {
            "cancelResult": "SUCCESS",
            "newOrderResult": "SUCCESS",
            "cancelResponse": {
                "orderId": 2002,
                "status": "CANCELED",
                "executedQty": "0.0005",
                "cummulativeQuoteQty": "24.50",
                "price": "49000.00",
            },
            "newOrderResponse": {
                "orderId": 3500,
                "status": "NEW",
                "side": "SELL",
                "type": "STOP_LOSS_LIMIT",
                "origQty": "0.0020",
            },
        }
        ws.cancel_order.return_value = {"orderId": 3500, "status": "CANCELED", "executedQty": "0"}
        ws.stop_loss_limit_sell.return_value = {"orderId": 3501, "status": "NEW", "origQty": "0.0015"}

        outcome = executor._amend_protective_stop("BTCUSDT", 49400.0, old_sl=49000.0)
        assert outcome == "placed"
        # Oversized replacement 3500 was canceled and right-sized stop 3501 placed for remaining 0.0015
        ws.cancel_order.assert_called_once_with("BTCUSDT", 3500)
        ws.stop_loss_limit_sell.assert_called_once()
        assert ws.stop_loss_limit_sell.call_args[0][1] == "0.0015"
        assert state.get_position("BTCUSDT")["quantity"] == pytest.approx(0.0015)
        assert state.get_position("BTCUSDT")["protective_order_id"] == 3501

        # Subcase 2: -2021 with partial fill in exc.data["cancelResponse"] and valid remaining qty -> replaces for rem qty
        ws.reset_mock()
        ws.cancel_replace_order.side_effect = WsApiError(
            -2021,
            "Order cancel-replace partially failed.",
            data={
                "cancelResult": "SUCCESS",
                "newOrderResult": "FAILURE",
                "cancelResponse": {
                    "orderId": 3501,
                    "status": "CANCELED",
                    "executedQty": "0.0005",
                    "cummulativeQuoteQty": "24.70",
                    "price": "49400.00",
                },
            },
        )
        ws.stop_loss_limit_sell.return_value = {"orderId": 3502, "status": "NEW", "origQty": "0.0010"}
        outcome2 = executor._amend_protective_stop("BTCUSDT", 49500.0, old_sl=49400.0)
        assert outcome2 == "amended"
        assert ws.stop_loss_limit_sell.call_args[0][1] == "0.001"
        assert state.get_position("BTCUSDT")["quantity"] == pytest.approx(0.0010)
        assert state.get_position("BTCUSDT")["protective_order_id"] == 3502

        # Subcase 3: -2021 with partial fill leaving dust residual -> finalizes exit and returns "filled"
        ws.reset_mock()
        ws.cancel_replace_order.side_effect = WsApiError(
            -2021,
            "Order cancel-replace partially failed.",
            data={
                "cancelResult": "SUCCESS",
                "newOrderResult": "FAILURE",
                "cancelResponse": {
                    "orderId": 3502,
                    "status": "CANCELED",
                    "executedQty": "0.0009",
                    "cummulativeQuoteQty": "44.55",
                    "price": "49500.00",
                },
            },
        )
        outcome3 = executor._amend_protective_stop("BTCUSDT", 49600.0, old_sl=49500.0)
        assert outcome3 == "filled"
        assert state.get_position("BTCUSDT") is None
        assert db.get_open_positions() == []
        ws.stop_loss_limit_sell.assert_not_called()

        # Subcase 4: cancelResult=SUCCESS & newOrderResult=SUCCESS but old stop filled leaving dust -> cancels redundant new_oid & returns "filled"
        pos2 = db.create_position("BTCUSDT", 50000.0, 0.0010, 50000.0, 49000.0, 52000.0)
        db.update_position(pos2, protective_order_id=4001)
        state.set_position(
            "BTCUSDT",
            {
                "id": pos2,
                "symbol": "BTCUSDT",
                "entry_price": 50000.0,
                "quantity": 0.0010,
                "high_water_mark": 50000.0,
                "stop_loss_price": 49000.0,
                "take_profit_price": 52000.0,
                "protective_order_id": 4001,
                "status": "OPEN",
            },
        )
        ws.reset_mock()
        ws.cancel_replace_order.side_effect = None
        ws.cancel_replace_order.return_value = {
            "cancelResult": "SUCCESS",
            "newOrderResult": "SUCCESS",
            "cancelResponse": {
                "orderId": 4001,
                "status": "CANCELED",
                "executedQty": "0.0009",
                "cummulativeQuoteQty": "44.10",
                "price": "49000.00",
            },
            "newOrderResponse": {"orderId": 4002, "status": "NEW", "side": "SELL", "type": "STOP_LOSS_LIMIT"},
        }
        outcome4 = executor._amend_protective_stop("BTCUSDT", 49400.0, old_sl=49000.0)
        assert outcome4 == "filled"
        ws.cancel_order.assert_called_once_with("BTCUSDT", 4002)
        assert state.get_position("BTCUSDT") is None
        assert db.get_open_positions() == []

        # Subcase 5: -2021 where market already breached old_sl & new_sl after partial fill -> clears protective_order_id and returns "unprotected"
        pos3 = db.create_position("BTCUSDT", 50000.0, 0.0020, 50000.0, 49000.0, 52000.0)
        db.update_position(pos3, protective_order_id=5001)
        state.set_position(
            "BTCUSDT",
            {
                "id": pos3,
                "symbol": "BTCUSDT",
                "entry_price": 50000.0,
                "quantity": 0.0020,
                "high_water_mark": 50000.0,
                "stop_loss_price": 49000.0,
                "take_profit_price": 52000.0,
                "protective_order_id": 5001,
                "status": "OPEN",
            },
        )
        ws.reset_mock()

        def _breach_and_2021(**kwargs):
            # Price drops below both new_sl and old_sl during cancel-replace
            state.update_depth("BTCUSDT", [["48500.0", "1.0"]], [["48501.0", "1.0"]])
            raise WsApiError(
                -2021,
                "Order cancel-replace partially failed.",
                data={
                    "cancelResult": "SUCCESS",
                    "newOrderResult": "FAILURE",
                    "cancelResponse": {
                        "orderId": 5001,
                        "status": "CANCELED",
                        "executedQty": "0.0005",
                        "cummulativeQuoteQty": "24.50",
                        "price": "49000.00",
                    },
                },
            )

        ws.cancel_replace_order.side_effect = _breach_and_2021
        outcome5 = executor._amend_protective_stop("BTCUSDT", 49400.0, old_sl=49000.0)
        assert outcome5 == "unprotected"
        ws.stop_loss_limit_sell.assert_not_called()
        assert state.get_position("BTCUSDT")["protective_order_id"] is None
        assert db.get_open_positions()[0]["protective_order_id"] is None


def test_amend_protective_stop_2021_without_data_probes_old_order(tmp_path) -> None:
    """REST failover / -2021 without .data['cancelResponse'] probes get_order(old_oid) before acting."""
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk.enable_exchange_stop_loss = True
    with DatabaseManager(str(tmp_path / "amend_2021_probe.db")) as db:
        fm = _make_filters_manager()
        ws = MagicMock()
        ws.get_order.side_effect = RuntimeError("ws unavailable")
        rest = MagicMock()
        rest.get_my_trades.return_value = []
        risk_manager = MagicMock()
        state = SystemState()
        state.update_depth("BTCUSDT", [["50000.0", "1.0"]], [["50001.0", "1.0"]])
        executor = OrderLifecycleManager(cfg, ws, rest, fm, db, risk_manager, state)

        def _seed_pos(oid: int, qty: float = 0.0020) -> int:
            pid = db.create_position("BTCUSDT", 50000.0, qty, 50000.0, 49000.0, 52000.0)
            db.update_position(pid, protective_order_id=oid)
            state.set_position(
                "BTCUSDT",
                {
                    "id": pid,
                    "symbol": "BTCUSDT",
                    "entry_price": 50000.0,
                    "quantity": qty,
                    "high_water_mark": 50000.0,
                    "stop_loss_price": 49000.0,
                    "take_profit_price": 52000.0,
                    "protective_order_id": oid,
                    "status": "OPEN",
                },
            )
            return pid

        # (a) REST -2021 without .data where old_oid was partially filled then CANCELED
        _seed_pos(6001, qty=0.0020)
        ws.cancel_replace_order.side_effect = RuntimeError("code=-2021 Order cancel-replace partially failed.")
        rest.get_order.return_value = {
            "orderId": 6001,
            "status": "CANCELED",
            "executedQty": "0.0005",
            "cummulativeQuoteQty": "24.50",
            "price": "49000.00",
            "fills": [],
        }
        ws.stop_loss_limit_sell.return_value = {"orderId": 6002, "status": "NEW", "origQty": "0.0015"}

        res_a = executor._amend_protective_stop("BTCUSDT", 49400.0, old_sl=49000.0)
        assert res_a == "amended"
        rest.get_order.assert_called_with("BTCUSDT", order_id=6001)
        ws.stop_loss_limit_sell.assert_called_once()
        assert ws.stop_loss_limit_sell.call_args[0][1] == "0.0015"
        assert state.get_position("BTCUSDT")["quantity"] == pytest.approx(0.0015)
        assert state.get_position("BTCUSDT")["protective_order_id"] == 6002
        assert any(r["exit_reason"] == "protective_stop_partial" for r in db.get_closed_positions(10))

        # (b) REST -2021 without .data where old_oid is FILLED -> settles with real PnL and returns "filled"
        ws.stop_loss_limit_sell.reset_mock()
        rest.get_order.return_value = {
            "orderId": 6002,
            "status": "FILLED",
            "executedQty": "0.0015",
            "cummulativeQuoteQty": "73.50",
            "price": "49000.00",
            "fills": [],
        }
        res_b = executor._amend_protective_stop("BTCUSDT", 49500.0, old_sl=49400.0)
        assert res_b == "filled"
        ws.stop_loss_limit_sell.assert_not_called()
        assert state.get_position("BTCUSDT") is None
        assert db.get_open_positions() == []
        closed_b = [r for r in db.get_closed_positions(10) if r["exit_reason"] == "exchange_stop"]
        assert len(closed_b) == 1
        # 0.0015 * (49000 - 50000) = -1.50 USDT
        assert closed_b[0]["realized_pnl"] == pytest.approx(-1.50)

        # (c) REST -2021 without .data where old_oid is still live (NEW) -> returns "unchanged" & preserves protective_order_id
        _seed_pos(6003, qty=0.0020)
        ws.stop_loss_limit_sell.reset_mock()
        rest.get_order.return_value = {
            "orderId": 6003,
            "status": "NEW",
            "executedQty": "0",
            "origQty": "0.0020",
            "price": "48850.00",
            "stopPrice": "49000.00",
        }
        res_c = executor._amend_protective_stop("BTCUSDT", 49400.0, old_sl=49000.0)
        assert res_c == "unchanged"
        ws.stop_loss_limit_sell.assert_not_called()
        assert state.get_position("BTCUSDT")["protective_order_id"] == 6003
        assert db.get_open_positions()[0]["protective_order_id"] == 6003


def test_update_position_stops_validates_best_bid_and_handles_filled_and_unprotected(
    tmp_path, caplog
) -> None:
    import logging
    from core.ws_client import WsApiError

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk.enable_exchange_stop_loss = True
    with DatabaseManager(str(tmp_path / "update_stops_edge.db")) as db:
        fm = _make_filters_manager()
        ws = MagicMock()
        ws.get_order = None
        rest = MagicMock()
        rest.get_my_trades.return_value = []
        risk_manager = MagicMock()
        state = SystemState()
        executor = OrderLifecycleManager(cfg, ws, rest, fm, db, risk_manager, state)
        executor.notifier = MagicMock()
        pid = db.create_position("BTCUSDT", 50000.0, 0.0020, 50000.0, 49000.0, 52000.0)
        db.update_position(pid, protective_order_id=7001)
        state.set_position(
            "BTCUSDT",
            {
                "id": pid,
                "symbol": "BTCUSDT",
                "entry_price": 50000.0,
                "quantity": 0.0020,
                "high_water_mark": 50000.0,
                "stop_loss_price": 49000.0,
                "take_profit_price": 52000.0,
                "protective_order_id": 7001,
                "status": "OPEN",
            },
        )
        # 1) best_bid=49950, mid=50000 -> sl=49960 (< mid but >= best_bid!) MUST raise ValueError
        state.update_depth("BTCUSDT", [["49950.0", "1.0"]], [["50050.0", "1.0"]])
        with pytest.raises(ValueError, match="market_ref"):
            executor.update_position_stops(pid, stop_loss_price=49960.0)
        ws.cancel_replace_order.assert_not_called()

        # 2) amend_outcome == "unprotected" -> emits CRITICAL log/alert and raises RuntimeError
        ws.cancel_replace_order.side_effect = WsApiError(
            -2021,
            "Order cancel-replace partially failed.",
            data={"cancelResult": "SUCCESS", "newOrderResult": "FAILURE"},
        )
        rest.get_order.return_value = {"orderId": 7001, "status": "CANCELED", "executedQty": "0"}
        ws.stop_loss_limit_sell.side_effect = RuntimeError("exchange unavailable")
        with caplog.at_level(logging.CRITICAL):
            with pytest.raises(RuntimeError, match="unprotected"):
                executor.update_position_stops(pid, stop_loss_price=49500.0)
        assert any("UNPROTECTED" in rec.getMessage() for rec in caplog.records)
        assert any(c.kwargs.get("level") == "CRITICAL" for c in executor.notifier.notify.call_args_list)

        # 3) amend_outcome == "filled" -> raises LookupError and does NOT leave open position
        pid2 = db.create_position("BTCUSDT", 50000.0, 0.0020, 50000.0, 49000.0, 52000.0)
        db.update_position(pid2, protective_order_id=7002)
        state.set_position(
            "BTCUSDT",
            {
                "id": pid2,
                "symbol": "BTCUSDT",
                "entry_price": 50000.0,
                "quantity": 0.0020,
                "high_water_mark": 50000.0,
                "stop_loss_price": 49000.0,
                "take_profit_price": 52000.0,
                "protective_order_id": 7002,
                "status": "OPEN",
            },
        )
        ws.cancel_replace_order.side_effect = WsApiError(-2011, "Unknown order sent.")
        rest.get_order.return_value = {
            "orderId": 7002,
            "status": "FILLED",
            "executedQty": "0.0020",
            "cummulativeQuoteQty": "98.00",
            "price": "49000.00",
            "fills": [],
        }
        with pytest.raises(LookupError, match="already closed"):
            executor.update_position_stops(pid2, stop_loss_price=49500.0)
        assert state.get_position("BTCUSDT") is None
