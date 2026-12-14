"""Regression tests for Wave 1 OrderLifecycleManager / PaperExecutionBroker fixes (B2-B4, B6, B8, B10, B13, B14, B18)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.config import AppConfig, DatabaseConfig, ExchangeConfig, RiskConfig, ServerConfig, StrategyConfig
from core.database import DatabaseManager
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.paper_broker import PaperExecutionBroker
from core.risk_manager import RiskManager
from core.state import SystemState
from core.ws_client import WsApiError


def _make_filters(symbol: str = "BTCUSDT", min_notional: str = "10") -> SymbolFilterCache:
    fc = SymbolFilterCache()
    fc._filters[symbol] = SymbolFilters(
        symbol=symbol,
        base_asset=symbol.replace("USDT", ""),
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        min_notional=Decimal(min_notional),
        multiplier_down=Decimal("0.2"),
    )
    return fc


def _make_cfg(tmp_path: Path, **risk_overrides) -> AppConfig:
    risk_kwargs = {
        "paper_trading": True,
        "armed_for_live_orders": True,
        "order_quote_usdt": 100.0,
        "max_order_notional_usdt": 500.0,
        "stop_loss_pct": 2.0,
        "take_profit_pct": 5.0,
        "trailing_stop_pct": 1.0,
        "trailing_activation_pct": 0.0,
        "breakeven_trigger_pct": 0.0,
        "grid_tp_enabled": False,
        "enable_exchange_stop_loss": False,
        "enable_order_test_preflight": False,
        "max_step_dust_pct": 0.0,
    }
    risk_kwargs.update(risk_overrides)
    return AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT", "ETHUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(**risk_kwargs),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "exec.db")),
    )


def test_b2_panic_exit_promotes_and_liquidates_partial_pending_limit_buy(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, entry_order_type="LIMIT")
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        state.update_depth("BTCUSDT", [["100.5", "5.0"]], [["100.6", "5.0"]])
        rm = RiskManager(cfg.risk, state, db=db)
        rest = MagicMock()
        ws = MagicMock()
        ex = OrderLifecycleManager(cfg, ws, rest, _make_filters(), db, rm, state)

        ex._pending_entries["BTCUSDT"] = {
            "order_id": 701,
            "client_order_id": "lb-701",
            "symbol": "BTCUSDT",
            "order_type": "LIMIT",
            "limit_price": Decimal("100.0"),
            "target_qty": Decimal("1.0"),
            "current_executed_qty": Decimal("0"),
            "current_quote_qty": Decimal("0"),
            "placed_at": 1000.0,
            "created_at": 1000.0,
            "reprice_count": 0,
            "ws_fee_usdt": Decimal("0"),
            "seen_trade_ids": set(),
            "strategy_id": "volatility_v1",
        }
        rest.get_open_orders.return_value = [
            {"orderId": 701, "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "status": "PARTIALLY_FILLED"}
        ]
        ws.cancel_order.return_value = {
            "orderId": 701,
            "clientOrderId": "lb-701",
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "LIMIT",
            "status": "CANCELED",
            "executedQty": "0.40",
            "cummulativeQuoteQty": "40.00",
            "fills": [],
        }
        rest.get_account.return_value = {
            "balances": [
                {"asset": "BTC", "free": "0.40", "locked": "0.0"},
                {"asset": "USDT", "free": "960.0", "locked": "0.0"},
            ]
        }
        ws.market_sell.return_value = {
            "orderId": 702,
            "clientOrderId": "panic-702",
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.40",
            "cummulativeQuoteQty": "40.40",
            "fills": [],
        }

        res = ex.panic_exit_all()
        assert res["closed_positions"] == 1
        assert res["errors"] == []
        ws.market_sell.assert_called_once_with("BTCUSDT", "0.4")
        assert db.get_open_positions() == []
        closed = db.get_closed_positions(10)
        assert len(closed) == 1
        assert closed[0]["exit_reason"] == "PANIC_CLOSE"
        assert closed[0]["quantity"] == pytest.approx(0.4)
    finally:
        db.close()


def test_b3_partial_protective_and_partial_exit_persist_closed_partial_rows(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, enable_exchange_stop_loss=True)
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        rm = RiskManager(cfg.risk, state, db=db)
        rest = MagicMock()
        ws = MagicMock()
        ex = OrderLifecycleManager(cfg, ws, rest, _make_filters(), db, rm, state)

        # Path 1: _apply_protective_partial_fill (probed partial protective fill when free_base=0 skips market_sell)
        p1 = db.create_position("BTCUSDT", 100.0, 1.0, 100.0, 98.0, 106.0, entry_fee_usdt=0.10)
        db.update_position(p1, protective_order_id=555)
        state.set_position(
            "BTCUSDT",
            {
                "id": p1,
                "symbol": "BTCUSDT",
                "entry_price": 100.0,
                "quantity": 1.0,
                "high_water_mark": 100.0,
                "stop_loss_price": 98.0,
                "take_profit_price": 106.0,
                "protective_order_id": 555,
                "entry_fee_usdt": 0.10,
                "status": "OPEN",
            },
        )
        rest.cancel_order.side_effect = RuntimeError("-2011: Unknown order sent.")
        rest.get_order.return_value = {
            "orderId": 555,
            "status": "CANCELED",
            "executedQty": "0.40",
            "cummulativeQuoteQty": "39.20",
            "price": "98.00",
            "fills": [],
        }
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.0", "locked": "0.0"}]}
        ws.stop_loss_limit_sell.return_value = {"orderId": 556, "status": "NEW"}

        res1 = ex.on_price_tick("BTCUSDT", 97.5)
        assert res1 is not None and res1["partial"] is True
        assert res1["reason"] == "protective_stop_partial"
        open_pos = db.get_open_positions()
        assert len(open_pos) == 1
        assert open_pos[0]["quantity"] == pytest.approx(0.6)
        assert open_pos[0]["protective_order_id"] == 556
        closed1 = db.get_closed_positions(10)
        assert len(closed1) == 1
        assert closed1[0]["status"] == "CLOSED_PARTIAL"
        assert closed1[0]["exit_reason"] == "protective_stop_partial"
        assert closed1[0]["realized_pnl"] == pytest.approx(-0.84)
        assert db.get_daily_realized_pnl() == pytest.approx(-0.84)

        # Path 2: _finalize_exit_order_fill partial market exit persists CLOSED_PARTIAL + re-arms protective stop
        pos_cur = state.get_position("BTCUSDT")
        assert pos_cur is not None
        pos_cur["protective_order_id"] = None
        state.set_position("BTCUSDT", pos_cur)
        ws.stop_loss_limit_sell.return_value = {"orderId": 557, "status": "NEW"}
        partial_exit_order = {
            "orderId": 777,
            "clientOrderId": "exit-777",
            "status": "PARTIALLY_FILLED",
            "type": "MARKET",
            "executedQty": "0.30",
            "cummulativeQuoteQty": "30.00",
            "fills": [],
        }
        res2 = ex._finalize_exit_order_fill(
            "BTCUSDT",
            pos_cur,
            partial_exit_order,
            Decimal("0.60"),
            "take_profit",
            Decimal("100.0"),
            Decimal("100.0"),
            p1,
        )
        assert res2 is not None and res2["partial"] is True
        assert state.get_position("BTCUSDT")["quantity"] == pytest.approx(0.3)
        assert state.get_position("BTCUSDT")["protective_order_id"] == 557
        closed2 = db.get_closed_positions(10)
        assert len(closed2) == 2
        assert rm._pending_partial_pnl["BTCUSDT"] == pytest.approx(closed1[0]["realized_pnl"] + closed2[0]["realized_pnl"])
    finally:
        db.close()


def test_b4_dangling_protective_stop_repaired_on_live_cancel_and_shadow_restart(tmp_path: Path) -> None:
    # 1. Live cancel + reconcile_open_orders + _amend_protective_stop -2011 recovery
    cfg = _make_cfg(tmp_path, enable_exchange_stop_loss=True)
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        state.update_depth("BTCUSDT", [["100.0", "5.0"]], [["100.1", "5.0"]])
        rm = RiskManager(cfg.risk, state, db=db)
        rest = MagicMock()
        ws = MagicMock()
        ex = OrderLifecycleManager(cfg, ws, rest, _make_filters(), db, rm, state)

        pid = db.create_position("BTCUSDT", 100.0, 1.0, 100.0, 98.0, 106.0)
        db.update_position(pid, protective_order_id=888)
        state.set_position(
            "BTCUSDT",
            {
                "id": pid,
                "symbol": "BTCUSDT",
                "entry_price": 100.0,
                "quantity": 1.0,
                "high_water_mark": 100.0,
                "stop_loss_price": 98.0,
                "take_profit_price": 106.0,
                "protective_order_id": 888,
                "status": "OPEN",
            },
        )
        rest.get_open_orders.return_value = []
        rest.get_order.return_value = {"orderId": 888, "status": "CANCELED", "executedQty": "0"}
        ws.stop_loss_limit_sell.return_value = {"orderId": 889, "status": "NEW"}

        ex.reconcile_open_orders()
        assert state.get_position("BTCUSDT")["protective_order_id"] == 889
        assert db.get_open_positions()[0]["protective_order_id"] == 889

        # Also _amend_protective_stop recovers from -2011 by placing fresh stop
        ws.cancel_replace_order.side_effect = WsApiError(-2011, "Unknown order sent.")
        rest.get_order.return_value = {"orderId": 889, "status": "CANCELED", "executedQty": "0"}
        ws.stop_loss_limit_sell.return_value = {"orderId": 890, "status": "NEW"}
        outcome = ex._amend_protective_stop("BTCUSDT", 99.0, old_sl=98.0, ref_price=101.0)
        assert outcome == "placed"
        assert state.get_position("BTCUSDT")["protective_order_id"] == 890
    finally:
        db.close()

    # 2. Shadow PaperExecutionBroker restart recovery
    shadow_db = DatabaseManager(str(tmp_path / "shadow_restart.db"))
    try:
        flt = _make_filters()
        depth_eng = MagicMock()
        depth_eng.get_orderbook.return_value = ([[100.0, 10.0]], [[100.1, 10.0]])

        st1 = SystemState()
        st1.update_depth("BTCUSDT", [["100.0", "10.0"]], [["100.1", "10.0"]])
        cfg_sh = _make_cfg(tmp_path, enable_exchange_stop_loss=True)
        cfg_sh.database.path = str(tmp_path / "shadow_restart.db")
        broker1 = PaperExecutionBroker(depth_engine=depth_eng, filters=flt, db=shadow_db, state=st1, config=cfg_sh.risk)
        broker1.start()
        ex1 = OrderLifecycleManager(cfg_sh, broker1, broker1, flt, shadow_db, RiskManager(cfg_sh.risk, st1, db=shadow_db), st1)
        pos1 = ex1.open_position("BTCUSDT", 100.05)
        assert pos1 is not None and pos1["protective_order_id"] is not None
        old_prot_id = pos1["protective_order_id"]
        assert len(broker1.get_open_orders("BTCUSDT")) == 1

        # Simulate restart: fresh PaperExecutionBroker has empty ephemeral _open_orders
        st2 = SystemState()
        st2.update_depth("BTCUSDT", [["100.0", "10.0"]], [["100.1", "10.0"]])
        broker2 = PaperExecutionBroker(depth_engine=depth_eng, filters=flt, db=shadow_db, state=st2, config=cfg_sh.risk)
        broker2.start()
        assert broker2.get_open_orders("BTCUSDT") == []
        ex2 = OrderLifecycleManager(cfg_sh, broker2, broker2, flt, shadow_db, RiskManager(cfg_sh.risk, st2, db=shadow_db), st2)
        ex2.restore_state()
        ex2.reconcile_open_orders()

        rearmed = st2.get_position("BTCUSDT")
        assert rearmed is not None
        assert rearmed["protective_order_id"] is not None
        assert rearmed["protective_order_id"] != old_prot_id
        assert len(broker2.get_open_orders("BTCUSDT")) == 1
    finally:
        shadow_db.close()


def test_b6_b8_reconcile_empty_without_filters_and_restore_pending_entries(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        rm = RiskManager(cfg.risk, state, db=db)
        rest = MagicMock()
        ws = MagicMock()
        # Empty SymbolFilterCache (get_filters returns None)
        ex = OrderLifecycleManager(cfg, ws, rest, SymbolFilterCache(), db, rm, state)

        # B8: active BUY LIMIT/LIMIT_MAKER orders restored unless symbol already has open position
        db.upsert_trade_audit(
            order_id="1001", symbol="BTCUSDT", side="BUY", order_type="LIMIT",
            price=100.0, quantity=0.5, executed_qty=0.1, status="PARTIALLY_FILLED", client_order_id="cid-1001",
        )
        db.upsert_trade_audit(
            order_id="1002", symbol="ETHUSDT", side="BUY", order_type="LIMIT_MAKER",
            price=200.0, quantity=0.5, executed_qty=0.0, status="NEW", client_order_id="cid-1002",
        )
        # ETHUSDT has an open position; XYZUSDT has an open position with 0 exchange balance & no filters (B6)
        db.create_position("ETHUSDT", 200.0, 0.5, 200.0, 195.0, 210.0)
        xyz_pid = db.create_position("XYZUSDT", 10.0, 5.0, 10.0, 9.5, 11.0)

        ex.restore_state()
        assert "BTCUSDT" in ex._pending_entries
        assert ex._pending_entries["BTCUSDT"]["order_id"] == 1001
        assert "ETHUSDT" not in ex._pending_entries
        assert 1001 in ex._tracked_orders

        rest.get_account.return_value = {"balances": [{"asset": "ETH", "free": "0.5", "locked": "0.0"}]}
        rec = ex.reconcile_positions_with_exchange()
        assert rec["closed_stale"] == 1
        open_syms = {p["symbol"] for p in db.get_open_positions()}
        assert open_syms == {"ETHUSDT"}
        assert xyz_pid not in {p["id"] for p in db.get_open_positions()}
    finally:
        db.close()


def test_b10_b13_b14_b18_atr_initial_sl_grid_dust_manual_dust_and_sl_persist_guard(tmp_path: Path) -> None:
    # B10: initial_stop_loss_price persists & drives ATR 1R evaluation
    cfg = _make_cfg(
        tmp_path,
        sl_mode="atr",
        stop_loss_pct=1.0,  # would be 99.0 if recomputed, but ATR initial SL is 95.0 (1R = 5.0)
        take_profit_pct=10.0,
        trailing_stop_pct=2.0,
        trailing_activation_pct=0.0,
        trailing_rsi_exhaustion_threshold=50.0,
        trailing_rsi_tighten_factor=0.5,
    )
    cfg.strategy.rsi_period = 2
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        rm = RiskManager(cfg.risk, state, db=db)
        rest = MagicMock()
        ws = MagicMock()
        ex = OrderLifecycleManager(cfg, ws, rest, _make_filters(), db, rm, state)

        pid = db.create_position(
            "BTCUSDT", 100.0, 1.0, 100.0, 95.0, 115.0, initial_stop_loss_price=95.0
        )
        assert db.get_open_positions()[0]["initial_stop_loss_price"] == pytest.approx(95.0)
        state.set_candles(
            "BTCUSDT",
            [{"close": "10"}, {"close": "12"}, {"close": "13"}, {"close": "11"}, {"close": "11"}],
        )
        state.set_position(
            "BTCUSDT",
            {
                "id": pid,
                "symbol": "BTCUSDT",
                "entry_price": 100.0,
                "quantity": 1.0,
                "high_water_mark": 102.0,
                "stop_loss_price": 98.5,
                "initial_stop_loss_price": 95.0,
                "take_profit_price": 115.0,
                "entry_fee_usdt": 0.0,
                "status": "OPEN",
            },
        )
        # At 101.0: gain is +1.0 (< 5.0 1R ATR stop!), so RSI tightening must NOT fire (102*(1-0.02)=99.96 < 101.0;
        # if 1R had wrongly used 1% stop_loss_pct=99.0, tightened trail 102*(1-0.01)=100.98 would stay <= 101,
        # check at 100.5 where normal trail=99.96 holds while tightened trail=100.98 would exit!).
        assert ex.on_price_tick("BTCUSDT", 100.5) is None
        ws.market_sell.assert_not_called()

        # B13: Grid TP dust-final close accounts unsold dust cost & notifies
        notifier = MagicMock()
        cfg_grid = _make_cfg(
            tmp_path,
            grid_tp_enabled=True,
            grid_tp_steps=[
                {"target_pct": 2.0, "sell_share_pct": 89.0},
                {"target_pct": 5.0, "sell_share_pct": 11.0},
            ],
        )
        cfg_grid.database.path = str(tmp_path / "grid.db")
        db_grid = DatabaseManager(cfg_grid.database.path)
        try:
            st_g = SystemState()
            ex_g = OrderLifecycleManager(
                cfg_grid, ws, rest, _make_filters(min_notional="10"), db_grid, RiskManager(cfg_grid.risk, st_g, db=db_grid), st_g, notifier=notifier
            )
            gp_id = db_grid.create_position("BTCUSDT", 100.0, 1.0, 100.0, 98.0, 110.0, entry_fee_usdt=0.20)
            st_g.set_position(
                "BTCUSDT",
                {
                    "id": gp_id,
                    "symbol": "BTCUSDT",
                    "entry_price": 100.0,
                    "quantity": 1.0,
                    "initial_quantity": 1.0,
                    "high_water_mark": 100.0,
                    "stop_loss_price": 98.0,
                    "take_profit_price": 110.0,
                    "entry_fee_usdt": 0.20,
                    "status": "OPEN",
                },
            )
            rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "1.0", "locked": "0.0"}]}
            ws.market_sell.return_value = {
                "orderId": 910,
                "status": "FILLED",
                "type": "MARKET",
                "executedQty": "0.89",
                "cummulativeQuoteQty": "80.10",  # fills at 90.0 so remaining 0.11*90=9.90 < min_notional 10 (dust!)
                "fills": [],
            }
            g_res = ex_g.on_price_tick("BTCUSDT", 103.0)
            assert g_res is not None and g_res["partial"] is False
            # Gross 0.89*(90-100)=-8.90 - fee 0.20 - unsold dust cost (0.11*100=11.0) = -20.10
            assert g_res["realized_pnl"] == pytest.approx(-20.10)
            notifier.notify.assert_called()
        finally:
            db_grid.close()

        # B14: Manual close dust guard closes cleanly as CLOSED_DUST without market_sell
        ws.market_sell.reset_mock()
        dust_id = db.create_position("BTCUSDT", 100.0, 0.005, 100.0, 98.0, 105.0)
        state.set_position(
            "BTCUSDT",
            {
                "id": dust_id,
                "symbol": "BTCUSDT",
                "entry_price": 100.0,
                "quantity": 0.005,
                "high_water_mark": 100.0,
                "stop_loss_price": 98.0,
                "take_profit_price": 105.0,
                "status": "OPEN",
            },
        )
        m_res = ex._close_manual_sync(dust_id)
        assert m_res["status"] == "CLOSED_DUST"
        ws.market_sell.assert_not_called()

        # B18: enable_exchange_stop_loss=True does NOT persist raised trailing SL if _amend_protective_stop returns unchanged
        cfg_sl = _make_cfg(
            tmp_path,
            enable_exchange_stop_loss=True,
            breakeven_trigger_pct=0.01,
            breakeven_fee_buffer_pct=0.0,
            trailing_stop_pct=1.0,
            take_profit_pct=20.0,
        )
        cfg_sl.database.path = str(tmp_path / "sl_guard.db")
        db_sl = DatabaseManager(cfg_sl.database.path)
        try:
            st_sl = SystemState()
            st_sl.update_depth("BTCUSDT", [["102.0", "5.0"]], [["102.1", "5.0"]])
            ws_sl = MagicMock()
            rest_sl = MagicMock()
            ex_sl = OrderLifecycleManager(cfg_sl, ws_sl, rest_sl, _make_filters(), db_sl, RiskManager(cfg_sl.risk, st_sl, db=db_sl), st_sl)
            sl_pid = db_sl.create_position("BTCUSDT", 100.0, 1.0, 100.0, 98.0, 120.0)
            db_sl.update_position(sl_pid, protective_order_id=950)
            st_sl.set_position(
                "BTCUSDT",
                {
                    "id": sl_pid,
                    "symbol": "BTCUSDT",
                    "entry_price": 100.0,
                    "quantity": 1.0,
                    "high_water_mark": 100.0,
                    "stop_loss_price": 98.0,
                    "take_profit_price": 120.0,
                    "protective_order_id": 950,
                    "entry_fee_usdt": 0.0,
                    "status": "OPEN",
                },
            )
            # Amend fails transiently -> "unchanged" -> stop_loss_price must stay 98.0
            ws_sl.cancel_replace_order.side_effect = RuntimeError("timeout")
            ex_sl.on_price_tick("BTCUSDT", 102.0)
            assert st_sl.get_position("BTCUSDT")["stop_loss_price"] == pytest.approx(98.0)
            assert db_sl.get_open_positions()[0]["stop_loss_price"] == pytest.approx(98.0)

            # Amend succeeds -> raised SL persisted in state & DB
            ws_sl.cancel_replace_order.side_effect = None
            ws_sl.cancel_replace_order.return_value = {
                "cancelResult": "SUCCESS",
                "newOrderResult": "SUCCESS",
                "cancelResponse": {"orderId": 950, "status": "CANCELED"},
                "newOrderResponse": {"orderId": 951, "status": "NEW", "side": "SELL", "type": "STOP_LOSS_LIMIT"},
            }
            ex_sl.on_price_tick("BTCUSDT", 103.0)
            assert st_sl.get_position("BTCUSDT")["stop_loss_price"] > 98.0
            assert db_sl.get_open_positions()[0]["stop_loss_price"] > 98.0
            assert db_sl.get_open_positions()[0]["protective_order_id"] == 951
        finally:
            db_sl.close()
    finally:
        db.close()


def test_iter2_amend_restored_does_not_persist_higher_sl_and_panic_partial_sell_records_partial(
    tmp_path: Path,
) -> None:
    # 1. _amend_protective_stop returning "restored" keeps old_sl in on_price_tick & reverts in update_position_stops
    cfg = _make_cfg(
        tmp_path,
        enable_exchange_stop_loss=True,
        breakeven_trigger_pct=0.01,
        breakeven_fee_buffer_pct=0.0,
        trailing_stop_pct=1.0,
        take_profit_pct=20.0,
    )
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        state.update_depth("BTCUSDT", [["102.0", "5.0"]], [["102.1", "5.0"]])
        rm = RiskManager(cfg.risk, state, db=db)
        rest = MagicMock()
        ws = MagicMock()
        ex = OrderLifecycleManager(cfg, ws, rest, _make_filters(), db, rm, state)

        pid = db.create_position("BTCUSDT", 100.0, 1.0, 100.0, 98.0, 120.0)
        db.update_position(pid, protective_order_id=601)
        state.set_position(
            "BTCUSDT",
            {
                "id": pid,
                "symbol": "BTCUSDT",
                "entry_price": 100.0,
                "quantity": 1.0,
                "high_water_mark": 100.0,
                "stop_loss_price": 98.0,
                "take_profit_price": 120.0,
                "protective_order_id": 601,
                "entry_fee_usdt": 0.0,
                "status": "OPEN",
            },
        )
        # -2021 cancels old stop (601), new_sl fails, fallback places old_sl (602) -> returns "restored"
        ws.cancel_replace_order.side_effect = WsApiError(
            -2021,
            "Order cancel-replace partially failed.",
            data={"cancelResult": "SUCCESS", "newOrderResult": "FAILURE"},
        )
        ws.stop_loss_limit_sell.return_value = {"orderId": 602, "status": "NEW"}
        outcome = ex._amend_protective_stop("BTCUSDT", 100.0, old_sl=98.0, ref_price=102.0)
        assert outcome == "restored"
        assert state.get_position("BTCUSDT")["protective_order_id"] == 602

        # on_price_tick must NOT persist raised SL when _amend_protective_stop returns "restored"
        ex.on_price_tick("BTCUSDT", 102.0)
        assert state.get_position("BTCUSDT")["stop_loss_price"] == pytest.approx(98.0)
        assert db.get_open_positions()[0]["stop_loss_price"] == pytest.approx(98.0)
        assert db.get_open_positions()[0]["protective_order_id"] == 603 or db.get_open_positions()[0]["protective_order_id"] == 602

        # update_position_stops must revert DB/state back to prev_sl (98.0) and raise RuntimeError
        ws.stop_loss_limit_sell.return_value = {"orderId": 604, "status": "NEW"}
        with pytest.raises(RuntimeError, match="Failed to amend exchange protective stop"):
            ex.update_position_stops(pid, stop_loss_price=99.5)
        assert state.get_position("BTCUSDT")["stop_loss_price"] == pytest.approx(98.0)
        assert db.get_open_positions()[0]["stop_loss_price"] == pytest.approx(98.0)

        # 2. panic_exit_all Step 4 partial market sell records CLOSED_PARTIAL & RiskManager partial leg
        rest.get_open_orders.return_value = []
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "1.0", "locked": "0.0"}]}
        ws.market_sell.return_value = {
            "orderId": 610,
            "clientOrderId": "panic-part-610",
            "status": "PARTIALLY_FILLED",
            "type": "MARKET",
            "executedQty": "0.40",
            "cummulativeQuoteQty": "40.80",
            "fills": [],
        }
        p_res = ex.panic_exit_all()
        assert p_res["closed_positions"] == 0
        assert any("Partial panic sell" in e for e in p_res["errors"])
        open_rows = db.get_open_positions()
        assert len(open_rows) == 1
        assert open_rows[0]["quantity"] == pytest.approx(0.6)
        assert open_rows[0]["protective_order_id"] is None
        closed_rows = db.get_closed_positions(10)
        assert len(closed_rows) == 1
        assert closed_rows[0]["status"] == "CLOSED_PARTIAL"
        assert closed_rows[0]["exit_reason"] == "PANIC_CLOSE_PARTIAL"
        assert closed_rows[0]["realized_pnl"] == pytest.approx(0.8)
        assert rm._pending_partial_pnl["BTCUSDT"] == pytest.approx(0.8)
    finally:
        db.close()


def test_close_dust_probes_2011_protective_fill_and_flushes_stranded_partial_pnl(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, paper_trading=True, armed_for_live_orders=False, enable_exchange_stop_loss=True)
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        state.is_running = True
        state.update_depth("BTCUSDT", [["98.0", "5.0"]], [["98.2", "5.0"]])
        rm = RiskManager(cfg.risk, state, db=db)
        rest = MagicMock()
        ws = MagicMock()
        ws.get_order = None
        ex = OrderLifecycleManager(cfg, ws, rest, _make_filters(), db, rm, state)

        # Case 1: -2011 on protective cancel during dust close -> probe confirms FILLED -> real PnL settled!
        pid1 = db.create_position("BTCUSDT", 100.0, 0.5, 100.0, 98.0, 105.0)
        db.update_position(pid1, protective_order_id=7101)
        pos1 = {
            "id": pid1,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 0.5,
            "high_water_mark": 100.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 105.0,
            "protective_order_id": 7101,
            "entry_fee_usdt": 0.0,
            "status": "OPEN",
        }
        state.set_position("BTCUSDT", pos1)
        rest.cancel_order.side_effect = RuntimeError("-2011: Unknown order sent.")
        rest.get_order.return_value = {
            "orderId": 7101,
            "status": "FILLED",
            "type": "STOP_LOSS_LIMIT",
            "executedQty": "0.5",
            "cummulativeQuoteQty": "49.0",
            "price": "98.0",
            "fills": [],
        }
        rest.get_my_trades.return_value = []
        settled = ex._close_dust_position(
            "BTCUSDT", pos1, pid1, Decimal("0.5"), Decimal("0"), Decimal("98.0"), context_reason="stop_loss"
        )
        assert settled is not None
        assert settled["realized_pnl"] == pytest.approx(-1.0)
        closed1 = db.get_closed_positions(10)
        assert closed1[0]["status"] == "CLOSED"
        assert closed1[0]["exit_reason"] == "exchange_stop"
        assert closed1[0]["realized_pnl"] == pytest.approx(-1.0)

        # Case 2: Genuine dust close flushes stranded _pending_partial_pnl into RiskManager accounting
        rm.record_trade_result("ETHUSDT", Decimal("4.5"), is_partial=True, notional_usdt=50.0)
        assert "ETHUSDT" in rm._pending_partial_pnl
        pid2 = db.create_position("ETHUSDT", 100.0, 0.001, 100.0, 98.0, 105.0)
        pos2 = {
            "id": pid2,
            "symbol": "ETHUSDT",
            "entry_price": 100.0,
            "quantity": 0.001,
            "high_water_mark": 100.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 105.0,
            "entry_fee_usdt": 0.0,
            "status": "OPEN",
        }
        state.set_position("ETHUSDT", pos2)
        ex._close_dust_position(
            "ETHUSDT", pos2, pid2, Decimal("0.001"), Decimal("0"), Decimal("100.0"), context_reason="stop_loss"
        )
        assert "ETHUSDT" not in rm._pending_partial_pnl
        assert rm._rolling_pnl_history[-1] == pytest.approx(4.5)

        # Case 3: _finalize_exit_order_fill includes probed_partial_qty in CUSUM notional
        captured_notional: list[float] = []
        orig_rec = rm.record_trade_result

        def _spy(sym, pnl, **kw):
            captured_notional.append(kw.get("notional_usdt"))
            return orig_rec(sym, pnl, **kw)

        rm.record_trade_result = _spy
        pid3 = db.create_position("BTCUSDT", 100.0, 1.0, 100.0, 98.0, 105.0)
        pos3 = {
            "id": pid3,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 1.0,
            "high_water_mark": 100.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 105.0,
            "entry_fee_usdt": 0.0,
            "status": "OPEN",
        }
        state.set_position("BTCUSDT", pos3)
        ex._finalize_exit_order_fill(
            "BTCUSDT",
            pos3,
            {
                "orderId": 7201,
                "status": "FILLED",
                "type": "MARKET",
                "executedQty": "0.6",
                "cummulativeQuoteQty": "61.2",
                "fills": [],
            },
            Decimal("0.6"),
            "take_profit",
            Decimal("102.0"),
            Decimal("100.0"),
            pid3,
            probed_partial_pnl=Decimal("0.4"),
            probed_partial_fee=Decimal("0"),
            probed_partial_qty=Decimal("0.4"),
        )
        # Notional MUST include both executed_qty (0.6) and probed_partial_qty (0.4) -> 100.0 * 1.0 = 100.0
        assert captured_notional[-1] == pytest.approx(100.0)
    finally:
        db.close()
