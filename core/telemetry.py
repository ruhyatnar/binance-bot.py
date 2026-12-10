"""Lightweight Linux process telemetry (/proc/self) with TTL caching."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any

_CLK_TCK = os.sysconf(os.sysconf_names["SC_CLK_TCK"]) if hasattr(os, "sysconf") else 100


class ProcessTelemetry:
    """Zero-dependency CPU, RSS memory, and thread sampler cached for low overhead."""

    def __init__(self, ttl_seconds: float = 5.0) -> None:
        self._ttl = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._cached_at: float = 0.0
        self._cached: dict[str, Any] = {}
        self._prev_proc_ticks: int | None = None
        self._prev_mono: float | None = None

    @staticmethod
    def _read_proc_status() -> tuple[float, int]:
        rss_kb = 0
        threads = 0
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        rss_kb = int(line.split()[1])
                    elif line.startswith("Threads:"):
                        threads = int(line.split()[1])
        except OSError:
            pass
        return round(rss_kb / 1024.0, 1), threads

    @staticmethod
    def _read_proc_cpu_ticks() -> int | None:
        try:
            with open("/proc/self/stat", "r", encoding="utf-8") as fh:
                raw = fh.read()
            rparen = raw.rfind(")")
            if rparen < 0:
                return None
            fields = raw[rparen + 2 :].split()
            # After "(comm)" + space: fields[11]=utime, fields[12]=stime
            return int(fields[11]) + int(fields[12])
        except (OSError, ValueError, IndexError):
            return None

    @staticmethod
    def _detect_loop_name() -> str:
        try:
            loop = asyncio.get_running_loop()
            mod = type(loop).__module__
            return "uvloop" if "uvloop" in mod else type(loop).__name__
        except RuntimeError:
            return "unknown"

    def snapshot(self, *, ws_clients: int = 0) -> dict[str, Any]:
        """Return cached CPU %, RSS MB, thread count, and event loop backend."""
        now = time.monotonic()
        with self._lock:
            if self._cached and (now - self._cached_at) < self._ttl:
                out = dict(self._cached)
                out["ws_clients"] = int(ws_clients)
                return out

            rss_mb, threads = self._read_proc_status()
            ticks = self._read_proc_cpu_ticks()
            cpu_pct = 0.0
            if (
                ticks is not None
                and self._prev_proc_ticks is not None
                and self._prev_mono is not None
            ):
                dt = now - self._prev_mono
                if dt > 0.05:
                    cpu_sec = max(0, ticks - self._prev_proc_ticks) / float(_CLK_TCK)
                    cpu_pct = round((cpu_sec / dt) * 100.0, 2)
            if ticks is not None:
                self._prev_proc_ticks = ticks
                self._prev_mono = now

            data = {
                "rss_mb": rss_mb,
                "cpu_pct": cpu_pct,
                "threads": threads,
                "cpu_cores": os.cpu_count() or 1,
                "event_loop": self._detect_loop_name(),
                "ws_clients": int(ws_clients),
            }
            self._cached = dict(data)
            self._cached_at = now
            return data
