"""Paper/Testnet soak watchdog monitoring bot health and status endpoints."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional fallback
    load_dotenv = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _redact_token(text: str, token: str) -> str:
    if token and len(token) >= 4:
        return text.replace(token, "[REDACTED]")
    return text


def _parse_timestamp(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if math.isfinite(ts) and ts > 0 else None
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            ts = float(raw)
            return ts if math.isfinite(ts) and ts > 0 else None
        except (ValueError, OverflowError):
            pass
        try:
            iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
            return ts if math.isfinite(ts) and ts > 0 else None
        except ValueError:
            return None
    return None


def _latest_diagnostic_timestamp(status: dict[str, Any]) -> float | None:
    diags = status.get("signal_diagnostics")
    if not isinstance(diags, dict) or not diags:
        return None
    latest: float | None = None
    for entry in diags.values():
        if not isinstance(entry, dict):
            continue
        for key in ("updated_at", "market_data_updated_at"):
            ts = _parse_timestamp(entry.get(key))
            if ts is not None and (latest is None or ts > latest):
                latest = ts
    return latest


def _fetch_json(url: str, token: str, timeout: float = 5.0) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_watchdog(
    base_url: str,
    duration_hours: float = 24.0,
    interval_seconds: float = 30.0,
    stall_threshold: int = 3,
    env_path: str | Path = ".env",
    *,
    expected_testnet: bool | None = None,
    expected_paper_trading: bool | None = None,
    expected_execution_backend: str | None = None,
    expected_trading_mode: str | None = None,
    forbid_live_armed: bool = False,
    check_readiness: bool = False,
    min_readiness_score: int | None = None,
    fail_on_restart: bool = False,
) -> dict[str, Any]:
    """Poll /api/v1/health and /api/v1/status, detect crashes/stalls, and return summary."""
    if load_dotenv is not None and Path(env_path).is_file():
        load_dotenv(env_path, override=False)
    token = os.environ.get("BOT_ADMIN_TOKEN", "")
    base = base_url.rstrip("/")
    deadline = time.monotonic() + duration_hours * 3600.0
    max_diag_age_seconds = max(120.0, float(interval_seconds) * max(1, int(stall_threshold)))

    checks = 0
    errors = 0
    stalls = 0
    restarts = 0
    last_boot_id: str | None = None
    issues: list[str] = []
    readiness_score: int | None = None
    readiness_status: str | None = None
    credentials_detail: str | None = None
    last_uptime: Any = None
    unchanged_count = 0
    diag_stale_count = 0

    def _record_issue(msg: str) -> None:
        safe = _redact_token(str(msg), token)
        if len(issues) < 200:
            issues.append(safe)

    while True:
        checks += 1
        try:
            health = _fetch_json(f"{base}/api/v1/health", token)
            if str(health.get("status", "")).lower() != "ok":
                errors += 1
                _record_issue(f"Health endpoint degraded: status={health.get('status')!r}")
                logger.warning("Health endpoint degraded: %s", health)

            raw_boot_id = health.get("boot_id")
            if isinstance(raw_boot_id, str) and raw_boot_id.strip():
                cur_boot_id = raw_boot_id.strip()
                if last_boot_id is None:
                    last_boot_id = cur_boot_id
                elif cur_boot_id != last_boot_id:
                    restarts += 1
                    msg = f"Bot restart detected: boot_id changed from {last_boot_id} to {cur_boot_id}"
                    _record_issue(msg)
                    logger.warning(msg)
                    last_boot_id = cur_boot_id

            status = _fetch_json(f"{base}/api/v1/status", token)

            def _field(name: str) -> Any:
                if name in status and status[name] is not None:
                    return status[name]
                return health.get(name)

            if expected_testnet is not None:
                actual_testnet = _field("testnet")
                if not isinstance(actual_testnet, bool) or actual_testnet != expected_testnet:
                    errors += 1
                    _record_issue(f"testnet mismatch: expected {expected_testnet}, got {actual_testnet!r}")

            if expected_paper_trading is not None:
                actual_paper = _field("paper_trading")
                if not isinstance(actual_paper, bool) or actual_paper != expected_paper_trading:
                    errors += 1
                    _record_issue(f"paper_trading mismatch: expected {expected_paper_trading}, got {actual_paper!r}")

            if expected_execution_backend is not None:
                actual_backend = _field("execution_backend")
                if str(actual_backend or "") != expected_execution_backend:
                    errors += 1
                    _record_issue(
                        f"execution_backend mismatch: expected {expected_execution_backend!r}, got {actual_backend!r}"
                    )

            if expected_trading_mode is not None:
                actual_mode = _field("trading_mode")
                if str(actual_mode or "").upper() != expected_trading_mode.upper():
                    errors += 1
                    _record_issue(
                        f"trading_mode mismatch: expected {expected_trading_mode!r}, got {actual_mode!r}"
                    )

            if forbid_live_armed:
                armed_val = _field("armed_for_live_orders")
                mode_val = str(_field("trading_mode") or "").upper()
                if armed_val is True or mode_val == "LIVE_ARMED":
                    errors += 1
                    _record_issue(
                        f"Live orders armed while forbid_live_armed is enabled "
                        f"(armed_for_live_orders={armed_val!r}, trading_mode={mode_val!r})"
                    )

            uptime = status.get("uptime_seconds", health.get("uptime_seconds"))
            if uptime is not None and uptime == last_uptime:
                unchanged_count += 1
                if unchanged_count >= stall_threshold:
                    stalls += 1
                    _record_issue(f"Potential bot stall detected (uptime={uptime})")
                    logger.warning("Potential bot stall detected (uptime=%s)", uptime)
            else:
                unchanged_count = 0
            last_uptime = uptime

            is_running = bool(status.get("is_running", health.get("is_running", health.get("running", False))))
            latest_diag_ts = _latest_diagnostic_timestamp(status)
            if is_running and latest_diag_ts is not None:
                diag_age = time.time() - latest_diag_ts
                if diag_age > max_diag_age_seconds:
                    diag_stale_count += 1
                    if diag_stale_count >= stall_threshold:
                        stalls += 1
                        _record_issue(
                            f"Trading engine diagnostics/market-data stale "
                            f"(age={diag_age:.1f}s > {max_diag_age_seconds:.1f}s)"
                        )
                        logger.warning(
                            "Trading engine diagnostics/market-data stale (age=%.1fs > %.1fs)",
                            diag_age,
                            max_diag_age_seconds,
                        )
                else:
                    diag_stale_count = 0
            else:
                diag_stale_count = 0
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            errors += 1
            safe_exc = _redact_token(str(exc), token)
            _record_issue(f"Watchdog poll failed: {safe_exc}")
            logger.error("Watchdog poll failed: %s", safe_exc)

        if check_readiness:
            try:
                readiness = _fetch_json(f"{base}/api/v1/system/readiness", token)
                raw_score = readiness.get("score")
                if (
                    isinstance(raw_score, (int, float))
                    and not isinstance(raw_score, bool)
                    and math.isfinite(float(raw_score))
                ):
                    readiness_score = int(raw_score)
                else:
                    readiness_score = None
                raw_r_status = readiness.get("status")
                readiness_status = str(raw_r_status).strip() if raw_r_status is not None else None
                raw_checks = readiness.get("checks")
                if isinstance(raw_checks, list):
                    for chk in raw_checks:
                        if isinstance(chk, dict) and chk.get("id") == "credentials":
                            det = chk.get("detail")
                            credentials_detail = _redact_token(str(det), token) if det is not None else None
                            break
                if readiness_status is not None and readiness_status.upper() == "BLOCKED":
                    errors += 1
                    _record_issue(f"Readiness status is BLOCKED (score={readiness_score})")
                if min_readiness_score is not None and (
                    readiness_score is None or readiness_score < int(min_readiness_score)
                ):
                    errors += 1
                    _record_issue(
                        f"Readiness score {readiness_score} < min_readiness_score {int(min_readiness_score)}"
                    )
            except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                errors += 1
                safe_exc = _redact_token(str(exc), token)
                _record_issue(f"Readiness poll failed: {safe_exc}")
                logger.error("Watchdog readiness poll failed: %s", safe_exc)

        if time.monotonic() >= deadline:
            break
        time.sleep(min(interval_seconds, max(0.0, deadline - time.monotonic())))

    return {
        "base_url": base,
        "checks": checks,
        "errors": errors,
        "stalls": stalls,
        "restarts": restarts,
        "boot_id": last_boot_id,
        "issues": issues,
        "readiness_score": readiness_score,
        "readiness_status": readiness_status,
        "credentials_detail": credentials_detail,
        "healthy": errors == 0 and stalls == 0 and (not fail_on_restart or restarts == 0),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Paper/Shadow Soak Watchdog")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="Bot API base URL")
    parser.add_argument("--duration-hours", type=float, default=24.0, help="Target soak duration in hours")
    parser.add_argument("--interval-seconds", type=float, default=30.0, help="Polling interval in seconds")
    parser.add_argument(
        "--mode",
        choices=("any", "mainnet_shadow", "testnet_paper"),
        default="any",
        help="Operational soak preset enforcing mode and safety invariants",
    )
    parser.add_argument("--check-readiness", action="store_true", help="Poll /api/v1/system/readiness each cycle")
    parser.add_argument(
        "--min-readiness-score",
        type=int,
        default=None,
        help="Fail soak if readiness score falls below this threshold (0-100)",
    )
    parser.add_argument(
        "--fail-on-restart",
        action="store_true",
        help="Mark soak unhealthy if boot_id changes mid-soak",
    )
    args = parser.parse_args(argv)

    kwargs: dict[str, Any] = {}
    if args.mode == "mainnet_shadow":
        kwargs.update(
            expected_testnet=False,
            expected_paper_trading=True,
            expected_execution_backend="shadow_local",
            expected_trading_mode="PAPER",
            forbid_live_armed=True,
            check_readiness=True,
            fail_on_restart=True,
        )
    elif args.mode == "testnet_paper":
        kwargs.update(
            expected_testnet=True,
            expected_paper_trading=True,
            forbid_live_armed=True,
        )

    if args.check_readiness or args.min_readiness_score is not None:
        kwargs["check_readiness"] = True
    if args.min_readiness_score is not None:
        kwargs["min_readiness_score"] = args.min_readiness_score
    if args.fail_on_restart:
        kwargs["fail_on_restart"] = True

    report = run_watchdog(
        base_url=args.url,
        duration_hours=args.duration_hours,
        interval_seconds=args.interval_seconds,
        **kwargs,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
