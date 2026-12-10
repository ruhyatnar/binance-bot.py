"""Paper/Testnet soak watchdog monitoring bot health and status endpoints."""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)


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
) -> dict[str, Any]:
    """Poll /api/v1/health and /api/v1/status, detect crashes/stalls, and return summary."""
    token = os.environ.get("BOT_ADMIN_TOKEN", "")
    base = base_url.rstrip("/")
    deadline = time.monotonic() + duration_hours * 3600.0

    checks = 0
    errors = 0
    stalls = 0
    last_uptime: Any = None
    unchanged_count = 0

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
