from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from scripts import backtest, doctor, preflight_probe


def test_doctor_check_bind_safety_normalizes_and_validates_token(monkeypatch) -> None:
    monkeypatch.delenv("BOT_ADMIN_TOKEN", raising=False)

    cfg_loopback = SimpleNamespace(server=SimpleNamespace(host="  LOCALHOST "), bot_admin_token="")
    ok, _ = doctor.check_bind_safety(cfg_loopback)
    assert ok is True

    cfg_short = SimpleNamespace(server=SimpleNamespace(host="0.0.0.0"), bot_admin_token="short-token")
    ok, _ = doctor.check_bind_safety(cfg_short)
    assert ok is False

    cfg_placeholder = SimpleNamespace(
        server=SimpleNamespace(host="0.0.0.0"),
        bot_admin_token="your_placeholder_token_that_is_over_32_chars",
    )
    ok, _ = doctor.check_bind_safety(cfg_placeholder)
    assert ok is False

    cfg_valid = SimpleNamespace(
        server=SimpleNamespace(host="0.0.0.0"),
        bot_admin_token="a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6",
    )
    ok, _ = doctor.check_bind_safety(cfg_valid)
    assert ok is True


def test_doctor_check_sqlite_wal_does_not_create_missing_db(tmp_path: Path) -> None:
    db_path = tmp_path / "missing.db"
    ok, msg = doctor.check_sqlite_wal(db_path)
    assert ok is True
    assert msg == "SQLite DB not created yet (WAL enabled on startup)"
    assert not db_path.exists()

    missing_parent_db = tmp_path / "no_such_dir" / "missing.db"
    ok_parent, _ = doctor.check_sqlite_wal(missing_parent_db)
    assert ok_parent is False


def test_preflight_probe_loads_env_and_redacts_error_detail(tmp_path: Path, monkeypatch, capsys) -> None:
    env_file = tmp_path / ".env.custom"
    env_file.write_text(
        "BINANCE_API_KEY=my_test_api_key_12345\nBINANCE_API_SECRET=my_test_api_secret_67890\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("BINANCE_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_API_SECRET", raising=False)

    fake_cfg = SimpleNamespace(
        exchange=SimpleNamespace(
            testnet=True,
            request_timeout_sec=3.0,
            recv_window_ms=5000,
            symbols=["BTCUSDT"],
        )
    )
    mock_client = MagicMock()
    mock_client.get_server_time.side_effect = RuntimeError(
        "auth failed for my_test_api_key_12345 / my_test_api_secret_67890"
    )

    with (
        patch("scripts.preflight_probe.load_config", return_value=fake_cfg),
        patch("scripts.preflight_probe.BinanceRestClient", return_value=mock_client),
    ):
        rc = preflight_probe.main(["--config", "config/config.example.yaml", "--env", str(env_file)])

    assert rc == 1
    err = capsys.readouterr().err
    assert "PREFLIGHT_FAIL: RuntimeError: auth failed for ***REDACTED*** / ***REDACTED***" in err
    assert "my_test_api_key_12345" not in err
    assert "my_test_api_secret_67890" not in err


def test_backtest_main_without_config_uses_valid_defaults(tmp_path: Path, monkeypatch, capsys) -> None:
    candles_file = tmp_path / "candles.json"
    candles_file.write_text(json.dumps([]), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    rc = backtest.main(["--input", str(candles_file), "--symbol", "BTCUSDT"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["symbol"] == "BTCUSDT"
    assert "net_pnl" in out


def test_gitignore_and_systemd_service_hygiene() -> None:
    root = Path(__file__).resolve().parent.parent
    gitignore = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "keys/" in gitignore
    assert "*.pem" in gitignore

    service = (root / "deploy" / "binance-bot.service").read_text(encoding="utf-8")
    assert "-/opt/binance_bot/logs" in service


def test_requirements_have_no_unicorn_or_picows() -> None:
    root = Path(__file__).resolve().parent.parent
    reqs = (root / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "unicorn" not in reqs and "picows" not in reqs


def test_systemd_service_allows_env_and_keys_writes() -> None:
    root = Path(__file__).resolve().parent.parent
    service = (root / "deploy" / "binance-bot.service").read_text(encoding="utf-8")
    assert "After=network-online.target time-sync.target chrony.service" in service
    assert "Wants=network-online.target time-sync.target chrony.service" in service
    assert "-/opt/binance_bot/.env" in service
    assert "-/opt/binance_bot/keys" in service
    assert "-/opt/binance_bot/logs" in service


def test_doctor_placeholder_and_port_checks() -> None:
    import socket

    ok_empty, _ = doctor.check_placeholder_secrets(
        SimpleNamespace(bot_admin_token="", binance_api_key="", binance_api_secret="")
    )
    assert ok_empty is True

    ok_bad, msg_bad = doctor.check_placeholder_secrets(
        SimpleNamespace(
            bot_admin_token="valid_token_without_marker",
            binance_api_key="your_api_key_here",
            binance_api_secret="",
        )
    )
    assert ok_bad is False
    assert "binance_api_key" in msg_bad

    ok_skip, msg_skip = doctor.check_port_available("127.0.0.1", None)
    assert ok_skip is True
    assert msg_skip == "skipped"

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    bound_port = sock.getsockname()[1]
    try:
        ok_busy, _ = doctor.check_port_available("127.0.0.1", bound_port)
        assert ok_busy is False
    finally:
        sock.close()

    ok_free, _ = doctor.check_port_available("127.0.0.1", bound_port)
    assert ok_free is True



def test_doctor_check_env_drift_delegates_missing_and_leaked_secret_checks(tmp_path):
    env_file = tmp_path / ".env"
    example_file = tmp_path / ".env.example"
    example_file.write_text("BINANCE_API_SECRET=leaked_real_secret_999\n", encoding="utf-8")
    env_file.write_text("BINANCE_API_SECRET=ok_secret\n", encoding="utf-8")

    ok, msg = doctor.check_env_drift(env_file, example_file)
    assert ok is False
    assert "BINANCE_API_SECRET" in msg
    assert "leaked" in msg.lower()
