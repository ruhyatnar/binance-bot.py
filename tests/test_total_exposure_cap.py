"""Aggregate exposure cap: risk.max_total_exposure_usdt."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_executor_safety import _make_executor
from test_limit_order_lifecycle import _build_limit_setup

from core.config import load_config, validate_and_apply_runtime_patch


def _held(state, symbol: str, qty: float) -> None:
    state.set_position(
        symbol,
        {"id": 1, "symbol": symbol, "quantity": qty, "entry_price": 100.0, "status": "OPEN"},
    )


def _resting(order_id: int, qty: str = "0.25") -> dict:
    return {
        "orderId": order_id,
        "status": "NEW",
        "type": "LIMIT",
        "origQty": qty,
        "executedQty": "0",
        "cummulativeQuoteQty": "0",
    }


# Order size is 25 USDT and the cap is 100 USDT.
@pytest.mark.parametrize(
    "held_qty, buys",
    [(0.50, True), (0.75, True), (0.76, False), (1.00, False), (1.50, False)],
    ids=["under", "at-limit", "just-over", "cap-already-full", "cap-already-exceeded"],
)
def test_new_buy_against_cap(tmp_path: Path, held_qty: float, buys: bool) -> None:
    executor, state, _rest, ws, _db = _make_executor(
        tmp_path,
        {"max_total_exposure_usdt": 100.0, "order_quote_usdt": 25.0, "max_open_positions": 5},
    )
    _held(state, "ETHUSDT", held_qty)
    executor.open_position("BTCUSDT", 100.0)
    assert ws.market_buy.called is buys


def test_held_positions_are_valued_at_current_mid(tmp_path: Path) -> None:
    executor, state, _rest, ws, _db = _make_executor(
        tmp_path,
        {"max_total_exposure_usdt": 100.0, "order_quote_usdt": 25.0, "max_open_positions": 5},
    )
    _held(state, "ETHUSDT", 0.5)  # 50 at entry, 80 at the current mid
    state.update_depth("ETHUSDT", [["159.0", "5"]], [["161.0", "5"]])
    executor.open_position("BTCUSDT", 100.0)
    ws.market_buy.assert_not_called()


def test_default_is_disabled(tmp_path: Path) -> None:
    executor, state, _rest, ws, _db = _make_executor(tmp_path, {"max_open_positions": 5})
    assert executor.config.risk.max_total_exposure_usdt == 0.0
    _held(state, "ETHUSDT", 1000.0)
    executor.open_position("BTCUSDT", 100.0)
    ws.market_buy.assert_called_once()


def test_pending_limit_buy_counts(tmp_path: Path) -> None:
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path, max_total_exposure_usdt=150.0, max_open_positions=5
    )
    with db:
        ws.limit_buy.return_value = _resting(1, "1.0")  # 100 USDT resting
        executor.open_position("BTCUSDT", 100.0)
        state.update_depth("ETHUSDT", [["100.00", "5"]], [["100.10", "5"]])
        executor.open_position("ETHUSDT", 100.0)
        assert ws.limit_buy.call_count == 1


def test_in_flight_market_buy_counts(tmp_path: Path) -> None:
    executor, _state, _rest, ws, _db = _make_executor(
        tmp_path,
        {"max_total_exposure_usdt": 40.0, "order_quote_usdt": 25.0, "max_open_positions": 5},
    )

    def _buy(symbol, _quote):
        if symbol == "BTCUSDT":
            executor.open_position("ETHUSDT", 100.0)
        return {"orderId": 1, "status": "EXPIRED", "executedQty": "0"}

    ws.market_buy.side_effect = _buy
    executor.open_position("BTCUSDT", 100.0)
    assert ws.market_buy.call_count == 1


def test_filled_limit_buy_counts_while_being_promoted(tmp_path: Path) -> None:
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path, max_total_exposure_usdt=150.0, max_open_positions=5
    )
    with db:
        ws.limit_buy.return_value = _resting(1, "1.0")
        executor.open_position("BTCUSDT", 100.0)
        state.update_depth("ETHUSDT", [["100.00", "5"]], [["100.10", "5"]])
        real_create = db.create_position

        def _create(*args, **kwargs):
            executor.open_position("ETHUSDT", 100.0)  # entry popped, position not yet in state
            return real_create(*args, **kwargs)

        db.create_position = _create
        executor.handle_execution_report(
            {"s": "BTCUSDT", "S": "BUY", "i": 1, "X": "FILLED", "x": "TRADE", "z": "1.0", "Z": "100.0"}
        )
        assert state.get_position("BTCUSDT") is not None
        assert ws.limit_buy.call_count == 1


@pytest.mark.parametrize("cap, buys", [(100.0, True), (99.0, False)])
def test_market_fallback_is_capped(tmp_path: Path, cap: float, buys: bool) -> None:
    executor, _state, ws, _rest, db, _cfg = _build_limit_setup(
        tmp_path,
        max_total_exposure_usdt=100.0,
        limit_order_max_reprices=0,
        limit_order_timeout_action="market_fallback",
    )
    with db:
        ws.limit_buy.return_value = _resting(1, "1.0")
        executor.open_position("BTCUSDT", 100.0)
        executor.config.risk.max_total_exposure_usdt = cap  # lowered while resting
        ws.cancel_order.return_value = {"orderId": 1, "status": "CANCELED", "executedQty": "0"}
        ws.market_buy.return_value = {"orderId": 2, "status": "EXPIRED", "executedQty": "0"}
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]
        executor.check_pending_orders(now=placed_at + 11.0)
        assert ws.market_buy.called is buys


def test_reprice_never_raises_committed_notional(tmp_path: Path) -> None:
    executor, state, ws, _rest, db, _cfg = _build_limit_setup(tmp_path, max_total_exposure_usdt=100.0)
    with db:
        ws.limit_buy.return_value = _resting(1, "1.0")
        executor.open_position("BTCUSDT", 100.0)
        state.update_depth("BTCUSDT", [["100.20", "5"]], [["100.30", "5"]])
        ws.cancel_replace_order.return_value = {
            "cancelResult": "SUCCESS",
            "newOrderResult": "SUCCESS",
            "cancelResponse": {"orderId": 1, "status": "CANCELED", "executedQty": "0"},
            "newOrderResponse": _resting(2, "0.99"),
        }
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]
        executor.check_pending_orders(now=placed_at + 11.0)
        sent = ws.cancel_replace_order.call_args.kwargs
        assert float(sent["quantity"]) * float(sent["price"]) <= 100.0


def test_reprice_is_cancelled_once_over_cap(tmp_path: Path) -> None:
    executor, _state, ws, _rest, db, _cfg = _build_limit_setup(tmp_path, max_total_exposure_usdt=100.0)
    with db:
        ws.limit_buy.return_value = _resting(1, "1.0")
        executor.open_position("BTCUSDT", 100.0)
        executor.config.risk.max_total_exposure_usdt = 50.0
        ws.cancel_order.return_value = {"orderId": 1, "status": "CANCELED", "executedQty": "0"}
        placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]
        executor.check_pending_orders(now=placed_at + 11.0)
        ws.cancel_replace_order.assert_not_called()
        ws.cancel_order.assert_called_once_with("BTCUSDT", 1)


def test_exits_are_not_blocked_over_cap(tmp_path: Path) -> None:
    executor, state, _rest, ws, _db = _make_executor(tmp_path, {"max_total_exposure_usdt": 1.0})
    state.set_position(
        "BTCUSDT",
        {
            "id": 1,
            "symbol": "BTCUSDT",
            "quantity": 1.0,
            "entry_price": 100.0,
            "high_water_mark": 100.0,
            "take_profit_price": 105.0,
            "stop_loss_price": 98.5,
            "status": "OPEN",
        },
    )
    ws.market_sell.return_value = {"orderId": 9, "status": "FILLED", "executedQty": "1.0", "fills": []}
    executor.on_price_tick("BTCUSDT", 90.0)
    ws.market_sell.assert_called_once()


def test_config_default_validation_and_runtime_patch() -> None:
    cfg = load_config("config/config.example.yaml", env_path=None)
    assert cfg.risk.max_total_exposure_usdt == 0.0
    with pytest.raises(ValueError, match="max_total_exposure_usdt"):
        validate_and_apply_runtime_patch(cfg, {"risk": {"max_total_exposure_usdt": -1}})
    validate_and_apply_runtime_patch(cfg, {"risk": {"max_total_exposure_usdt": 75.0}})
    assert cfg.risk.max_total_exposure_usdt == 75.0


def test_open_risk_cap_blocks_a_buy_that_would_exceed_it(tmp_path: Path) -> None:
    overrides = {"order_quote_usdt": 25.0, "max_open_positions": 5, "stop_loss_pct": 2.0, "sl_mode": "fixed_pct"}
    # Held position risks 10 x (100 - 96) = 40 USDT; the new buy risks 2% of 25 = 0.5 USDT.
    for cap, buys in ((40.5, True), (40.4, False), (0.0, True)):
        executor, state, _rest, ws, _db = _make_executor(tmp_path, {**overrides, "max_total_open_risk_usdt": cap})
        state.set_position(
            "ETHUSDT",
            {"id": 1, "symbol": "ETHUSDT", "quantity": 10.0, "entry_price": 100.0, "stop_loss_price": 96.0},
        )
        executor.open_position("BTCUSDT", 100.0)
        assert ws.market_buy.called is buys, cap


def test_position_without_a_stop_is_fully_at_risk(tmp_path: Path) -> None:
    executor, state, _rest, ws, _db = _make_executor(
        tmp_path, {"max_total_open_risk_usdt": 50.0, "max_open_positions": 5}
    )
    _held(state, "ETHUSDT", 1.0)  # 100 USDT, no stop
    executor.open_position("BTCUSDT", 100.0)
    ws.market_buy.assert_not_called()


def test_open_risk_cap_cannot_be_negative(tmp_path: Path) -> None:
    config = load_config("config/config.example.yaml", env_path=None)
    with pytest.raises(ValueError, match="max_total_open_risk_usdt"):
        validate_and_apply_runtime_patch(config, {"risk": {"max_total_open_risk_usdt": -1}})
