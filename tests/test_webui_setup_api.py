from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi.testclient import TestClient

from core.config import load_config
from core.state import SystemState as BotState
from server.app import create_app


@pytest.fixture
def setup_env(tmp_path: Path):
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.exchange.testnet = True
    cfg.risk.paper_trading = True
    cfg.risk.armed_for_live_orders = False
    cfg.bot_admin_token = "test-secret-token-1234567890abcdef"
    cfg.binance_api_key = "your_binance_api_key_here"
    cfg.binance_api_secret = "your_binance_api_secret_here"
    cfg.binance_private_key_path = None
    cfg.database.path = str(tmp_path / "test.db")
    cfg.exchange.symbols = ["BTCUSDT"]

    tmp_env = tmp_path / ".env"
    tmp_cfg = tmp_path / "config.yaml"
    tmp_cfg.write_text(
        yaml.safe_dump({"exchange": {"testnet": True}, "risk": {"paper_trading": True}}),
        encoding="utf-8",
    )

    restart_spy = {"called": False}

    def _on_restart() -> None:
        restart_spy["called"] = True

    app = create_app(
        config=cfg,
        state=BotState(),
        config_path=str(tmp_cfg),
        env_path=str(tmp_env),
        on_restart_requested=_on_restart,
    )
    client = TestClient(app)
    auth_headers = {"Authorization": f"Bearer {cfg.bot_admin_token}"}
    return {
        "client": client,
        "auth_headers": auth_headers,
        "cfg": cfg,
        "tmp_env": tmp_env,
        "tmp_cfg": tmp_cfg,
        "restart_spy": restart_spy,
    }


def test_setup_endpoints_require_auth(setup_env):
    client = setup_env["client"]
    assert client.get("/api/v1/setup/status").status_code == 401
    assert client.post("/api/v1/setup/test-connection", json={}).status_code == 401
    assert client.post("/api/v1/setup/keygen", json={}).status_code == 401
    assert client.post("/api/v1/setup/complete", json={}).status_code == 401


def test_status_payload_includes_setup_required_and_has_credentials(setup_env):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]
    resp = client.get("/api/v1/status", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["setup_required"] is True
    assert body["has_credentials"] is False


def test_setup_status_never_exposes_secrets(setup_env):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]
    setup_env["cfg"].binance_api_key = "REAL_API_KEY_12345678"
    setup_env["cfg"].binance_api_secret = "SUPER_SECRET_VALUE_999"

    resp = client.get("/api/v1/setup/status", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert "binance_api_secret" not in body
    assert "SUPER_SECRET_VALUE_999" not in str(body)
    assert "REAL_API_KEY_12345678" not in str(body)
    assert body["setup_required"] is False
    assert body["has_api_key"] is True
    assert body["api_key_preview"] == "REAL...5678"
    for key in (
        "auth_method",
        "testnet",
        "paper_trading",
        "armed_for_live_orders",
        "has_telegram",
        "has_discord",
        "symbols",
    ):
        assert key in body


def test_setup_complete_rejects_invalid_env_chars(setup_env):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]
    resp = client.post(
        "/api/v1/setup/complete",
        headers=auth_headers,
        json={
            "mode": "testnet_paper",
            "auth_method": "hmac",
            "api_key": "abc\nEVIL=1",
            "api_secret": "sec123",
        },
    )
    assert resp.status_code == 400


def test_setup_complete_rejects_private_key_outside_keys_dir(setup_env):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]
    resp = client.post(
        "/api/v1/setup/complete",
        headers=auth_headers,
        json={
            "mode": "testnet_paper",
            "auth_method": "ed25519",
            "api_key": "abc12345",
            "private_key_path": "../../etc/passwd",
        },
    )
    assert resp.status_code == 400


def test_setup_test_connection_redacts_secrets_in_error(setup_env, monkeypatch):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]

    class FakeRestClient:
        def __init__(self, **kwargs):
            pass

        def get_server_time(self):
            return {"serverTime": 1700000000000}

        def get_account(self):
            raise RuntimeError("failed with KEY_ABC_111 and SECRET_XYZ_999")

        def close(self):
            pass

    monkeypatch.setattr("server.app.BinanceRestClient", FakeRestClient)

    resp = client.post(
        "/api/v1/setup/test-connection",
        headers=auth_headers,
        json={
            "testnet": True,
            "auth_method": "hmac",
            "api_key": "KEY_ABC_111",
            "api_secret": "SECRET_XYZ_999",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "KEY_ABC_111" not in (body["error"] or "")
    assert "SECRET_XYZ_999" not in (body["error"] or "")


def test_setup_test_connection_success(setup_env, monkeypatch):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]

    class FakeRestClient:
        def __init__(self, **kwargs):
            pass

        def get_server_time(self):
            return {"serverTime": 1700000000000}

        def get_account(self):
            return {
                "canTrade": True,
                "balances": [{"asset": "USDT", "free": "1234.56", "locked": "0.0"}],
            }

        def close(self):
            pass

    monkeypatch.setattr("server.app.BinanceRestClient", FakeRestClient)

    resp = client.post(
        "/api/v1/setup/test-connection",
        headers=auth_headers,
        json={
            "testnet": True,
            "auth_method": "hmac",
            "api_key": "KEY_ABC_111",
            "api_secret": "SECRET_XYZ_999",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["can_trade"] is True
    assert body["usdt_balance"] == "1234.56"
    assert isinstance(body["clock_offset_ms"], int)
    assert body["error"] is None


def test_setup_keygen_returns_keypair_info(setup_env, monkeypatch, tmp_path):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]

    priv = tmp_path / "keys" / "binance_ed25519.pem"
    pub = tmp_path / "keys" / "binance_ed25519.pub.pem"
    priv.parent.mkdir(parents=True, exist_ok=True)
    pub.write_text("-----BEGIN PUBLIC KEY-----\nTEST\n-----END PUBLIC KEY-----\n", encoding="utf-8")

    def fake_keygen(out_dir="keys", name="binance_ed25519", force=False):
        return priv, pub, "sha256:abcdef123456"

    monkeypatch.setattr("server.app.generate_ed25519_keypair", fake_keygen)

    resp = client.post("/api/v1/setup/keygen", headers=auth_headers, json={"force": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["private_key_path"] == str(priv)
    assert "BEGIN PUBLIC KEY" in body["public_key_pem"]
    assert body["fingerprint_sha256"] == "sha256:abcdef123456"


def test_setup_complete_saves_atomically_and_triggers_restart(setup_env):
    import time

    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]
    tmp_env = setup_env["tmp_env"]
    tmp_cfg = setup_env["tmp_cfg"]
    restart_spy = setup_env["restart_spy"]

    with client:
        resp = client.post(
            "/api/v1/setup/complete",
            headers=auth_headers,
            json={
                "mode": "testnet_paper",
                "auth_method": "hmac",
                "api_key": "REAL_KEY_1234",
                "api_secret": "REAL_SECRET_5678",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "saved"
        assert body["restarting"] is True
        assert body["mode"] == "testnet_paper"

        deadline = time.monotonic() + 2.0
        while not restart_spy["called"] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert restart_spy["called"] is True

    env_text = tmp_env.read_text(encoding="utf-8")
    assert "BINANCE_API_KEY=REAL_KEY_1234" in env_text
    assert "BINANCE_API_SECRET=REAL_SECRET_5678" in env_text

    cfg_data = yaml.safe_load(tmp_cfg.read_text(encoding="utf-8"))
    assert cfg_data["exchange"]["testnet"] is True
    assert cfg_data["risk"]["paper_trading"] is True
    assert cfg_data["risk"]["armed_for_live_orders"] is False


def test_setup_status_mode_public_key_and_notifications(setup_env, tmp_path: Path):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]
    cfg = setup_env["cfg"]

    priv = tmp_path / "test_ed25519.pem"
    pub = tmp_path / "test_ed25519.pub"
    priv.write_text("PRIVATE", encoding="utf-8")
    pub.write_text("-----BEGIN PUBLIC KEY-----\nTESTPUB\n-----END PUBLIC KEY-----\n", encoding="utf-8")

    cfg.binance_private_key_path = str(priv)
    cfg.exchange.testnet = False
    cfg.risk.paper_trading = True
    cfg.notifications.telegram_bot_token = "tg-token"
    cfg.notifications.telegram_chat_id = "12345"
    cfg.notifications.discord_webhook_url = "https://discord.example/hook"

    resp = client.get("/api/v1/setup/status", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "mainnet_paper"
    assert body["private_key_path"] == str(priv)
    assert "TESTPUB" in (body["public_key_pem"] or "")
    assert body["has_telegram"] is True
    assert body["has_discord"] is True


def test_setup_test_connection_derives_testnet_from_mode_and_includes_message(
    setup_env, monkeypatch
):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]
    captured: dict[str, object] = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def get_server_time(self):
            return {"serverTime": 1700000000000}

        def get_account(self):
            return {"canTrade": True, "balances": [{"asset": "USDT", "free": "123.45"}]}

        def close(self):
            pass

    monkeypatch.setattr("server.app.BinanceRestClient", _FakeClient)

    resp = client.post(
        "/api/v1/setup/test-connection",
        headers=auth_headers,
        json={
            "mode": "mainnet_paper",
            "auth_method": "hmac",
            "api_key": "KEY_12345678",
            "api_secret": "SECRET_12345678",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert captured["testnet"] is False
    assert isinstance(body["message"], str) and "Mainnet" in body["message"]


def test_health_enriched_and_toggle_blocks_without_credentials(setup_env):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]

    h = client.get("/api/v1/health")
    assert h.status_code == 200
    hbody = h.json()
    assert hbody["status"] == "ok"
    assert "running" in hbody
    assert hbody["is_running"] == hbody["running"]
    assert hbody["setup_required"] is True
    assert hbody["testnet"] is True
    assert hbody["paper_trading"] is True
    assert hbody["trading_mode"] == "PAPER"

    # Pause first (default is_running=True), then trying to resume without creds must return 400
    r_pause = client.post("/api/v1/control/toggle", headers=auth_headers)
    assert r_pause.status_code == 200
    assert r_pause.json()["is_running"] is False

    r_resume = client.post("/api/v1/control/toggle", headers=auth_headers)
    assert r_resume.status_code == 400
    assert "credentials" in r_resume.json()["detail"].lower()


def test_setup_test_connection_ed25519_default_key_path(setup_env, monkeypatch, tmp_path):
    client = setup_env["client"]
    auth_headers = setup_env["auth_headers"]
    captured: dict[str, object] = {}

    monkeypatch.chdir(tmp_path)
    key_file = tmp_path / "keys" / "binance_ed25519.pem"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("dummy-pem", encoding="utf-8")

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def get_server_time(self):
            return {"serverTime": 1700000000000}

        def get_account(self):
            return {"canTrade": True, "balances": [{"asset": "USDT", "free": "10"}]}

        def close(self):
            pass

    monkeypatch.setattr("server.app.BinanceRestClient", _FakeClient)

    resp = client.post(
        "/api/v1/setup/test-connection",
        headers=auth_headers,
        json={
            "mode": "testnet_paper",
            "auth_method": "ed25519",
            "api_key": "KEY_ED25519",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert captured["private_key_path"] == "keys/binance_ed25519.pem"
