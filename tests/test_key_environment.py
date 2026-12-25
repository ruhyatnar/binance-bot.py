"""API keys are tied to the environment they were issued for."""

import os

import pytest
from test_webui_setup_api import setup_env  # noqa: F401  (pytest fixture)

from core.config import load_config


@pytest.mark.parametrize(
    "declared, keeps_key",
    [(None, True), ("testnet", True), ("mainnet", False), ("main", False)],
)
def test_key_declared_for_another_environment_is_not_used(monkeypatch, declared, keeps_key):
    monkeypatch.setenv("BINANCE_API_KEY", "real-key")
    monkeypatch.setenv("BINANCE_API_SECRET", "real-secret")
    monkeypatch.delenv("BINANCE_KEY_ENVIRONMENT", raising=False)
    if declared:
        monkeypatch.setenv("BINANCE_KEY_ENVIRONMENT", declared)
    config = load_config("config/config.example.yaml", env_path=None)  # testnet: true
    assert bool(config.binance_api_key) is keeps_key
    assert bool(config.binance_api_secret) is keeps_key


def _complete(env, **body):
    return env["client"].post(
        "/api/v1/setup/complete", headers=env["auth_headers"], json={"auth_method": "hmac", **body}
    )


def test_switching_environment_requires_a_new_key(setup_env):  # noqa: F811
    setup_env["cfg"].binance_api_key = "TESTNET_KEY_12345678"
    setup_env["cfg"].binance_api_secret = "TESTNET_SECRET_12345678"
    resp = _complete(setup_env, mode="mainnet_paper")
    assert resp.status_code == 400
    assert "mainnet" in resp.json()["detail"]


def test_saved_key_reaches_the_restarted_process_and_is_labelled(setup_env, monkeypatch):  # noqa: F811
    for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCE_PRIVATE_KEY_PATH", "BINANCE_KEY_ENVIRONMENT"):
        monkeypatch.setenv(name, "stale")
    resp = _complete(setup_env, mode="mainnet_paper", api_key="NEW_KEY_12345678", api_secret="NEW_SECRET_123456")
    assert resp.status_code == 200
    # The in-app restart re-execs with this environment, and dotenv does not override it.
    assert os.environ["BINANCE_API_KEY"] == "NEW_KEY_12345678"
    assert os.environ["BINANCE_KEY_ENVIRONMENT"] == "mainnet"
