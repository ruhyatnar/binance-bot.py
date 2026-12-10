"""Security and validation tests for FastAPI REST and WebSocket endpoints."""

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from core.state import SystemState
from server.app import create_app
from tests.test_core import make_app_config


def _make_test_client() -> tuple[TestClient, str]:
    token = "test-admin-token-123"
    cfg = make_app_config(bot_admin_token=token)
    state = SystemState()
    db = MagicMock()
    db.get_closed_positions.return_value = []
    app = create_app(config=cfg, state=state, db=db)
    return TestClient(app), token


def test_trades_limit_validation() -> None:
    client, token = _make_test_client()
    headers = {"Authorization": f"Bearer {token}"}

    assert client.get("/api/v1/trades?limit=-1", headers=headers).status_code == 422
    assert client.get("/api/v1/trades?limit=1000", headers=headers).status_code == 422
    assert client.get("/api/v1/trades?limit=50", headers=headers).status_code == 200


def test_ws_stream_first_frame_auth_success() -> None:
    client, token = _make_test_client()

    with client.websocket_connect("/ws/stream") as ws:
        ws.send_json({"type": "auth", "token": token})
        payload = ws.receive_json()
        assert "is_running" in payload
        assert "balance_usdt" in payload


def test_ws_stream_first_frame_auth_invalid_closes_1008() -> None:
    client, _token = _make_test_client()

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/stream") as ws:
            ws.send_json({"type": "auth", "token": "wrong-token"})
            ws.receive_json()
    assert exc_info.value.code == 1008


def test_verify_ws_token_removed() -> None:
    import server.auth as auth_mod

    assert not hasattr(auth_mod, "verify_ws_token")


def test_auth_failure_limiter_returns_429_with_retry_after() -> None:
    client, token = _make_test_client()
    bad_headers = {"Authorization": "Bearer wrong-token"}

    for _ in range(10):
        resp = client.get("/api/v1/trades", headers=bad_headers)
        assert resp.status_code == 401

    resp_429 = client.get("/api/v1/trades", headers=bad_headers)
    assert resp_429.status_code == 429
    assert int(resp_429.headers["Retry-After"]) >= 1

    # Even valid token is blocked while rate-limited for that IP
    resp_valid_while_limited = client.get(
        "/api/v1/trades",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp_valid_while_limited.status_code == 429


def test_idempotency_replay_on_mutating_endpoints(tmp_path) -> None:
    token = "test-admin-token-123"
    cfg = make_app_config(bot_admin_token=token)
    state = SystemState()
    state.is_running = True
    executor = MagicMock()
    executor.panic_exit_all.return_value = {
        "canceled_orders": 2,
        "closed_positions": 1,
        "errors": [],
    }
    app = create_app(
        config=cfg,
        state=state,
        executor=executor,
        config_path=str(tmp_path / "config.yaml"),
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    # 1. POST /api/v1/control/toggle
    r1 = client.post(
        "/api/v1/control/toggle",
        headers={**headers, "Idempotency-Key": "toggle-1"},
    )
    r2 = client.post(
        "/api/v1/control/toggle",
        headers={**headers, "Idempotency-Key": "toggle-1"},
    )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json() == r2.json() == {"is_running": False}
    assert state.is_running is False  # Toggled only once

    # 2. POST /api/v1/control/panic-exit
    p1 = client.post(
        "/api/v1/control/panic-exit",
        headers={**headers, "X-Request-Id": "panic-1"},
    )
    p2 = client.post(
        "/api/v1/control/panic-exit",
        headers={**headers, "X-Request-Id": "panic-1"},
    )
    assert p1.status_code == 200
    assert p2.status_code == 200
    assert p1.json() == p2.json()
    assert executor.panic_exit_all.call_count == 1

    # 3. PATCH /api/v1/config
    c1 = client.patch(
        "/api/v1/config",
        json={"risk": {"max_open_positions": 3}},
        headers={**headers, "Idempotency-Key": "cfg-1"},
    )
    c2 = client.patch(
        "/api/v1/config",
        json={"risk": {"max_open_positions": 5}},
        headers={**headers, "Idempotency-Key": "cfg-1"},
    )
    assert c1.status_code == 200
    assert c2.status_code == 200
    assert c1.json() == c2.json()
    assert cfg.risk.max_open_positions == 3


def test_ws_max_concurrent_clients_cap() -> None:
    token = "test-admin-token-123"
    cfg = make_app_config(bot_admin_token=token)
    cfg.server.max_ws_clients = 1
    state = SystemState()
    app = create_app(config=cfg, state=state)
    client = TestClient(app)

    with client.websocket_connect("/ws/stream") as ws1:
        ws1.send_json({"type": "auth", "token": token})
        payload = ws1.receive_json()
        assert "is_running" in payload

        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws/stream") as ws2:
                ws2.receive_json()
        assert exc_info.value.code == 1013


def test_ws_max_clients_counts_unauthenticated_and_releases_on_auth_failure() -> None:
    token = "test-admin-token-123"
    cfg = make_app_config(bot_admin_token=token)
    cfg.server.max_ws_clients = 1
    state = SystemState()
    app = create_app(config=cfg, state=state)
    client = TestClient(app)

    with client.websocket_connect("/ws/stream") as ws1:
        with pytest.raises(WebSocketDisconnect) as exc_cap:
            with client.websocket_connect("/ws/stream") as ws2:
                ws2.receive_json()
        assert exc_cap.value.code == 1013

        ws1.send_json({"type": "auth", "token": "wrong-token"})
        with pytest.raises(WebSocketDisconnect) as exc_auth:
            ws1.receive_json()
        assert exc_auth.value.code == 1008

    with client.websocket_connect("/ws/stream") as ws3:
        ws3.send_json({"type": "auth", "token": token})
        payload = ws3.receive_json()
        assert "is_running" in payload


def test_bind_safety_guard() -> None:
    from main import validate_bind_safety

    # Loopback allowed with short token
    validate_bind_safety("127.0.0.1", "short")
    validate_bind_safety("localhost", "short")
    validate_bind_safety("::1", "short")

    # Non-loopback rejected with < 32 char token
    with pytest.raises(ValueError):
        validate_bind_safety("0.0.0.0", "too-short-token")

    # Non-loopback allowed with >= 32 char token
    validate_bind_safety("0.0.0.0", "a" * 32)


def test_idempotency_cache_max_entries_eviction() -> None:
    from server.app import IdempotencyCache

    now = 100.0
    cache = IdempotencyCache(ttl_seconds=60.0, max_entries=3, clock=lambda: now)

    cache.set("k1", {"v": 1})
    cache.set("k2", {"v": 2})
    cache.set("k3", {"v": 3})
    assert cache.get("k1") == {"v": 1}

    # Adding 4th entry evicts the oldest ("k1")
    cache.set("k4", {"v": 4})
    assert cache.get("k1") is None
    assert cache.get("k2") == {"v": 2}
    assert cache.get("k3") == {"v": 3}
    assert cache.get("k4") == {"v": 4}

    # Updating an existing key refreshes its position and does not evict others
    cache.set("k2", {"v": 20})
    cache.set("k5", {"v": 5})
    assert cache.get("k3") is None
    assert cache.get("k2") == {"v": 20}
    assert cache.get("k4") == {"v": 4}
    assert cache.get("k5") == {"v": 5}

    # Advancing clock past TTL prunes expired entries from the front
    now = 161.0
    cache.set("k6", {"v": 6})
    assert cache.get("k2") is None
    assert cache.get("k4") is None
    assert cache.get("k5") is None
    assert cache.get("k6") == {"v": 6}


def test_ui_index_cache_control_no_cache() -> None:
    client, _token = _make_test_client()

    for path in ("/ui", "/ui/", "/ui/index.html"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-cache"


def test_status_includes_trading_mode() -> None:
    client, token = _make_test_client()
    resp = client.get("/api/v1/status", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    body = resp.json()
    assert "trading_mode" in body
    assert body["trading_mode"] in ("PAPER", "LIVE_ARMED", "LIVE_DISARMED")

