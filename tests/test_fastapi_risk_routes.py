"""Focused API contract tests for the extracted FastAPI risk router."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from core.state import SystemState
from server.app import create_app
from server.schemas import RiskLockCreateRequest
from tests.test_core import make_app_config


@pytest.fixture
def risk_api():
    token = "test-risk-api-token"
    risk_manager = MagicMock()
    risk_manager.get_active_pair_locks.return_value = [{"symbol": "BTCUSDT", "reason": "test"}]
    risk_manager.lock_pair.return_value = {"symbol": "DOGEUSDT", "reason": "manual"}
    risk_manager.unlock_pair.return_value = True
    risk_manager.reset_cusum.return_value = {"enabled": True, "count": 0}

    app = create_app(
        config=make_app_config(bot_admin_token=token),
        state=SystemState(),
        executor=SimpleNamespace(risk_manager=risk_manager),
    )
    with TestClient(app) as client:
        yield client, token, risk_manager


def test_risk_routes_require_authentication(risk_api):
    client, _token, risk_manager = risk_api

    assert client.get("/api/v1/risk/locks").status_code == 401
    assert client.post("/api/v1/risk/locks", json={"symbol": "DOGEUSDT"}).status_code == 401
    assert client.delete("/api/v1/risk/locks/DOGEUSDT").status_code == 401
    assert client.post("/api/v1/risk/cusum/reset").status_code == 401

    risk_manager.get_active_pair_locks.assert_not_called()
    risk_manager.lock_pair.assert_not_called()
    risk_manager.unlock_pair.assert_not_called()
    risk_manager.reset_cusum.assert_not_called()


@pytest.mark.parametrize("minutes", [True, 0, -1, 10080.1])
def test_create_risk_lock_rejects_invalid_duration(risk_api, minutes):
    client, token, risk_manager = risk_api

    response = client.post(
        "/api/v1/risk/locks",
        json={"symbol": "DOGEUSDT", "minutes": minutes},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 422
    risk_manager.lock_pair.assert_not_called()


@pytest.mark.parametrize("minutes", [float("inf"), float("-inf"), float("nan")])
def test_risk_lock_schema_rejects_non_finite_duration(minutes):
    with pytest.raises(ValidationError):
        RiskLockCreateRequest.model_validate({"symbol": "DOGEUSDT", "minutes": minutes})


def test_risk_lock_crud_contract(risk_api):
    client, token, risk_manager = risk_api
    headers = {"Authorization": f"Bearer {token}"}

    created = client.post(
        "/api/v1/risk/locks",
        json={"symbol": " dogeusdt ", "minutes": 20, "reason": " test "},
        headers=headers,
    )
    assert created.status_code == 200
    assert created.json() == {"status": "locked", "lock": {"symbol": "DOGEUSDT", "reason": "manual"}}
    risk_manager.lock_pair.assert_called_once_with("DOGEUSDT", 20.0, reason="test")

    listed = client.get("/api/v1/risk/locks", headers=headers)
    assert listed.status_code == 200
    assert listed.json() == {"locks": [{"symbol": "BTCUSDT", "reason": "test"}]}

    deleted = client.delete("/api/v1/risk/locks/DOGEUSDT", headers=headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"status": "unlocked", "symbol": "DOGEUSDT", "removed": True}
    risk_manager.unlock_pair.assert_called_once_with("DOGEUSDT")


def test_cusum_reset_contract(risk_api):
    client, token, risk_manager = risk_api

    response = client.post(
        "/api/v1/risk/cusum/reset",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "reset", "cusum": {"enabled": True, "count": 0}}
    risk_manager.reset_cusum.assert_called_once_with()
