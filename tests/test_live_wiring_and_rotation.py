import asyncio
from decimal import Decimal
import logging
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.depth_manager import DepthCacheEngine
from core.state import SystemState
from core.ws_client import SpeedExecutionEngine
import main as main_module


def test_ws_client_should_rotate_and_rotate():
    ws = SpeedExecutionEngine(
        api_key="",
        api_secret="",
        rest_client=MagicMock(),
        state=MagicMock(),
        testnet=True,
    )
    ws._user_stream_started_at = None
    assert ws.should_rotate(now=100000.0) is False

    ws._user_stream_started_at = 1000.0
    assert ws.should_rotate(now=1000.0 + 22 * 3600) is False
    assert ws.should_rotate(now=1000.0 + 23 * 3600) is True

    old_client, old_loop = MagicMock(), MagicMock()
    ws.client, ws._loop = old_client, old_loop
    ws.start = MagicMock()
    ws.rotate()
    ws.start.assert_called_once()
    old_client.websocket_api.close_connection.assert_called_once()
    old_loop.stop.assert_called_once()


def test_depth_engine_should_rotate():
    engine = DepthCacheEngine(symbols=["BTCUSDT"])
    engine._started_at = None
    assert engine.should_rotate(now=100000.0) is False

    engine._started_at = 500.0
    assert engine.should_rotate(now=500.0 + 22 * 3600) is False
    assert engine.should_rotate(now=500.0 + 23 * 3600) is True


def test_reconcile_loop_rotates_only_when_no_in_flight(monkeypatch):
    monkeypatch.setattr(main_module, "_RECONCILE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main_module, "_has_valid_credentials", lambda cfg: True)

    config = MagicMock()
    executor = MagicMock()
    executor.has_in_flight_orders.return_value = True
    ws_client = MagicMock()
    ws_client.should_rotate.return_value = True
    depth_engine = MagicMock()
    depth_engine.should_rotate.return_value = True

    async def _run_blocked():
        shutdown_event = asyncio.Event()

        async def stop_soon():
            await asyncio.sleep(0.03)
            shutdown_event.set()

        await asyncio.gather(
            main_module.reconcile_loop(config, executor, shutdown_event, ws_client=ws_client, depth_engine=depth_engine),
            stop_soon(),
        )

    asyncio.run(_run_blocked())
    ws_client.rotate.assert_not_called()
    depth_engine.force_restart.assert_not_called()

    # Now clear in-flight symbols and verify rotation triggers
    executor.has_in_flight_orders.return_value = False

    async def _run_allowed():
        shutdown_event = asyncio.Event()

        async def stop_soon_2():
            await asyncio.sleep(0.03)
            shutdown_event.set()

        await asyncio.gather(
            main_module.reconcile_loop(config, executor, shutdown_event, ws_client=ws_client, depth_engine=depth_engine),
            stop_soon_2(),
        )

    asyncio.run(_run_allowed())
    ws_client.rotate.assert_called()
    depth_engine.force_restart.assert_called()


def test_executor_has_in_flight_orders_uses_lock(tmp_path):
    from tests.test_executor_audit_fixes import _make_executor

    db, _, _, _, executor, _ = _make_executor(tmp_path)
    with db:
        assert executor.has_in_flight_orders() is False
        executor._in_flight_symbols.add("BTCUSDT")
        assert executor.has_in_flight_orders() is True


def test_trading_engine_loop_wires_filters_and_btc_price(monkeypatch):
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.01)

    config = MagicMock()
    config.exchange.symbols = ["BTCUSDT"]
    config.exchange.ws_stale_seconds = 30.0

    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["50000.0", "1.0"]], [["50002.0", "1.0"]])
    depth_engine.is_stale.return_value = False

    scanner = MagicMock()
    scanner.evaluate.return_value = (False, {"reason": "ok"})

    executor = MagicMock()
    executor.risk_manager.update_btc_price = MagicMock()

    state = MagicMock()
    state.is_running = True
    state.get_candles.return_value = [
        {"close": "49000", "high": "49500"},
        {"close": "49500", "high": "50100"},
        {"close": "50000", "high": "50200"},
    ]

    async def _run():
        shutdown_event = asyncio.Event()

        async def stop_soon():
            await asyncio.sleep(0.03)
            shutdown_event.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=MagicMock(),
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
                volume_stats_cache={"BTCUSDT": (10.0, 5.0)},
            ),
            stop_soon(),
        )

    asyncio.run(_run())

    executor.risk_manager.update_btc_price.assert_called_with(50001.0)
    assert scanner.evaluate.called
    kwargs = scanner.evaluate.call_args.kwargs
    assert kwargs["completed_closes"] == [Decimal("49000"), Decimal("49500")]
    assert kwargs["high_24h"] is None
    assert kwargs["recent_high"] == Decimal("50200")


def test_trading_engine_loop_throttles_stale_user_stream_warning_and_logs_recovery(monkeypatch, caplog):
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.005)

    fake_now = [100.0]
    monkeypatch.setattr(
        main_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: fake_now[0],
            strftime=time.strftime,
            gmtime=time.gmtime,
        ),
    )

    config = MagicMock()
    config.exchange.symbols = []
    config.exchange.ws_stale_seconds = 30.0

    ws_client = MagicMock()
    # Stale for first 3 calls (at t=100, 100, 161), then recovers on 4th call
    stale_sequence = iter([True, True, True, False])

    def _is_stale(_threshold):
        val = next(stale_sequence, False)
        if ws_client.is_user_stream_stale.call_count == 2:
            fake_now[0] = 161.0
        return val

    ws_client.is_user_stream_stale.side_effect = _is_stale

    state = MagicMock()
    state.is_running = True

    async def _run():
        shutdown_event = asyncio.Event()

        async def stop_soon():
            while ws_client.is_user_stream_stale.call_count < 4:
                await asyncio.sleep(0.005)
            shutdown_event.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=config,
                depth_engine=MagicMock(),
                rest_client=MagicMock(),
                scanner=MagicMock(),
                executor=MagicMock(),
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
                ws_client=ws_client,
            ),
            stop_soon(),
        )

    with caplog.at_level(logging.INFO, logger=main_module.logger.name):
        asyncio.run(_run())

    stale_warnings = [
        rec for rec in caplog.records
        if rec.levelno == logging.WARNING and "User data stream is stale" in rec.getMessage()
    ]
    recovery_infos = [
        rec for rec in caplog.records
        if rec.levelno == logging.INFO and "User data stream recovered" in rec.getMessage()
    ]
    assert len(stale_warnings) == 2
    assert ws_client.probe_heartbeat.call_count == 2
    assert len(recovery_infos) == 1


def test_trading_engine_loop_handles_malformed_candles_without_keyerror(monkeypatch):
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.01)

    config = MagicMock()
    config.exchange.symbols = ["ETHUSDT"]
    config.exchange.ws_stale_seconds = 30.0

    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["2000.0", "1.0"]], [["2002.0", "1.0"]])
    depth_engine.is_stale.return_value = False

    scanner = MagicMock()
    scanner.evaluate.return_value = (False, {"reason": "ok"})

    executor = MagicMock()
    state = MagicMock()
    state.is_running = True
    state.get_candles.return_value = [
        {"open_time": 1},  # missing close & high
        {"open_time": 2, "close": None, "high": "2050"},
        {"open_time": 3, "close": "2010", "high": None},
        {"open_time": 4, "close": "2020", "high": "2060"},
    ]

    async def _run():
        shutdown_event = asyncio.Event()

        async def stop_soon():
            await asyncio.sleep(0.03)
            shutdown_event.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=MagicMock(),
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
                volume_stats_cache={"ETHUSDT": (5.0, 2.0)},
            ),
            stop_soon(),
        )

    asyncio.run(_run())

    assert scanner.evaluate.called
    kwargs = scanner.evaluate.call_args.kwargs
    assert kwargs["completed_closes"] == [Decimal("2010")]
    assert kwargs["high_24h"] is None
    assert kwargs["recent_high"] == Decimal("2060")


def test_trading_engine_loop_restarts_stale_depth_when_monotonic_under_60s(monkeypatch):
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(
        main_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: 12.0,
            strftime=time.strftime,
            gmtime=time.gmtime,
        ),
    )

    config = MagicMock()
    config.exchange.symbols = ["BTCUSDT"]
    config.exchange.ws_stale_seconds = 30.0

    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["50000.0", "1.0"]], [["50002.0", "1.0"]])
    depth_engine.is_stale.return_value = True

    scanner = MagicMock()
    executor = MagicMock()
    state = MagicMock()
    state.is_running = True

    async def _run():
        shutdown_event = asyncio.Event()

        async def stop_soon():
            await asyncio.sleep(0.03)
            shutdown_event.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=MagicMock(),
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
            ),
            stop_soon(),
        )

    asyncio.run(_run())

    depth_engine.force_restart.assert_called_once()
    scanner.evaluate.assert_not_called()


def test_compute_volume_stats_and_loop_forward_lookbacks_and_fee_rate(monkeypatch):
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.01)
    candles = [{"close": "100", "high": str(100 + i), "volume": str(i + 1)} for i in range(6)]
    # Latest closed is candles[-2] (volume=5.0); lookback=2 averages candles[-4] (3.0) and candles[-3] (4.0) -> 3.5
    latest_v, avg_v = main_module._compute_volume_stats(candles, lookback_bars=2)
    assert latest_v == 5.0
    assert avg_v == 3.5

    config = MagicMock()
    config.exchange.symbols = ["BTCUSDT"]
    config.exchange.ws_stale_seconds = 30.0
    config.strategy.knife_guard_lookback_bars = 2
    config.strategy.symbol_overrides = {}
    config.risk.take_profit_pct = 3.0
    config.risk.estimated_fee_rate_pct = 0.075

    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["100.0", "1.0"]], [["100.2", "1.0"]])
    depth_engine.is_stale.return_value = False
    scanner = MagicMock()
    scanner.evaluate.return_value = (False, {"reason": "ok"})
    executor = MagicMock()
    state = MagicMock()
    state.is_running = True
    state.get_candles.return_value = [
        {"open_time": 1, "close": "100", "high": "999"},
        {"open_time": 2, "close": "101", "high": "105"},
        {"open_time": 3, "close": "102", "high": "108"},
    ]

    async def _run():
        shutdown_event = asyncio.Event()

        async def stop_soon():
            await asyncio.sleep(0.03)
            shutdown_event.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=MagicMock(),
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
                volume_stats_cache={"BTCUSDT": (latest_v, avg_v)},
            ),
            stop_soon(),
        )

    asyncio.run(_run())
    kwargs = scanner.evaluate.call_args.kwargs
    assert kwargs["recent_high"] == Decimal("108")  # sliced to last 2 bars, ignoring 999
    assert kwargs["round_trip_fee_pct"] == Decimal("0.150")


def test_w4_1_cash_mode_skips_new_entries_while_monitoring_pinned_and_btc() -> None:
    cfg = MagicMock()
    cfg.exchange.symbols = ["BTCUSDT", "SOLUSDT"]
    cfg.exchange.ws_stale_seconds = 30.0
    cfg.exchange.engine_poll_interval_seconds = 0.05
    cfg.strategy.knife_guard_lookback_bars = 2
    cfg.strategy.symbol_overrides = {}
    cfg.strategy.kline_interval = "1m"
    cfg.strategy.enable_mtf_regime = False
    cfg.risk.take_profit_pct = 5.0
    cfg.risk.estimated_fee_rate_pct = 0.1

    state = SystemState()
    state.is_running = True
    # Before initialization, fallback to config.exchange.symbols
    assert state.has_symbol_sets() is False
    assert main_module._resolve_entry_symbols(state, cfg) == ["BTCUSDT", "SOLUSDT"]
    # MagicMock state also safely falls back (has_symbol_sets() is not True)
    mock_state = MagicMock()
    mock_state.get_entry_symbols.return_value = []
    assert main_module._resolve_entry_symbols(mock_state, cfg) == ["BTCUSDT", "SOLUSDT"]

    # CASH mode: explicit empty entry_symbols while pinned ETHUSDT (open position) + BTCUSDT stay monitored
    state.set_position("ETHUSDT", {"symbol": "ETHUSDT", "entry_price": 100.0, "qty": 1.0, "status": "OPEN"})
    state.set_symbol_sets([], ["ETHUSDT"], ["ETHUSDT", "BTCUSDT"])
    assert state.has_symbol_sets() is True
    assert main_module._resolve_entry_symbols(state, cfg) == []

    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["100.0", "1.0"]], [["100.1", "1.0"]])
    depth_engine.is_stale.return_value = False
    scanner = MagicMock()
    scanner.evaluate.return_value = (
        True,
        {"reason": "triggered", "gain_pct": 3.0, "volume_ratio": 2.0, "spread_pct": 0.1, "checks": []},
    )
    executor = MagicMock()
    executor.has_pending_entries.return_value = False
    seen_price_ticks: set[str] = set()
    btc_prices: list[float] = []

    def _on_tick(sym, *args, **kwargs):
        seen_price_ticks.add(sym)

    executor.on_price_tick.side_effect = _on_tick
    executor.risk_manager.update_btc_price.side_effect = lambda px: btc_prices.append(px)

    async def _run():
        shutdown_event = asyncio.Event()

        async def _stop():
            for _ in range(40):
                if "ETHUSDT" in seen_price_ticks and btc_prices:
                    break
                await asyncio.sleep(0.01)
            shutdown_event.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=cfg,
                depth_engine=depth_engine,
                rest_client=MagicMock(),
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
                volume_stats_cache={"ETHUSDT": (20.0, 10.0), "BTCUSDT": (20.0, 10.0)},
                external_kline_refresh=True,
            ),
            _stop(),
        )

    asyncio.run(_run())
    assert "ETHUSDT" in seen_price_ticks
    assert btc_prices
    scanner.evaluate.assert_not_called()
    executor.open_position.assert_not_called()
