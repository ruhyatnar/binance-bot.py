"""Unit and integration tests for PaperExecutionBroker, PaperRestProxy, and L2 shadow matching."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import main as main_module

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ScreenerConfig,
    ServerConfig,
    StrategyConfig,
)
from core.database import DatabaseManager
from core.error_taxonomy import classify_binance_error
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.paper_broker import PaperBrokerError, PaperExecutionBroker, PaperRestProxy
from core.risk_manager import RiskManager
from core.state import SystemState


class _StubDepthEngine:
    def __init__(self) -> None:
        self._books: dict[str, tuple[list[tuple[str, str]], list[tuple[str, str]]]] = {}

    def set_book(self, sym: str, bids: list[tuple[str, str]], asks: list[tuple[str, str]]) -> None:
        self._books[sym.upper()] = (bids, asks)

    def get_orderbook(self, sym: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        return self._books.get(sym.upper(), ([], []))


def _make_filters() -> SymbolFilterCache:
    cache = SymbolFilterCache()
    cache._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal("5.0"),
    )
    return cache


def _make_cfg(**risk_overrides) -> AppConfig:
    rk_kw = dict(
        paper_trading=True,
        armed_for_live_orders=False,
        order_quote_usdt=100.0,
        max_order_notional_usdt=500.0,
        max_open_positions=2,
        take_profit_pct=4.0,
        stop_loss_pct=2.0,
        trailing_stop_pct=0.0,
        estimated_fee_rate_pct=0.1,
        shadow_initial_usdt=500.0,
        shadow_maker_fee_pct=0.1,
        shadow_taker_fee_pct=0.1,
        shadow_latency_ms=0,
        enable_exchange_stop_loss=True,
        enable_order_test_preflight=True,
        grid_tp_enabled=False,
        max_slippage_pct=5.0,
    )
    rk_kw.update(risk_overrides)
    return AppConfig(
        exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(**rk_kw),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
        screener=ScreenerConfig(),
    )


def test_paper_broker_market_vwap_slippage_fees_and_wallet_persistence(tmp_path: Path) -> None:
    db_file = tmp_path / "shadow.db"
    db = DatabaseManager(str(db_file))
    depth = _StubDepthEngine()
    filters = _make_filters()
    state = SystemState()

    try:
        # Level 1 ask: 0.5 BTC @ 100 (= $50), Level 2 ask: 1.0 BTC @ 102
        depth.set_book("BTCUSDT", bids=[("99.5", "2.0")], asks=[("100.0", "0.5"), ("102.0", "1.0")])
        broker = PaperExecutionBroker(
            depth_engine=depth,
            filters=filters,
            db=db,
            state=state,
            initial_usdt=200.0,
            maker_fee_pct=0.1,
            taker_fee_pct=0.1,
            latency_ms=0,
        )
        broker.start()
        assert state.get_asset_balance("USDT") == pytest.approx(200.0)

        # Spend $101 -> fills 0.5 @ 100 ($50) + 0.5 @ 102 ($51) = 1.0 BTC, VWAP = 101.0
        # Default buy_fee_in_base=True: 0.1% commission deducted in BTC (0.001 BTC), USDT spends exact 101.0!
        order = broker.market_buy("BTCUSDT", "101")
        assert order["status"] == "FILLED"
        assert float(order["executedQty"]) == pytest.approx(1.0)
        assert float(order["cummulativeQuoteQty"]) == pytest.approx(101.0)
        assert all(f["commissionAsset"] == "BTC" for f in order["fills"])
        assert float(order["fills"][0]["commission"]) + float(order["fills"][1]["commission"]) == pytest.approx(0.001)
        assert state.get_asset_balance("BTC") == pytest.approx(0.999)
        assert state.get_asset_balance("USDT") == pytest.approx(200.0 - 101.0)

        # Insufficient virtual USDT raises -2010
        with pytest.raises(PaperBrokerError) as exc_info:
            broker.market_buy("BTCUSDT", "150")
        assert classify_binance_error(exc_info.value).code == -2010

        broker.stop()
        # Restarting broker from same SQLite restores wallet & increments orderId cleanly
        state2 = SystemState()
        broker2 = PaperExecutionBroker(
            depth_engine=depth,
            filters=filters,
            db=db,
            state=state2,
            initial_usdt=999.0,  # Saved state overrides initial_usdt
            latency_ms=0,
        )
        assert state2.get_asset_balance("BTC") == pytest.approx(0.999)
        assert state2.get_asset_balance("USDT") == pytest.approx(200.0 - 101.0)
        sell = broker2.market_sell("BTCUSDT", "0.999")
        assert sell["status"] == "FILLED"
        assert int(sell["orderId"]) > int(order["orderId"])
    finally:
        db.close()


def test_paper_broker_limit_queue_partial_fill_cancel_replace_and_protective_sl_integration(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "shadow_int.db"))
    depth = _StubDepthEngine()
    filters = _make_filters()
    state = SystemState()
    state.is_running = True
    raw_public_rest = MagicMock()
    raw_public_rest.get_klines.return_value = []

    cfg = _make_cfg(
        entry_order_type="LIMIT",
        limit_entry_offset_bps=50.0,
        order_quote_usdt=100.0,
    )

    try:
        depth.set_book("BTCUSDT", bids=[("100.0", "1.0"), ("99.5", "1.0")], asks=[("100.2", "2.0")])
        broker = PaperExecutionBroker(
            depth_engine=depth,
            filters=filters,
            db=db,
            state=state,
            config=cfg.risk,
            latency_ms=0,
        )
        rest_proxy = PaperRestProxy(raw_public_rest, broker)
        rm = RiskManager(cfg.risk, state, db)
        executor = OrderLifecycleManager(
            config=cfg,
            ws_client=broker,
            rest_client=rest_proxy,
            filters=filters,
            db=db,
            risk_manager=rm,
            state=state,
        )
        broker._on_execution_report = executor.handle_execution_report
        broker.start()

        # Verify public market data delegates while account/orders hit broker
        rest_proxy.get_klines("BTCUSDT", "5m", 10)
        raw_public_rest.get_klines.assert_called_once_with("BTCUSDT", "5m", 10)

        # LIMIT_MAKER crossing spread expires immediately with 0 fill
        exp = broker.limit_buy("BTCUSDT", "0.5", "100.2", post_only=True)
        assert exp["status"] == "EXPIRED"
        assert float(exp["executedQty"]) == 0.0

        # Open pending LIMIT BUY via OrderLifecycleManager on Mainnet paper!
        res = executor.open_position("BTCUSDT", 100.0)
        assert res is None  # Pending LIMIT placed
        assert executor.has_pending_entries()
        pending_oid = next(iter(executor._pending_entries.values()))["order_id"]

        # Cancel-replace down/up cleanly via PaperExecutionBroker
        cr = broker.cancel_replace_order(
            "BTCUSDT",
            pending_oid,
            "BUY",
            "LIMIT",
            "1.0",
            "99.5",
            cancel_replace_mode="STOP_ON_FAILURE",
        )
        assert cr["cancelResult"] == "SUCCESS"
        assert cr["newOrderResult"] == "SUCCESS"
        new_oid = int(cr["newOrderResponse"]["orderId"])
        # Sync executor pending pointer for test cleanly
        executor._pending_entries["BTCUSDT"]["order_id"] = new_oid
        executor._pending_entries["BTCUSDT"]["limit_price"] = Decimal("99.5")
        executor._pending_entries["BTCUSDT"]["target_qty"] = Decimal("1.0")

        # Tick 1: best_bid=99.5, ask drops to 99.5 with qty 2.5 against queue_ahead 2.0 (1.0+1.0) -> fills 0.5 partial!
        b1 = [("99.5", "2.0"), ("99.0", "1.0")]
        a1 = [("99.5", "2.5")]
        depth.set_book("BTCUSDT", b1, a1)
        reps1 = broker.on_depth_tick("BTCUSDT", b1, a1, ts_ms=1000)
        assert len(reps1) == 1
        assert reps1[0]["X"] == "PARTIALLY_FILLED"
        assert float(reps1[0]["l"]) == pytest.approx(0.5)
        assert executor.has_pending_entries()  # Still open for remaining 0.5

        # Tick 2: best_ask trades strictly below 99.5 (99.4) -> remaining 0.5 fills!
        # OrderLifecycleManager automatically promotes to OPEN position + places STOP_LOSS_LIMIT!
        b2 = [("99.3", "2.0")]
        a2 = [("99.4", "2.0")]
        depth.set_book("BTCUSDT", b2, a2)
        reps2 = broker.on_depth_tick("BTCUSDT", b2, a2, ts_ms=2000)
        assert len(reps2) == 1
        assert reps2[0]["X"] == "FILLED"
        assert not executor.has_pending_entries()

        pos = state.get_position("BTCUSDT")
        assert pos is not None
        assert pos["status"] == "OPEN"
        # 1.0 BTC executed minus 0.1% maker base fee (0.001 BTC) = 0.999 BTC net sellable qty!
        assert float(pos["quantity"]) == pytest.approx(0.999)
        assert pos["protective_order_id"] is not None
        assert len(broker.get_open_orders("BTCUSDT")) == 1  # The protective STOP_LOSS_LIMIT

        # Tick 3: Price crashes to 97.4 (<= 2% SL ~97.51) -> STOP_LOSS_LIMIT executes on PaperExecutionBroker
        # and handle_execution_report closes position automatically!
        b3 = [("97.4", "3.0")]
        a3 = [("97.6", "2.0")]
        depth.set_book("BTCUSDT", b3, a3)
        reps3 = broker.on_depth_tick("BTCUSDT", b3, a3, ts_ms=3000)
        assert len(reps3) == 1
        assert reps3[0]["S"] == "SELL"
        assert reps3[0]["o"] == "STOP_LOSS_LIMIT"
        assert reps3[0]["X"] == "FILLED"

        assert state.get_position("BTCUSDT") is None
        assert len(broker.get_open_orders("BTCUSDT")) == 0
        metrics = db.get_performance_metrics()
        assert metrics["total_trades"] == 1
        assert metrics["losses"] == 1
        assert metrics["net_pnl"] < 0
    finally:
        db.close()


def test_defense_in_depth_real_ws_or_mock_still_blocked_on_mainnet_paper(tmp_path: Path) -> None:
    """Only PaperExecutionBroker (is_paper_broker is True) may execute when testnet=False & paper_trading=True."""
    db = DatabaseManager(str(tmp_path / "defense.db"))
    try:
        state = SystemState()
        state.is_running = True
        filters = _make_filters()
        cfg = _make_cfg(paper_trading=True, armed_for_live_orders=False)
        rm = RiskManager(cfg.risk, state, db)
        fake_ws = MagicMock()  # Note: bool(MagicMock().is_paper_broker) would be True without `is True` check!
        fake_rest = MagicMock()
        executor = OrderLifecycleManager(
            config=cfg,
            ws_client=fake_ws,
            rest_client=fake_rest,
            filters=filters,
            db=db,
            risk_manager=rm,
            state=state,
        )
        assert executor.open_position("BTCUSDT", 100.0) is None
        fake_ws.market_buy.assert_not_called()
        fake_ws.limit_buy.assert_not_called()

        # Also verify PaperExecutionBroker with paper_trading=False refuses execution
        depth = _StubDepthEngine()
        depth.set_book("BTCUSDT", [("99", "5")], [("100", "5")])
        broker = PaperExecutionBroker(depth_engine=depth, filters=filters, db=db, state=state, latency_ms=0)
        cfg_disarmed = _make_cfg(paper_trading=False, armed_for_live_orders=True)
        ex2 = OrderLifecycleManager(
            config=cfg_disarmed,
            ws_client=broker,
            rest_client=PaperRestProxy(fake_rest, broker),
            filters=filters,
            db=db,
            risk_manager=RiskManager(cfg_disarmed.risk, state, db),
            state=state,
        )
        assert ex2.open_position("BTCUSDT", 100.0) is None
        assert len(broker.get_open_orders()) == 0
    finally:
        db.close()


def test_reconcile_loop_runs_for_shadow_broker_without_api_keys(monkeypatch) -> None:
    """Shadow PaperExecutionBroker must reconcile locally even with empty API keys."""
    monkeypatch.setattr(main_module, "_RECONCILE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main_module, "_has_valid_credentials", lambda cfg: False)

    config = MagicMock()
    depth = _StubDepthEngine()
    depth.should_rotate = MagicMock(return_value=True)
    depth.force_restart = MagicMock()
    filters = _make_filters()
    broker = PaperExecutionBroker(depth_engine=depth, filters=filters, latency_ms=0)

    executor_shadow = MagicMock()
    executor_shadow.has_in_flight_orders.return_value = False

    async def _run(ws_obj, ex_obj):
        shutdown = asyncio.Event()

        async def _stop():
            await asyncio.sleep(0.03)
            shutdown.set()

        await asyncio.gather(
            main_module.reconcile_loop(config, ex_obj, shutdown, ws_client=ws_obj, depth_engine=depth),
            _stop(),
        )

    asyncio.run(_run(broker, executor_shadow))
    executor_shadow.reconcile_open_orders.assert_called()
    executor_shadow.reconcile_positions_with_exchange.assert_called()
    depth.force_restart.assert_called()

    # Non-paper MagicMock must stay skipped when credentials are missing.
    executor_mock = MagicMock()
    asyncio.run(_run(MagicMock(), executor_mock))
    executor_mock.reconcile_open_orders.assert_not_called()


def test_paper_broker_cancel_replace_raises_2021_on_2010_and_syncs_outside_lock() -> None:
    import threading

    depth = _StubDepthEngine()
    depth.set_book("BTCUSDT", bids=[("100.0", "5.0")], asks=[("100.2", "5.0")])
    filters = _make_filters()

    lock_free_during_sync: list[bool] = []
    broker_ref: list[PaperExecutionBroker] = []

    class _LockProbeState(SystemState):
        def update_balance(self, asset: str, free: float) -> None:
            if broker_ref:
                b = broker_ref[0]
                acquired_on_other_thread = [False]

                def _probe() -> None:
                    got = b._lock.acquire(blocking=False)
                    if got:
                        b._lock.release()
                    acquired_on_other_thread[0] = got

                t = threading.Thread(target=_probe)
                t.start()
                t.join(timeout=2.0)
                lock_free_during_sync.append(acquired_on_other_thread[0])
            super().update_balance(asset, free)

    state = _LockProbeState()
    broker = PaperExecutionBroker(
        depth_engine=depth,
        filters=filters,
        state=state,
        initial_usdt=200.0,
        maker_fee_pct=0.0,
        taker_fee_pct=0.0,
        latency_ms=0,
    )
    broker_ref.append(broker)

    # Buy 1.0 BTC @ 100.2, then place a protective STOP_LOSS_LIMIT for 1.0 BTC
    broker.market_buy("BTCUSDT", "100.2")
    sll = broker.stop_loss_limit_sell("BTCUSDT", "1.0", "98.0", "97.5")
    old_oid = int(sll["orderId"])

    # Cancel-replace requesting 2.0 BTC (> free 1.0 BTC) -> cancel succeeds, new order fails -2010 -> MUST raise -2021!
    lock_free_during_sync.clear()
    with pytest.raises(PaperBrokerError) as exc_info:
        broker.cancel_replace_order(
            symbol="BTCUSDT",
            cancel_order_id=old_oid,
            side="SELL",
            order_type="STOP_LOSS_LIMIT",
            quantity="2.0",
            price="98.0",
            stop_price="98.5",
            cancel_replace_mode="STOP_ON_FAILURE",
        )
    assert exc_info.value.code == -2021
    assert isinstance(exc_info.value.data, dict)
    assert exc_info.value.data["cancelResult"] == "SUCCESS"
    assert exc_info.value.data["newOrderResult"] == "FAILURE"
    assert exc_info.value.data["cancelResponse"]["orderId"] == old_oid
    assert exc_info.value.data["cancelResponse"]["status"] == "CANCELED"
    assert exc_info.value.data["newOrderResponse"]["code"] == -2010
    # Every balance sync ran strictly OUTSIDE broker._lock
    assert lock_free_during_sync and all(lock_free_during_sync)
    assert state.get_asset_balance("BTC") == pytest.approx(1.0)

    # Under ALLOW_FAILURE when old_rec is missing and new order fails -> cancelResult MUST be FAILURE
    with pytest.raises(PaperBrokerError) as exc_allow:
        broker.cancel_replace_order(
            symbol="BTCUSDT",
            cancel_order_id=999999,
            side="SELL",
            order_type="STOP_LOSS_LIMIT",
            quantity="2.0",
            price="98.0",
            stop_price="98.5",
            cancel_replace_mode="ALLOW_FAILURE",
        )
    assert exc_allow.value.code == -2010
    assert isinstance(exc_allow.value.data, dict)
    assert exc_allow.value.data["cancelResult"] == "FAILURE"
    assert exc_allow.value.data["newOrderResult"] == "FAILURE"


def test_w3_2_no_phantom_passive_fills_when_bids_rise_cancel_or_scroll_off_book() -> None:
    """Rising bids, cancellations above limit price, or scrolling off top-10 MUST NOT cause phantom fills."""
    depth = _StubDepthEngine()
    filters = _make_filters()
    state = SystemState()
    depth.set_book("BTCUSDT", bids=[("100.0", "1.0"), ("99.5", "1.0")], asks=[("100.2", "2.0")])
    broker = PaperExecutionBroker(
        depth_engine=depth,
        filters=filters,
        state=state,
        initial_usdt=500.0,
        maker_fee_pct=0.1,
        taker_fee_pct=0.1,
        latency_ms=0,
    )

    order = broker.limit_buy("BTCUSDT", "1.0", "99.5")
    oid = int(order["orderId"])
    assert order["status"] == "NEW"
    assert state.get_asset_balance("USDT") == pytest.approx(500.0 - 99.5)

    # 1) Massive higher bids appear and then cancel while best_bid > 99.5 -> zero fill & queue unchanged
    q_before = broker._open_orders[oid]["queue_ahead_qty"]
    reps_surge = broker.on_depth_tick(
        "BTCUSDT",
        bids=[("100.5", "50.0"), ("100.0", "1.0"), ("99.5", "1.0")],
        asks=[("100.6", "2.0")],
        ts_ms=1000,
    )
    assert reps_surge == []
    reps_cancel = broker.on_depth_tick(
        "BTCUSDT",
        bids=[("100.0", "1.0"), ("99.5", "1.0")],
        asks=[("100.2", "2.0")],
        ts_ms=2000,
    )
    assert reps_cancel == []
    assert broker._open_orders[oid]["queue_ahead_qty"] == q_before

    # 2) Market rallies far above 99.5 so 99.5 scrolls off top-10 partial depth -> zero fill!
    reps_rally = broker.on_depth_tick(
        "BTCUSDT",
        bids=[("105.0", "3.0"), ("104.5", "2.0")],
        asks=[("105.2", "2.0")],
        ts_ms=3000,
    )
    assert reps_rally == []
    assert oid in broker._open_orders
    assert broker._open_orders[oid]["queue_ahead_qty"] == q_before
    assert state.get_asset_balance("BTC") == 0.0

    # 3) Symmetrically, resting passive SELL LIMIT must NOT phantom-fill when asks drop below lim_px
    broker._balances["BTC"] = {"free": Decimal("0"), "locked": Decimal("1.0")}
    sell_oid = 9_999_001
    broker._open_orders[sell_oid] = {
        "orderId": sell_oid,
        "clientOrderId": "ls-test-1",
        "symbol": "BTCUSDT",
        "side": "SELL",
        "type": "LIMIT",
        "status": "NEW",
        "price": Decimal("105.0"),
        "stopPrice": Decimal("0"),
        "origQty": Decimal("1.0"),
        "executedQty": Decimal("0"),
        "cummulativeQuoteQty": Decimal("0"),
        "time": 3000,
        "updateTime": 3000,
        "fills": [],
        "queue_ahead_qty": Decimal("1.0"),
        "last_level_vol": Decimal("2.0"),
    }
    # Price drops to 100.0/100.2 (105.0 scrolled off top-10 asks!) -> MUST NOT decrement ask queue or fill!
    reps_drop = broker.on_depth_tick(
        "BTCUSDT",
        bids=[("100.0", "2.0")],
        asks=[("100.2", "2.0"), ("100.5", "3.0")],
        ts_ms=4000,
    )
    assert reps_drop == []
    assert sell_oid in broker._open_orders
    assert broker._open_orders[sell_oid]["queue_ahead_qty"] == Decimal("1.0")


def test_w3_2_stop_loss_limit_sell_rejects_immediate_trigger_2010() -> None:
    """stop_loss_limit_sell with stop_price >= live best_bid must raise Binance -2010 without locking balance."""
    depth = _StubDepthEngine()
    depth.set_book("BTCUSDT", bids=[("100.0", "5.0")], asks=[("100.2", "5.0")])
    filters = _make_filters()
    state = SystemState()
    broker = PaperExecutionBroker(
        depth_engine=depth,
        filters=filters,
        state=state,
        initial_usdt=500.0,
        maker_fee_pct=0.0,
        taker_fee_pct=0.0,
        latency_ms=0,
    )
    broker.market_buy("BTCUSDT", "100.2")
    assert state.get_asset_balance("BTC") == pytest.approx(1.0)

    # stop_price == best_bid (100.0) -> -2010
    with pytest.raises(PaperBrokerError, match="trigger immediately") as exc_eq:
        broker.stop_loss_limit_sell("BTCUSDT", "1.0", "100.0", "99.5")
    assert exc_eq.value.code == -2010
    assert classify_binance_error(exc_eq.value).code == -2010
    assert state.get_asset_balance("BTC") == pytest.approx(1.0)  # Balance unlocked & intact

    # stop_price > best_bid (101.0) -> -2010
    with pytest.raises(PaperBrokerError, match="trigger immediately") as exc_gt:
        broker.stop_loss_limit_sell("BTCUSDT", "1.0", "101.0", "100.5")
    assert exc_gt.value.code == -2010

    # stop_price < best_bid (99.0) -> succeeds cleanly
    ok = broker.stop_loss_limit_sell("BTCUSDT", "1.0", "99.0", "98.5")
    assert ok["status"] == "NEW"


def test_w3_2_buy_fee_in_base_limit_locked_quote_refund_and_quote_fee_opt_out() -> None:
    """Verify base-asset BUY fee parity on limit/market fills, clean locked-quote refund, and buy_fee_in_base=False."""
    depth = _StubDepthEngine()
    depth.set_book("BTCUSDT", bids=[("99.5", "1.0")], asks=[("100.0", "2.0")])
    filters = _make_filters()
    state = SystemState()
    broker = PaperExecutionBroker(
        depth_engine=depth,
        filters=filters,
        state=state,
        initial_usdt=200.0,
        maker_fee_pct=0.1,
        taker_fee_pct=0.1,
        latency_ms=0,
        buy_fee_in_base=True,
    )

    # Resting LIMIT BUY 1.0 BTC @ 99.5 locks exact 99.5 USDT (no extra quote fee locked)
    lim = broker.limit_buy("BTCUSDT", "1.0", "99.5")
    assert lim["status"] == "NEW"
    acct_open = {b["asset"]: b for b in broker.get_account()["balances"]}
    assert float(acct_open["USDT"]["free"]) == pytest.approx(100.5)
    assert float(acct_open["USDT"]["locked"]) == pytest.approx(99.5)

    # Fill through at 99.4 -> spends exact 99.5 USDT, unlocks 0 residual locked USDT, credits 0.999 BTC
    reps = broker.on_depth_tick("BTCUSDT", bids=[("99.3", "2.0")], asks=[("99.4", "2.0")], ts_ms=1000)
    assert len(reps) == 1
    assert reps[0]["X"] == "FILLED"
    assert reps[0]["N"] == "BTC"
    assert float(reps[0]["n"]) == pytest.approx(0.001)
    acct_done = {b["asset"]: b for b in broker.get_account()["balances"]}
    assert float(acct_done["USDT"]["free"]) == pytest.approx(100.5)
    assert float(acct_done["USDT"]["locked"]) == pytest.approx(0.0)
    assert float(acct_done["BTC"]["free"]) == pytest.approx(0.999)

    # Explicit opt-out buy_fee_in_base=False still deducts quote asset commission
    broker_q = PaperExecutionBroker(
        depth_engine=depth,
        filters=filters,
        initial_usdt=200.0,
        maker_fee_pct=0.1,
        taker_fee_pct=0.1,
        latency_ms=0,
        buy_fee_in_base=False,
    )
    mb = broker_q.market_buy("BTCUSDT", "100.0")
    assert mb["fills"][0]["commissionAsset"] == "USDT"
    acct_q = {b["asset"]: b for b in broker_q.get_account()["balances"]}
    assert float(acct_q["BTC"]["free"]) == pytest.approx(1.0)
    assert float(acct_q["USDT"]["free"]) == pytest.approx(200.0 - 100.0 - 0.1)

