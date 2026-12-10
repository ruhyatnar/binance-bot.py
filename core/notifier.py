from __future__ import annotations

import ipaddress
import logging
import queue
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Protocol, Sequence

from core.json_fast import dumps_bytes as _json_dumps_bytes

logger = logging.getLogger(__name__)


def validate_webhook_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate an outbound webhook URL against SSRF rules (HTTPS & globally routable public host only)."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Webhook URL must be non-empty")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Webhook URL must use HTTPS scheme, got {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise ValueError("SSRF blocked: embedded credentials in webhook URL are not allowed")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Webhook URL missing hostname")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError(f"SSRF blocked: forbidden internal webhook host {host!r}")

    def _assert_public_ip(ip_obj: ipaddress._BaseAddress) -> None:
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            _assert_public_ip(ip_obj.ipv4_mapped)
            return
        if (
            (not ip_obj.is_global)
            or ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"SSRF blocked: non-public IP address {ip_obj}")

    try:
        ip_literal = ipaddress.ip_address(host.rstrip("]").lstrip("["))
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        _assert_public_ip(ip_literal)
        return cleaned

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"SSRF blocked: DNS resolution failed for {host!r}: {exc}") from exc
        if not infos:
            raise ValueError(f"SSRF blocked: DNS returned no addresses for {host!r}")
        for _fam, _type, _proto, _canon, sockaddr in infos:
            addr_str = str(sockaddr[0]).split("%")[0]
            _assert_public_ip(ipaddress.ip_address(addr_str))
    return cleaned


class NotificationProvider(Protocol):
    def send(self, event: str, title: str, message: str, level: str = "INFO") -> None:
        ...


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP redirects on outbound webhooks to prevent open-redirect SSRF bypasses."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(f"SSRF blocked: HTTP redirect ({code}) rejected for outbound webhook")


_WEBHOOK_OPENER = urllib.request.build_opener(_NoRedirectHandler())
_MAX_RESPONSE_BYTES = 65536


def _post_json(url: str, payload: dict[str, object], timeout: float = 5.0) -> None:
    data = _json_dumps_bytes(payload)
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _WEBHOOK_OPENER.open(req, timeout=timeout) as resp:
        resp.read(_MAX_RESPONSE_BYTES)


def _redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


class TelegramProvider:
    def __init__(self, bot_token: str, chat_id: str, timeout: float = 5.0) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._timeout = timeout

    def send(self, event: str, title: str, message: str, level: str = "INFO") -> None:
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        text = f"[{level}] {title}\n{message}"
        try:
            _post_json(url, {"chat_id": self._chat_id, "text": text}, timeout=self._timeout)
        except Exception as exc:
            safe_msg = _redact_secret(f"{type(exc).__name__}: {exc}", self._bot_token)
            raise RuntimeError(safe_msg) from None


class DiscordProvider:
    def __init__(self, webhook_url: str, timeout: float = 5.0) -> None:
        self._webhook_url = webhook_url
        self._timeout = timeout

    def send(self, event: str, title: str, message: str, level: str = "INFO") -> None:
        safe_url = validate_webhook_url(self._webhook_url)
        content = f"**[{level}] {title}**\n{message}"
        try:
            _post_json(safe_url, {"content": content}, timeout=self._timeout)
        except Exception as exc:
            safe_msg = _redact_secret(f"{type(exc).__name__}: {exc}", self._webhook_url)
            raise RuntimeError(safe_msg) from None


class WebhookProvider:
    def __init__(self, webhook_url: str, timeout: float = 5.0) -> None:
        self._webhook_url = webhook_url
        self._timeout = timeout

    def send(self, event: str, title: str, message: str, level: str = "INFO") -> None:
        safe_url = validate_webhook_url(self._webhook_url)
        payload = {
            "event": event,
            "title": title,
            "message": message,
            "level": level,
        }
        try:
            _post_json(safe_url, payload, timeout=self._timeout)
        except Exception as exc:
            safe_msg = _redact_secret(f"{type(exc).__name__}: {exc}", self._webhook_url)
            raise RuntimeError(safe_msg) from None


class NotifierManager:
    def __init__(
        self,
        providers: Sequence[NotificationProvider] | None = None,
        cooldown_seconds: float = 30.0,
    ) -> None:
        self._providers: list[NotificationProvider] = list(providers or [])
        self._cooldown_seconds = cooldown_seconds
        self._last_sent: dict[str, float] = {}
        self._lock = threading.Lock()
        self._async_queue: queue.Queue[tuple[str, str, str, str]] = queue.Queue(maxsize=64)
        self._worker_started = False

    def _claim_cooldown_slot(self, event: str) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._last_sent) > 256:
                stale_cutoff = now - max(self._cooldown_seconds * 4.0, 300.0)
                self._last_sent = {k: ts for k, ts in self._last_sent.items() if ts > stale_cutoff}
            last = self._last_sent.get(event)
            if last is not None and (now - last) < self._cooldown_seconds:
                return False
            self._last_sent[event] = now
            return True

    def _dispatch_to_providers(
        self,
        event: str,
        title: str,
        message: str,
        level: str,
    ) -> tuple[int, list[str]]:
        sent_count = 0
        errors: list[str] = []
        for provider in list(self._providers):
            try:
                provider.send(event, title, message, level)
                sent_count += 1
            except Exception as exc:
                err_txt = f"{type(exc).__name__}: {exc}"
                token = getattr(provider, "_bot_token", "") or getattr(provider, "_webhook_url", "")
                if token:
                    err_txt = _redact_secret(err_txt, str(token))
                errors.append(err_txt)
                logger.warning(
                    "Notification failed for %s (%s): %s",
                    type(provider).__name__,
                    event,
                    err_txt,
                )
        return sent_count, errors

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker_started:
                return
            self._worker_started = True
        worker = threading.Thread(
            target=self._async_worker_loop,
            name="notifier-async",
            daemon=True,
        )
        worker.start()

    def _async_worker_loop(self) -> None:
        while True:
            event, title, message, level = self._async_queue.get()
            try:
                self._dispatch_to_providers(event, title, message, level)
            finally:
                self._async_queue.task_done()

    def notify(self, event: str, title: str, message: str, level: str = "INFO") -> None:
        if not self._claim_cooldown_slot(event):
            return
        self._dispatch_to_providers(event, title, message, level)

    def notify_async(self, event: str, title: str, message: str, level: str = "INFO") -> None:
        """Enqueue a non-blocking notification onto the bounded background worker."""
        if not self._providers or not self._claim_cooldown_slot(event):
            return
        self._ensure_worker()
        try:
            self._async_queue.put_nowait((event, title, message, level))
        except queue.Full:
            logger.warning("Async notification queue full; dropped event=%s", event)

    def send_sync(self, event: str, title: str, message: str, level: str = "INFO") -> tuple[bool, list[str]]:
        """Dispatch synchronously without cooldown suppression and report delivery results."""
        if not self._providers:
            return False, ["No notification providers configured"]
        sent_count, errors = self._dispatch_to_providers(event, title, message, level)
        return sent_count > 0, errors
