"""Unit tests for LIMIT/LIMIT_MAKER entries, unfilled order timeout, auto cancel-replace, and partial fills."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import ANY, MagicMock

import pytest

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
    validate_and_apply_runtime_patch,
)
from core.database import DatabaseManager
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.risk_manager import RiskManager
from core.state import SystemState
from core.ws_client import WsApiError


def _build_limit_setup(tmp_path: Path, **risk_overrides):
    db = DatabaseManager(str(tmp_path / "limit.db"))
    state = SystemState()
    state.update_depth("BTCUSDT", [["100.00", "5.0"]], [["100.10", "5.0"]])
    risk_kwargs = {
        "order_quote_usdt": 100.0,
        "max_open_positions": 1,
        "take_profit_pct": 5.0,
        "stop_loss_pct": 1.5,
        "trailing_stop_pct": 1.0,
        "paper_trading": False,
        "armed_for_live_orders": True,
        "enable_order_test_preflight": False,
        "enable_exchange_stop_loss": False,
        "entry_order_type": "LIMIT",
        "limit_entry_offset_bps": 0.0,
        "limit_order_timeout_seconds": 10,
        "limit_order_max_reprices": 2,
        "limit_order_max_chase_pct": 0.5,
        "limit_order_timeout_action": "cancel",
    }
    risk_kwargs.update(risk_overrides)
    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT", "ETHUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(**risk_kwargs),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "limit.db")),
    )
    filters = SymbolFilterCache()
    for sym, base in (("BTCUSDT", "BTC"), ("ETHUSDT", "ETH")):
        filters._filters[sym] = SymbolFilters(
            symbol=sym,
            base_asset=base,
            quote_asset="USDT",
            tick_size=Decimal("0.01"),
            step_size=Decimal("0.01"),
            min_qty=Decimal("0.01"),
            min_notional=Decimal("10"),
        )
    risk = RiskManager(cfg.risk, state, db=db)
    rest = MagicMock()
    rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "10.0", "locked": "0.0"}]}
    ws = MagicMock()
    ws.get_order = None  # force rest_client.get_order unless explicitly attached
    executor = OrderLifecycleManager(
        config=cfg,
        ws_client=ws,
        rest_client=rest,
        filters=filters,
        db=db,
        risk_manager=risk,
        state=state,
    )
    return executor, state, ws, rest, db, cfg


def test_limit_maker_clamps_below_best_ask_and_tracks_pending_slot(tmp_path: Path) -> None:
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path,
        entry_order_type="LIMIT_MAKER",
        limit_entry_offset_bps=-50.0,  # would cross 100.10 ask without post-only clamp
        max_open_positions=1,
    )
    with db:
        ws.limit_buy.return_value = {
            "orderId": 5001,
            "clientOrderId": "lb-5001",
            "status": "NEW",
            "type": "LIMIT_MAKER",
            "origQty": "0.99",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }

        pos = executor.open_position("BTCUSDT", 100.05)
        assert pos is None  # resting on book
        assert executor.has_pending_entries() is True
        assert "BTCUSDT" in executor.get_active_symbols()
        # Clamped 1 tick below best_ask (100.10 - 0.01 = 100.09)
        ws.limit_buy.assert_called_once_with("BTCUSDT", "0.99", "100.09", post_only=True)

        # Duplicate entry on BTCUSDT and new entry on ETHUSDT are both blocked by pending slot
        state.update_depth("ETHUSDT", [["50.00", "5.0"]], [["50.05", "5.0"]])
        assert executor.open_position("BTCUSDT", 100.05) is None
        assert executor.open_position("ETHUSDT", 50.02) is None
        assert ws.limit_buy.call_count == 1


def test_limit_buy_async_ws_fill_promotes_position(tmp_path: Path) -> None:
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(tmp_path)
    with db:
        ws.limit_buy.return_value = {
            "orderId": 5002,
            "clientOrderId": "lb-5002",
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        assert executor.open_position("BTCUSDT", 100.05) is None
        assert state.get_position("BTCUSDT") is None

        # Simulate User Data Stream executionReport FILLED
        executor.handle_execution_report({
            "e": "executionReport",
            "s": "BTCUSDT",
            "i": 5002,
            "S": "BUY",
            "o": "LIMIT",
            "x": "TRADE",
            "X": "FILLED",
            "p": "100.00",
            "q": "1.0",
            "z": "1.0",
            "Z": "100.00",
            "n": "0.1",
            "N": "USDT",
            "c": "lb-5002",
        })

        assert executor.has_pending_entries() is False
        pos = state.get_position("BTCUSDT")
        assert pos is not None
        assert pos["entry_price"] == 100.0
        assert pos["quantity"] == 1.0
        assert pos["entry_fee_usdt"] == pytest.approx(0.1)
        assert len(db.get_open_positions()) == 1


def test_limit_timeout_reprices_via_atomic_cancel_replace_with_partial_fill_qty(tmp_path: Path) -> None:
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path,
        limit_order_timeout_seconds=10,
        limit_order_max_reprices=2,
        limit_order_max_chase_pct=1.0,
    )
    with db:
        ws.limit_buy.return_value = {
            "orderId": 6001,
            "status": "PARTIALLY_FILLED",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0.4",
            "cummulativeQuoteQty": "40.0",
        }
        executor.open_position("BTCUSDT", 100.05)
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]

        # Price ticks up +0.20% (within 1.0% max chase)
        state.update_depth("BTCUSDT", [["100.20", "5.0"]], [["100.25", "5.0"]])
        ws.cancel_replace_order.return_value = {
            "cancelResult": "SUCCESS",
            "newOrderResult": "SUCCESS",
            "cancelResponse": {"orderId": 6001, "status": "CANCELED", "executedQty": "0.4", "cummulativeQuoteQty": "40.0"},
            "newOrderResponse": {"orderId": 6002, "status": "NEW", "type": "LIMIT", "origQty": "0.6", "executedQty": "0", "cummulativeQuoteQty": "0"},
        }

        res = executor.check_pending_orders(now=placed_at + 12.0)
        assert res["repriced"] == 1
        # Replacement qty MUST be remaining 0.6 (1.0 - 0.4), NEVER full 1.0!
        ws.cancel_replace_order.assert_called_once_with(
            new_client_order_id=ANY,
            symbol="BTCUSDT",
            cancel_order_id=6001,
            side="BUY",
            order_type="LIMIT",
            quantity="0.6",
            price="100.2",
            time_in_force="GTC",
            cancel_replace_mode="STOP_ON_FAILURE",
        )
        assert executor._pending_entries["BTCUSDT"]["order_id"] == 6002
        assert executor._pending_entries["BTCUSDT"]["reprice_count"] == 1
        assert executor._pending_entries["BTCUSDT"]["prior_executed_qty"] == Decimal("0.4")
        assert 6001 not in executor._tracked_orders
        assert 6002 in executor._tracked_orders


def test_limit_chase_guard_cancels_instead_of_repricing_or_market_fallback(tmp_path: Path) -> None:
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path,
        limit_order_timeout_seconds=10,
        limit_order_max_reprices=3,
        limit_order_max_chase_pct=0.3,
        limit_order_timeout_action="market_fallback",  # must still NOT market-buy when chase exceeded!
    )
    with db:
        ws.limit_buy.return_value = {
            "orderId": 7001,
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        executor.open_position("BTCUSDT", 100.0)
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]

        # Price surged +1.0% > 0.3% chase limit
        state.update_depth("BTCUSDT", [["101.00", "5.0"]], [["101.10", "5.0"]])
        ws.cancel_order.return_value = {"orderId": 7001, "status": "CANCELED", "executedQty": "0", "cummulativeQuoteQty": "0"}

        res = executor.check_pending_orders(now=placed_at + 11.0)
        assert res["canceled"] == 1
        ws.cancel_replace_order.assert_not_called()
        ws.market_buy.assert_not_called()
        ws.cancel_order.assert_called_once_with("BTCUSDT", 7001)
        assert executor.has_pending_entries() is False
        assert state.get_position("BTCUSDT") is None


def test_limit_final_timeout_promotes_partial_fill_and_supports_market_fallback(tmp_path: Path) -> None:
    # Case A: timeout_action = "cancel" with partial fill -> promotes partial fill into OPEN position
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path,
        limit_order_timeout_seconds=10,
        limit_order_max_reprices=0,
        limit_order_timeout_action="cancel",
    )
    with db:
        ws.limit_buy.return_value = {
            "orderId": 8001,
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        executor.open_position("BTCUSDT", 100.0)
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]
        ws.cancel_order.return_value = {
            "orderId": 8001,
            "status": "CANCELED",
            "executedQty": "0.5",
            "cummulativeQuoteQty": "50.0",
        }

        res = executor.check_pending_orders(now=placed_at + 12.0)
        assert res["promoted"] == 1
        pos = state.get_position("BTCUSDT")
        assert pos is not None
        assert pos["quantity"] == 0.5
        assert pos["entry_price"] == 100.0
        assert len(db.get_open_positions()) == 1

    # Case B: timeout_action = "market_fallback" buys remaining quote and opens full position
    executor2, state2, ws2, _rest2, db2, _cfg2 = _build_limit_setup(
        tmp_path / "fb",
        limit_order_timeout_seconds=10,
        limit_order_max_reprices=0,
        limit_order_max_chase_pct=1.0,
        limit_order_timeout_action="market_fallback",
    )
    with db2:
        ws2.limit_buy.return_value = {
            "orderId": 8002,
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        executor2.open_position("BTCUSDT", 100.0)
        placed_at2 = executor2._pending_entries["BTCUSDT"]["placed_at"]
        ws2.cancel_order.return_value = {"orderId": 8002, "status": "CANCELED", "executedQty": "0.3", "cummulativeQuoteQty": "30.0"}
        ws2.market_buy.return_value = {
            "orderId": 8003,
            "status": "FILLED",
            "type": "MARKET",
            "origQty": "0.7",
            "executedQty": "0.7",
            "cummulativeQuoteQty": "70.35",
            "fills": [{"price": "100.5", "qty": "0.7", "commission": "0.07", "commissionAsset": "USDT"}],
        }
        res2 = executor2.check_pending_orders(now=placed_at2 + 12.0)
        assert res2["promoted"] == 1
        ws2.market_buy.assert_called_once_with("BTCUSDT", "70")
        pos2 = state2.get_position("BTCUSDT")
        assert pos2 is not None
        assert pos2["quantity"] == pytest.approx(1.0)
        assert pos2["entry_price"] == pytest.approx(100.35)


def test_limit_cancel_replace_2022_race_probes_filled_order_and_promotes(tmp_path: Path) -> None:
    executor, state, ws, rest, db, _cfg = _build_limit_setup(tmp_path)
    with db:
        ws.limit_buy.return_value = {
            "orderId": 9001,
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        executor.open_position("BTCUSDT", 100.0)
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]

        state.update_depth("BTCUSDT", [["100.10", "5.0"]], [["100.15", "5.0"]])
        ws.cancel_replace_order.side_effect = WsApiError(-2022, "Order cancel-replace failed.")
        rest.get_order.return_value = {
            "orderId": 9001,
            "status": "FILLED",
            "executedQty": "1.0",
            "cummulativeQuoteQty": "100.0",
        }

        res = executor.check_pending_orders(now=placed_at + 12.0)
        assert res["promoted"] == 1
        assert executor.has_pending_entries() is False
        assert state.get_position("BTCUSDT") is not None


def test_reconcile_open_orders_does_not_force_cancel_managed_pending_entry(tmp_path: Path) -> None:
    executor, _state, ws, rest, db, _cfg = _build_limit_setup(
        tmp_path, order_timeout_seconds=10
    )
    with db:
        ws.limit_buy.return_value = {
            "orderId": 9100,
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        executor.open_position("BTCUSDT", 100.0)

        # Simulate reconcile seeing both our managed pending order (9100) and an unrelated stale order (9200)
        rest.get_open_orders.return_value = [
            {"orderId": 9100, "symbol": "BTCUSDT", "side": "BUY", "status": "NEW", "time": 1000},
            {"orderId": 9200, "symbol": "ETHUSDT", "side": "BUY", "status": "NEW", "time": 1000},
        ]
        summary = executor.reconcile_open_orders()
        ws.cancel_order.assert_called_once_with("ETHUSDT", 9200)
        assert summary["canceled"] == [9200]
        assert 9100 in executor._tracked_orders


def test_config_runtime_patch_validates_limit_fields(tmp_path: Path) -> None:
    _, _, _, _, db, cfg = _build_limit_setup(tmp_path)
    with db:
        updated = validate_and_apply_runtime_patch(
            cfg,
            {
                "risk": {
                    "entry_order_type": "limit_maker",
                    "limit_order_timeout_seconds": 20,
                    "limit_order_max_reprices": 3,
                    "limit_order_max_chase_pct": 0.4,
                    "limit_order_timeout_action": "MARKET_FALLBACK",
                }
            },
        )
        assert updated["risk"]["entry_order_type"] == "LIMIT_MAKER"
        assert updated["risk"]["limit_order_timeout_action"] == "market_fallback"

        with pytest.raises(ValueError, match="entry_order_type"):
            validate_and_apply_runtime_patch(cfg, {"risk": {"entry_order_type": "STOP"}})
        with pytest.raises(ValueError, match="limit_order_timeout_action"):
            validate_and_apply_runtime_patch(cfg, {"risk": {"limit_order_timeout_action": "retry"}})


def test_smart_cancel_triggers_early_before_timeout_and_blocks_market_fallback(tmp_path: Path) -> None:
    # Case 1: Early smart-cancel fires BEFORE limit_order_timeout_seconds elapses, even when max_reprices == 0
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path / "early",
        paper_trading=True,
        armed_for_live_orders=False,
        limit_order_timeout_seconds=60,
        limit_order_max_reprices=0,
        limit_order_max_chase_pct=10.0,
        limit_order_timeout_action="market_fallback",
        pending_smart_cancel_enabled=True,
        pending_max_runaway_atr=1.5,
        pending_max_bars_ttl=50,
    )
    with db:
        ws.limit_buy.return_value = {
            "orderId": 9301,
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        executor.open_position("BTCUSDT", 100.0)
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]

        # 20 candles with ATR=2.0 -> runaway threshold = 100 + 1.5*2 = 103.0
        state.set_candles(
            "BTCUSDT",
            [
                {"open_time": int((placed_at - 3000 + i * 60) * 1000), "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}
                for i in range(20)
            ],
        )
        state.update_depth("BTCUSDT", [["104.0", "5.0"]], [["104.2", "5.0"]])
        ws.cancel_order.return_value = {"orderId": 9301, "status": "CANCELED", "executedQty": "0"}

        # Only 2s elapsed (< 60s timeout), yet smart-cancel MUST fire immediately without market_fallback!
        res = executor.check_pending_orders(now=placed_at + 2.0)
        assert res["canceled"] == 1
        ws.cancel_order.assert_called_once_with("BTCUSDT", 9301)
        ws.market_buy.assert_not_called()
        assert executor.has_pending_entries() is False

    # Case 2: On final timeout with max_reprices == 0 and timeout_action == "market_fallback",
    # signal reversal (last closed bar bearish >= 0.3% below EMA9) MUST block market_fallback!
    executor2, state2, ws2, _rest2, db2, _cfg2 = _build_limit_setup(
        tmp_path / "rev",
        paper_trading=True,
        armed_for_live_orders=False,
        limit_order_timeout_seconds=10,
        limit_order_max_reprices=0,
        limit_order_max_chase_pct=5.0,
        limit_order_timeout_action="market_fallback",
        pending_smart_cancel_enabled=True,
        pending_max_runaway_atr=0.0,
        pending_max_bars_ttl=50,
    )
    with db2:
        ws2.limit_buy.return_value = {
            "orderId": 9302,
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        executor2.open_position("BTCUSDT", 100.0)
        placed_at2 = executor2._pending_entries["BTCUSDT"]["placed_at"]

        # 12 closed bars around 100 followed by sharp reversal bar (open 100 -> close 98.5 < EMA9, -1.5% >= 0.3%) + live bar
        rev_candles = [
            {"open_time": int((placed_at2 - 2000 + i * 60) * 1000), "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0}
            for i in range(11)
        ]
        rev_candles.append(
            {"open_time": int((placed_at2 - 2000 + 11 * 60) * 1000), "open": 100.0, "high": 100.1, "low": 98.4, "close": 98.5}
        )
        rev_candles.append(
            {"open_time": int((placed_at2 - 2000 + 12 * 60) * 1000), "open": 98.5, "high": 98.6, "low": 98.4, "close": 98.5}
        )
        state2.set_candles("BTCUSDT", rev_candles)
        state2.update_depth("BTCUSDT", [["98.5", "5.0"]], [["98.6", "5.0"]])
        ws2.cancel_order.return_value = {"orderId": 9302, "status": "CANCELED", "executedQty": "0"}

        res2 = executor2.check_pending_orders(now=placed_at2 + 12.0)
        assert res2["canceled"] == 1
        ws2.cancel_order.assert_called_once_with("BTCUSDT", 9302)
        ws2.market_buy.assert_not_called()


def test_settle_terminated_pending_rounds_rem_quote_to_quote_precision(tmp_path: Path) -> None:
    executor, _state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path / "prec",
        paper_trading=True,
        armed_for_live_orders=False,
        limit_order_timeout_seconds=10,
        limit_order_max_reprices=0,
        limit_order_max_chase_pct=5.0,
        limit_order_timeout_action="market_fallback",
    )
    with db:
        # Set quote_precision=2 on BTCUSDT filter (matching real Binance USDT pairs preventing -1111)
        old_flt = executor.filters.get_filters("BTCUSDT")
        assert old_flt is not None
        executor.filters._filters["BTCUSDT"] = SymbolFilters(
            symbol=old_flt.symbol,
            base_asset=old_flt.base_asset,
            quote_asset=old_flt.quote_asset,
            tick_size=old_flt.tick_size,
            step_size=old_flt.step_size,
            min_qty=old_flt.min_qty,
            min_notional=old_flt.min_notional,
            quote_precision=2,
        )
        ws.limit_buy.return_value = {
            "orderId": 9401,
            "status": "NEW",
            "type": "LIMIT",
            "origQty": "1.0",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        executor.open_position("BTCUSDT", 100.0)
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]
        # Partial fill leaves unrounded remainder: 100 - 30.123456 = 69.876544 -> must round DOWN to "69.87"
        ws.cancel_order.return_value = {
            "orderId": 9401,
            "status": "CANCELED",
            "executedQty": "0.3",
            "cummulativeQuoteQty": "30.123456",
        }
        ws.market_buy.return_value = {
            "orderId": 9402,
            "status": "FILLED",
            "type": "MARKET",
            "origQty": "0.69",
            "executedQty": "0.69",
            "cummulativeQuoteQty": "69.87",
            "fills": [],
        }

        res = executor.check_pending_orders(now=placed_at + 12.0)
        assert res["promoted"] == 1
        ws.market_buy.assert_called_once_with("BTCUSDT", "69.87")
