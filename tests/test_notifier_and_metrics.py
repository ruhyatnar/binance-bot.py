from __future__ import annotations

import asyncio
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from core.database import DatabaseManager
from core.notifier import NotifierManager


def test_notifier_throttles_duplicate_events_and_swallows_http_errors() -> None:
    provider = MagicMock()
    provider.send.side_effect = ConnectionError("network down")

    manager = NotifierManager(providers=[provider], cooldown_seconds=30.0)

    # Should not raise even when provider raises ConnectionError
    manager.notify("trade_open", "Opened BTC", "Long 0.1 BTC", level="INFO")
    # Duplicate event within cooldown should be throttled (dropped)
    manager.notify("trade_open", "Opened BTC", "Long 0.1 BTC", level="INFO")
    # Different event should still be sent
    manager.notify("trade_close", "Closed BTC", "PnL +10", level="INFO")

    assert provider.send.call_count == 2


def test_performance_metrics_endpoint_requires_auth_and_computes_win_rate(tmp_path) -> None:
    os.environ["DASHBOARD_TOKEN"] = "secret-test-token"
    db_path = str(tmp_path / "metrics_test.db")
    with DatabaseManager(db_path=db_path) as db:
        # Seed 3 closed positions: +10, +20, -10
        p1 = db.create_position("BTCUSDT", 100.0, 1.0, 100.0, 95.0, 110.0)
        db.close_position(p1, realized_pnl=10.0, exit_reason="TP")

        p2 = db.create_position("ETHUSDT", 200.0, 1.0, 200.0, 190.0, 220.0)
        db.close_position(p2, realized_pnl=20.0, exit_reason="TP")

        p3 = db.create_position("SOLUSDT", 50.0, 1.0, 50.0, 40.0, 60.0)
        db.close_position(p3, realized_pnl=-10.0, exit_reason="SL")

        from core.config import (
            AppConfig,
            DatabaseConfig,
            ExchangeConfig,
            RiskConfig,
            ServerConfig,
            StrategyConfig,
        )
        from core.state import SystemState
        from server.app import create_app

        config = AppConfig(
            exchange=ExchangeConfig(symbols=["BTCUSDT"]),
            strategy=StrategyConfig(),
            risk=RiskConfig(),
            server=ServerConfig(),
            database=DatabaseConfig(path=db_path),
            bot_admin_token="secret-test-token",
        )
        state = SystemState()
        app = create_app(config=config, state=state, db=db)
        with TestClient(app) as client:
            # Unauthenticated -> 401
            resp_unauth = client.get("/api/v1/metrics")
            assert resp_unauth.status_code == 401

            resp_trades_unauth = client.get("/api/v1/trades")
            assert resp_trades_unauth.status_code == 401

            headers = {"Authorization": "Bearer secret-test-token"}
            resp = client.get("/api/v1/metrics", headers=headers)
            assert resp.status_code == 200
            data = resp.json()
            assert data["total_trades"] == 3
            assert data["wins"] == 2
            assert data["losses"] == 1
            assert data["win_rate_pct"] == 66.67
            assert data["net_pnl"] == 20.0
            assert data["profit_factor"] == 3.0

            resp_trades = client.get("/api/v1/trades", headers=headers)
            assert resp_trades.status_code == 200
            trades = resp_trades.json()
            assert len(trades) == 3


def test_notifier_concurrent_same_event_respects_cooldown() -> None:
    provider = MagicMock()
    manager = NotifierManager(providers=[provider], cooldown_seconds=30.0)
    num_threads = 16
    barrier = threading.Barrier(num_threads)

    def _worker() -> None:
        barrier.wait()
        manager.notify("same_event", "Title", "Message", level="INFO")

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        futures = [pool.submit(_worker) for _ in range(num_threads)]
        for f in futures:
            f.result()

    assert provider.send.call_count == 1


def test_notifier_logs_exception_message_on_failure(caplog) -> None:
    provider = MagicMock()
    provider.send.side_effect = RuntimeError("webhook 503 timeout")
    manager = NotifierManager(providers=[provider], cooldown_seconds=30.0)

    with caplog.at_level(logging.WARNING, logger="core.notifier"):
        manager.notify("err_event", "Title", "Message", level="ERROR")

    assert "webhook 503 timeout" in caplog.text
