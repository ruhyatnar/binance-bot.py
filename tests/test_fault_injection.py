"""Fault injection on the order path: unknown outcomes, failed startup reconcile, stop failures."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from test_executor_safety import _make_executor

import main
from core.database import DatabaseManager
from core.ws_client import SpeedExecutionEngine

NOT_FOUND = RuntimeError("APIError(code=-2013): Order does not exist.")


def _timeout(cid: str = "mb_test") -> TimeoutError:
    exc = TimeoutError("no response")
    exc.client_order_id = cid
    return exc


def _filled(qty: str = "0.25") -> dict:
    return {
        "orderId": 42,
        "clientOrderId": "mb_test",
        "status": "FILLED",
        "type": "MARKET",
        "origQty": qty,
        "executedQty": qty,
        "cummulativeQuoteQty": "25.0",
    }


def _ambiguous_buy(tmp_path):
    executor, state, rest, ws, db = _make_executor(tmp_path, {"max_open_positions": 5})
    ws.market_buy.side_effect = _timeout()
    with pytest.raises(TimeoutError):
        executor.open_position("BTCUSDT", 100.0)
    ws.market_buy.side_effect = None
    rest.get_open_orders.return_value = []
    return executor, state, rest, ws, db


def test_unknown_buy_outcome_blocks_a_second_buy(tmp_path):
    executor, _state, _rest, ws, _db = _ambiguous_buy(tmp_path)
    assert executor.open_position("BTCUSDT", 100.0) is None
    assert ws.market_buy.call_count == 1


def test_unknown_buy_counts_towards_max_open_positions(tmp_path):
    executor, _state, _rest, ws, _db = _ambiguous_buy(tmp_path)
    executor.config.risk.max_open_positions = 1
    executor.open_position("ETHUSDT", 100.0)
    assert ws.market_buy.call_count == 1


def test_rejected_buy_does_not_block(tmp_path):
    executor, _state, _rest, ws, _db = _make_executor(tmp_path, {"max_open_positions": 5})
    ws.market_buy.side_effect = RuntimeError("APIError(code=-1013): Filter failure")
    for _ in range(2):
        with pytest.raises(RuntimeError):
            executor.open_position("BTCUSDT", 100.0)
    assert ws.market_buy.call_count == 2


def test_reconcile_adopts_a_buy_that_did_fill(tmp_path):
    executor, state, rest, _ws, _db = _ambiguous_buy(tmp_path)
    rest.get_order.return_value = _filled()
    rest.get_my_trades.return_value = []
    executor.reconcile_open_orders()
    rest.get_order.assert_called_with("BTCUSDT", orig_client_order_id="mb_test")
    assert state.get_position("BTCUSDT") is not None
    assert executor.unknown_entry_symbols() == []


def test_not_found_is_trusted_only_after_the_receive_window(tmp_path):
    executor, _state, rest, _ws, _db = _ambiguous_buy(tmp_path)
    rest.get_order.side_effect = NOT_FOUND
    executor.reconcile_open_orders()
    assert executor.unknown_entry_symbols() == ["BTCUSDT"]
    executor._unknown_entries["BTCUSDT"]["since"] -= 120
    executor.reconcile_open_orders()
    assert executor.unknown_entry_symbols() == []


def test_probe_failure_keeps_the_block(tmp_path):
    executor, _state, rest, _ws, _db = _ambiguous_buy(tmp_path)
    executor._unknown_entries["BTCUSDT"]["since"] -= 3600
    rest.get_order.side_effect = TimeoutError("still down")
    executor.reconcile_open_orders()
    assert executor.unknown_entry_symbols() == ["BTCUSDT"]


def test_still_open_unknown_order_is_cancelled_then_settled(tmp_path):
    executor, state, rest, _ws, _db = _ambiguous_buy(tmp_path)
    rest.get_order.return_value = {"orderId": 42, "status": "NEW", "executedQty": "0"}
    executor.reconcile_open_orders()
    rest.cancel_order.assert_called_once_with("BTCUSDT", order_id=42)
    assert executor.unknown_entry_symbols() == ["BTCUSDT"]
    rest.get_order.return_value = {"orderId": 42, "status": "CANCELED", "executedQty": "0"}
    executor.reconcile_open_orders()
    assert executor.unknown_entry_symbols() == []
    assert state.get_position("BTCUSDT") is None


def test_unknown_entry_survives_a_restart(tmp_path):
    executor, _state, rest, ws, _db = _make_executor(tmp_path, {"max_open_positions": 5})
    with DatabaseManager(str(tmp_path / "bot.db")) as db:
        executor.db = db
        ws.market_buy.side_effect = _timeout()
        with pytest.raises(TimeoutError):
            executor.open_position("BTCUSDT", 100.0)
        reborn = type(executor)(
            config=executor.config, state=executor.state, db=db, rest_client=rest,
            ws_client=ws, filters=executor.filters, risk_manager=executor.risk_manager,
        )
        assert reborn.unknown_entry_symbols() == ["BTCUSDT"]


def test_ws_client_tags_the_error_with_the_client_order_id():
    engine = SpeedExecutionEngine.__new__(SpeedExecutionEngine)
    engine.rest_client = MagicMock()
    engine.rest_client.new_market_buy.side_effect = TimeoutError("rest down")
    engine._is_ws_ready = lambda: False
    engine._record_rest_failover = lambda: None
    with pytest.raises(TimeoutError) as caught:
        engine.market_buy("BTCUSDT", "25", new_client_order_id="mb_abc")
    assert caught.value.client_order_id == "mb_abc"


def test_failed_startup_reconcile_blocks_entries_even_after_resume(tmp_path):
    executor, state, _rest, ws, _db = _make_executor(tmp_path, {"max_open_positions": 5})
    state.reconcile_required = True
    state.is_running = True  # what /resume and the API toggle do
    assert executor.risk_manager.can_open_position("BTCUSDT") == (False, "reconciliation_required")
    executor.open_position("BTCUSDT", 100.0)
    ws.market_buy.assert_not_called()


@pytest.mark.parametrize("account_ok", [True, False])
def test_reconcile_loop_lifts_the_startup_block_only_after_a_full_sync(tmp_path, monkeypatch, account_ok):
    executor, state, rest, _ws, _db = _make_executor(tmp_path)
    state.reconcile_required = True
    if not account_ok:
        rest.get_account.side_effect = TimeoutError("down")
    executor.reconcile_open_orders = lambda: {}
    executor.reconcile_positions_with_exchange = lambda: {}
    monkeypatch.setattr(main, "_has_valid_credentials", lambda _cfg: True)

    async def run() -> None:
        stop = asyncio.Event()
        calls = []

        async def wait(_event, _seconds):
            calls.append(1)
            if len(calls) > 1:
                stop.set()

        monkeypatch.setattr(main, "_wait_or_shutdown", wait)
        await main.reconcile_loop(executor.config, executor, stop, rest_client=rest, state=state)

    asyncio.run(run())
    assert state.reconcile_required is not account_ok
