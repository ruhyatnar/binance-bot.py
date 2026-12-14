from __future__ import annotations

import os
import socket
import stat
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import main
from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from scripts import doctor, keygen, preflight_probe


def _make_app_config(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    bot_admin_token: str = "",
    db_path: str = "data/bot_audit.db",
    request_timeout_sec: float = 3.0,
) -> AppConfig:
    return AppConfig(
        exchange=ExchangeConfig(
            testnet=True,
            symbols=["BTCUSDT"],
            recv_window_ms=5000,
            request_timeout_sec=request_timeout_sec,
        ),
        strategy=StrategyConfig(),
        risk=RiskConfig(),
        server=ServerConfig(host=host, port=port),
        database=DatabaseConfig(path=db_path),
        bot_admin_token=bot_admin_token,
    )


def test_preflight_probe_success_with_mocked_rest(monkeypatch):
    monkeypatch.setenv("BINANCE_API_KEY", "test-key")
    monkeypatch.setenv("BINANCE_API_SECRET", "test-secret")
    monkeypatch.setenv("BINANCE_PRIVATE_KEY_PATH", "")

    cfg = _make_app_config()
    now_ms = int(time.time() * 1000)
    mock_client = MagicMock()
    mock_client.get_server_time.return_value = {"serverTime": now_ms}
    mock_client.get_account.return_value = {"canTrade": True}
    mock_client.get_exchange_info.return_value = {
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01", "minPrice": "0.01", "maxPrice": "1000000"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.0001", "minQty": "0.0001", "maxQty": "1000"},
                    {"filterType": "NOTIONAL", "minNotional": "5.0"},
                ],
            }
        ]
    }

    with (
        patch.object(preflight_probe, "load_config", return_value=cfg),
        patch.object(preflight_probe, "BinanceRestClient", return_value=mock_client) as cls_mock,
    ):
        rc = preflight_probe.run_preflight_probe(config_path="config/config.example.yaml", max_clock_offset_ms=5000)

    assert rc == 0
    cls_mock.assert_called_once_with(
        api_key="test-key",
        api_secret="test-secret",
        private_key_path=None,
        testnet=True,
        timeout_ms=3000,
        recv_window_ms=5000,
    )
    mock_client.get_exchange_info.assert_called_once_with(symbols=["BTCUSDT"])
    mock_client.close.assert_called_once()


def test_preflight_probe_fails_on_clock_offset(monkeypatch):
    monkeypatch.setenv("BINANCE_API_KEY", "test-key")
    monkeypatch.setenv("BINANCE_API_SECRET", "test-secret")

    cfg = _make_app_config()
    mock_client = MagicMock()
    mock_client.get_server_time.return_value = {"serverTime": 1000}

    with (
        patch.object(preflight_probe, "load_config", return_value=cfg),
        patch.object(preflight_probe, "BinanceRestClient", return_value=mock_client),
    ):
        rc = preflight_probe.run_preflight_probe(max_clock_offset_ms=1000)

    assert rc == 1
    mock_client.close.assert_called_once()


def test_keygen_creates_ed25519_pem_with_0600_and_fingerprint(tmp_path):
    priv_path, pub_path, fp = keygen.generate_ed25519_keypair(out_dir=tmp_path, name="testkey")

    assert priv_path.is_file()
    assert pub_path.is_file()
    assert stat.S_IMODE(priv_path.stat().st_mode) == 0o600
    assert "BEGIN PRIVATE KEY" in priv_path.read_text(encoding="utf-8")
    assert "BEGIN PUBLIC KEY" in pub_path.read_text(encoding="utf-8")
    assert len(fp) == 64

    # Without --force, CLI returns 1
    assert keygen.main(["--out-dir", str(tmp_path), "--name", "testkey"]) == 1
    # With --force, CLI returns 0
    assert keygen.main(["--out-dir", str(tmp_path), "--name", "testkey", "--force"]) == 0


def test_doctor_checks_and_run(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    example_file = tmp_path / ".env.example"
    example_file.write_text("BINANCE_API_KEY=\nBINANCE_API_SECRET=\n", encoding="utf-8")
    env_file.write_text("BINANCE_API_KEY=abc\nBINANCE_API_SECRET=xyz\n", encoding="utf-8")
    os.chmod(env_file, 0o644)

    ok, _ = doctor.check_env_drift(env_file, example_file)
    assert ok

    ok_perm, _ = doctor.check_file_permissions([env_file])
    assert not ok_perm
    os.chmod(env_file, 0o600)
    ok_perm, _ = doctor.check_file_permissions([env_file])
    assert ok_perm

    db_path = tmp_path / "bot_audit.db"
    ok_wal, _ = doctor.check_sqlite_wal(db_path)
    assert ok_wal

    unsafe_cfg = _make_app_config(host="0.0.0.0", bot_admin_token="")
    monkeypatch.delenv("BOT_ADMIN_TOKEN", raising=False)
    ok_bind, _ = doctor.check_bind_safety(unsafe_cfg)
    assert not ok_bind

    token_cfg = _make_app_config(host="0.0.0.0", bot_admin_token="cfg-secret-" + "a" * 32)
    ok_bind_cfg_token, _ = doctor.check_bind_safety(token_cfg)
    assert ok_bind_cfg_token

    monkeypatch.setenv("BOT_ADMIN_TOKEN", "env-secret-" + "b" * 32)
    ok_bind_env_token, _ = doctor.check_bind_safety(unsafe_cfg)
    assert ok_bind_env_token
    monkeypatch.delenv("BOT_ADMIN_TOKEN", raising=False)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]

    safe_cfg = _make_app_config(host="127.0.0.1", port=free_port, db_path=str(db_path), request_timeout_sec=4.5)
    now_ms = int(time.time() * 1000)
    mock_client = MagicMock()
    mock_client.get_server_time.return_value = {"serverTime": now_ms}

    with (
        patch.object(doctor, "load_config", return_value=safe_cfg),
        patch.object(doctor, "BinanceRestClient", return_value=mock_client) as cls_mock,
    ):
        rc = doctor.run_doctor(
            config_path="config/config.example.yaml",
            env_path=str(env_file),
            example_path=str(example_file),
        )
    assert rc == 0
    assert cls_mock.call_args.kwargs["timeout_ms"] == 4500
    mock_client.close.assert_called_once()


def test_main_cli_subcommands(tmp_path, capsys):
    assert main.cli_main(["--help"]) == 0
    help_out = capsys.readouterr().out
    for keyword in ("run", "doctor", "preflight", "keygen"):
        assert keyword in help_out

    rc_keygen = main.cli_main(["keygen", "--out-dir", str(tmp_path), "--name", "cli_key"])
    assert rc_keygen == 0
    assert (tmp_path / "cli_key.pem").is_file()

    with patch("scripts.doctor.main", return_value=0) as doc_mock:
        rc_doc = main.cli_main(["doctor", "--skip-rest"])
    assert rc_doc == 0
    doc_mock.assert_called_once_with(["--skip-rest"])

    with patch("scripts.doctor.main", return_value=0) as doc_alias_mock:
        rc_doc_alias = main.cli_main(["--doctor", "--skip-rest"])
    assert rc_doc_alias == 0
    doc_alias_mock.assert_called_once_with(["--skip-rest"])

    with patch("scripts.preflight_probe.main", return_value=0) as pre_mock:
        rc_pre = main.cli_main(["preflight", "--max-clock-offset-ms", "2000"])
    assert rc_pre == 0
    pre_mock.assert_called_once_with(["--max-clock-offset-ms", "2000"])

    assert main.cli_main(["unknown-cmd"]) == 2


def test_validate_bind_safety_placeholder_token(caplog):
    import pytest

    placeholder_token = "your_placeholder_token_that_is_over_32_chars_long"
    with pytest.raises(ValueError, match="placeholder"):
        main.validate_bind_safety("0.0.0.0", placeholder_token)

    with caplog.at_level("WARNING"):
        main.validate_bind_safety("127.0.0.1", placeholder_token)
    assert "placeholder" in caplog.text.lower()


def test_doctor_uses_custom_env_and_cfg_credentials(tmp_path):
    from types import SimpleNamespace
    from scripts import doctor

    custom_env = tmp_path / "custom.env"
    custom_env.write_text("BINANCE_API_KEY=from_env\n", encoding="utf-8")
    fake_cfg = SimpleNamespace(
        binance_api_key="cfg_key",
        binance_api_secret="cfg_secret",
        binance_private_key_path="",
        database=SimpleNamespace(path=str(tmp_path / "db.sqlite")),
        exchange=SimpleNamespace(testnet=True, request_timeout_sec=1.0, recv_window_ms=5000),
        server=SimpleNamespace(host="127.0.0.1"),
        bot_admin_token="",
    )
    with (
        patch("scripts.doctor.load_config", return_value=fake_cfg) as mock_load,
        patch("scripts.doctor.check_env_drift", return_value=(True, "ok")),
        patch("scripts.doctor.check_file_permissions", return_value=(True, "ok")),
        patch("scripts.doctor.check_sqlite_wal", return_value=(True, "ok")),
        patch("scripts.doctor.check_bind_safety", return_value=(True, "ok")),
    ):
        rc = doctor.run_doctor(
            config_path="config/config.example.yaml",
            env_path=str(custom_env),
            example_path=".env.example",
            skip_rest=True,
        )

    assert rc == 0
    mock_load.assert_called_once_with("config/config.example.yaml", env_path=str(custom_env))


def test_run_bot_validates_bind_safety_before_resource_init():
    import asyncio
    from types import SimpleNamespace
    import pytest

    unsafe_cfg = SimpleNamespace(
        server=SimpleNamespace(host="0.0.0.0", port=8000),
        bot_admin_token="short",
        exchange=SimpleNamespace(testnet=True),
    )
    with (
        patch("main.load_config", return_value=unsafe_cfg),
        patch("main.DatabaseManager") as mock_db,
        patch("main.BinanceRestClient") as mock_rest,
        patch("main.DepthCacheEngine") as mock_depth,
        patch("main.SpeedExecutionEngine") as mock_ws,
    ):
        with pytest.raises(ValueError, match="BOT_ADMIN_TOKEN"):
            asyncio.run(main.run_bot())

    mock_db.assert_not_called()
    mock_rest.assert_not_called()
    mock_depth.assert_not_called()
    mock_ws.assert_not_called()


def test_run_bot_cleans_up_resources_on_startup_failure():
    import asyncio
    from types import SimpleNamespace
    import pytest

    safe_cfg = SimpleNamespace(
        server=SimpleNamespace(host="127.0.0.1", port=8000),
        bot_admin_token="",
        database=SimpleNamespace(path=":memory:"),
        binance_api_key="k",
        binance_api_secret="s",
        binance_private_key_path=None,
        exchange=SimpleNamespace(
            testnet=True,
            recv_window_ms=5000,
            request_timeout_sec=1.0,
            symbols=["BTCUSDT"],
        ),
        strategy=SimpleNamespace(),
        risk=SimpleNamespace(),
        notifications=SimpleNamespace(
            telegram_bot_token="",
            telegram_chat_id="",
            discord_webhook_url="",
            alert_webhook_url="",
            cooldown_seconds=60,
        ),
    )
    mock_db = MagicMock()
    mock_rest = MagicMock()
    mock_depth = MagicMock()
    mock_ws = MagicMock()

    with (
        patch("main.load_config", return_value=safe_cfg),
        patch("main.DatabaseManager", return_value=mock_db),
        patch("main.BinanceRestClient", return_value=mock_rest),
        patch("main.DepthCacheEngine", return_value=mock_depth),
        patch("main.SpeedExecutionEngine", return_value=mock_ws),
        patch("main.OrderLifecycleManager") as mock_exec_cls,
        patch("main.create_app", side_effect=RuntimeError("boom")),
    ):
        mock_exec_cls.return_value = MagicMock()
        with pytest.raises(RuntimeError, match="boom"):
            asyncio.run(main.run_bot())

    mock_depth.stop.assert_called_once()
    mock_ws.stop.assert_called_once()
    mock_rest.close.assert_called_once()
    mock_db.close.assert_called_once()


def test_cli_main_returns_nonzero_on_invalid_config(capsys):
    with patch("main.run_bot", side_effect=FileNotFoundError("missing config.yaml")):
        rc = main.cli_main([])

    assert rc == 1
    assert "missing config.yaml" in capsys.readouterr().err


def test_has_valid_credentials_requires_secret_or_existing_key_file(tmp_path):
    from types import SimpleNamespace

    # Key only, no secret or key file -> False
    assert main._has_valid_credentials(
        SimpleNamespace(binance_api_key="real-key", binance_api_secret="", binance_private_key_path=None)
    ) is False

    # Key + placeholder secret -> False
    assert main._has_valid_credentials(
        SimpleNamespace(binance_api_key="real-key", binance_api_secret="your_secret_here", binance_private_key_path=None)
    ) is False

    # Key + non-existent key file -> False
    assert main._has_valid_credentials(
        SimpleNamespace(
            binance_api_key="real-key",
            binance_api_secret="",
            binance_private_key_path=str(tmp_path / "missing.pem"),
        )
    ) is False

    # Key + valid secret -> True
    assert main._has_valid_credentials(
        SimpleNamespace(binance_api_key="real-key", binance_api_secret="real-secret", binance_private_key_path=None)
    ) is True

    # Key + existing key file -> True
    pem_file = tmp_path / "ed25519.pem"
    pem_file.write_text("dummy-pem")
    assert main._has_valid_credentials(
        SimpleNamespace(
            binance_api_key="real-key",
            binance_api_secret="",
            binance_private_key_path=str(pem_file),
        )
    ) is True


def test_run_bot_without_credentials_starts_uvicorn_in_setup_mode():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    safe_cfg = SimpleNamespace(
        server=SimpleNamespace(host="127.0.0.1", port=8000),
        bot_admin_token="",
        database=SimpleNamespace(path=":memory:"),
        binance_api_key="",
        binance_api_secret="",
        binance_private_key_path=None,
        exchange=SimpleNamespace(
            testnet=True,
            recv_window_ms=5000,
            request_timeout_sec=1.0,
            symbols=["BTCUSDT"],
        ),
        strategy=SimpleNamespace(),
        risk=SimpleNamespace(),
        notifications=SimpleNamespace(
            telegram_bot_token="",
            telegram_chat_id="",
            discord_webhook_url="",
            alert_webhook_url="",
            cooldown_seconds=60,
        ),
    )
    mock_db = MagicMock()
    mock_rest = MagicMock()
    mock_depth = MagicMock()
    mock_ws = MagicMock()
    mock_server = MagicMock()
    mock_server.serve = AsyncMock(return_value=None)

    with (
        patch("main.load_config", return_value=safe_cfg),
        patch("main.DatabaseManager", return_value=mock_db),
        patch("main.BinanceRestClient", return_value=mock_rest),
        patch("main.DepthCacheEngine", return_value=mock_depth),
        patch("main.SpeedExecutionEngine", return_value=mock_ws),
        patch("main.OrderLifecycleManager", return_value=MagicMock()),
        patch("main.create_app", return_value=MagicMock()),
        patch("main.uvicorn.Server", return_value=mock_server),
    ):
        rc = asyncio.run(main.run_bot())

    assert rc == 0
    mock_server.serve.assert_awaited_once()
    mock_ws.start.assert_not_called()
    assert main.system_state.is_running is False
