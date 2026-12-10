from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from binance_sdk_spot.websocket_streams.models import PartialBookDepthResponse
from fastapi.testclient import TestClient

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
from core.depth_manager import DepthCacheEngine
from core.state import SystemState
from core.telemetry import ProcessTelemetry
import main as main_module
from server.app import create_app


def _make_cfg(token: str = "test-admin-token-123", push_interval: float = 0.25) -> AppConfig:
    return AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT", "SOLUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(paper_trading=True, stop_loss_pct=1.5, take_profit_pct=3.0),
        server=ServerConfig(host="127.0.0.1", port=8000, ws_push_interval_seconds=push_interval),
        database=DatabaseConfig(path=":memory:"),
        screener=ScreenerConfig(),
        bot_admin_token=token,
    )


def test_depth_cache_direct_attribute_parsing_and_versions(monkeypatch):
    engine = DepthCacheEngine(["BTCUSDT"])
    monkeypatch.setattr("core.depth_manager.time.monotonic", lambda: 100.0)

    model = PartialBookDepthResponse.from_dict(
        {
            "lastUpdateId": 42,
            "bids": [["100.5", "1.25"], ["100.4", "2.0"]],
            "asks": [["100.6", "3.0"], ["100.7", "4.0"]],
        }
    )
    engine._on_depth("BTCUSDT", model)
    ver, bids_t, asks_t = engine.get_orderbook_with_version("btcusdt", limit=1)
    assert ver == 1
    assert bids_t == ((100.5, 1.25),)
    assert asks_t == ((100.6, 3.0),)
    assert engine.get_orderbook("BTCUSDT", limit=2) == (
        [[100.5, 1.25], [100.4, 2.0]],
        [[100.6, 3.0], [100.7, 4.0]],
    )

    engine._on_depth("BTCUSDT", {"bids": [["101.0", "1.0"]], "asks": [["101.2", "1.0"]]})
    ver2, _, _ = engine.get_orderbook_with_version("BTCUSDT")
    assert ver2 == 2


def test_system_state_delta_incremental_logs_and_indexes():
    state = SystemState()
    state.set_symbol_sets(["BTCUSDT"], [], ["BTCUSDT", "SOLUSDT"])
    state.set_candles("BTCUSDT", [{"time": 1000, "open": 10, "high": 12, "low": 9, "close": 11}])
    c_ver, c_tuple = state.get_candles_ref("BTCUSDT")
    assert c_ver == 1
    assert isinstance(c_tuple, tuple) and len(c_tuple) == 1

    state.set_screener_snapshot(
        {
            "enabled": True,
            "candidates": [{"symbol": "SOLUSDT", "high_24h": "185.50"}],
        }
    )
    assert state.get_screener_high_24h("solusdt") == Decimal("185.50")
    assert state.get_screener_high_24h("UNKNOWN") is None

    assert state.has_position("BTCUSDT") is False
    state.set_position("BTCUSDT", {"id": 1, "symbol": "BTCUSDT", "entry_price": 100.0})
    assert state.has_position("BTCUSDT") is True

    state.add_log("INFO", "first")
    base, cursor = state.snapshot_readonly()
    assert base["log_seq"] == 1
    assert len(base["logs"]) == 1

    # No changes -> delta is None
    empty_delta, cursor = state.build_delta(cursor)
    assert empty_delta is None

    # Incremental log + depth change
    state.add_log("WARNING", "second")
    state.update_depth("BTCUSDT", [[100.0, 2.0]], [[100.5, 1.5]])
    delta, cursor = state.build_delta(cursor)
    assert delta is not None
    assert delta["frame"] == "delta"
    assert [entry["message"] for entry in delta["logs_append"]] == ["second"]
    assert "logs" not in delta
    assert "BTCUSDT" in delta["depth_by_symbol"]

    # Pruned symbol triggers depth_removed
    state.prune_symbols({"SOLUSDT"})
    delta_prune, cursor = state.build_delta(cursor)
    assert delta_prune is not None
    assert "BTCUSDT" in delta_prune["depth_removed"]

    # Log overflow triggers logs_reset
    for i in range(215):
        state.add_log("INFO", f"burst-{i}")
    delta_reset, _ = state.build_delta(cursor)
    assert delta_reset is not None
    assert delta_reset.get("logs_reset") is True
    assert len(delta_reset["logs"]) == 200


def test_process_telemetry_samples_proc_self_and_caches():
    tel = ProcessTelemetry(ttl_seconds=10.0)
    first = tel.snapshot(ws_clients=2)
    assert first["rss_mb"] > 0
    assert first["threads"] >= 1
    assert first["cpu_pct"] >= 0.0
    assert first["ws_clients"] == 2

    second = tel.snapshot(ws_clients=5)
    assert second["rss_mb"] == first["rss_mb"]
    assert second["ws_clients"] == 5


def test_database_ram_pragmas(tmp_path: Path):
    db = DatabaseManager(str(tmp_path / "pragmas.db"))
    try:
        assert db._conn.execute("PRAGMA cache_size;").fetchone()[0] == -4000
        assert db._conn.execute("PRAGMA mmap_size;").fetchone()[0] == 0
        assert str(db._conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "wal"
    finally:
        db.close()


def test_ws_stream_delta_mode_full_compat_and_instant_config_wake(tmp_path: Path):
    token = "test-admin-token-123"
    cfg = _make_cfg(token=token, push_interval=1.5)
    state = SystemState()
    state.add_log("INFO", "booted")
    changed_events: list[set[str]] = []

    app = create_app(
        config=cfg,
        state=state,
        config_path=str(tmp_path / "config.yaml"),
        on_config_updated=lambda keys: changed_events.append(set(keys)),
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    # Legacy handshake without mode keeps returning full snapshot
    with client.websocket_connect("/ws/stream") as ws_legacy:
        ws_legacy.send_json({"type": "auth", "token": token})
        msg = ws_legacy.receive_json()
        assert "is_running" in msg
        assert "logs" in msg
        assert "frame" not in msg

    # New delta mode handshake
    with client.websocket_connect("/ws/stream") as ws_delta:
        ws_delta.send_json({"type": "auth", "token": token, "mode": "delta"})
        frame1 = ws_delta.receive_json()
        assert frame1["frame"] == "full"
        assert frame1["kline_interval"] == "1m"
        assert frame1["config_version"] == 1
        assert "system_resources" in frame1
        assert len(frame1["logs"]) == 1

        # Mutate config & logs -> should wake quickly well before 1.5s push_interval
        t0 = time.monotonic()
        resp = client.patch(
            "/api/v1/config",
            headers=headers,
            json={"strategy": {"kline_interval": "5m"}, "risk": {"take_profit_pct": 4.2}},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["config_version"] == 2
        assert changed_events == [{"strategy.kline_interval", "risk.take_profit_pct"}]

        frame2 = ws_delta.receive_json()
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert frame2["frame"] == "delta"
        assert frame2["config_version"] == 2
        assert frame2["kline_interval"] == "5m"
        assert frame2["config"]["strategy"]["kline_interval"] == "5m"
        assert frame2["config"]["risk"]["take_profit_pct"] == 4.2
        assert "logs" not in frame2


def test_gzip_middleware_and_backtest_concurrency_lock(tmp_path: Path, monkeypatch):
    token = "test-admin-token-123"
    cfg = _make_cfg(token=token)
    state = SystemState()

    entered = threading.Event()
    release = threading.Event()

    def slow_run_backtest(candles, config, **kwargs):
        entered.set()
        release.wait(timeout=3.0)
        return {
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": Decimal("0"),
            "gross_pnl": Decimal("0"),
            "net_pnl": Decimal("0"),
            "max_drawdown": Decimal("0"),
            "profit_factor": Decimal("0"),
        }

    monkeypatch.setattr("scripts.backtest.run_backtest", slow_run_backtest)
    rest_client = MagicMock()
    rest_client.get_klines.return_value = [
        [1000, "100", "101", "99", "100", "10"],
        [61000, "100", "102", "99", "101", "12"],
    ]
    app = create_app(
        config=cfg,
        state=state,
        rest_client=rest_client,
        config_path=str(tmp_path / "config.yaml"),
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    # Static vendor JS > 1KB must be gzipped when client sends Accept-Encoding: gzip
    gz_resp = client.get(
        "/ui/vendor/lightweight-charts.standalone.production.js",
        headers={"Accept-Encoding": "gzip"},
    )
    assert gz_resp.status_code == 200
    assert gz_resp.headers.get("content-encoding") == "gzip"

    # Concurrent second backtest returns 409
    first_result: dict[str, int] = {}

    def _run_first():
        r = client.post(
            "/api/v1/backtest/run",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "1m", "limit": 2},
        )
        first_result["status"] = r.status_code

    th = threading.Thread(target=_run_first)
    th.start()
    assert entered.wait(timeout=2.0)

    second_resp = client.post(
        "/api/v1/backtest/run",
        headers=headers,
        json={"symbol": "BTCUSDT", "interval": "1m", "limit": 2},
    )
    assert second_resp.status_code == 409

    release.set()
    th.join(timeout=3.0)
    assert first_result["status"] == 200


def test_trading_engine_and_screener_wake_events(monkeypatch):
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 5.0)
    monkeypatch.setattr(main_module, "_KLINE_REFRESH_INTERVAL_SECONDS", 300.0)

    state = SystemState()
    cfg = _make_cfg()
    rest_client = MagicMock()
    rest_client.get_klines.return_value = [[1000, "100", "101", "99", "100", "10"]]
    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["100", "1"]], [["101", "1"]])
    depth_engine.is_stale.return_value = False
    scanner = MagicMock()
    scanner.evaluate.return_value = (False, {"reason": "ok"})
    executor = MagicMock()

    async def _run():
        shutdown = asyncio.Event()
        refresh_ev = asyncio.Event()
        task = asyncio.create_task(
            main_module.trading_engine_loop(
                config=cfg,
                depth_engine=depth_engine,
                rest_client=rest_client,
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown,
                has_creds=False,
                config_refresh_event=refresh_ev,
            )
        )
        await asyncio.sleep(0.03)
        assert rest_client.get_klines.call_count == 0
        refresh_ev.set()
        await asyncio.sleep(0.05)
        assert rest_client.get_klines.call_count >= 1
        shutdown.set()
        await task

    asyncio.run(_run())

    # Screener wake transition (enabled True -> False triggers restore run)
    screener_calls = []

    async def fake_screener():
        screener_calls.append(cfg.screener.enabled)

    async def _run_screener():
        shutdown = asyncio.Event()
        wake_ev = asyncio.Event()
        cfg.screener.scan_interval_minutes = 60
        cfg.screener.enabled = True
        task = asyncio.create_task(
            main_module.screener_loop(
                config=cfg,
                run_screener_once=fake_screener,
                shutdown_event=shutdown,
                screener_wake_event=wake_ev,
            )
        )
        await asyncio.sleep(0.03)
        wake_ev.set()
        await asyncio.sleep(0.03)
        cfg.screener.enabled = False
        wake_ev.set()
        await asyncio.sleep(0.03)
        shutdown.set()
        await task

    asyncio.run(_run_screener())
    assert screener_calls == [True, False]


def test_ws_stream_ping_pong_and_throughput_tracker():
    from server.app import RollingThroughputTracker

    now = [100.0]
    tracker = RollingThroughputTracker(window_seconds=6, clock=lambda: now[0])
    tracker.record(3)
    now[0] = 101.2
    tracker.record(3)
    snap = tracker.snapshot(ws_stale=False)
    assert snap["throughput_buckets"] == [0, 0, 0, 0, 3, 3]
    assert snap["messages_per_sec"] == 1.0
    assert snap["ws_stale"] is False

    cfg = _make_cfg(push_interval=0.2)
    state = SystemState()
    app = create_app(
        config=cfg,
        state=state,
    )
    client = TestClient(app)
    with client.websocket_connect("/ws/stream") as ws:
        ws.send_json({"type": "auth", "token": cfg.bot_admin_token, "mode": "delta"})
        base = ws.receive_json()
        assert base["frame"] == "full"

        state.add_log("INFO", "ping-pong throughput tick")
        ws.send_json({"type": "ping", "client_sent_at": 4321.5})

        pong = None
        for _ in range(5):
            frame = ws.receive_json()
            if frame.get("type") == "pong":
                pong = frame
                break
        assert pong is not None
        assert pong["client_sent_at"] == 4321.5
        assert isinstance(pong["stream_metrics"]["throughput_buckets"], list)
        assert len(pong["stream_metrics"]["throughput_buckets"]) == 6
        assert pong["stream_metrics"]["messages_per_sec"] > 0.0

