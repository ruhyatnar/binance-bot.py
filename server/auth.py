"""Authentication helpers for REST and WebSocket endpoints."""

import hmac
import math
import threading
import time
from collections import defaultdict, deque
from typing import Callable, Optional

from fastapi import Header, HTTPException, Request, status


class AuthFailureLimiter:
    """Per-IP sliding-window rate limiter for failed authentication attempts."""

    def __init__(
        self,
        max_failures: int = 10,
        window_seconds: float = 300.0,
        max_tracked_ips: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.max_tracked_ips = max(1, int(max_tracked_ips))
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _evict(self, now: float) -> None:
        cutoff = now - self.window_seconds
        for ip in [k for k, v in self._failures.items() if not v or v[-1] <= cutoff]:
            del self._failures[ip]
        while len(self._failures) >= self.max_tracked_ips:
            del self._failures[next(iter(self._failures))]

    def _prune(self, client_ip: str, now: float) -> deque[float]:
        if client_ip not in self._failures and len(self._failures) >= self.max_tracked_ips:
            self._evict(now)
        timestamps = self._failures[client_ip]
        cutoff = now - self.window_seconds
        while timestamps and timestamps[0] <= cutoff:
            timestamps.popleft()
        return timestamps

    def is_limited(self, client_ip: str) -> tuple[bool, int]:
        """Return (is_limited, retry_after_seconds) for the given client IP."""
        with self._lock:
            now = self._clock()
            if client_ip not in self._failures:
                return False, 0
            timestamps = self._prune(client_ip, now)
            if len(timestamps) >= self.max_failures:
                retry_after = max(1, int(math.ceil(self.window_seconds - (now - timestamps[0]))))
                return True, retry_after
            return False, 0

    def record_failure(self, client_ip: str) -> None:
        """Record a failed authentication attempt for the given client IP."""
        with self._lock:
            now = self._clock()
            timestamps = self._prune(client_ip, now)
            timestamps.append(now)

    def reset(self, client_ip: str) -> None:
        """Clear recorded failures for the given client IP."""
        with self._lock:
            self._failures.pop(client_ip, None)


def verify_token_value(provided: Optional[str], expected: str) -> bool:
    """Validate a provided token against the expected token using constant-time comparison."""
    if not isinstance(provided, str) or not isinstance(expected, str):
        return False
    if not expected or not provided:
        return False
    try:
        return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    """Extract the token from an 'Authorization: Bearer <token>' header."""
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token if token else None


def make_auth_dependency(
    expected_token: str,
    limiter: Optional[AuthFailureLimiter] = None,
) -> Callable[..., str]:
    """Build a FastAPI dependency that enforces Bearer token authentication."""

    def require_auth(
        request: Request,
        authorization: Optional[str] = Header(default=None),
    ) -> str:
        client_ip = request.client.host if request.client else "unknown"
        if limiter is not None:
            limited, retry_after = limiter.is_limited(client_ip)
            if limited:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many failed authentication attempts",
                    headers={"Retry-After": str(retry_after)},
                )

        token = extract_bearer_token(authorization)
        if not verify_token_value(token, expected_token):
            if limiter is not None:
                limiter.record_failure(client_ip)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized",
            )

        if limiter is not None:
            limiter.reset(client_ip)
        return token  # type: ignore[return-value]

    return require_auth
