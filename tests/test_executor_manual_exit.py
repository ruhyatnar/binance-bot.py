from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest

from tests.test_executor_audit_fixes import _make_executor


def _seed(db, state, qty=0.01, protective=None):
    pid = db.create_position(
        symbol="BTCUSDT", entry_price=50000.0, quantity=qty, high_water_mark=50000.0,
        stop_loss_price=49000.0, take_profit_price=52000.0,
    )
    pos = {"id": pid, "symbol": "BTCUSDT", "side": "BUY", "quantity": qty,
           "entry_price": 50000.0, "high_water_mark": 50000.0,
           "stop_loss_price": 49000.0, "take_profit_price": 52000.0, "status": "OPEN"}
    if protective is not None:
        pos["protective_order_id"] = protective
        db.update_position(pid, protective_order_id=protective)
    state.set_position("BTCUSDT", pos)
    return pid


def _sell_order(qty="0.01", price="51000"):
    return {"orderId": 9, "status": "FILLED", "executedQty": qty,
            "cummulativeQuoteQty": str(float(qty) * float(price)),
            "fills": [{"price": price, "qty": qty, "commission": "0.1", "commissionAsset": "USDT"}]}


def test_manual_close_records_pnl_and_trade_result(tmp_path: Path) -> None:
    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = _seed(db, state)
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.01", "locked": "0"}]}
        ws.market_sell.return_value = _sell_order()
        seen = []
        ex.risk_manager.record_trade_result = lambda s, p: seen.append((s, p))
        res = asyncio.run(ex.close_position_manual(pid))
        assert res["status"] == "CLOSED"
        assert state.get_position("BTCUSDT") is None
        assert len(seen) == 1 and seen[0][1] > 0
        assert state.get_daily_pnl() > 0
        assert not db.get_open_positions()


def test_manual_close_zero_executed_keeps_position(tmp_path: Path) -> None:
    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = _seed(db, state)
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.01", "locked": "0"}]}
        ws.market_sell.return_value = {"orderId": 9, "status": "EXPIRED", "executedQty": "0"}
        with pytest.raises(RuntimeError):
            asyncio.run(ex.close_position_manual(pid))
        assert state.get_position("BTCUSDT") is not None
        assert db.get_open_positions()
        assert "BTCUSDT" not in ex._in_flight_symbols


def test_manual_close_caps_qty_and_errors_distinct(tmp_path: Path) -> None:
    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = _seed(db, state)
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.005", "locked": "0"}]}
        ws.market_sell.return_value = _sell_order("0.005")
        asyncio.run(ex.close_position_manual(pid))
        assert ws.market_sell.call_args[0][1] == "0.005"
        with pytest.raises(LookupError):
            asyncio.run(ex.close_position_manual(9999))


def test_manual_close_blocked_when_in_flight(tmp_path: Path) -> None:
    db, state, _rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = _seed(db, state)
        ex._in_flight_symbols.add("BTCUSDT")
        with pytest.raises(RuntimeError):
            asyncio.run(ex.close_position_manual(pid))
        ws.market_sell.assert_not_called()


def test_update_stops_validation(tmp_path: Path) -> None:
    db, state, _rest, _ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = _seed(db, state)
        state.depth_by_symbol["BTCUSDT"] = {"mid_price": 50000.0, "bids": [], "asks": []}
        for kw in ({"stop_loss_price": float("nan")}, {"take_profit_price": float("inf")},
                   {"stop_loss_price": 51000.0}, {"take_profit_price": 49500.0}):
            with pytest.raises(ValueError):
                ex.update_position_stops(pid, **kw)
        out = ex.update_position_stops(pid, stop_loss_price=49500.0, take_profit_price=53000.0)
        assert out["stop_loss_price"] == 49500.0


def test_update_stops_blocked_when_in_flight(tmp_path: Path) -> None:
    db, state, rest, _ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = _seed(db, state, protective=2002)
        ex._in_flight_symbols.add("BTCUSDT")
        with pytest.raises(RuntimeError):
            ex.update_position_stops(pid, stop_loss_price=49500.0)
        assert db.get_open_positions()[0]["stop_loss_price"] == 49000.0
        assert state.get_position("BTCUSDT")["stop_loss_price"] == 49000.0
        rest.cancel_order.assert_not_called()


def test_open_position_post_fill_failure_still_tracked(tmp_path: Path) -> None:
    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        ex.config.risk.paper_trading = True
        ws.market_buy.return_value = {"orderId": 1, "status": "FILLED", "executedQty": "0.001",
                                      "cummulativeQuoteQty": "50", "fills": []}
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.001", "locked": "0"}]}
        orig = db.create_position
        calls = {"n": 0}

        def flaky(**kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("db down")
            return orig(**kw)

        db.create_position = flaky
        ex.open_position("BTCUSDT", 50000.0)
        assert state.get_position("BTCUSDT") is not None
        ws.market_sell.assert_not_called()


def test_exec_report_protective_fill_closes_position(tmp_path: Path) -> None:
    db, state, _rest, _ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = _seed(db, state, protective=777)
        seen = []
        ex.risk_manager.record_trade_result = lambda s, p: seen.append((s, p))
        ex.handle_execution_report({"i": 777, "s": "BTCUSDT", "S": "SELL", "o": "STOP_LOSS_LIMIT",
                                    "p": "48900", "q": "0.01", "z": "0.01", "Z": "490.0",
                                    "X": "FILLED", "c": "x"})
        assert state.get_position("BTCUSDT") is None
        assert not db.get_open_positions()
        assert len(seen) == 1 and seen[0][1] < 0


def test_exec_report_db_error_does_not_abort_state(tmp_path: Path) -> None:
    db, _state, _rest, _ws, ex, _ = _make_executor(tmp_path)
    with db:
        def boom(**kw):
            raise RuntimeError("db")

        db.upsert_trade_audit = boom
        ex.handle_execution_report({"i": 5, "s": "BTCUSDT", "S": "BUY", "o": "LIMIT", "p": "1",
                                    "q": "1", "z": "0", "X": "NEW", "c": "c"})
        assert 5 in ex._tracked_orders


def test_open_inflight_counts_toward_max(tmp_path: Path) -> None:
    db, _state, _rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        ex.risk_manager.config.max_open_positions = 1
        ex._in_flight_symbols.add("ETHUSDT")
        assert ex.open_position("BTCUSDT", 50000.0) is None
        ws.market_buy.assert_not_called()


def test_failed_exit_backs_off(tmp_path: Path) -> None:
    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        _seed(db, state)
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.01", "locked": "0"}]}
        ws.market_sell.side_effect = RuntimeError("net")
        ex.on_price_tick("BTCUSDT", 48000.0)
        ex.on_price_tick("BTCUSDT", 48000.0)
        assert ws.market_sell.call_count == 1


def test_panic_records_trade_result(tmp_path: Path) -> None:
    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        _seed(db, state)
        rest.get_open_orders.return_value = []
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.01", "locked": "0"}]}
        ws.market_sell.return_value = _sell_order()
        seen = []
        ex.risk_manager.record_trade_result = lambda s, p: seen.append((s, p))
        ex.panic_exit_all()
        assert len(seen) == 1


def test_reconcile_stale_zero_balance_rechecked(tmp_path: Path) -> None:
    db, state, rest, _ws, ex, _ = _make_executor(tmp_path)
    with db:
        pid = _seed(db, state)
        rest.get_account.side_effect = [
            {"balances": [{"asset": "BTC", "free": "0", "locked": "0"}]},
            {"balances": [{"asset": "BTC", "free": "0.01", "locked": "0"}]},
        ]
        res = ex.reconcile_positions_with_exchange()
        assert res["closed_stale"] == 0
        assert db.get_open_positions()


def test_panic_exit_settles_filled_protective_stop_with_real_pnl(tmp_path: Path) -> None:
    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        _seed(db, state, qty=0.01, protective=2002)
        rest.get_open_orders.return_value = [
            {"orderId": 2002, "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_LOSS_LIMIT", "status": "NEW"}
        ]
        ws.cancel_order.side_effect = RuntimeError("-2011: Unknown order sent.")
        rest.get_order.return_value = {
            "orderId": 2002,
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_LOSS_LIMIT",
            "status": "FILLED",
            "executedQty": "0.01",
            "cummulativeQuoteQty": "490.00",
            "price": "49000.00",
            "fills": [],
        }
        rest.get_my_trades.return_value = []
        # Base balance is already 0 after protective stop filled
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0", "locked": "0"}]}

        res = ex.panic_exit_all()
        assert res["closed_positions"] == 1
        assert res["errors"] == []
        ws.market_sell.assert_not_called()
        assert state.get_position("BTCUSDT") is None
        assert db.get_open_positions() == []
        closed = db.get_closed_positions(10)
        assert len(closed) == 1
        assert closed[0]["status"] == "CLOSED"
        assert closed[0]["exit_reason"] == "exchange_stop"
        # Entry 50000 * 0.01 = 500, exit 49000 * 0.01 = 490 -> realized PnL = -10.0 (NOT 0.0 / CLOSED_DUST)
        assert closed[0]["realized_pnl"] == pytest.approx(-10.0)


def test_panic_exit_preserves_open_position_when_balance_locked_or_stop_cancel_failed(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        ex.notifier = MagicMock()
        _seed(db, state, qty=0.01, protective=2002)
        rest.get_open_orders.return_value = [
            {"orderId": 2002, "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_LOSS_LIMIT", "status": "NEW"}
        ]
        ws.cancel_order.side_effect = RuntimeError("transient cancel timeout")
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0", "locked": "0.01"}]}

        res = ex.panic_exit_all()
        assert res["closed_positions"] == 0
        assert any("locked=" in err for err in res["errors"])
        ws.market_sell.assert_not_called()
        # Position MUST stay OPEN in both DB and state (NEVER deleted as CLOSED_DUST)
        assert state.get_position("BTCUSDT") is not None
        open_pos = db.get_open_positions()
        assert len(open_pos) == 1
        assert open_pos[0]["status"] == "OPEN"
        assert db.get_closed_positions(10) == []
        assert ex.notifier.notify.called
        assert any(c.kwargs.get("level") == "CRITICAL" for c in ex.notifier.notify.call_args_list)


def test_panic_exit_preserves_open_position_when_stop_probe_fails_transiently(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        ex.notifier = MagicMock()
        _seed(db, state, qty=0.01, protective=2002)
        rest.get_open_orders.return_value = [
            {"orderId": 2002, "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_LOSS_LIMIT", "status": "NEW"}
        ]
        ws.cancel_order.side_effect = RuntimeError("-2011: Unknown order sent.")
        ws.get_order.side_effect = TimeoutError("ws get_order timeout")
        rest.get_order.side_effect = TimeoutError("rest get_order timeout")
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0", "locked": "0"}]}

        res = ex.panic_exit_all()
        assert res["closed_positions"] == 0
        assert len(res["errors"]) >= 1
        assert any("prot_probe_uncertain=True" in err for err in res["errors"])
        ws.market_sell.assert_not_called()
        assert state.get_position("BTCUSDT") is not None
        open_pos = db.get_open_positions()
        assert len(open_pos) == 1
        assert open_pos[0]["status"] == "OPEN"
        assert db.get_closed_positions(10) == []
        assert ex.notifier.notify.called
        assert any(c.kwargs.get("level") == "CRITICAL" for c in ex.notifier.notify.call_args_list)


def test_cancel_order_manual_inflight_guard_partial_fill_and_audit(tmp_path: Path) -> None:
    db, state, rest, ws, ex, _ = _make_executor(tmp_path)
    with db:
        ex.config.risk.paper_trading = True

        # 1) Respects _in_flight_symbols
        ex._in_flight_symbols.add("BTCUSDT")
        with pytest.raises(RuntimeError, match="already in flight"):
            ex.cancel_order_manual("BTCUSDT", 555)
        ws.cancel_order.assert_not_called()
        ex._in_flight_symbols.discard("BTCUSDT")

        # 2) Pending BUY partial fill on manual cancel -> settles position & upserts CANCELED in trade_audit
        ex._pending_entries["BTCUSDT"] = {
            "order_id": 6001,
            "client_order_id": "lb-6001",
            "symbol": "BTCUSDT",
            "order_type": "LIMIT",
            "limit_price": Decimal("50000.0"),
            "target_qty": Decimal("0.01"),
            "target_quote_usdt": Decimal("500.0"),
            "prior_executed_qty": Decimal("0"),
            "prior_quote_qty": Decimal("0"),
            "prior_fee_usdt": Decimal("0"),
            "current_executed_qty": Decimal("0"),
            "current_quote_qty": Decimal("0"),
        }
        ex._tracked_orders[6001] = {"orderId": 6001, "symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "status": "NEW"}
        ws.cancel_order.return_value = {
            "orderId": 6001,
            "clientOrderId": "lb-6001",
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "LIMIT",
            "status": "CANCELED",
            "origQty": "0.01",
            "executedQty": "0.005",
            "cummulativeQuoteQty": "250.0",
            "fills": [],
        }
        rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "0.005", "locked": "0"}]}
        res_buy = ex.cancel_order_manual("BTCUSDT", 6001)
        assert res_buy["status"] == "CANCELED"
        assert "BTCUSDT" not in ex._pending_entries
        assert 6001 not in ex._tracked_orders
        pos = state.get_position("BTCUSDT")
        assert pos is not None and pos["quantity"] == pytest.approx(0.005)
        audit_rows = db.get_recent_trade_audit(limit=10)
        assert any(r["order_id"] == "6001" and r["status"] == "CANCELED" for r in audit_rows)

        # 3) Protective SELL returns -2011 -> probes get_order -> FILLED -> closes position with real PnL
        pid = int(pos["id"])
        pos["protective_order_id"] = 6002
        db.update_position(pid, protective_order_id=6002)
        state.set_position("BTCUSDT", pos)
        ws.cancel_order.side_effect = RuntimeError("-2011: Unknown order sent.")
        ws.get_order = None
        rest.get_order.return_value = {
            "orderId": 6002,
            "symbol": "BTCUSDT",
            "side": "SELL",
            "type": "STOP_LOSS_LIMIT",
            "status": "FILLED",
            "origQty": "0.005",
            "executedQty": "0.005",
            "cummulativeQuoteQty": "245.0",
            "price": "49000.0",
            "fills": [],
        }
        rest.get_my_trades.return_value = []
        res_prot = ex.cancel_order_manual("BTCUSDT", 6002)
        assert res_prot["status"] == "FILLED"
        assert state.get_position("BTCUSDT") is None
        closed = db.get_closed_positions(10)
        assert len(closed) == 1
        assert closed[0]["realized_pnl"] == pytest.approx(-5.0)
