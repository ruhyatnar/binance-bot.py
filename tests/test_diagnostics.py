from core.state import SystemState


def test_state_snapshot_includes_signal_diagnostics():
    state = SystemState()
    state.update_signal_diagnostic(
        "BTCUSDT",
        {
            "triggered": False,
            "reason": "below_gain_threshold",
            "gain_pct": 1.2,
            "vol_ratio": 1.8,
            "spread_pct": 0.04,
            "updated_at": "2026-12-02T09:00:00+00:00",
        },
    )

    snap = state.snapshot()
    assert "signal_diagnostics" in snap
    assert snap["signal_diagnostics"]["BTCUSDT"]["reason"] == "below_gain_threshold"
    assert snap["signal_diagnostics"]["BTCUSDT"]["gain_pct"] == 1.2


def test_diagnostic_feed_status_preserves_metrics_and_notifies_only_on_change():
    state = SystemState()
    state.update_depth("BTCUSDT", [[100.0, 1.0]], [[101.0, 1.0]])
    state.update_signal_diagnostic(
        "BTCUSDT",
        {"triggered": True, "reason": "triggered", "gain_pct": 2.5},
    )
    notices = []
    state.register_change_listener(notices.append)

    state.update_signal_diagnostic_feed_status("btcusdt", "stale")
    state.update_signal_diagnostic_feed_status("BTCUSDT", "stale")

    diagnostic = state.snapshot()["signal_diagnostics"]["BTCUSDT"]
    assert diagnostic["feed_status"] == "stale"
    assert diagnostic["market_data_updated_at"] == state.get_depth("BTCUSDT")["updated_at"]
    assert diagnostic["triggered"] is True
    assert diagnostic["gain_pct"] == 2.5
    assert notices == [False]


def test_initial_diagnostic_feed_status_waits_for_depth():
    state = SystemState()

    state.update_signal_diagnostic_feed_status("BTCUSDT", "waiting")

    diagnostic = state.snapshot()["signal_diagnostics"]["BTCUSDT"]
    assert diagnostic["feed_status"] == "waiting"
    assert diagnostic["reason"] == "waiting_for_depth"
    assert diagnostic["market_data_updated_at"] is None


def test_diagnostic_feed_status_rejects_unknown_status():
    import pytest

    with pytest.raises(ValueError, match="Unsupported signal diagnostic feed status"):
        SystemState().update_signal_diagnostic_feed_status("BTCUSDT", "unknown")


def test_trading_engine_maps_volume_ratio_to_vol_ratio():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import main

    state = SystemState()
    state.is_running = True
    shutdown_event = asyncio.Event()

    config = SimpleNamespace(
        exchange=SimpleNamespace(symbols=["BTCUSDT"], ws_stale_seconds=15.0),
        strategy=SimpleNamespace(kline_interval="1m", kline_limit=10),
    )
    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["100.0", "1.0"]], [["100.1", "1.0"]])
    depth_engine.is_stale.return_value = False

    rest_client = MagicMock()
    scanner = MagicMock()
    scanner.evaluate.return_value = (
        False,
        {
            "reason": "below_gain_threshold",
            "gain_pct": 0.5,
            "volume_ratio": 2.35,
            "spread_pct": 0.1,
            "checks": ["gain_ok", "spread_ok"],
        },
    )

    executor = MagicMock()

    async def _run_once():
        task = asyncio.create_task(
            main.trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=rest_client,
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
            )
        )
        await asyncio.sleep(0.05)
        shutdown_event.set()
        await task

    asyncio.run(_run_once())
    diag = state.snapshot()["signal_diagnostics"]["BTCUSDT"]
    assert diag["vol_ratio"] == 2.35
    assert diag["checks"] == ["gain_ok", "spread_ok"]
    assert diag["feed_status"] == "fresh"
    assert diag["market_data_updated_at"] is not None


def test_trading_engine_marks_empty_stale_book_and_throttles_warning(monkeypatch, caplog):
    import asyncio
    import logging
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import main

    monkeypatch.setattr(main, "_ENGINE_POLL_INTERVAL_SECONDS", 0.05)
    state = SystemState()
    state.is_running = True
    shutdown_event = asyncio.Event()
    config = SimpleNamespace(
        exchange=SimpleNamespace(symbols=["BTCUSDT"], ws_stale_seconds=0.1),
        strategy=SimpleNamespace(kline_interval="1m", kline_limit=10),
    )
    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([], [])
    depth_engine.is_stale.return_value = True

    async def _run_multiple_ticks():
        task = asyncio.create_task(
            main.trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=MagicMock(),
                scanner=MagicMock(),
                executor=MagicMock(),
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
            )
        )
        await asyncio.sleep(0.13)
        shutdown_event.set()
        await task

    with caplog.at_level(logging.WARNING, logger="main"):
        asyncio.run(_run_multiple_ticks())

    diagnostic = state.snapshot()["signal_diagnostics"]["BTCUSDT"]
    assert diagnostic["feed_status"] == "stale"
    assert diagnostic["reason"] == "depth_feed_stale"
    assert depth_engine.force_restart.call_count == 1
    assert sum("Depth stream stale for BTCUSDT" in record.message for record in caplog.records) == 1


def test_trading_engine_recovers_stale_symbols_individually(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import main

    monkeypatch.setattr(main, "_ENGINE_POLL_INTERVAL_SECONDS", 0.05)
    state = SystemState()
    state.is_running = True
    shutdown_event = asyncio.Event()
    config = SimpleNamespace(
        exchange=SimpleNamespace(symbols=["BTCUSDT", "ETHUSDT"], ws_stale_seconds=0.1),
        strategy=SimpleNamespace(kline_interval="1m", kline_limit=10),
    )
    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([], [])
    depth_engine.is_stale.return_value = True
    depth_engine.resubscribe_symbol = MagicMock(return_value=True)

    async def _run_multiple_symbols():
        task = asyncio.create_task(
            main.trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=MagicMock(),
                scanner=MagicMock(),
                executor=MagicMock(),
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
            )
        )
        await asyncio.sleep(0.02)
        shutdown_event.set()
        await task

    asyncio.run(_run_multiple_symbols())

    assert depth_engine.resubscribe_symbol.call_count == 2
    depth_engine.force_restart.assert_not_called()


def test_trading_engine_uses_volume_stats_cache_without_get_candles_per_tick():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import main

    state = SystemState()
    state.is_running = True
    shutdown_event = asyncio.Event()

    config = SimpleNamespace(
        exchange=SimpleNamespace(symbols=["BTCUSDT"], ws_stale_seconds=15.0),
        strategy=SimpleNamespace(kline_interval="1m", kline_limit=10),
    )
    rest_client = MagicMock()
    rest_client.get_klines.return_value = [
        [1000, "100", "101", "99", "100", "10.0"],
        [2000, "100", "102", "99", "101", "30.0"],
    ]

    volume_stats_cache: dict[str, tuple[float, float]] = {}
    main._refresh_klines_for_symbols(rest_client, config, state, volume_stats_cache)
    assert volume_stats_cache["BTCUSDT"] == (30.0, 10.0)

    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["100.0", "1.0"]], [["100.1", "1.0"]])
    depth_engine.is_stale.return_value = False

    scanner = MagicMock()
    scanner.evaluate.return_value = (False, {"reason": "ok", "gain_pct": 0.0, "volume_ratio": 1.5, "spread_pct": 0.1})
    executor = MagicMock()

    async def _run_once():
        task = asyncio.create_task(
            main.trading_engine_loop(
                config=config,
                depth_engine=depth_engine,
                rest_client=rest_client,
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown_event,
                has_creds=True,
                volume_stats_cache=volume_stats_cache,
            )
        )
        await asyncio.sleep(0.05)
        shutdown_event.set()
        await task

    asyncio.run(_run_once())
    scanner.evaluate.assert_called()
    _, kwargs = scanner.evaluate.call_args
    assert kwargs["latest_volume"] == 30.0
    assert kwargs["avg_volume"] == 10.0



def test_state_snapshot_releases_lock_before_deepcopy(monkeypatch):
    import copy
    import threading
    import core.state as state_mod

    state = state_mod.SystemState()
    state.update_depth("BTCUSDT", [[100.0, 1.0]], [[101.0, 1.0]])
    state.set_position("BTCUSDT", {"symbol": "BTCUSDT"})
    state.update_signal_diagnostic("BTCUSDT", {"ok": True})

    orig_deepcopy = copy.deepcopy
    lock_free_observed = []

    def spy_deepcopy(obj, *args, **kwargs):
        acquired_in_thread = []

        def _try_acquire():
            got = state._lock.acquire(blocking=False)
            if got:
                state._lock.release()
            acquired_in_thread.append(got)

        t = threading.Thread(target=_try_acquire)
        t.start()
        t.join()
        lock_free_observed.append(acquired_in_thread[0])
        return orig_deepcopy(obj, *args, **kwargs)

    monkeypatch.setattr(state_mod.copy, "deepcopy", spy_deepcopy)
    snap = state.snapshot()

    assert lock_free_observed and all(lock_free_observed)
    snap["depth_by_symbol"]["BTCUSDT"]["bids"][0][0] = 0.0
    assert state.get_depth("BTCUSDT")["bids"][0][0] == 100.0
