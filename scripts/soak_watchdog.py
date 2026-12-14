"""Paper/Testnet soak watchdog monitoring bot health and status endpoints."""

from __future__ import annotations

import argparse
import json
import logging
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


def _parse_timestamp(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if ts > 0 else None
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            return float(raw)
        except ValueError:
            pass
        try:
            iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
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
    last_uptime: Any = None
    unchanged_count = 0
    diag_stale_count = 0

    while True:
        checks += 1
        try:
            health = _fetch_json(f"{base}/api/v1/health", token)
            if str(health.get("status", "")).lower() != "ok":
                errors += 1
                logger.warning("Health endpoint degraded: %s", health)
            status = _fetch_json(f"{base}/api/v1/status", token)
            uptime = status.get("uptime_seconds", health.get("uptime_seconds"))
            if uptime is not None and uptime == last_uptime:
                unchanged_count += 1
                if unchanged_count >= stall_threshold:
                    stalls += 1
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
            logger.error("Watchdog poll failed: %s", exc)

        if time.monotonic() >= deadline:
            break
        time.sleep(min(interval_seconds, max(0.0, deadline - time.monotonic())))

    return {
        "base_url": base,
        "checks": checks,
        "errors": errors,
        "stalls": stalls,
        "healthy": errors == 0 and stalls == 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Testnet Soak Watchdog")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="Bot API base URL")
    parser.add_argument("--duration-hours", type=float, default=24.0, help="Target soak duration in hours")
    parser.add_argument("--interval-seconds", type=float, default=30.0, help="Polling interval in seconds")
    args = parser.parse_args(argv)

    report = run_watchdog(
        base_url=args.url,
        duration_hours=args.duration_hours,
        interval_seconds=args.interval_seconds,
    )
    print(json.dumps(report, indent=2))
    return 0 if report["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
