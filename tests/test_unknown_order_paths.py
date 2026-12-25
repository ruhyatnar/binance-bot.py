"""Ambiguous outcomes on the limit-entry paths must neither double-buy nor lose a fill."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest
from test_limit_order_lifecycle import _build_limit_setup

from core.ws_client import SpeedExecutionEngine, WsApiError

RESTING = {
    "orderId": 1,
    "clientOrderId": "lb_a",
    "status": "NEW",
    "type": "LIMIT",
    "origQty": "1.0",
    "executedQty": "0",
    "cummulativeQuoteQty": "0",
}


def _order(order_id: int, status: str, qty: str, quote: str, **extra) -> dict:
    return {**RESTING, "orderId": order_id, "status": status, "executedQty": qty, "cummulativeQuoteQty": quote, **extra}


def _pending(tmp_path, **risk):
    executor, state, ws, rest, db, _cfg = _build_limit_setup(tmp_path, limit_order_timeout_seconds=10, **risk)
    ws.limit_buy.return_value = dict(RESTING)
    rest.get_open_orders.return_value = []
    rest.get_my_trades.return_value = []
    executor.open_position("BTCUSDT", 100.0)
    return executor, state, ws, rest, db


def _timeout_pending(executor):
    return executor.check_pending_orders(now=executor._pending_entries["BTCUSDT"]["placed_at"] + 11.0)


def _ambiguous_fallback(tmp_path, partial: str, quote: str):
    executor, state, ws, rest, db = _pending(
        tmp_path, limit_order_max_reprices=0, limit_order_max_chase_pct=1.0, limit_order_timeout_action="market_fallback"
    )
    ws.cancel_order.return_value = _order(1, "CANCELED", partial, quote)
    exc = TimeoutError("no response")
    exc.client_order_id = "mb_fb"
    ws.market_buy.side_effect = exc
    _timeout_pending(executor)
    return executor, state, ws, rest, db


def test_ambiguous_market_fallback_blocks_the_symbol(tmp_path):
    executor, _state, ws, _rest, db = _ambiguous_fallback(tmp_path, "0", "0")
    with db:
        assert executor.unknown_entry_symbols() == ["BTCUSDT"]
        executor.open_position("BTCUSDT", 100.0)
        assert ws.limit_buy.call_count == 1


def test_ambiguous_fallback_after_a_partial_fill_keeps_both_fills(tmp_path):
    executor, state, _ws, rest, db = _ambiguous_fallback(tmp_path, "0.3", "30.0")
    with db:
        assert state.get_position("BTCUSDT") is None
        rest.get_order.return_value = _order(2, "FILLED", "0.7", "70.0")
        executor.reconcile_open_orders()
        assert state.get_position("BTCUSDT")["quantity"] == 1.0


def test_partial_fill_is_still_opened_when_the_fallback_never_arrived(tmp_path):
    executor, state, _ws, rest, db = _ambiguous_fallback(tmp_path, "0.3", "30.0")
    with db:
        executor._unknown_entries["BTCUSDT"]["since"] -= 120
        rest.get_order.side_effect = WsApiError(-2013, "Order does not exist.")
        executor.reconcile_open_orders()
        assert state.get_position("BTCUSDT")["quantity"] == 0.3


def test_ambiguous_reprice_tracks_the_replacement_order(tmp_path):
    executor, state, ws, rest, db = _pending(tmp_path, limit_order_max_reprices=2, limit_order_max_chase_pct=5.0)
    with db:
        state.update_depth("BTCUSDT", [["100.40", "5.0"]], [["100.50", "5.0"]])
        ws.cancel_replace_order.side_effect = TimeoutError("no response")
        _timeout_pending(executor)
        new_cid = ws.cancel_replace_order.call_args.kwargs["new_client_order_id"]
        assert executor.has_pending_entries() is False
        assert executor.unknown_entry_symbols() == ["BTCUSDT"]

        def get_order(sym, order_id=None, orig_client_order_id=None):
            if order_id == 1:
                return _order(1, "CANCELED", "0.2", "20.0")
            assert orig_client_order_id == new_cid
            return _order(2, "FILLED", "0.5", "50.0")

        rest.get_order.side_effect = get_order
        executor.reconcile_open_orders()
        assert state.get_position("BTCUSDT")["quantity"] == 0.7
        assert executor.unknown_entry_symbols() == []


@pytest.mark.parametrize("code", [-1003, -2010])
def test_an_error_after_an_ambiguous_submit_blocks_whatever_its_code(tmp_path, code):
    executor, _state, ws, _rest, db, _cfg = _build_limit_setup(tmp_path)
    exc = WsApiError(code, "Account has insufficient balance" if code == -2010 else "Too many requests")
    exc.outcome_unknown = True
    exc.client_order_id = "lb_a"
    ws.limit_buy.side_effect = exc
    with db:
        with pytest.raises(WsApiError):
            executor.open_position("BTCUSDT", 100.0)
        assert executor.unknown_entry_symbols() == ["BTCUSDT"]


def test_restored_pending_order_has_a_single_owner(tmp_path):
    executor, state, _ws, rest, db = _pending(tmp_path, limit_order_max_reprices=0)
    with db:
        executor._unknown_entries["BTCUSDT"] = {"client_order_id": "lb_a", "quote_usdt": "100", "since": time.time()}
        rest.get_order.return_value = _order(1, "FILLED", "1.0", "100.0")
        executor._resolve_unknown_entries()
        assert executor.unknown_entry_symbols() == []
        assert state.get_position("BTCUSDT") is None


def _unknown(tmp_path):
    executor, state, _ws, rest, db, _cfg = _build_limit_setup(tmp_path)
    rest.get_open_orders.return_value = []
    executor._unknown_entries["BTCUSDT"] = {"client_order_id": "lb_a", "quote_usdt": "100", "since": time.time()}
    return executor, state, rest, db


def test_fill_that_nets_to_dust_does_not_block_forever(tmp_path):
    executor, state, rest, db = _unknown(tmp_path)
    with db:
        rest.get_order.return_value = _order(1, "CANCELED", "0.00001", "0.001")
        rest.get_my_trades.return_value = [{"id": 5, "price": "100", "qty": "0.00001", "commission": "0.00001", "commissionAsset": "BTC"}]
        executor.reconcile_open_orders()
        assert executor.unknown_entry_symbols() == []
        assert state.get_position("BTCUSDT") is None


def test_fee_lookup_failure_does_not_delay_the_position(tmp_path):
    executor, state, rest, db = _unknown(tmp_path)
    with db:
        rest.get_order.return_value = _order(1, "FILLED", "1.0", "100.0")
        rest.get_my_trades.side_effect = TimeoutError("down")
        executor.reconcile_open_orders()
        assert state.get_position("BTCUSDT") is not None


def _engine(probe_results):
    engine = SpeedExecutionEngine.__new__(SpeedExecutionEngine)
    engine.recv_window_ms = 40
    engine.rest_client = MagicMock()
    engine.rest_client.get_order.side_effect = probe_results
    engine._is_ws_ready = lambda: True
    engine._record_rest_failover = lambda: None
    engine._acquire_ws_budget = lambda **_: None

    def _fail(_make_coro):
        raise ConnectionError("dropped")

    engine._ws_data = _fail
    engine._place = lambda *a, **k: None
    return engine


def test_buy_is_not_resent_while_the_first_request_may_still_arrive():
    engine = _engine([WsApiError(-2013, "Order does not exist."), {"orderId": 9}])
    assert engine.market_buy("BTCUSDT", "25")["orderId"] == 9
    engine.rest_client.new_market_buy.assert_not_called()


def test_failed_probe_after_ambiguous_submit_is_flagged():
    engine = _engine([WsApiError(-1003, "Too many requests")])
    with pytest.raises(WsApiError) as caught:
        engine.market_buy("BTCUSDT", "25")
    assert caught.value.outcome_unknown is True
