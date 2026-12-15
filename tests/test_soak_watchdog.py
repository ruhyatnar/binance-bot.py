"""Unit tests for scripts/soak_watchdog.py mode invariants, restart tracking, and readiness polling."""

from __future__ import annotations

import json
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from scripts import soak_watchdog


def test_parse_timestamp_rejects_bool_non_finite_and_non_positive() -> None:
    for bad in (True, False, None, 0, -1, -100.5, float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf", "0", "", "not-a-ts"):
        assert soak_watchdog._parse_timestamp(bad) is None, f"Expected None for {bad!r}"

    assert soak_watchdog._parse_timestamp(1_700_000_000) == 1_700_000_000.0
    assert soak_watchdog._parse_timestamp("1700000000.5") == 1_700_000_000.5
    iso_ts = soak_watchdog._parse_timestamp("2025-01-01T00:00:00Z")
    assert iso_ts is not None and iso_ts > 0


def test_watchdog_boot_id_restart_detection_and_absent_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_ADMIN_TOKEN", "tok-boot-test-1234567890")
    monkeypatch.setattr(soak_watchdog.time, "sleep", lambda _s: None)

    # 1. Changing boot_id mid-soak increments restarts and fails when fail_on_restart=True
    ticks = iter([0.0, 0.0, 0.5, 0.5, 2.0])
    monkeypatch.setattr(soak_watchdog.time, "monotonic", lambda: next(ticks, 2.0))
    poll = {"n": 0}

    def _fake_fetch_restart(url: str, token: str, timeout: float = 5.0) -> dict[str, Any]:
        if url.endswith("/health"):
            poll["n"] += 1
            return {"status": "ok", "boot_id": "boot-a" if poll["n"] == 1 else "boot-b", "uptime_seconds": float(poll["n"] * 10)}
        return {"is_running": True, "uptime_seconds": float(poll["n"] * 10)}

    monkeypatch.setattr(soak_watchdog, "_fetch_json", _fake_fetch_restart)
    rep_fail = soak_watchdog.run_watchdog(
        "http://127.0.0.1:8000",
        duration_hours=1.0 / 3600.0,
        interval_seconds=0.1,
        env_path=tmp_path / "missing.env",
        fail_on_restart=True,
    )
    assert rep_fail["restarts"] == 1
    assert rep_fail["boot_id"] == "boot-b"
    assert rep_fail["errors"] == 0
    assert rep_fail["healthy"] is False
    assert any("boot_id" in item for item in rep_fail["issues"])

    # When fail_on_restart=False, restart is still counted/reported without failing healthy
    ticks2 = iter([0.0, 0.0, 0.5, 0.5, 2.0])
    monkeypatch.setattr(soak_watchdog.time, "monotonic", lambda: next(ticks2, 2.0))
    poll["n"] = 0
    rep_warn = soak_watchdog.run_watchdog(
        "http://127.0.0.1:8000",
        duration_hours=1.0 / 3600.0,
        interval_seconds=0.1,
        env_path=tmp_path / "missing.env",
        fail_on_restart=False,
    )
    assert rep_warn["restarts"] == 1
    assert rep_warn["healthy"] is True

    # 2. Absent / None boot_id is a no-op
    ticks3 = iter([0.0, 2.0])
    monkeypatch.setattr(soak_watchdog.time, "monotonic", lambda: next(ticks3, 2.0))
    monkeypatch.setattr(
        soak_watchdog,
        "_fetch_json",
        lambda url, token, timeout=5.0: {"status": "ok", "boot_id": None} if url.endswith("/health") else {"is_running": True, "uptime_seconds": 10.0},
    )
    rep_none = soak_watchdog.run_watchdog(
        "http://127.0.0.1:8000",
        duration_hours=1.0 / 3600.0,
        interval_seconds=0.1,
        env_path=tmp_path / "missing.env",
        fail_on_restart=True,
    )
    assert rep_none["restarts"] == 0
    assert rep_none["boot_id"] is None
    assert rep_none["healthy"] is True


def test_watchdog_mode_safety_invariants_and_readiness_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_token = "super_secret_watchdog_token_999999"
    monkeypatch.setenv("BOT_ADMIN_TOKEN", secret_token)
    monkeypatch.setattr(soak_watchdog.time, "sleep", lambda _s: None)

    # 1. Matching mainnet shadow + healthy readiness passes cleanly
    t_ok = iter([0.0, 5.0])
    monkeypatch.setattr(soak_watchdog.time, "monotonic", lambda: next(t_ok, 5.0))

    def _fetch_mainnet_shadow_ok(url: str, token: str, timeout: float = 5.0) -> dict[str, Any]:
        if url.endswith("/health"):
            return {
                "status": "ok",
                "boot_id": "boot-shadow-1",
                "testnet": False,
                "paper_trading": True,
                "execution_backend": "shadow_local",
                "trading_mode": "PAPER",
            }
        if url.endswith("/system/readiness"):
            return {
                "score": 88,
                "status": "READY",
                "checks": [
                    {"id": "db_health", "status": "PASS", "detail": "ok"},
                    {"id": "credentials", "status": "PASS", "detail": "Local shadow broker active · shadow soak 12/30"},
                ],
            }
        return {
            "is_running": True,
            "uptime_seconds": 42.0,
            "armed_for_live_orders": False,
            "signal_diagnostics": {"BTCUSDT": {"updated_at": time.time()}},
        }

    monkeypatch.setattr(soak_watchdog, "_fetch_json", _fetch_mainnet_shadow_ok)
    rep_ok = soak_watchdog.run_watchdog(
        "http://127.0.0.1:8000",
        duration_hours=1.0 / 3600.0,
        interval_seconds=0.1,
        env_path=tmp_path / "missing.env",
        expected_testnet=False,
        expected_paper_trading=True,
        expected_execution_backend="shadow_local",
        expected_trading_mode="PAPER",
        forbid_live_armed=True,
        check_readiness=True,
        min_readiness_score=80,
        fail_on_restart=True,
    )
    assert rep_ok["healthy"] is True
    assert rep_ok["errors"] == 0
    assert rep_ok["readiness_score"] == 88
    assert rep_ok["readiness_status"] == "READY"
    assert "shadow soak 12/30" in str(rep_ok["credentials_detail"])

    # 2. Mismatched mode, live armed, and BLOCKED / low readiness fail with zero token leakage
    t_bad = iter([0.0, 5.0])
    monkeypatch.setattr(soak_watchdog.time, "monotonic", lambda: next(t_bad, 5.0))

    def _fetch_bad(url: str, token: str, timeout: float = 5.0) -> dict[str, Any]:
        if url.endswith("/health"):
            return {"status": "ok", "boot_id": "boot-x"}
        if url.endswith("/system/readiness"):
            return {
                "score": 45,
                "status": "BLOCKED",
                "checks": [{"id": "credentials", "status": "FAIL", "detail": "missing keys"}],
            }
        return {
            "is_running": True,
            "uptime_seconds": 10.0,
            "testnet": True,
            "paper_trading": False,
            "execution_backend": "binance_live",
            "trading_mode": "LIVE_ARMED",
            "armed_for_live_orders": True,
        }

    monkeypatch.setattr(soak_watchdog, "_fetch_json", _fetch_bad)
    rep_bad = soak_watchdog.run_watchdog(
        "http://127.0.0.1:8000",
        duration_hours=1.0 / 3600.0,
        interval_seconds=0.1,
        env_path=tmp_path / "missing.env",
        expected_testnet=False,
        expected_paper_trading=True,
        expected_execution_backend="shadow_local",
        expected_trading_mode="PAPER",
        forbid_live_armed=True,
        check_readiness=True,
        min_readiness_score=80,
    )
    assert rep_bad["healthy"] is False
    assert rep_bad["errors"] >= 7
    assert rep_bad["readiness_status"] == "BLOCKED"
    assert rep_bad["readiness_score"] == 45

    # 3. Readiness fetch exception redacts secret token cleanly
    t_err = iter([0.0, 5.0])
    monkeypatch.setattr(soak_watchdog.time, "monotonic", lambda: next(t_err, 5.0))

    def _fetch_readiness_err(url: str, token: str, timeout: float = 5.0) -> dict[str, Any]:
        if url.endswith("/health"):
            return {"status": "ok"}
        if url.endswith("/system/readiness"):
            raise urllib.error.URLError(f"boom bearer={secret_token}")
        return {"is_running": True, "uptime_seconds": 5.0}

    monkeypatch.setattr(soak_watchdog, "_fetch_json", _fetch_readiness_err)
    rep_err = soak_watchdog.run_watchdog(
        "http://127.0.0.1:8000",
        duration_hours=1.0 / 3600.0,
        interval_seconds=0.1,
        env_path=tmp_path / "missing.env",
        check_readiness=True,
    )
    assert rep_err["healthy"] is False
    assert rep_err["errors"] == 1
    serialized = json.dumps(rep_err)
    assert secret_token not in serialized
    assert "[REDACTED]" in serialized


def test_watchdog_cli_mode_presets_forward_expected_kwargs(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    captured: list[dict[str, Any]] = []

    def _spy_run_watchdog(**kwargs: Any) -> dict[str, Any]:
        captured.append(kwargs)
        return {"base_url": kwargs["base_url"], "checks": 1, "errors": 0, "stalls": 0, "restarts": 0, "healthy": True}

    monkeypatch.setattr(soak_watchdog, "run_watchdog", _spy_run_watchdog)

    rc_shadow = soak_watchdog.main(["--url", "http://127.0.0.1:8000", "--duration-hours", "0.01", "--mode", "mainnet_shadow", "--min-readiness-score", "85"])
    assert rc_shadow == 0
    assert json.loads(capsys.readouterr().out)["healthy"] is True
    assert captured[-1]["expected_testnet"] is False
    assert captured[-1]["expected_paper_trading"] is True
    assert captured[-1]["expected_execution_backend"] == "shadow_local"
    assert captured[-1]["expected_trading_mode"] == "PAPER"
    assert captured[-1]["forbid_live_armed"] is True
    assert captured[-1]["check_readiness"] is True
    assert captured[-1]["min_readiness_score"] == 85
    assert captured[-1]["fail_on_restart"] is True

    rc_testnet = soak_watchdog.main(["--url", "http://127.0.0.1:8000", "--mode", "testnet_paper"])
    assert rc_testnet == 0
    capsys.readouterr()
    assert captured[-1]["expected_testnet"] is True
    assert captured[-1]["expected_paper_trading"] is True
    assert captured[-1]["forbid_live_armed"] is True
    assert "expected_execution_backend" not in captured[-1]
    assert "fail_on_restart" not in captured[-1]

    rc_any = soak_watchdog.main(["--url", "http://127.0.0.1:8000", "--check-readiness", "--fail-on-restart"])
    assert rc_any == 0
    capsys.readouterr()
    assert captured[-1]["check_readiness"] is True
    assert captured[-1]["fail_on_restart"] is True
