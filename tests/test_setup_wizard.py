from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath

import pytest
import yaml

from scripts.check_env_drift import check_env_drift, parse_env_file
from scripts.setup_wizard import (
    ensure_admin_token,
    main,
    render_systemd_service,
    save_setup_config_atomic,
    validate_env_value,
    write_env_atomic,
)


def test_validate_env_value_rejects_control_chars():
    assert validate_env_value("BINANCE_API_KEY", "valid_key_123") == "valid_key_123"
    for bad in ("abc\ndef", "abc\rdef", "abc\x00def"):
        with pytest.raises(ValueError):
            validate_env_value("BINANCE_API_KEY", bad)


def test_write_env_atomic_sets_0600_and_passes_env_drift(tmp_path):
    env_file = tmp_path / ".env"
    write_env_atomic(
        env_file,
        {"BOT_ADMIN_TOKEN": "a" * 64, "BINANCE_API_KEY": "", "BINANCE_API_SECRET": ""},
        example_path=Path(".env.example"),
    )
    if os.name == "posix":
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    ok, issues = check_env_drift(env_file, Path(".env.example"))
    assert ok is True and issues == []


def test_write_env_atomic_rejects_newline_injection(tmp_path):
    with pytest.raises(ValueError):
        write_env_atomic(
            tmp_path / ".env",
            {"BINANCE_API_KEY": "abc\nBOT_ADMIN_TOKEN=hacked"},
            example_path=Path(".env.example"),
        )


def test_write_env_atomic_uncomments_and_appends(tmp_path):
    env_file = tmp_path / ".env"
    write_env_atomic(
        env_file,
        {
            "BOT_ADMIN_TOKEN": "b" * 64,
            "BINANCE_PRIVATE_KEY_PATH": "keys/binance_ed25519.pem",
            "CUSTOM_EXTRA_KEY": "hello",
        },
        example_path=Path(".env.example"),
    )
    parsed = parse_env_file(env_file)
    assert parsed["BOT_ADMIN_TOKEN"] == "b" * 64
    assert parsed["BINANCE_PRIVATE_KEY_PATH"] == "keys/binance_ed25519.pem"
    assert parsed["CUSTOM_EXTRA_KEY"] == "hello"
    assert "BINANCE_API_KEY" in parsed
    assert "BINANCE_API_SECRET" in parsed


def test_ensure_admin_token_preserves_existing_valid_token(tmp_path):
    env_file = tmp_path / ".env"
    existing = "f" * 64
    write_env_atomic(env_file, {"BOT_ADMIN_TOKEN": existing}, example_path=Path(".env.example"))
    token, generated = ensure_admin_token(env_file, example_path=Path(".env.example"))
    assert token == existing and generated is False


def test_ensure_admin_token_generates_when_missing_or_placeholder(tmp_path):
    env_file = tmp_path / ".env"
    token, generated = ensure_admin_token(env_file, example_path=Path(".env.example"))
    assert generated is True
    assert len(token) == 64
    parsed = parse_env_file(env_file)
    assert parsed["BOT_ADMIN_TOKEN"] == token

    # Running again is idempotent
    token2, generated2 = ensure_admin_token(env_file, example_path=Path(".env.example"))
    assert token2 == token and generated2 is False


def test_save_setup_config_atomic_updates_testnet_and_never_arms_live(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(Path("config/config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    save_setup_config_atomic(
        cfg_path,
        testnet=False,
        paper_trading=False,
        armed_for_live_orders=True,
        host="0.0.0.0",
        port=9090,
    )
    # Safety rail: armed_for_live_orders harus dipaksa False
    loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert loaded["exchange"]["testnet"] is False
    assert loaded["risk"]["paper_trading"] is False
    assert loaded["risk"]["armed_for_live_orders"] is False
    assert loaded["server"]["host"] == "0.0.0.0"
    assert loaded["server"]["port"] == 9090


def test_render_systemd_service_replaces_placeholders(tmp_path):
    rendered = render_systemd_service(
        Path("deploy/binance-bot.service"),
        user="alice",
        group="alice",
        workdir=PurePosixPath("/home/alice/bot"),
    )
    assert "<LINUX_USER>" not in rendered
    assert "/opt/binance_bot" not in rendered
    assert "User=alice" in rendered
    assert "Group=alice" in rendered
    assert "WorkingDirectory=/home/alice/bot" in rendered


def test_systemd_installer_reports_unsupported_platform(monkeypatch, tmp_path, capsys):
    from scripts import setup_wizard

    monkeypatch.setattr(setup_wizard, "grp", None)

    assert setup_wizard._install_systemd_service(tmp_path) == 1
    assert "requires a POSIX environment" in capsys.readouterr().err


def test_main_non_interactive_prepares_env_and_dirs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    example = tmp_path / ".env.example"
    example.write_text(
        "BINANCE_API_KEY=your_api_key_here\n"
        "BINANCE_API_SECRET=your_api_secret_here\n"
        "BOT_ADMIN_TOKEN=your_bot_admin_token_here\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "config.yaml"
    cfg.write_text("exchange:\n  testnet: true\nrisk:\n  paper_trading: true\n", encoding="utf-8")

    rc = main(["--non-interactive", "--env", str(tmp_path / ".env"), "--config", str(cfg)])
    assert rc == 0
    assert (tmp_path / "data").is_dir()
    assert (tmp_path / "keys").is_dir()
    assert (tmp_path / "logs").is_dir()
    ok, issues = check_env_drift(tmp_path / ".env", example)
    assert ok is True and issues == []



def test_terminal_wizard_ed25519_handles_existing_keypair(tmp_path, monkeypatch):
    from scripts.setup_wizard import _run_terminal_wizard, generate_ed25519_keypair

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.example").write_text(
        "BINANCE_API_KEY=your_api_key_here\n"
        "BINANCE_API_SECRET=your_api_secret_here\n"
        "BOT_ADMIN_TOKEN=your_bot_admin_token_here\n",
        encoding="utf-8",
    )
    (tmp_path / "config.yaml").write_text(
        "exchange:\n  testnet: true\nrisk:\n  paper_trading: true\n",
        encoding="utf-8",
    )

    priv_path, _, _ = generate_ed25519_keypair(out_dir="keys", force=False)
    original_pem = priv_path.read_text(encoding="utf-8")

    # Case 1: "n" reuses existing .pem unchanged and returns 0
    answers_reuse = iter(["1", "2", "test_api_key", "n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers_reuse, ""))
    rc_reuse = _run_terminal_wizard(tmp_path / ".env", tmp_path / "config.yaml", tmp_path / ".env.example")
    assert rc_reuse == 0
    assert priv_path.read_text(encoding="utf-8") == original_pem

    # Case 2: "y" overwrites existing .pem and returns 0
    answers_overwrite = iter(["1", "2", "test_api_key", "y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers_overwrite, ""))
    rc_overwrite = _run_terminal_wizard(tmp_path / ".env", tmp_path / "config.yaml", tmp_path / ".env.example")
    assert rc_overwrite == 0
    assert priv_path.read_text(encoding="utf-8") != original_pem
