"""Unit tests for Task 1.3: Executor safety, race handling, and live gates."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.config import RiskConfig, load_config
from core.executor import OrderLifecycleManager
from core.rest_client import BinanceRestClient
from core.risk_manager import RiskManager
from core.state import SystemState


def _make_filters():
    filters = MagicMock()
    filters.round_price.side_effect = lambda sym, p: p
    filters.round_qty.side_effect = lambda sym, q: q
    filters.round_step_size.side_effect = lambda sym, q: q
    filters.is_valid_order.return_value = (True, "")
    filters.format_decimal.side_effect = lambda d: str(d)
    filters.get_base_asset.side_effect = lambda sym: sym.replace("USDT", "")
    return filters


def _make_executor(tmp_path, risk_overrides=None):
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk = RiskConfig(
        **{
            **cfg.risk.__dict__,
            "entry_order_type": "MARKET",
            "max_order_notional_usdt": 1000.0,
            "max_step_dust_pct": 0.0,
            "enable_exchange_stop_loss": False,
            "btc_crash_drop_pct": 0.0,
            **(risk_overrides or {}),
        }
    )
    state = SystemState()
    db = MagicMock()
    db.create_position.return_value = 1
    rest = MagicMock()
    rest.get_orderbook_ticker.return_value = {"bidPrice": "100.0", "askPrice": "100.05"}
    rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "1.0", "locked": "0.0"}]}
    ws = MagicMock()
    filters = _make_filters()
    risk = RiskManager(cfg.risk, state)
    executor = OrderLifecycleManager(
        config=cfg,
        state=state,
        db=db,
        rest_client=rest,
        ws_client=ws,
        filters=filters,
        risk_manager=risk,
    )
    return executor, state, rest, ws, db


def test_reconcile_open_orders_excludes_active_protective_order_from_timeout(tmp_path):
    executor, state, rest, ws, _ = _make_executor(
        tmp_path, {"order_timeout_seconds": 90}
    )
    state.set_position("BTCUSDT", {"symbol": "BTCUSDT", "protective_order_id": 1001})
    rest.get_open_orders.return_value = [
        {"orderId": 1001, "symbol": "BTCUSDT", "side": "SELL", "status": "NEW", "time": 1000},
        {"orderId": 2002, "symbol": "ETHUSDT", "side": "BUY", "status": "NEW", "time": 1000},
    ]

    result = executor.reconcile_open_orders()

    ws.cancel_order.assert_called_once_with("ETHUSDT", 2002)
    assert result["canceled"] == [2002]
    assert 1001 in executor._tracked_orders


def test_on_price_tick_handles_2011_partially_filled_protective_order(tmp_path):
    executor, state, rest, ws, _ = _make_executor(tmp_path)
    state.set_position(
        "BTCUSDT",
        {
            "id": 1,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 1.0,
            "high_water_mark": 100.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 105.0,
            "protective_order_id": 555,
            "entry_fee_usdt": 0.0,
        },
    )
    exc = RuntimeError("APIError(code=-2011): Unknown order sent.")
    rest.cancel_order.side_effect = exc
    rest.get_order.return_value = {
        "orderId": 555,
        "status": "PARTIALLY_FILLED",
        "executedQty": "0.4",
    }
    ws.market_sell.return_value = {
        "orderId": 777,
        "status": "FILLED",
        "executedQty": "0.6",
        "cummulativeQuoteQty": "58.2",
        "fills": [],
    }

    res = executor.on_price_tick("BTCUSDT", 97.0)

    assert res is not None
    ws.market_sell.assert_called_once_with("BTCUSDT", "0.6")


def test_on_price_tick_pre_exit_free_balance_clamp(tmp_path):
    executor, state, rest, ws, _ = _make_executor(tmp_path)
    state.set_position(
        "BTCUSDT",
        {
            "id": 1,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 1.0,
            "high_water_mark": 100.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 105.0,
            "entry_fee_usdt": 0.0,
        },
    )
    rest.get_account.return_value = {
        "balances": [{"asset": "BTC", "free": "0.85", "locked": "0.0"}]
    }
    ws.market_sell.return_value = {
        "orderId": 888,
        "status": "FILLED",
        "executedQty": "0.85",
        "cummulativeQuoteQty": "82.45",
        "fills": [],
    }

    res = executor.on_price_tick("BTCUSDT", 97.0)

    assert res is not None
    ws.market_sell.assert_called_once_with("BTCUSDT", "0.85")


def test_open_position_persists_entry_fee_usdt_and_clamps_when_fills_empty(tmp_path):
    executor, state, rest, ws, _ = _make_executor(
        tmp_path,
        {
            "sizing_mode": "fixed",
            "order_quote_usdt": 50.0,
            "enable_exchange_stop_loss": False,
            "armed_for_live_orders": True,
        },
    )
    ws.market_buy.return_value = {
        "orderId": 111,
        "status": "FILLED",
        "executedQty": "0.5",
        "origQty": "0.5",
        "cummulativeQuoteQty": "50.0",
        "fills": [{"price": "100.0", "qty": "0.5", "commission": "0.05", "commissionAsset": "USDT"}],
    }

    pos = executor.open_position("BTCUSDT", 100.0)
    assert pos is not None
    assert pos["entry_fee_usdt"] == 0.05

    # Now test empty fills fallback clamp to free balance
    rest.get_account.return_value = {
        "balances": [{"asset": "ETH", "free": "0.42", "locked": "0.0"}]
    }
    ws.market_buy.return_value = {
        "orderId": 112,
        "status": "FILLED",
        "executedQty": "0.5",
        "origQty": "0.5",
        "cummulativeQuoteQty": "50.0",
        "fills": [],
    }

    pos2 = executor.open_position("ETHUSDT", 100.0)
    assert pos2 is not None
    assert pos2["quantity"] == 0.42


def test_open_position_live_arming_and_notional_and_preflight_gates(tmp_path):
    # 1. Live trading not armed -> blocked
    executor, _, rest, ws, _ = _make_executor(
        tmp_path,
        {"paper_trading": False, "armed_for_live_orders": False, "sizing_mode": "fixed", "order_quote_usdt": 50.0},
    )
    assert executor.open_position("BTCUSDT", 100.0) is None
    ws.market_buy.assert_not_called()

    # 2. Exceeds max_order_notional_usdt -> blocked
    executor2, _, _, ws2, _ = _make_executor(
        tmp_path,
        {
            "paper_trading": False,
            "armed_for_live_orders": True,
            "max_order_notional_usdt": 25.0,
            "sizing_mode": "fixed",
            "order_quote_usdt": 50.0,
        },
    )
    assert executor2.open_position("BTCUSDT", 100.0) is None
    ws2.market_buy.assert_not_called()

    # 3. enable_order_test_preflight failure -> blocked
    executor3, _, rest3, ws3, _ = _make_executor(
        tmp_path,
        {
            "paper_trading": True,
            "enable_order_test_preflight": True,
            "sizing_mode": "fixed",
            "order_quote_usdt": 50.0,
            "max_order_notional_usdt": 100.0,
        },
    )
    rest3.test_new_order.side_effect = RuntimeError("preflight rejected")
    assert executor3.open_position("BTCUSDT", 100.0) is None
    rest3.test_new_order.assert_called_once()
    ws3.market_buy.assert_not_called()


def test_open_position_preflight_uses_real_rest_client_test_new_order_method(tmp_path):
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk = RiskConfig(
        **{
            **cfg.risk.__dict__,
            "entry_order_type": "MARKET",
            "paper_trading": True,
            "enable_order_test_preflight": True,
            "enable_exchange_stop_loss": False,
            "btc_crash_drop_pct": 0.0,
            "sizing_mode": "fixed",
            "order_quote_usdt": 50.0,
            "max_order_notional_usdt": 100.0,
            "max_step_dust_pct": 0.0,
        }
    )
    state = SystemState()
    db = MagicMock()
    db.create_position.return_value = 1
    rest = MagicMock(spec=BinanceRestClient)
    rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "1.0", "locked": "0.0"}]}
    ws = MagicMock()
    ws.market_buy.return_value = {
        "orderId": 42,
        "clientOrderId": "cid-42",
        "status": "FILLED",
        "type": "MARKET",
        "executedQty": "0.5",
        "origQty": "0.5",
        "cummulativeQuoteQty": "50.0",
        "fills": [],
    }
    filters = _make_filters()
    risk = RiskManager(cfg.risk, state)
    executor = OrderLifecycleManager(
        config=cfg,
        state=state,
        db=db,
        rest_client=rest,
        ws_client=ws,
        filters=filters,
        risk_manager=risk,
    )

    assert not hasattr(rest, "test_order")
    pos = executor.open_position("BTCUSDT", 100.0)
    assert pos is not None
    rest.test_new_order.assert_called_once_with(
        symbol="BTCUSDT",
        side="BUY",
        order_type="MARKET",
        quote_order_qty="50.0",
    )
    ws.market_buy.assert_called_once()


def test_on_price_tick_throttles_hwm_db_writes_and_flushes_on_threshold_or_interval(tmp_path):
    executor, state, _rest, ws, db = _make_executor(
        tmp_path,
        {
            "breakeven_trigger_pct": 0.0001,  # 0.01% so SL moves immediately on tiny tick
            "breakeven_fee_buffer_pct": 0.0,
        },
    )
    state.set_position(
        "BTCUSDT",
        {
            "id": 7,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 1.0,
            "high_water_mark": 100.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 110.0,
            "entry_fee_usdt": 0.0,
        },
    )

    mono_now = [1000.0]
    with patch("core.executor.time.monotonic", side_effect=lambda: mono_now[0]):
        # 1. Tiny tick (+0.02% < 0.05%) at t=1000.0 -> state updated, HWM DB write throttled,
        #    while SL update persists immediately.
        executor.on_price_tick("BTCUSDT", 100.02)
        assert state.get_position("BTCUSDT")["high_water_mark"] == 100.02
        hwm_calls = [c for c in db.update_position.call_args_list if "high_water_mark" in c.kwargs]
        sl_calls = [c for c in db.update_position.call_args_list if "stop_loss_price" in c.kwargs]
        assert len(hwm_calls) == 0
        assert len(sl_calls) == 1

        # 2. Another tiny tick (+0.04% over 100.0) at t=1004.0 (< 5s) -> still throttled in DB
        mono_now[0] = 1004.0
        executor.on_price_tick("BTCUSDT", 100.04)
        assert state.get_position("BTCUSDT")["high_water_mark"] == 100.04
        hwm_calls = [c for c in db.update_position.call_args_list if "high_water_mark" in c.kwargs]
        assert len(hwm_calls) == 0

        # 3. Tick >= 0.05% over last persisted HWM (100.0) -> flushed to DB
        mono_now[0] = 1004.5
        executor.on_price_tick("BTCUSDT", 100.06)
        assert state.get_position("BTCUSDT")["high_water_mark"] == 100.06
        hwm_calls = [c for c in db.update_position.call_args_list if "high_water_mark" in c.kwargs]
        assert len(hwm_calls) == 1
        assert hwm_calls[-1].kwargs == {"high_water_mark": 100.06}

        # 4. Tiny tick (+0.01% over 100.06) at t=1009.6 (>= 5.0s since t=1004.5) -> flushed to DB
        mono_now[0] = 1009.6
        executor.on_price_tick("BTCUSDT", 100.07)
        assert state.get_position("BTCUSDT")["high_water_mark"] == 100.07
        hwm_calls = [c for c in db.update_position.call_args_list if "high_water_mark" in c.kwargs]
        assert len(hwm_calls) == 2
        assert hwm_calls[-1].kwargs == {"high_water_mark": 100.07}
        assert 7 in executor._last_hwm_persisted

        # 5. Close position on take-profit -> tracking entry cleaned up
        ws.market_sell.return_value = {
            "orderId": 999,
            "status": "FILLED",
            "executedQty": "1.0",
            "cummulativeQuoteQty": "110.0",
            "fills": [],
        }
        res = executor.on_price_tick("BTCUSDT", 110.0)
        assert res is not None
        assert 7 not in executor._last_hwm_persisted



def test_clamp_stop_limit_price_never_rounds_below_floor():
    from decimal import Decimal
    from core.filters import SymbolFilterCache, SymbolFilters

    fm = SymbolFilterCache()
    fm._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.10"),
        step_size=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("5.0"),
        multiplier_down=Decimal("0.95"),
    )
    # ref=100.05 -> floor=95.0475; ROUND_DOWN would give 95.00 (< 95.0475), must round up to 95.10
    clamped = fm.clamp_stop_limit_price("BTCUSDT", Decimal("100.05"), Decimal("90.00"))
    assert clamped == Decimal("95.10")
    assert clamped >= Decimal("100.05") * Decimal("0.95")


def test_dust_exit_cancels_protective_order_first(tmp_path):
    executor, state, rest, ws, db = _make_executor(tmp_path, {"enable_exchange_stop_loss": True})
    executor.filters.is_valid_order.return_value = (False, "below minNotional")
    state.set_position(
        "BTCUSDT",
        {
            "id": 9,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 0.0001,
            "high_water_mark": 100.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 105.0,
            "protective_order_id": 555,
            "status": "OPEN",
        },
    )
    res = executor.on_price_tick("BTCUSDT", 97.0)
    assert res is None
    rest.cancel_order.assert_called_once_with("BTCUSDT", 555)
    db.close_position.assert_called_once()
    assert state.get_position("BTCUSDT") is None


def test_fixed_usdt_alias_respects_max_order_notional_and_executor_forwards_rsi_config(tmp_path):
    executor, state, rest, ws, _ = _make_executor(
        tmp_path,
        {
            "sizing_mode": "fixed_usdt",
            "order_quote_usdt": 150.0,
            "max_order_notional_usdt": 100.0,
            "armed_for_live_orders": True,
        },
    )
    assert executor.open_position("BTCUSDT", 100.0) is None
    ws.market_buy.assert_not_called()

    # Custom trailing RSI tightening & rsi_period forwarded by on_price_tick
    ex2, st2, _, ws2, _ = _make_executor(
        tmp_path,
        {
            "take_profit_pct": 10.0,
            "stop_loss_pct": 2.0,
            "trailing_stop_pct": 2.0,
            "trailing_rsi_exhaustion_threshold": 0.0,
            "trailing_rsi_tighten_factor": 0.55,
        },
    )
    ex2.config.strategy.rsi_period = 2
    st2.set_candles(
        "BTCUSDT",
        [
            {"close": "10"},
            {"close": "12"},
            {"close": "11"},
            {"close": "13"},
            {"close": "12.5"},
            {"close": "12.6"},
        ],
    )
    st2.set_position(
        "BTCUSDT",
        {
            "id": 12,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 1.0,
            "high_water_mark": 103.0,
            "stop_loss_price": 98.0,
            "take_profit_price": 110.0,
            "entry_fee_usdt": 0.0,
        },
    )
    # With exhaustion threshold=0 (disabled), 101.5 stays above 2% trail (100.94)
    assert ex2.on_price_tick("BTCUSDT", 101.5) is None
    ws2.market_sell.assert_not_called()

    # Now enable threshold=50 & tighten_factor=0.5 -> tightened trail triggers market sell
    ex2.config.risk.trailing_rsi_exhaustion_threshold = 50.0
    ex2.config.risk.trailing_rsi_tighten_factor = 0.5
    st2.set_candles(
        "BTCUSDT",
        [
            {"close": "10"},
            {"close": "12"},
            {"close": "13"},
            {"close": "11"},
            {"close": "11"},
        ],
    )
    ws2.market_sell.return_value = {
        "orderId": 990,
        "status": "FILLED",
        "executedQty": "1.0",
        "cummulativeQuoteQty": "101.5",
        "fills": [],
    }
    res = ex2.on_price_tick("BTCUSDT", 101.5)
    assert res is not None
    assert res["reason"] == "trailing_stop"


def test_fixed_mode_free_usdt_precheck_and_insufficient_balance_backoff(tmp_path):
    executor, state, rest, ws, _ = _make_executor(
        tmp_path,
        {
            "paper_trading": True,
            "sizing_mode": "fixed",
            "order_quote_usdt": 50.0,
            "enable_order_test_preflight": True,
        },
    )
    # 1) Synced free USDT below order_quote_usdt blocks open BEFORE /order/test & sets backoff
    state.update_balance("USDT", 12.0)
    assert executor.open_position("BTCUSDT", 100.0) is None
    rest.test_new_order.assert_not_called()
    ws.market_buy.assert_not_called()
    assert "USDT" in executor._insufficient_balance_until

    # Even if another symbol ticks immediately during backoff, neither preflight nor order fires
    assert executor.open_position("ETHUSDT", 100.0) is None
    rest.test_new_order.assert_not_called()
    ws.market_buy.assert_not_called()

    # 2) Exchange -2010 insufficient balance during market_buy activates backoff preventing spam
    executor._insufficient_balance_until.clear()
    state.update_balance("USDT", 500.0)
    ws.market_buy.side_effect = RuntimeError("-2010: Account has insufficient balance for requested action.")
    try:
        executor.open_position("BTCUSDT", 100.0)
    except RuntimeError:
        pass
    assert rest.test_new_order.call_count == 1
    assert ws.market_buy.call_count == 1

    # Immediate retry must be suppressed by backoff (zero extra /order/test or market_buy calls)
    assert executor.open_position("BTCUSDT", 100.0) is None
    assert rest.test_new_order.call_count == 1
    assert ws.market_buy.call_count == 1


def test_market_sell_uses_market_lot_size_step(tmp_path):
    from decimal import Decimal
    from core.filters import SymbolFilterCache

    executor, state, rest, ws, _ = _make_executor(
        tmp_path,
        {"paper_trading": True, "take_profit_pct": 2.0, "stop_loss_pct": 1.0, "trailing_stop_pct": 0.0},
    )
    cache = SymbolFilterCache()
    cache.load_from_exchange_info(
        {
            "symbols": [
                {
                    "symbol": "SOLUSDT",
                    "baseAsset": "SOL",
                    "quoteAsset": "USDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "1000"},
                        {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.05", "minQty": "0.05", "maxQty": "500"},
                        {"filterType": "NOTIONAL", "minNotional": "5.0"},
                    ],
                }
            ]
        }
    )
    executor.filters = cache
    rest.get_account.return_value = {"balances": [{"asset": "SOL", "free": "1.234", "locked": "0.0"}]}
    state.set_position(
        "SOLUSDT",
        {
            "id": 77,
            "symbol": "SOLUSDT",
            "entry_price": 100.0,
            "quantity": 1.234,
            "high_water_mark": 100.0,
            "stop_loss_price": 99.0,
            "take_profit_price": 102.0,
            "entry_fee_usdt": 0.0,
        },
    )
    ws.market_sell.return_value = {
        "orderId": 888,
        "status": "FILLED",
        "executedQty": "1.20",
        "cummulativeQuoteQty": "123.60",
        "fills": [],
    }
    res = executor.on_price_tick("SOLUSDT", 103.0)
    assert res is not None
    # Rounded down to MARKET_LOT_SIZE.stepSize (0.05) -> "1.2", NOT LOT_SIZE "1.234"
    ws.market_sell.assert_called_once_with("SOLUSDT", "1.2")
