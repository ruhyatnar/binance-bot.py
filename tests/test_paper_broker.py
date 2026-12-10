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
        order = broker.market_buy("BTCUSDT", "101")
        assert order["status"] == "FILLED"
        assert float(order["executedQty"]) == pytest.approx(1.0)
        assert float(order["cummulativeQuoteQty"]) == pytest.approx(101.0)
        assert float(order["fills"][0]["commission"]) + float(order["fills"][1]["commission"]) == pytest.approx(0.101)
        assert state.get_asset_balance("BTC") == pytest.approx(1.0)
        assert state.get_asset_balance("USDT") == pytest.approx(200.0 - 101.0 - 0.101)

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
        assert state2.get_asset_balance("BTC") == pytest.approx(1.0)
        assert state2.get_asset_balance("USDT") == pytest.approx(200.0 - 101.0 - 0.101)
        sell = broker2.market_sell("BTCUSDT", "1.0")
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
        assert float(pos["quantity"]) == pytest.approx(1.0)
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
