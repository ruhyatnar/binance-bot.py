import sys
sys.path.insert(0, "tests")
import pytest
from fastapi.testclient import TestClient
from test_webui_control_api import _make_test_app
from server.auth import AuthFailureLimiter

H = {"Authorization": "Bearer test-secret-token"}


@pytest.fixture
def ctx(tmp_path):
    app, db, _cfg, ex = _make_test_app(tmp_path)
    try:
        with TestClient(app) as client:
            yield client, ex
    finally:
        db.close()


def test_backtest_ok_and_validation(ctx):
    c, _ = ctx
    r = c.post("/api/v1/backtest/run", json={"limit": 50}, headers=H)
    assert r.status_code == 200, r.text
    for bad in ({"limit": 0}, {"limit": 5000}, {"limit": "x"}, {"limit": 1.5},
                {"symbol": "EVILUSDT"}, {"interval": "7x"}):
        assert c.post("/api/v1/backtest/run", json=bad, headers=H).status_code == 400


def test_stops_validation_and_503(ctx):
    c, ex = ctx
    for v in ("abc", "nan", "inf", [1], True):
        r = c.patch("/api/v1/positions/1/stops", json={"stop_loss_price": v}, headers=H)
        assert r.status_code == 400, v
    ex.update_position_stops.side_effect = ValueError("Position 9 not found")
    assert c.patch("/api/v1/positions/9/stops", json={"stop_loss_price": 1}, headers=H).status_code == 404


def test_close_position_error_mapping(ctx):
    from unittest.mock import AsyncMock

    c, ex = ctx
    ex.close_position_manual = AsyncMock(side_effect=LookupError("Open position 999999 not found"))
    assert c.post("/api/v1/positions/999999/close", headers=H).status_code == 404
    ex.close_position_manual = AsyncMock(side_effect=RuntimeError("Order already in flight for BTCUSDT"))
    assert c.post("/api/v1/positions/1/close", headers=H).status_code == 409


def test_cancel_symbol_allowlist_and_502(ctx):
    c, ex = ctx
    assert c.delete("/api/v1/orders/EVILUSDT/1", headers=H).status_code == 400
    ex.ws_client.cancel_order.side_effect = RuntimeError("boom")
    assert c.delete("/api/v1/orders/btcusdt/1", headers=H).status_code == 502


def test_security_headers(ctx):
    c, _ = ctx
    r = c.get("/api/v1/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert c.get("/ui/vendor/lightweight-charts.standalone.production.js").status_code == 200


def test_limiter_bounded():
    lim = AuthFailureLimiter(max_tracked_ips=5)
    for i in range(50):
        lim.record_failure(f"ip{i}")
    assert len(lim._failures) <= 5


def test_ws_bad_token_rate_limited(ctx):
    c, _ = ctx
    for _ in range(10):
        with c.websocket_connect("/ws/stream") as ws:
            ws.send_json({"type": "auth", "token": "bad"})
    with pytest.raises(Exception):
        with c.websocket_connect("/ws/stream") as ws:
            ws.receive_text()
