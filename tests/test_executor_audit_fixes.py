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
    with db:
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
    db, state, _, ws_client, executor, _ = _make_executor(
        tmp_path,
        sizing_mode="fixed_fractional",
    )
    with db:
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
    with db:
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
    with db:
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


def test_panic_exit_promoted_pending_buy_deducts_base_commission_once(tmp_path: Path) -> None:
    import pytest

    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        state.update_depth("BTCUSDT", [["50000.0", "1.0"]], [["50001.0", "1.0"]])
        ex._pending_entries["BTCUSDT"] = {
            "order_id": 9101,
            "client_order_id": "lb-9101",
            "symbol": "BTCUSDT",
            "order_type": "LIMIT",
            "limit_price": Decimal("50000.0"),
            "target_qty": Decimal("0.0100"),
            "prior_executed_qty": Decimal("0"),
            "prior_quote_qty": Decimal("0"),
            "current_executed_qty": Decimal("0"),
            "current_quote_qty": Decimal("0"),
            "prior_fee_usdt": Decimal("0"),
            "prior_fee_base": Decimal("0"),
            "seen_trade_ids": set(),
        }
        rest.get_open_orders.return_value = [
            {"orderId": 9101, "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "status": "PARTIALLY_FILLED"}
        ]
        # 0.0100 BTC filled @ 50000 with 0.0001 BTC base commission -> net_qty MUST be 0.0099 (NOT 0.0098!)
        ws.cancel_order.return_value = {
            "orderId": 9101,
            "clientOrderId": "lb-9101",
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "LIMIT",
            "status": "CANCELED",
            "executedQty": "0.0100",
            "cummulativeQuoteQty": "500.00",
            "fills": [
                {
                    "tradeId": 55,
                    "price": "50000.00",
                    "qty": "0.0100",
                    "commission": "0.0001",
                    "commissionAsset": "BTC",
                }
            ],
        }
        rest.get_account.return_value = {
            "balances": [{"asset": "BTC", "free": "0.0099", "locked": "0.0"}]
        }
        ws.market_sell.return_value = {
            "orderId": 9102,
            "clientOrderId": "panic-9102",
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "MARKET",
            "status": "FILLED",
            "executedQty": "0.0099",
            "cummulativeQuoteQty": "495.00",
            "fills": [
                {
                    "price": "50000.00",
                    "qty": "0.0099",
                    "commission": "0.50",
                    "commissionAsset": "USDT",
                }
            ],
        }

        res = ex.panic_exit_all()
        assert res["closed_positions"] == 1
        assert res["errors"] == []
        # Sold qty is 0.0099 (commission deducted once, not twice to 0.0098)
        ws.market_sell.assert_called_once_with("BTCUSDT", "0.0099")
        closed = db.get_closed_positions(10)
        assert len(closed) == 1
        # Entry fee = 0.0001 * 50000 = 5.0 USDT (once) + exit fee 0.50 USDT = 5.50 USDT; gross PnL = 0 -> net PnL = -5.50
        assert closed[0]["fee_usdt"] == pytest.approx(5.50)
        assert closed[0]["realized_pnl"] == pytest.approx(-5.50)


def test_panic_exit_reconciles_partial_protective_stop_then_liquidates_remainder(tmp_path: Path) -> None:
    import pytest

    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = db.create_position(
            symbol="BTCUSDT",
            entry_price=50000.0,
            quantity=0.0100,
            high_water_mark=50000.0,
            stop_loss_price=49000.0,
            take_profit_price=52000.0,
        )
        db.update_position(pid, protective_order_id=3003)
        state.set_position(
            "BTCUSDT",
            {
                "id": pid,
                "symbol": "BTCUSDT",
                "entry_price": 50000.0,
                "quantity": 0.0100,
                "high_water_mark": 50000.0,
                "stop_loss_price": 49000.0,
                "take_profit_price": 52000.0,
                "protective_order_id": 3003,
                "status": "OPEN",
            },
        )
        rest.get_open_orders.return_value = [
            {"orderId": 3003, "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_LOSS_LIMIT", "status": "PARTIALLY_FILLED"}
        ]
        ws.cancel_order.return_value = {
            "orderId": 3003,
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_LOSS_LIMIT",
            "status": "CANCELED",
            "executedQty": "0.0040",
            "cummulativeQuoteQty": "196.00",
            "price": "49000.00",
            "fills": [],
        }
        rest.get_my_trades.return_value = []
        rest.get_account.return_value = {
            "balances": [{"asset": "BTC", "free": "0.0060", "locked": "0.0"}]
        }
        ws.market_sell.return_value = {
            "orderId": 3004,
            "clientOrderId": "panic-3004",
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "MARKET",
            "status": "FILLED",
            "executedQty": "0.0060",
            "cummulativeQuoteQty": "291.00",
            "fills": [],
        }

        res = ex.panic_exit_all()
        assert res["closed_positions"] == 1
        assert res["errors"] == []
        ws.market_sell.assert_called_once_with("BTCUSDT", "0.006")
        assert db.get_open_positions() == []
        closed = db.get_closed_positions(10)
        assert len(closed) == 2
        reasons = {r["exit_reason"] for r in closed}
        assert reasons == {"protective_stop_partial", "PANIC_CLOSE"}
        total_pnl = sum(r["realized_pnl"] for r in closed)
        # 0.004 * (49000 - 50000) + 0.006 * (48500 - 50000) = -4.0 + -9.0 = -13.0
        assert total_pnl == pytest.approx(-13.0)


def test_orphan_adoption_persists_fee_uses_atr_and_live_market_ref(tmp_path: Path) -> None:
    import pytest

    db, state, rest, ws, ex, _ = _make_executor(tmp_path, symbols=["BTCUSDT", "ETHUSDT"])
    with db:
        ex.config.risk.sl_mode = "atr"
        ex.config.risk.atr_sl_multiplier = 1.5
        ex.config.risk.atr_tp_multiplier = 3.0
        ex.config.risk.enable_exchange_stop_loss = True
        ex.config.strategy.atr_period = 14

        # Seed 20 closed bars + 1 live bar with high-low = 2.0 (ATR = 2.0) on BTCUSDT and ETHUSDT
        candles = [
            {"open_time": 1_700_000_000_000 + i * 60_000, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}
            for i in range(21)
        ]
        state.set_candles("BTCUSDT", candles)
        state.set_candles("ETHUSDT", candles)

        # BTCUSDT: live best_bid=99.0 > ATR SL (100 - 1.5*2 = 97.0) -> protective stop placed using market_ref=99.0!
        state.update_depth("BTCUSDT", [["99.0", "5.0"]], [["99.2", "5.0"]])
        # ETHUSDT: live best_bid=96.0 <= ATR SL (97.0) -> doomed -2010 protective stop MUST be skipped!
        state.update_depth("ETHUSDT", [["96.0", "5.0"]], [["96.2", "5.0"]])

        db.upsert_trade_audit(
            order_id="8001",
            symbol="BTCUSDT",
            side="BUY",
            order_type="MARKET",
            price=100.0,
            quantity=1.0,
            executed_qty=1.0,
            status="FILLED",
            client_order_id="bot-buy-8001",
            fee_usdt=0.25,
            fee_asset="USDT",
        )
        db.upsert_trade_audit(
            order_id="8002",
            symbol="ETHUSDT",
            side="BUY",
            order_type="MARKET",
            price=100.0,
            quantity=1.0,
            executed_qty=1.0,
            status="FILLED",
            client_order_id="bot-buy-8002",
            fee_usdt=0.15,
            fee_asset="USDT",
        )
        rest.get_account.return_value = {
            "balances": [
                {"asset": "BTC", "free": "1.0", "locked": "0.0"},
                {"asset": "ETH", "free": "1.0", "locked": "0.0"},
            ]
        }
        ws.stop_loss_limit_sell.return_value = {"orderId": 9901, "status": "NEW", "origQty": "1.0"}

        captured_refs: list[tuple[str, Decimal]] = []
        orig_place = ex._place_protective_stop

        def _spy_place(sym, qty, sl, ref_price):
            captured_refs.append((sym, ref_price))
            return orig_place(sym, qty, sl, ref_price)

        ex._place_protective_stop = _spy_place
        res = ex.reconcile_positions_with_exchange()
        assert res["adopted_orphans"] == 2

        btc_pos = state.get_position("BTCUSDT")
        eth_pos = state.get_position("ETHUSDT")
        assert btc_pos is not None and eth_pos is not None
        # Persisted entry_fee_usdt from matched_buy
        assert btc_pos["entry_fee_usdt"] == pytest.approx(0.25)
        assert eth_pos["entry_fee_usdt"] == pytest.approx(0.15)
        db_rows = {r["symbol"]: r for r in db.get_open_positions()}
        assert db_rows["BTCUSDT"]["entry_fee_usdt"] == pytest.approx(0.25)
        assert db_rows["ETHUSDT"]["entry_fee_usdt"] == pytest.approx(0.15)
        # ATR bracket levels: SL = 100 - 1.5*2 = 97.0, TP = 100 + 3.0*2 = 106.0
        assert btc_pos["stop_loss_price"] == pytest.approx(97.0)
        assert btc_pos["take_profit_price"] == pytest.approx(106.0)
        # BTCUSDT placed protective stop with live best_bid market_ref (99.0); ETHUSDT skipped doomed stop!
        assert captured_refs == [("BTCUSDT", Decimal("99.0"))]
        assert btc_pos.get("protective_order_id") == 9901
        assert eth_pos.get("protective_order_id") is None
