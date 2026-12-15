"""FastAPI application factory for the Binance Spot Trading Bot."""

import asyncio
import copy
import json
import math
import logging
import os
import re
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from core.config import (
    AppConfig,
    editable_config_payload,
    save_config_atomic,
    validate_and_apply_runtime_patch,
)
from core.executor import OrderLifecycleManager
from core.json_fast import USING_ORJSON, dumps_str as _fast_json_dumps
from core.notifier import NotifierManager, validate_webhook_url
from core.readiness import evaluate_production_readiness
from core.rest_client import BinanceRestClient
from core.state import SystemState
from core.telemetry import ProcessTelemetry
from scripts.backtest import INTERVAL_MS as _BACKTEST_INTERVAL_MS
from scripts.keygen import generate_ed25519_keypair
from scripts.setup_wizard import save_setup_config_atomic, validate_env_value, write_env_atomic
from server import ai_analyst
from server.auth import AuthFailureLimiter, make_auth_dependency, verify_token_value

logger = logging.getLogger(__name__)

_PLACEHOLDER_MARKERS = ("your_", "placeholder", "changeme", "xxx")
_ALLOWED_CHART_INTERVALS = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w", "1M"}
_PAIR_LOCK_RE = re.compile(r"^(?:\*|[A-Z0-9]{2,20})$")
_MAX_KEY_FILE_BYTES = 65536
_EDITABLE_SECTIONS = ("exchange", "strategy", "risk", "server", "database", "notifications", "screener")


def _resolve_safe_key_path(raw_path: Any, *, must_exist: bool = True) -> str:
    """Validate and resolve a private key path strictly within the keys/ directory."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        raise ValueError("private_key_path is required")
    try:
        validate_env_value("BINANCE_PRIVATE_KEY_PATH", cleaned)
    except ValueError as exc:
        raise ValueError("Invalid or unavailable private key path inside keys/") from exc
    keys_root = Path("keys").resolve()
    resolved = Path(cleaned).resolve()
    try:
        resolved.relative_to(keys_root)
    except ValueError as exc:
        raise ValueError("Invalid or unavailable private key path inside keys/") from exc
    if must_exist:
        if not resolved.is_file():
            raise ValueError("Invalid or unavailable private key path inside keys/")
        try:
            if resolved.stat().st_size > _MAX_KEY_FILE_BYTES:
                raise ValueError("Invalid or unavailable private key path inside keys/")
        except OSError as exc:
            raise ValueError("Invalid or unavailable private key path inside keys/") from exc
    return cleaned


def _is_placeholder(value: str | None) -> bool:
    cleaned = (value or "").strip()
    if not cleaned:
        return True
    lower = cleaned.lower()
    return any(marker in lower for marker in _PLACEHOLDER_MARKERS)


def _has_valid_credentials(config: AppConfig) -> bool:
    if _is_placeholder(config.binance_api_key):
        return False
    has_secret = not _is_placeholder(config.binance_api_secret)
    key_path = getattr(config, "binance_private_key_path", None)
    has_key_file = bool(key_path) and Path(str(key_path)).is_file()
    return has_secret or has_key_file


def _mask_api_key(api_key: str | None) -> str:
    cleaned = (api_key or "").strip()
    if _is_placeholder(cleaned):
        return ""
    if len(cleaned) <= 8:
        return "****"
    return f"{cleaned[:4]}...{cleaned[-4:]}"


def _redact_secrets(message: str, *secrets: str | None) -> str:
    redacted = message
    for secret in secrets:
        if secret and len(secret) >= 4:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


class RollingThroughputTracker:
    """Thread-safe 1-second bucket ring buffer tracking stream update throughput."""

    def __init__(self, window_seconds: int = 6, clock: Callable[[], float] = time.monotonic) -> None:
        self._window = max(2, int(window_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[int, int] = {}

    def record(self, count: int = 1) -> None:
        sec = int(self._clock())
        with self._lock:
            self._buckets[sec] = self._buckets.get(sec, 0) + count
            cutoff = sec - self._window - 2
            stale_keys = [k for k in self._buckets if k < cutoff]
            for old in stale_keys:
                del self._buckets[old]

    def snapshot(self, *, ws_stale: bool = False) -> dict[str, Any]:
        sec = int(self._clock())
        with self._lock:
            buckets = [
                int(self._buckets.get(sec - offset, 0))
                for offset in range(self._window - 1, -1, -1)
            ]
        total = sum(buckets)
        return {
            "messages_per_sec": round(total / float(self._window), 2),
            "throughput_buckets": buckets,
            "ws_stale": bool(ws_stale),
        }


class IdempotencyCache:
    """In-memory bounded TTL cache for mutating endpoint idempotency keys."""

    def __init__(
        self,
        ttl_seconds: float = 120.0,
        max_entries: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

    def get(self, key: str) -> Optional[dict[str, Any]]:
        """Return cached response for key if present and not expired."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires_at, payload = entry
        if self._clock() >= expires_at:
            self._entries.pop(key, None)
            return None
        return payload

    def set(self, key: str, value: dict[str, Any]) -> None:
        """Store response for key with configured TTL, pruning expired and oldest entries."""
        now = self._clock()
        while self._entries:
            _, (exp, _) = next(iter(self._entries.items()))
            if now >= exp:
                self._entries.popitem(last=False)
            else:
                break

        if key in self._entries:
            self._entries.move_to_end(key)
        self._entries[key] = (now + self.ttl_seconds, value)

        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)


def _get_idempotency_key(request: Request) -> Optional[str]:
    """Extract Idempotency-Key or X-Request-Id header value if present."""
    raw = request.headers.get("Idempotency-Key") or request.headers.get("X-Request-Id")
    if not raw:
        return None
    cleaned = raw.strip()
    return cleaned if cleaned else None


def _normalize_klines(raw_klines: list[Any]) -> list[dict[str, Any]]:
    """Normalize Binance REST kline arrays into lightweight chart candle dicts."""
    candles: list[dict[str, Any]] = []
    for k in raw_klines:
        if isinstance(k, dict):
            item = dict(k)
            if "time" not in item and item.get("open_time") is not None:
                raw_ts = int(item["open_time"])
                item["time"] = raw_ts // 1000 if raw_ts > 1_000_000_000_000 else raw_ts
            candles.append(item)
            continue
        if isinstance(k, (list, tuple)) and len(k) >= 6:
            candles.append(
                {
                    "time": int(k[0]) // 1000,
                    "open": float(k[1]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                    "volume": float(k[5]),
                }
            )
    return candles


def create_app(
    config: AppConfig,
    state: SystemState,
    executor: Any = None,
    rest_client: Any = None,
    db: Any = None,
    config_path: str | None = None,
    env_path: str = ".env",
    on_restart_requested: Callable[[], None] | None = None,
    on_screener_refresh: Callable[[], Any] | None = None,
    on_config_updated: Callable[[set[str]], None] | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    boot_id = uuid.uuid4().hex[:12]
    enable_openapi = os.getenv("BOT_ENABLE_OPENAPI") == "1"

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            if isinstance(state, SystemState):
                state.unregister_change_listener(_signal_ws)

    app = FastAPI(
        title="Binance Spot Trading Bot",
        openapi_url="/openapi.json" if enable_openapi else None,
        docs_url="/docs" if enable_openapi else None,
        redoc_url="/redoc" if enable_openapi else None,
        lifespan=lifespan,
    )
    auth_limiter = AuthFailureLimiter()
    require_auth = make_auth_dependency(config.bot_admin_token, limiter=auth_limiter)
    idempotency_cache = IdempotencyCache(ttl_seconds=120.0)
    max_ws_clients = int(getattr(config.server, "max_ws_clients", 10) or 10)
    active_ws_clients = 0
    webui_dir = Path(__file__).resolve().parent.parent / "webui"
    resolved_config_path = config_path or "config/config.yaml"

    inflight: dict[str, asyncio.Future] = {}
    system_lock = asyncio.Lock()
    config_lock = asyncio.Lock()
    backtest_lock = asyncio.Lock()
    ai_lock = asyncio.Lock()
    telemetry = ProcessTelemetry(ttl_seconds=5.0)

    ws_waiters: set[asyncio.Event] = set()
    ws_hub_loop: Optional[asyncio.AbstractEventLoop] = None
    ws_priority_seq = 0
    throughput_tracker = RollingThroughputTracker(window_seconds=6)

    def _get_ws_stale() -> bool:
        ws_exec = getattr(executor, "ws_client", None) if executor is not None else None
        if ws_exec is not None and callable(getattr(ws_exec, "get_metrics", None)):
            try:
                return bool((ws_exec.get_metrics() or {}).get("ws_stale", False))
            except Exception:
                return False
        return False

    def _wake_ws_waiters(priority: bool = False) -> None:
        nonlocal ws_priority_seq
        if priority:
            ws_priority_seq += 1
        for ev in list(ws_waiters):
            ev.set()

    def _signal_ws(priority: bool = False) -> None:
        throughput_tracker.record()
        if not ws_waiters:
            return
        target_loop = ws_hub_loop
        if target_loop is None or target_loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is target_loop:
            _wake_ws_waiters(priority)
        else:
            try:
                target_loop.call_soon_threadsafe(_wake_ws_waiters, priority)
            except RuntimeError:
                pass

    if isinstance(state, SystemState):
        state.register_change_listener(_signal_ws)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'",
        )
        return response

    app.add_middleware(GZipMiddleware, minimum_size=1024)

    async def _idempotent(key: Optional[str], fn: Callable[[], Any]) -> Any:
        """Run fn once per idempotency key; concurrent duplicates await the first."""
        if key is None:
            return await fn()
        cached = idempotency_cache.get(key)
        if cached is not None:
            return cached
        pending = inflight.get(key)
        if pending is not None:
            return await asyncio.shield(pending)
        fut = asyncio.get_running_loop().create_future()
        inflight[key] = fut
        try:
            res = await fn()
            idempotency_cache.set(key, res)
            fut.set_result(res)
            return res
        except BaseException as exc:
            fut.set_exception(exc)
            fut.exception()
            raise
        finally:
            inflight.pop(key, None)

    def _finite(name: str, v: Any) -> Optional[float]:
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            raise HTTPException(status_code=400, detail=f"{name} must be a number")
        try:
            f = float(v)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"{name} must be a number")
        if not math.isfinite(f):
            raise HTTPException(status_code=400, detail=f"{name} must be finite")
        return f

    async def _run_captured(name: str, extra_args: Optional[list[str]] = None) -> dict[str, Any]:
        """Run a script module in a subprocess (no global stdout redirect) under a lock."""
        import subprocess
        import sys
        if system_lock.locked():
            raise HTTPException(status_code=409, detail="Another system check is running")
        async with system_lock:
            def _run() -> dict[str, Any]:
                root = str(Path(__file__).resolve().parent.parent)
                cmd = [sys.executable, "-m", name] + list(extra_args or [])
                proc = subprocess.run(
                    cmd,
                    cwd=root, capture_output=True, text=True, timeout=120,
                    env={**os.environ, "PYTHONPATH": root},
                )
                raw_out = (proc.stdout or "") + (proc.stderr or "")
                notifs = getattr(config, "notifications", None)
                safe_out = _redact_secrets(
                    raw_out,
                    getattr(config, "bot_admin_token", None),
                    getattr(config, "binance_api_key", None),
                    getattr(config, "binance_api_secret", None),
                    getattr(notifs, "telegram_bot_token", None) if notifs else None,
                    getattr(notifs, "discord_webhook_url", None) if notifs else None,
                    getattr(notifs, "alert_webhook_url", None) if notifs else None,
                )
                return {"ok": proc.returncode == 0, "exit_code": proc.returncode, "output": safe_out}
            try:
                return await asyncio.to_thread(_run)
            except subprocess.TimeoutExpired:
                raise HTTPException(status_code=504, detail="Check timed out")

    ws_cached_text: Optional[str] = None
    ws_cached_at: float = 0.0
    last_screener_refresh_at: float = 0.0

    def _invalidate_ws_cache(*, priority: bool = True) -> None:
        nonlocal ws_cached_text
        ws_cached_text = None
        _signal_ws(priority=priority)

    def _is_allowed_symbol(sym: str) -> bool:
        norm = sym.strip().upper()
        if not norm:
            return False
        allowed: set[str] = {s.strip().upper() for s in config.exchange.symbols if s and s.strip()}
        if hasattr(state, "get_monitored_symbols"):
            allowed.update(s.strip().upper() for s in state.get_monitored_symbols() if s)
        for pos in state.get_positions():
            s = str(pos.get("symbol", "")).strip().upper()
            if s:
                allowed.add(s)
        for order in state.get_open_orders():
            s = str(order.get("symbol", "")).strip().upper()
            if s:
                allowed.add(s)
        if hasattr(state, "get_screener_snapshot"):
            snap = state.get_screener_snapshot() or {}
            for s in snap.get("active_symbols") or []:
                if s:
                    allowed.add(str(s).strip().upper())
            for cand in snap.get("candidates") or []:
                if isinstance(cand, dict) and cand.get("symbol"):
                    allowed.add(str(cand["symbol"]).strip().upper())
        return norm in allowed

    def _sanitized_config_payload() -> dict[str, Any]:
        return editable_config_payload(config)

    def _is_shadow_backend() -> bool:
        ws_exec = getattr(executor, "ws_client", None) if executor is not None else None
        return getattr(ws_exec, "is_paper_broker", False) is True

    def _execution_backend() -> str:
        if _is_shadow_backend():
            return "shadow_local"
        return "binance_testnet" if bool(config.exchange.testnet) else "binance_live"

    def _compute_runtime_meta() -> dict[str, Any]:
        monitored = (
            state.get_monitored_symbols()
            if hasattr(state, "get_monitored_symbols") and state.get_monitored_symbols()
            else list(config.exchange.symbols)
        )
        paper_trading = bool(config.risk.paper_trading)
        armed = bool(config.risk.armed_for_live_orders)
        has_creds = _has_valid_credentials(config) or _is_shadow_backend()
        if paper_trading:
            trading_mode = "PAPER"
        elif armed:
            trading_mode = "LIVE_ARMED"
        else:
            trading_mode = "LIVE_DISARMED"

        risk_manager = getattr(executor, "risk_manager", None) if executor is not None else None
        risk_guards = (
            risk_manager.get_runtime_status()
            if risk_manager is not None and callable(getattr(risk_manager, "get_runtime_status", None))
            else None
        )
        ws_exec = getattr(executor, "ws_client", None) if executor is not None else None
        ws_metrics = (
            ws_exec.get_metrics()
            if ws_exec is not None and callable(getattr(ws_exec, "get_metrics", None))
            else {"using_orjson": USING_ORJSON}
        )
        sys_res = telemetry.snapshot(ws_clients=active_ws_clients)
        if db is not None and callable(getattr(db, "get_storage_health", None)):
            try:
                sh = db.get_storage_health()
                if isinstance(sh, dict):
                    sys_res["storage_health"] = sh
            except Exception:
                pass
        return {
            "symbols": monitored,
            "paper_trading": paper_trading,
            "armed_for_live_orders": armed,
            "has_credentials": has_creds,
            "setup_required": not has_creds,
            "trading_mode": trading_mode,
            "execution_backend": _execution_backend(),
            "kline_interval": getattr(getattr(config, "strategy", None), "kline_interval", "1m"),
            "config_version": state.get_config_version() if isinstance(state, SystemState) else 1,
            "risk_guards": risk_guards if isinstance(risk_guards, dict) else None,
            "ws_execution": ws_metrics if isinstance(ws_metrics, dict) else {"using_orjson": USING_ORJSON},
            "system_resources": sys_res,
        }

    def _attach_server_meta(payload: dict[str, Any], *, include_screener: bool = True) -> dict[str, Any]:
        meta = _compute_runtime_meta()
        payload["symbols"] = meta["symbols"]
        payload["paper_trading"] = meta["paper_trading"]
        payload["armed_for_live_orders"] = meta["armed_for_live_orders"]
        payload["has_credentials"] = meta["has_credentials"]
        payload["setup_required"] = meta["setup_required"]
        payload["trading_mode"] = meta["trading_mode"]
        payload["execution_backend"] = meta["execution_backend"]
        payload["kline_interval"] = meta["kline_interval"]
        payload["config_version"] = meta["config_version"]
        payload["system_resources"] = meta["system_resources"]
        payload["ws_execution"] = meta["ws_execution"]
        if meta["risk_guards"] is not None:
            payload["risk_guards"] = meta["risk_guards"]
        if include_screener and "screener" not in payload and hasattr(state, "get_screener_snapshot"):
            screener_snap = dict(state.get_screener_snapshot() or {})
            screener_cfg = getattr(config, "screener", None)
            if screener_cfg is not None:
                screener_snap.setdefault("enabled", bool(getattr(screener_cfg, "enabled", False)))
                screener_snap.setdefault(
                    "scan_interval_minutes",
                    int(getattr(screener_cfg, "scan_interval_minutes", 15) or 15),
                )
            payload["screener"] = screener_snap
        return payload

    def _build_status_payload(*, readonly: bool = False) -> dict[str, Any]:
        if readonly and isinstance(state, SystemState):
            payload, _ = state.snapshot_readonly()
            return _attach_server_meta(payload, include_screener=False)
        payload = state.snapshot()
        return _attach_server_meta(payload, include_screener=True)

    def _get_ws_status_text(ttl_seconds: float) -> str:
        nonlocal ws_cached_text, ws_cached_at
        now = time.monotonic()
        if ws_cached_text is None or (now - ws_cached_at) >= ttl_seconds:
            ws_cached_text = _fast_json_dumps(_build_status_payload(readonly=True))
            ws_cached_at = now
        return ws_cached_text

    @app.get("/", include_in_schema=False)
    async def root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/ui")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        svg_path = webui_dir / "favicon.svg"
        if svg_path.is_file():
            return FileResponse(svg_path, media_type="image/svg+xml")
        return Response(status_code=204)

    @app.get("/ui", include_in_schema=False)
    @app.get("/ui/", include_in_schema=False)
    @app.get("/ui/index.html", include_in_schema=False)
    async def serve_ui_index() -> FileResponse:
        index_file = webui_dir / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=404, detail="UI index.html not found")
        return FileResponse(index_file, headers={"Cache-Control": "no-cache"})

    app.mount(
        "/ui",
        StaticFiles(directory=str(webui_dir), check_dir=False),
        name="ui",
    )

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        paper_trading = bool(config.risk.paper_trading)
        armed = bool(getattr(config.risk, "armed_for_live_orders", False))
        if paper_trading:
            trading_mode = "PAPER"
        elif armed:
            trading_mode = "LIVE_ARMED"
        else:
            trading_mode = "LIVE_DISARMED"
        is_running = bool(state.is_running)
        return {
            "status": "ok",
            "boot_id": boot_id,
            "running": is_running,
            "is_running": is_running,
            "setup_required": not (_has_valid_credentials(config) or _is_shadow_backend()),
            "testnet": bool(config.exchange.testnet),
            "paper_trading": paper_trading,
            "trading_mode": trading_mode,
            "execution_backend": _execution_backend(),
        }

    @app.get("/api/v1/logs")
    async def logs_endpoint(
        limit: int = Query(default=200, ge=1, le=500),
        level: Optional[str] = Query(default=None),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        all_logs = state.snapshot().get("logs", [])
        if level:
            target_level = level.strip().upper()
            all_logs = [entry for entry in all_logs if str(entry.get("level", "")).upper() == target_level]
        return {"logs": all_logs[-limit:]}

    @app.get("/api/v1/status")
    async def status_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        return _build_status_payload()

    @app.get("/api/v1/candles/{symbol}")
    async def candles_endpoint(
        symbol: str,
        interval: Optional[str] = Query(default=None),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        norm_symbol = symbol.strip().upper()
        if not _is_allowed_symbol(norm_symbol):
            raise HTTPException(
                status_code=400,
                detail=f"Symbol '{norm_symbol}' is not in configured symbols",
            )
        strategy_interval = getattr(getattr(config, "strategy", None), "kline_interval", "1m") or "1m"
        target_interval = str(interval).strip() if interval is not None and str(interval).strip() else strategy_interval
        if target_interval not in _ALLOWED_CHART_INTERVALS:
            raise HTTPException(status_code=400, detail=f"Unsupported interval '{target_interval}'")

        bt_rest_client = rest_client or (getattr(executor, "rest_client", None) if executor is not None else None)
        if target_interval == strategy_interval:
            candles = _normalize_klines(state.get_candles(norm_symbol))
            if not candles and bt_rest_client is not None and hasattr(bt_rest_client, "get_klines"):
                try:
                    raw_klines = await asyncio.to_thread(
                        bt_rest_client.get_klines,
                        norm_symbol,
                        target_interval,
                        config.strategy.kline_limit,
                    )
                    candles = _normalize_klines(raw_klines or [])
                except Exception as exc:
                    logger.warning("Failed to fetch klines for %s: %s", norm_symbol, exc)
                    candles = []
        else:
            candles = []
            if bt_rest_client is not None and hasattr(bt_rest_client, "get_klines"):
                try:
                    raw_klines = await asyncio.to_thread(
                        bt_rest_client.get_klines,
                        norm_symbol,
                        target_interval,
                        config.strategy.kline_limit,
                    )
                    candles = _normalize_klines(raw_klines or [])
                except Exception as exc:
                    logger.warning("Failed to fetch klines (%s) for %s: %s", target_interval, norm_symbol, exc)
                    candles = []
        return {"symbol": norm_symbol, "interval": target_interval, "candles": candles}


    @app.post("/api/v1/control/toggle")
    async def control_toggle(
        request: Request,
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        async def _do() -> dict[str, Any]:
            target_running = not state.is_running
            if target_running and not (_has_valid_credentials(config) or _is_shadow_backend()):
                raise HTTPException(
                    status_code=400,
                    detail="Configure API credentials before starting the bot.",
                )
            state.is_running = target_running
            _invalidate_ws_cache()
            state.add_log(
                "INFO",
                f"Engine {'resumed' if state.is_running else 'paused'} via API",
            )
            return {"is_running": state.is_running}

        key = _get_idempotency_key(request)
        return await _idempotent(f"toggle:{key}" if key else None, _do)

    @app.post("/api/v1/control/panic-exit")
    async def control_panic_exit(
        request: Request,
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        async def _do() -> dict[str, Any]:
            if executor is None:
                state.is_running = False
                _invalidate_ws_cache()
                return {
                    "status": "paused",
                    "canceled_orders": 0,
                    "closed_positions": 0,
                    "errors": ["executor not attached"],
                }
            exec_result = await asyncio.to_thread(executor.panic_exit_all)
            _invalidate_ws_cache()
            return {"status": "executed", **exec_result}

        key = _get_idempotency_key(request)
        return await _idempotent(f"panic-exit:{key}" if key else None, _do)

    @app.get("/api/v1/trades")
    async def trades_endpoint(
        limit: int = Query(default=100, ge=1, le=500),
        _token: str = Depends(require_auth),
    ) -> list[dict[str, Any]]:
        if db is None:
            return []
        return await asyncio.to_thread(db.get_closed_positions, limit=limit)

    @app.get("/api/v1/metrics")
    async def metrics_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        if db is None:
            return {
                "total_trades": 0,
                "wins": 0,
                "losses": 0,
                "win_rate_pct": 0.0,
                "net_pnl": 0.0,
                "max_drawdown": 0.0,
                "profit_factor": 0.0,
                "sharpe_ratio": 0.0,
                "sortino_ratio": 0.0,
                "expectancy_usdt": 0.0,
                "avg_win_usdt": 0.0,
                "avg_loss_usdt": 0.0,
                "exit_reason_breakdown": {},
                "equity_curve": [],
            }
        return await asyncio.to_thread(db.get_performance_metrics)

    @app.post("/api/v1/ai/analyze")
    async def ai_analyze_endpoint(
        body: dict[str, Any] = Body(default_factory=dict),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        """Read-only analysis via the local agy CLI; never touches orders or config."""
        if not ai_analyst.agy_available():
            raise HTTPException(status_code=503, detail="agy CLI is not installed or not on PATH")
        focus = body.get("focus", "")
        if not isinstance(focus, str) or len(focus) > 300:
            raise HTTPException(status_code=400, detail="focus must be a string up to 300 characters")
        if ai_lock.locked():
            raise HTTPException(status_code=409, detail="An AI analysis is already running")
        async with ai_lock:
            metrics = await asyncio.to_thread(db.get_performance_metrics) if db is not None else {}
            trades = await asyncio.to_thread(db.get_closed_positions, limit=20) if db is not None else []
            prompt = ai_analyst.build_prompt(_compute_runtime_meta(), metrics, trades, focus)
            try:
                text = await ai_analyst.run_agy(prompt)
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail="AI analysis timed out")
            except Exception as exc:
                logger.warning("AI analysis failed: %s", exc)
                raise HTTPException(status_code=502, detail="AI analysis failed")
        notifs = getattr(config, "notifications", None)
        return {
            "analysis": _redact_secrets(
                text,
                config.bot_admin_token,
                config.binance_api_key,
                config.binance_api_secret,
                getattr(notifs, "telegram_bot_token", None) if notifs else None,
                getattr(notifs, "discord_webhook_url", None) if notifs else None,
                getattr(notifs, "alert_webhook_url", None) if notifs else None,
            )
        }

    @app.get("/api/v1/tca")
    async def tca_endpoint(
        limit: int = Query(default=500, ge=1, le=5000),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if db is None or not callable(getattr(db, "get_tca_summary", None)):
            return {
                "sample_orders": 0,
                "mean_slippage_bps": 0.0,
                "p95_slippage_bps": 0.0,
                "mean_spread_bps": 0.0,
                "maker_fill_rate_pct": 0.0,
                "maker_orders": 0,
                "taker_orders": 0,
                "latency_signal_to_fill_p50_ms": 0.0,
                "latency_signal_to_fill_p95_ms": 0.0,
                "latency_submit_to_fill_p50_ms": 0.0,
                "latency_submit_to_fill_p95_ms": 0.0,
                "total_fees_usdt": 0.0,
                "gross_pnl_usdt": 0.0,
                "net_pnl_usdt": 0.0,
                "fee_drag_pct": 0.0,
                "by_symbol": [],
                "by_order_type": [],
            }
        return await asyncio.to_thread(db.get_tca_summary, limit=limit)

    @app.get("/api/v1/config")
    async def get_config_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        return _sanitized_config_payload()


    @app.patch("/api/v1/config")
    async def patch_config_endpoint(
        request: Request,
        payload: dict[str, Any] = Body(...),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        payload = dict(payload)
        confirm_live_trading = payload.pop("confirm_live_trading", False)
        if type(confirm_live_trading) is not bool:
            raise HTTPException(status_code=400, detail="confirm_live_trading must be a boolean")
        risk_patch = payload.get("risk", {})
        if not isinstance(risk_patch, dict):
            raise HTTPException(status_code=400, detail="Section 'risk' must be an object")

        async def _do() -> dict[str, Any]:
            async with config_lock:
                will_enable_live_trading = (
                    risk_patch.get("paper_trading", config.risk.paper_trading) is False
                    and risk_patch.get("armed_for_live_orders", config.risk.armed_for_live_orders) is True
                )
                changes_live_switch = bool(
                    {"paper_trading", "armed_for_live_orders"} & risk_patch.keys()
                )
                exch_patch = payload.get("exchange", {})
                effective_testnet = (
                    exch_patch.get("testnet", config.exchange.testnet)
                    if isinstance(exch_patch, dict)
                    else config.exchange.testnet
                )
                current_soak = int(getattr(config.risk, "min_shadow_soak_trades", 0) or 0)
                raw_soak_patch = risk_patch.get("min_shadow_soak_trades")
                lowers_shadow_soak = (
                    "min_shadow_soak_trades" in risk_patch
                    and not isinstance(raw_soak_patch, bool)
                    and isinstance(raw_soak_patch, (int, float))
                    and raw_soak_patch < current_soak
                )
                disables_mainnet_exchange_stop = (
                    risk_patch.get("enable_exchange_stop_loss") is False
                    and bool(getattr(config.risk, "enable_exchange_stop_loss", False)) is True
                    and effective_testnet is False
                )
                loosens_live_guard = (
                    (isinstance(exch_patch, dict) and exch_patch.get("testnet") is False)
                    or risk_patch.get("enforce_readiness_arming_gate") is False
                    or lowers_shadow_soak
                    or disables_mainnet_exchange_stop
                )
                if (
                    (will_enable_live_trading and changes_live_switch) or loosens_live_guard
                ) and not confirm_live_trading:
                    raise HTTPException(
                        status_code=400,
                        detail="Explicit confirmation is required to enable live orders",
                    )

                before_vals: dict[tuple[str, str], Any] = {}
                for sec in _EDITABLE_SECTIONS:
                    sec_patch = payload.get(sec)
                    if not isinstance(sec_patch, dict):
                        continue
                    sec_obj = getattr(config, sec, None)
                    if sec_obj is None:
                        continue
                    for k in sec_patch:
                        if hasattr(sec_obj, k):
                            before_vals[(sec, k)] = copy.deepcopy(getattr(sec_obj, k))
                try:
                    updated = validate_and_apply_runtime_patch(config, payload)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                try:
                    await asyncio.to_thread(save_config_atomic, config, resolved_config_path)
                except Exception as exc:
                    for (sec, k), old_val in before_vals.items():
                        sec_obj = getattr(config, sec, None)
                        if sec_obj is not None:
                            setattr(sec_obj, k, old_val)
                    logger.warning("Failed to save updated config atomically: %s", exc)
                    raise HTTPException(status_code=500, detail="Failed to persist configuration") from exc

                changed_keys: set[str] = set()
                for (sec, k), old_val in before_vals.items():
                    new_val = getattr(getattr(config, sec, None), k, None)
                    if new_val != old_val:
                        changed_keys.add(f"{sec}.{k}")

                cfg_version = 1
                if isinstance(state, SystemState):
                    cfg_version = state.bump_config_version() if changed_keys else state.get_config_version()
                if changed_keys and on_config_updated is not None:
                    try:
                        on_config_updated(changed_keys)
                    except Exception as exc:
                        logger.warning("on_config_updated callback failed: %s", exc)
                _invalidate_ws_cache(priority=True)
                restart_required = sorted(
                    key
                    for key in changed_keys
                    if key.split(".", 1)[0]
                    in {"exchange", "server", "database", "notifications"}
                    or key
                    in {
                        "risk.paper_trading",
                        "risk.shadow_db_path",
                        "risk.local_paper_broker_on_testnet",
                        "risk.shadow_initial_usdt",
                        "risk.shadow_maker_fee_pct",
                        "risk.shadow_taker_fee_pct",
                        "risk.shadow_latency_ms",
                    }
                )
                return {
                    "status": "updated",
                    "config_version": cfg_version,
                    "restart_required": restart_required,
                    **updated,
                }

        key = _get_idempotency_key(request)
        return await _idempotent(f"patch-config:{key}" if key else None, _do)

    @app.post("/api/v1/positions/{position_id}/close")
    async def close_position_endpoint(
        position_id: int,
        request: Request,
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if executor is None:
            raise HTTPException(status_code=503, detail="Executor not available")

        async def _do() -> dict[str, Any]:
            try:
                res = await executor.close_position_manual(position_id)
                _invalidate_ws_cache()
                return res
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except ValueError as exc:
                code = 404 if "not found" in str(exc).lower() else 409
                raise HTTPException(status_code=code, detail=str(exc)) from exc

        key = _get_idempotency_key(request)
        return await _idempotent(f"close-pos:{position_id}:{key}" if key else None, _do)

    @app.patch("/api/v1/positions/{position_id}/stops")
    async def update_position_stops_endpoint(
        position_id: int,
        request: Request,
        payload: dict[str, Any] = Body(...),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if executor is None:
            raise HTTPException(status_code=503, detail="Executor not available")
        sl = _finite("stop_loss_price", payload.get("stop_loss_price"))
        tp = _finite("take_profit_price", payload.get("take_profit_price"))
        if sl is None and tp is None:
            raise HTTPException(
                status_code=400,
                detail="At least one of stop_loss_price or take_profit_price must be provided",
            )
        if sl is not None and sl <= 0:
            raise HTTPException(status_code=400, detail="stop_loss_price must be > 0")
        if tp is not None and tp <= 0:
            raise HTTPException(status_code=400, detail="take_profit_price must be > 0")

        async def _do() -> dict[str, Any]:
            try:
                res = await asyncio.to_thread(
                    executor.update_position_stops,
                    position_id,
                    stop_loss_price=sl,
                    take_profit_price=tp,
                )
                _invalidate_ws_cache()
                return res
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except RuntimeError as exc:
                code = 409 if "in flight" in str(exc).lower() else 502
                raise HTTPException(status_code=code, detail=str(exc)) from exc
            except ValueError as exc:
                code = 404 if "not found" in str(exc).lower() else 400
                raise HTTPException(status_code=code, detail=str(exc)) from exc

        key = _get_idempotency_key(request)
        return await _idempotent(f"patch-stops:{position_id}:{key}" if key else None, _do)

    @app.delete("/api/v1/orders/{symbol}/{order_id}")
    async def cancel_order_endpoint(
        symbol: str,
        order_id: int,
        request: Request,
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        sym = symbol.strip().upper()
        if not _is_allowed_symbol(sym):
            raise HTTPException(status_code=400, detail=f"Symbol '{sym}' is not in configured symbols")
        if executor is None:
            raise HTTPException(status_code=503, detail="Executor not available")
        if isinstance(OrderLifecycleManager, type) and isinstance(executor, OrderLifecycleManager):
            async def _do() -> dict[str, Any]:
                try:
                    res = await asyncio.to_thread(executor.cancel_order_manual, sym, order_id)
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except RuntimeError as exc:
                    if "in flight" in str(exc).lower():
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                    logger.warning("cancel_order_manual failed for %s/%s: %s", sym, order_id, exc)
                    raise HTTPException(status_code=502, detail="Exchange error while canceling order") from exc
                except HTTPException:
                    raise
                except Exception as exc:
                    logger.warning("cancel_order_manual failed for %s/%s: %s", sym, order_id, exc)
                    raise HTTPException(status_code=502, detail="Exchange error while canceling order") from exc
                _invalidate_ws_cache()
                return res

            key = _get_idempotency_key(request)
            return await _idempotent(f"cancel-order:{sym}:{order_id}:{key}" if key else None, _do)

        ws_client = getattr(executor, "ws_client", None)
        rc = getattr(executor, "rest_client", None)
        if ws_client is not None and hasattr(ws_client, "cancel_order"):
            cancel = ws_client.cancel_order
        elif rc is not None and hasattr(rc, "cancel_order"):
            cancel = rc.cancel_order
        else:
            raise HTTPException(status_code=503, detail="No order cancellation client available")

        async def _do() -> dict[str, Any]:
            try:
                order_resp = await asyncio.to_thread(cancel, sym, order_id)
            except HTTPException:
                raise
            except Exception as exc:
                logger.warning("cancel_order failed for %s/%s: %s", sym, order_id, exc)
                raise HTTPException(status_code=502, detail="Exchange error while canceling order") from exc
            _invalidate_ws_cache()
            return {"status": "canceled", "symbol": sym, "order_id": order_id, "order": order_resp}

        key = _get_idempotency_key(request)
        return await _idempotent(f"cancel-order:{sym}:{order_id}:{key}" if key else None, _do)

    @app.post("/api/v1/screener/refresh")
    async def screener_refresh_endpoint(
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        nonlocal last_screener_refresh_at
        if on_screener_refresh is None:
            raise HTTPException(status_code=503, detail="Screener refresh callback not available")
        now = time.monotonic()
        if last_screener_refresh_at > 0.0 and (now - last_screener_refresh_at) < 15.0:
            retry_after = max(1, int(math.ceil(15.0 - (now - last_screener_refresh_at))))
            raise HTTPException(
                status_code=429,
                detail=f"Screener refresh on cooldown; retry in {retry_after}s",
            )
        last_screener_refresh_at = now
        result = on_screener_refresh()
        if asyncio.iscoroutine(result):
            result = await result
        _invalidate_ws_cache()
        return {"status": "refreshed", "screener": result}

    @app.post("/api/v1/system/doctor")
    async def system_doctor_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        extra_args = ["--skip-port"]
        if resolved_config_path and Path(resolved_config_path).is_file():
            extra_args.extend(["--config", str(resolved_config_path)])
        if env_path and Path(env_path).is_file():
            extra_args.extend(["--env", str(env_path)])
        return await _run_captured("scripts.doctor", extra_args=extra_args)

    @app.post("/api/v1/system/preflight")
    async def system_preflight_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        extra_args: list[str] = []
        if resolved_config_path and Path(resolved_config_path).is_file():
            extra_args.extend(["--config", str(resolved_config_path)])
        if env_path and Path(env_path).is_file():
            extra_args.extend(["--env", str(env_path)])
        return await _run_captured("scripts.preflight_probe", extra_args=extra_args)

    @app.post("/api/v1/system/test-notification")
    async def test_notification_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        notifier = getattr(executor, "notifier", None)
        if notifier is None or not hasattr(notifier, "notify"):
            return {"sent": False, "detail": "Notifier not configured"}
        providers = getattr(notifier, "_providers", None)
        if isinstance(providers, list) and len(providers) == 0:
            return {"sent": False, "detail": "No notification providers configured"}
        if isinstance(NotifierManager, type) and isinstance(notifier, NotifierManager):
            sent, errors = await asyncio.to_thread(
                notifier.send_sync,
                "webui_test",
                "Binance Bot WebUI",
                "Test notification from Binance Bot WebUI",
                "INFO",
            )
            if not sent:
                notifs = getattr(config, "notifications", None)
                detail = errors[0] if errors else "No notification providers configured"
                detail = _redact_secrets(
                    detail,
                    getattr(config, "bot_admin_token", None),
                    getattr(notifs, "telegram_bot_token", None) if notifs else None,
                    getattr(notifs, "discord_webhook_url", None) if notifs else None,
                    getattr(notifs, "alert_webhook_url", None) if notifs else None,
                )
                return {"sent": False, "detail": detail}
            return {"sent": True, "detail": "Test notification dispatched"}
        await asyncio.to_thread(
            notifier.notify,
            "webui_test",
            "Binance Bot WebUI",
            "Test notification from Binance Bot WebUI",
            "INFO",
        )
        return {"sent": True, "detail": "Test notification dispatched"}

    @app.get("/api/v1/setup/status")
    async def setup_status_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        has_creds = _has_valid_credentials(config)
        is_shadow = _is_shadow_backend()
        key_path = getattr(config, "binance_private_key_path", None)
        auth_method = "ed25519" if key_path else "hmac"
        if config.risk.paper_trading:
            mode = "testnet_paper" if config.exchange.testnet else "mainnet_paper"
        elif config.exchange.testnet:
            mode = "testnet_live"
        elif config.risk.armed_for_live_orders:
            mode = "live_armed"
        else:
            mode = "live_disarmed"
        public_key_pem: Optional[str] = None
        if key_path:
            key_p = Path(str(key_path))
            pub_pem_candidate = key_p.with_suffix(".pub.pem")
            pub_candidate = pub_pem_candidate if pub_pem_candidate.is_file() else key_p.with_suffix(".pub")
            if pub_candidate.is_file():
                try:
                    if pub_candidate.stat().st_size <= _MAX_KEY_FILE_BYTES:
                        public_key_pem = pub_candidate.read_text(encoding="utf-8")
                except Exception:
                    public_key_pem = None
        notif = getattr(config, "notifications", None)
        has_telegram = bool(
            getattr(notif, "telegram_bot_token", "") and getattr(notif, "telegram_chat_id", "")
        )
        has_discord = bool(getattr(notif, "discord_webhook_url", ""))
        return {
            "setup_required": not (has_creds or is_shadow),
            "has_api_key": not _is_placeholder(config.binance_api_key),
            "has_api_secret": not _is_placeholder(config.binance_api_secret),
            "api_key_preview": _mask_api_key(config.binance_api_key),
            "auth_method": auth_method,
            "mode": mode,
            "private_key_path": str(key_path) if key_path else None,
            "public_key_pem": public_key_pem,
            "testnet": bool(config.exchange.testnet),
            "paper_trading": bool(config.risk.paper_trading),
            "armed_for_live_orders": bool(config.risk.armed_for_live_orders),
            "has_telegram": has_telegram,
            "has_discord": has_discord,
            "symbols": list(config.exchange.symbols),
        }

    @app.post("/api/v1/setup/test-connection")
    async def setup_test_connection_endpoint(
        body: dict[str, Any] = Body(...),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if "mode" in body and body["mode"] is not None:
            testnet = str(body["mode"]).strip() in {"testnet_paper", "testnet_live"}
        else:
            raw_testnet = body.get("testnet", True)
            testnet = (
                raw_testnet
                if isinstance(raw_testnet, bool)
                else str(raw_testnet).strip().lower() not in {"0", "false", "no", ""}
            )
        auth_method = str(body.get("auth_method") or "hmac").strip().lower()
        if auth_method not in {"hmac", "ed25519"}:
            return {
                "ok": False,
                "clock_offset_ms": None,
                "can_trade": False,
                "usdt_balance": None,
                "error": "Invalid auth_method",
                "message": "Invalid auth_method",
            }
        api_key = str(body.get("api_key") or "").strip()
        if not api_key and not _is_placeholder(config.binance_api_key):
            api_key = str(config.binance_api_key).strip()
        api_secret = str(body.get("api_secret") or "").strip()
        if not api_secret and not _is_placeholder(config.binance_api_secret):
            api_secret = str(config.binance_api_secret).strip()
        private_key_path = str(body.get("private_key_path") or "").strip() or None
        if auth_method == "ed25519" and not private_key_path:
            saved_key_path = getattr(config, "binance_private_key_path", None)
            if saved_key_path and not _is_placeholder(str(saved_key_path)):
                private_key_path = str(saved_key_path).strip()
            else:
                private_key_path = "keys/binance_ed25519.pem"

        if not api_key:
            return {
                "ok": False,
                "clock_offset_ms": None,
                "can_trade": False,
                "usdt_balance": None,
                "error": "api_key is required",
                "message": "api_key is required",
            }
        if auth_method == "ed25519":
            try:
                private_key_path = _resolve_safe_key_path(private_key_path, must_exist=True)
            except ValueError as exc:
                msg = str(exc)
                return {
                    "ok": False,
                    "clock_offset_ms": None,
                    "can_trade": False,
                    "usdt_balance": None,
                    "error": msg,
                    "message": msg,
                }
        elif not api_secret:
            return {
                "ok": False,
                "clock_offset_ms": None,
                "can_trade": False,
                "usdt_balance": None,
                "error": "api_secret is required for hmac auth",
                "message": "api_secret is required for hmac auth",
            }

        def _probe() -> dict[str, Any]:
            client = BinanceRestClient(
                api_key=api_key,
                api_secret="" if auth_method == "ed25519" else api_secret,
                private_key_path=str(private_key_path) if auth_method == "ed25519" else None,
                testnet=testnet,
            )
            try:
                server_time = client.get_server_time()
                local_ms = int(time.time() * 1000)
                server_ms = int(server_time.get("serverTime", local_ms))
                clock_offset_ms = server_ms - local_ms
                account = client.get_account()
                can_trade = bool(account.get("canTrade", False))
                usdt_balance = None
                for bal in account.get("balances", []):
                    if isinstance(bal, dict) and bal.get("asset") == "USDT":
                        usdt_balance = str(bal.get("free", "0"))
                        break
                env_label = "Testnet" if testnet else "Mainnet"
                return {
                    "ok": True,
                    "clock_offset_ms": clock_offset_ms,
                    "can_trade": can_trade,
                    "usdt_balance": usdt_balance,
                    "error": None,
                    "message": f"Connected to Binance {env_label} (offset {clock_offset_ms}ms)",
                }
            finally:
                try:
                    client.close()
                except Exception:
                    pass

        try:
            return await asyncio.to_thread(_probe)
        except Exception as exc:
            err_msg = _redact_secrets(str(exc), api_key, api_secret, config.bot_admin_token)
            return {
                "ok": False,
                "clock_offset_ms": None,
                "can_trade": False,
                "usdt_balance": None,
                "error": err_msg,
                "message": err_msg,
            }

    @app.post("/api/v1/setup/keygen")
    async def setup_keygen_endpoint(
        body: dict[str, Any] = Body(default_factory=dict),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        force = bool(body.get("force", False))
        try:
            priv_path, pub_path, fingerprint = await asyncio.to_thread(
                generate_ed25519_keypair,
                out_dir="keys",
                name="binance_ed25519",
                force=force,
            )
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        public_key_pem = Path(pub_path).read_text(encoding="utf-8")
        return {
            "private_key_path": str(priv_path),
            "public_key_pem": public_key_pem,
            "fingerprint_sha256": fingerprint,
        }

    @app.post("/api/v1/setup/complete")
    async def setup_complete_endpoint(
        body: dict[str, Any] = Body(...),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        mode = str(body.get("mode") or "").strip()
        if mode not in {"testnet_paper", "testnet_live", "mainnet_paper", "live_disarmed"}:
            raise HTTPException(status_code=400, detail="Invalid mode")

        auth_method = str(body.get("auth_method") or "hmac").strip().lower()
        if auth_method not in {"hmac", "ed25519"}:
            raise HTTPException(status_code=400, detail="Invalid auth_method")

        api_key = str(body.get("api_key") or "").strip()
        api_secret = str(body.get("api_secret") or "").strip()
        private_key_path = str(body.get("private_key_path") or "").strip()

        env_updates: dict[str, str] = {}
        if api_key:
            env_updates["BINANCE_API_KEY"] = api_key
        elif _is_placeholder(config.binance_api_key):
            raise HTTPException(status_code=400, detail="api_key is required")

        if auth_method == "ed25519":
            try:
                private_key_path = _resolve_safe_key_path(private_key_path, must_exist=True)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            env_updates["BINANCE_PRIVATE_KEY_PATH"] = private_key_path
            env_updates["BINANCE_API_SECRET"] = ""
        else:
            if api_secret:
                env_updates["BINANCE_API_SECRET"] = api_secret
            elif _is_placeholder(config.binance_api_secret):
                raise HTTPException(status_code=400, detail="api_secret is required")
            env_updates["BINANCE_PRIVATE_KEY_PATH"] = ""

        if bool(body.get("clear_notifications", False)):
            env_updates["TELEGRAM_BOT_TOKEN"] = ""
            env_updates["TELEGRAM_CHAT_ID"] = ""
            env_updates["DISCORD_WEBHOOK_URL"] = ""
        else:
            if bool(body.get("clear_telegram", False)):
                env_updates["TELEGRAM_BOT_TOKEN"] = ""
                env_updates["TELEGRAM_CHAT_ID"] = ""
            if bool(body.get("clear_discord", False)):
                env_updates["DISCORD_WEBHOOK_URL"] = ""
            for optional_key, env_name in (
                ("telegram_bot_token", "TELEGRAM_BOT_TOKEN"),
                ("telegram_chat_id", "TELEGRAM_CHAT_ID"),
                ("discord_webhook_url", "DISCORD_WEBHOOK_URL"),
            ):
                if optional_key in body and body[optional_key] is not None:
                    cleaned_val = str(body[optional_key]).strip()
                    if not cleaned_val:
                        continue
                    if optional_key == "discord_webhook_url":
                        try:
                            cleaned_val = await asyncio.to_thread(validate_webhook_url, cleaned_val)
                        except ValueError as exc:
                            raise HTTPException(status_code=400, detail=str(exc)) from exc
                    env_updates[env_name] = cleaned_val

        try:
            for k, v in env_updates.items():
                validate_env_value(k, v)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        testnet = mode in {"testnet_paper", "testnet_live"}
        paper_trading = mode in {"testnet_paper", "mainnet_paper"}

        async with config_lock:
            await asyncio.to_thread(write_env_atomic, Path(env_path), env_updates)
            await asyncio.to_thread(
                save_setup_config_atomic,
                Path(resolved_config_path),
                testnet=testnet,
                paper_trading=paper_trading,
                armed_for_live_orders=False,
            )

        if on_restart_requested is not None:
            try:
                asyncio.get_running_loop().call_later(0.5, on_restart_requested)
            except RuntimeError:
                pass

        return {
            "status": "saved",
            "boot_id": boot_id,
            "restarting": bool(on_restart_requested),
            "mode": mode,
        }

    @app.get("/api/v1/audit-orders")
    async def audit_orders_endpoint(
        limit: int = 100,
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if db is None:
            return {"orders": []}
        orders = await asyncio.to_thread(
            db.get_recent_trade_audit,
            limit=max(1, min(int(limit), 1000)),
        )
        return {"orders": orders}


    allowed_intervals = set(_BACKTEST_INTERVAL_MS.keys())

    @app.post("/api/v1/backtest/run")
    async def backtest_run_endpoint(
        payload: dict[str, Any] = Body(...),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if backtest_lock.locked():
            raise HTTPException(status_code=409, detail="Another backtest is already running")
        async with backtest_lock:
            return await _run_backtest_impl(payload)

    async def _load_backtest_inputs(payload: dict[str, Any]) -> dict[str, Any]:
        from contextlib import closing
        from core.history_store import HistoricalKlineStore
        from scripts.backtest import interval_to_ms
        from strategy.scanner import get_effective_strategy

        default_sym = config.exchange.symbols[0] if config.exchange.symbols else "BTCUSDT"
        symbol = str(payload.get("symbol") or default_sym).strip().upper()
        interval = str(payload.get("interval") or config.strategy.kline_interval or "1m").strip()
        raw_detail = payload.get("timeframe_detail")
        timeframe_detail = str(raw_detail).strip() if raw_detail is not None and str(raw_detail).strip() else None
        use_cache = bool(payload.get("use_cache", False))
        raw_days = payload.get("days", 30)
        raw_limit = payload.get("limit", 200)
        if raw_limit is None:
            raw_limit = 200
        if use_cache:
            if isinstance(raw_days, bool) or not isinstance(raw_days, int) or not 1 <= raw_days <= 365:
                raise HTTPException(status_code=400, detail="days must be an integer between 1 and 365")
            if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not 1 <= raw_limit <= 20000:
                raise HTTPException(status_code=400, detail="limit must be an integer between 1 and 20000 when use_cache=true")
        else:
            if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not 1 <= raw_limit <= 1000:
                raise HTTPException(status_code=400, detail="limit must be an integer between 1 and 1000")
        limit = raw_limit
        if not _is_allowed_symbol(symbol):
            raise HTTPException(status_code=400, detail=f"Symbol '{symbol}' is not in configured symbols")
        if interval not in allowed_intervals:
            raise HTTPException(status_code=400, detail=f"Unsupported interval '{interval}'")

        max_detail_candles = 5000 if not use_cache else 20000
        if timeframe_detail is not None:
            if timeframe_detail not in allowed_intervals:
                raise HTTPException(status_code=400, detail=f"Unsupported timeframe_detail '{timeframe_detail}'")
            try:
                main_ms = interval_to_ms(interval)
                detail_ms = interval_to_ms(timeframe_detail)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if detail_ms >= main_ms:
                raise HTTPException(
                    status_code=400,
                    detail=f"timeframe_detail '{timeframe_detail}' must be smaller than interval '{interval}'",
                )
            est_detail_count = limit * (main_ms // detail_ms)
            if not use_cache and est_detail_count > max_detail_candles:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Requested detail range ({est_detail_count} bars) exceeds API cap "
                        f"({max_detail_candles}); reduce limit or choose a larger timeframe_detail"
                    ),
                )

        eff_strat = get_effective_strategy(config.strategy, symbol)
        mtf_enabled = bool(getattr(eff_strat, "enable_mtf_regime", False))
        mtf_iv = str(getattr(eff_strat, "mtf_kline_interval", "15m") or "15m").strip()
        need_htf = (mtf_enabled or bool(payload.get("include_htf", False))) and mtf_iv != interval
        htf_candles: list[dict[str, Any]] | None = None
        detail_candles: list[dict[str, Any]] | None = None

        if use_cache:
            def _load_from_cache() -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
                end_ms = int(time.time() * 1000)
                start_ms = end_ms - int(raw_days) * 86_400_000
                with closing(HistoricalKlineStore("data/market_history.db")) as store:
                    c_list = store.load_klines(symbol, interval, start_ms=start_ms, end_ms=end_ms)
                    if not c_list:
                        c_list = store.load_klines(symbol, interval, limit=limit)
                    elif limit and len(c_list) > limit and "limit" in payload:
                        c_list = c_list[-limit:]
                    d_list: list[dict[str, Any]] | None = None
                    h_list: list[dict[str, Any]] | None = None
                    if timeframe_detail is not None and c_list:
                        m_ms = interval_to_ms(interval)
                        d_list = store.load_klines(
                            symbol,
                            timeframe_detail,
                            start_ms=int(c_list[0]["open_time"]),
                            end_ms=int(c_list[-1]["open_time"]) + m_ms,
                        )
                    if need_htf and c_list:
                        h_ms = interval_to_ms(mtf_iv)
                        warm_ms = max(2, int(getattr(eff_strat, "mtf_ema_period", 50))) * h_ms
                        h_list = store.load_klines(
                            symbol,
                            mtf_iv,
                            start_ms=int(c_list[0]["open_time"]) - warm_ms,
                            end_ms=int(c_list[-1]["open_time"]) + h_ms,
                        ) or None
                return c_list, d_list, h_list

            candles, detail_candles, htf_candles = await asyncio.to_thread(_load_from_cache)
            if not candles:
                raise HTTPException(
                    status_code=404,
                    detail=f"No local cached klines found for {symbol} ({interval}); run `main.py download-data` first.",
                )
        else:
            bt_rest_client = rest_client or (getattr(executor, "rest_client", None) if executor is not None else None)
            if bt_rest_client is None or not hasattr(bt_rest_client, "get_klines"):
                raise HTTPException(status_code=503, detail="REST client not available for klines")

            try:
                raw_klines = await asyncio.to_thread(bt_rest_client.get_klines, symbol, interval, limit)
            except Exception as exc:
                logger.warning("Backtest kline fetch failed for %s (%s): %s", symbol, interval, exc)
                raise HTTPException(status_code=502, detail="Failed to fetch historical klines from exchange") from exc
            candles = _normalize_klines(raw_klines or [])
            for c in candles:
                if "open_time" not in c and "time" in c:
                    c["open_time"] = int(c["time"]) * 1000

            if timeframe_detail is not None and candles:
                main_ms = interval_to_ms(interval)
                start_ms = int(candles[0]["open_time"])
                end_ms = int(candles[-1]["open_time"]) + main_ms

                def _fetch_detail_klines() -> list[dict[str, Any]]:
                    collected: list[dict[str, Any]] = []
                    cur = start_ms
                    for _ in range(5):
                        if cur >= end_ms or len(collected) >= max_detail_candles:
                            break
                        try:
                            batch_raw = bt_rest_client.get_klines(
                                symbol,
                                timeframe_detail,
                                1000,
                                start_time=cur,
                                end_time=end_ms,
                            )
                        except TypeError:
                            batch_raw = bt_rest_client.get_klines(symbol, timeframe_detail, 1000)
                            batch_norm = _normalize_klines(batch_raw or [])
                            for item in batch_norm:
                                if "open_time" not in item and "time" in item:
                                    item["open_time"] = int(item["time"]) * 1000
                            return [c for c in batch_norm if start_ms <= int(c["open_time"]) < end_ms]
                        batch_norm = _normalize_klines(batch_raw or [])
                        if not batch_norm:
                            break
                        for item in batch_norm:
                            if "open_time" not in item and "time" in item:
                                item["open_time"] = int(item["time"]) * 1000
                        collected.extend(batch_norm)
                        last_open = int(batch_norm[-1]["open_time"])
                        if last_open < cur or len(batch_norm) < 1000:
                            break
                        cur = last_open + 1
                    return [c for c in collected if start_ms <= int(c["open_time"]) < end_ms]

                try:
                    detail_candles = await asyncio.to_thread(_fetch_detail_klines)
                except Exception as exc:
                    logger.warning("Backtest detail kline fetch failed for %s (%s): %s", symbol, timeframe_detail, exc)
                    raise HTTPException(status_code=502, detail="Failed to fetch detail klines from exchange") from exc

            if need_htf and candles and (len(candles) >= 20 or bool(payload.get("include_htf", False))):
                try:
                    main_ms_span = interval_to_ms(interval)
                    htf_ms_span = interval_to_ms(mtf_iv)
                    span_ms = max(
                        0,
                        (int(candles[-1]["open_time"]) + main_ms_span) - int(candles[0]["open_time"]),
                    )
                    bars_needed = (span_ms // max(1, htf_ms_span)) + 2
                    warmup_htf = (
                        max(2, int(getattr(eff_strat, "mtf_ema_period", 50)))
                        + max(2, int(getattr(eff_strat, "mtf_slope_bars", 2)))
                        + 10
                    )
                    htf_limit = min(1000, max(60, bars_needed + warmup_htf))
                    raw_htf = await asyncio.to_thread(bt_rest_client.get_klines, symbol, mtf_iv, htf_limit)
                    norm_htf = _normalize_klines(raw_htf or [])
                    for item in norm_htf:
                        if "open_time" not in item and "time" in item:
                            item["open_time"] = int(item["time"]) * 1000
                    htf_candles = norm_htf or None
                except Exception as exc:
                    logger.debug("Optional HTF kline fetch skipped for %s (%s): %s", symbol, mtf_iv, exc)

        raw_fee_rate = _finite("fee_rate", payload.get("fee_rate"))
        raw_fee_pct = _finite("fee_rate_pct", payload.get("fee_rate_pct"))
        if raw_fee_rate is not None and not (0.0 <= raw_fee_rate <= 0.1):
            raise HTTPException(status_code=400, detail="fee_rate must be between 0 and 0.1")
        if raw_fee_pct is not None and not (0.0 <= raw_fee_pct <= 10.0):
            raise HTTPException(status_code=400, detail="fee_rate_pct must be between 0 and 10")
        raw_slip = _finite("slippage_bps", payload.get("slippage_bps"))
        if raw_slip is not None and not (0.0 <= raw_slip <= 1000.0):
            raise HTTPException(status_code=400, detail="slippage_bps must be between 0 and 1000")

        return {
            "symbol": symbol,
            "interval": interval,
            "timeframe_detail": timeframe_detail,
            "use_cache": use_cache,
            "candles": candles,
            "detail_candles": detail_candles,
            "htf_candles": htf_candles,
            "raw_fee_rate": raw_fee_rate,
            "raw_fee_pct": raw_fee_pct,
            "raw_slip": raw_slip,
            "simulate_limit_entry": bool(payload.get("simulate_limit_entry", False)),
        }

    def _build_run_backtest_kwargs(
        loaded: dict[str, Any], cfg_obj: AppConfig, run_backtest_fn: Any
    ) -> dict[str, Any]:
        import inspect
        from decimal import Decimal

        sig = inspect.signature(run_backtest_fn)
        accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        bt_kwargs: dict[str, Any] = {}
        if accepts_kw or "symbol" in sig.parameters:
            bt_kwargs["symbol"] = loaded["symbol"]
        if accepts_kw or "simulate_grid_tp" in sig.parameters:
            bt_kwargs["simulate_grid_tp"] = bool(
                getattr(getattr(cfg_obj, "risk", None), "grid_tp_enabled", False)
            )
        if (accepts_kw or "htf_candles" in sig.parameters) and loaded["htf_candles"] is not None:
            bt_kwargs["htf_candles"] = loaded["htf_candles"]
        if (accepts_kw or "simulate_limit_entry" in sig.parameters) and loaded["simulate_limit_entry"]:
            bt_kwargs["simulate_limit_entry"] = True
        if loaded["raw_fee_rate"] is not None:
            bt_kwargs["fee_rate"] = Decimal(str(loaded["raw_fee_rate"]))
        elif loaded["raw_fee_pct"] is not None:
            bt_kwargs["fee_rate"] = Decimal(str(loaded["raw_fee_pct"])) / Decimal("100")
        if loaded["raw_slip"] is not None:
            bt_kwargs["slippage_bps"] = Decimal(str(loaded["raw_slip"]))
        if loaded["detail_candles"] is not None:
            bt_kwargs["detail_candles"] = loaded["detail_candles"]
        return bt_kwargs

    async def _run_backtest_impl(payload: dict[str, Any]) -> dict[str, Any]:
        from decimal import Decimal
        from scripts.backtest import run_backtest

        loaded = await _load_backtest_inputs(payload)
        symbol = loaded["symbol"]
        interval = loaded["interval"]
        timeframe_detail = loaded["timeframe_detail"]
        candles = loaded["candles"]
        detail_candles = loaded["detail_candles"]
        bt_kwargs = _build_run_backtest_kwargs(loaded, config, run_backtest)

        raw_res = await asyncio.to_thread(run_backtest, candles, config, **bt_kwargs)
        clean_res = {
            k: float(v) if isinstance(v, Decimal) else v
            for k, v in raw_res.items()
            if k != "trade_returns"
        }
        response_payload: dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "candles": len(candles),
            "use_cache": loaded["use_cache"],
            "result": clean_res,
        }
        if timeframe_detail is not None:
            response_payload["timeframe_detail"] = timeframe_detail
            response_payload["detail_candles"] = len(detail_candles or [])
        return response_payload

    @app.post("/api/v1/backtest/validate")
    async def backtest_validate_endpoint(
        payload: dict[str, Any] = Body(...),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if backtest_lock.locked():
            raise HTTPException(status_code=409, detail="Another backtest is already running")
        async with backtest_lock:
            from decimal import Decimal
            from core.history_store import interval_to_ms
            from strategy.validation import evaluate_validation_gate, run_walk_forward_optimization

            raw_windows = payload.get("n_windows", 4)
            raw_mc = payload.get("monte_carlo_runs", 500)
            raw_embargo_bars = payload.get("embargo_bars", 0)
            raw_dsr_trials = payload.get("dsr_num_trials", None)
            raw_objective = payload.get("objective", "calmar")
            if isinstance(raw_windows, bool) or not isinstance(raw_windows, int) or not 2 <= raw_windows <= 12:
                raise HTTPException(status_code=400, detail="n_windows must be an integer between 2 and 12")
            if isinstance(raw_mc, bool) or not isinstance(raw_mc, int) or not 50 <= raw_mc <= 5000:
                raise HTTPException(status_code=400, detail="monte_carlo_runs must be an integer between 50 and 5000")
            if (
                isinstance(raw_embargo_bars, bool)
                or not isinstance(raw_embargo_bars, int)
                or not 0 <= raw_embargo_bars <= 500
            ):
                raise HTTPException(status_code=400, detail="embargo_bars must be an integer between 0 and 500")
            if raw_dsr_trials is not None and (
                isinstance(raw_dsr_trials, bool)
                or not isinstance(raw_dsr_trials, int)
                or not 1 <= raw_dsr_trials <= 100000
            ):
                raise HTTPException(status_code=400, detail="dsr_num_trials must be an integer between 1 and 100000")
            if not isinstance(raw_objective, str) or raw_objective not in {"calmar", "sharpe", "net_pnl"}:
                raise HTTPException(status_code=400, detail="objective must be one of: calmar, sharpe, net_pnl")

            loaded = await _load_backtest_inputs(payload)
            fee_dec = None
            if loaded["raw_fee_rate"] is not None:
                fee_dec = Decimal(str(loaded["raw_fee_rate"]))
            elif loaded["raw_fee_pct"] is not None:
                fee_dec = Decimal(str(loaded["raw_fee_pct"])) / Decimal("100")
            slip_dec = Decimal(str(loaded["raw_slip"] if loaded["raw_slip"] is not None else 0.0))
            embargo_ms = raw_embargo_bars * interval_to_ms(loaded["interval"]) if raw_embargo_bars > 0 else 0

            wfo_res = await asyncio.to_thread(
                run_walk_forward_optimization,
                loaded["candles"],
                config,
                n_windows=raw_windows,
                objective=raw_objective,
                symbol=loaded["symbol"],
                htf_candles=loaded["htf_candles"],
                detail_candles=loaded["detail_candles"],
                fee_rate=fee_dec,
                slippage_bps=slip_dec,
                simulate_grid_tp=bool(getattr(getattr(config, "risk", None), "grid_tp_enabled", False)),
                simulate_limit_entry=loaded["simulate_limit_entry"],
                monte_carlo_runs=raw_mc,
                dsr_num_trials=raw_dsr_trials,
                embargo_ms=embargo_ms,
            )
            return {
                "symbol": loaded["symbol"],
                "interval": loaded["interval"],
                "candles": len(loaded["candles"]),
                "use_cache": loaded["use_cache"],
                **wfo_res,
                "validation_gate": evaluate_validation_gate(wfo_res),
            }

    @app.get("/api/v1/risk/locks")
    async def list_risk_locks_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        rm = getattr(executor, "risk_manager", None) if executor is not None else None
        if rm is not None and callable(getattr(rm, "get_active_pair_locks", None)):
            return {"locks": await asyncio.to_thread(rm.get_active_pair_locks)}
        if db is not None and callable(getattr(db, "get_active_pair_locks", None)):
            return {"locks": await asyncio.to_thread(db.get_active_pair_locks)}
        return {"locks": []}

    @app.post("/api/v1/risk/locks")
    async def create_risk_lock_endpoint(
        payload: dict[str, Any] = Body(...),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        rm = getattr(executor, "risk_manager", None) if executor is not None else None
        if rm is None or not callable(getattr(rm, "lock_pair", None)):
            raise HTTPException(status_code=503, detail="Risk manager unavailable")
        symbol = str(payload.get("symbol", "")).strip().upper()
        if not symbol or not _PAIR_LOCK_RE.fullmatch(symbol):
            raise HTTPException(status_code=400, detail="symbol must be a valid pair or '*'")
        minutes = _finite("minutes", payload.get("minutes", 60))
        if minutes is None or minutes <= 0 or minutes > 10080:
            raise HTTPException(status_code=400, detail="minutes must be between 0 and 10080")
        reason = str(payload.get("reason") or "manual_ui").strip()[:120]
        entry = await asyncio.to_thread(rm.lock_pair, symbol, minutes, reason=reason)
        _invalidate_ws_cache()
        return {"status": "locked", "lock": entry}

    @app.delete("/api/v1/risk/locks/{symbol}")
    async def delete_risk_lock_endpoint(
        symbol: str,
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        rm = getattr(executor, "risk_manager", None) if executor is not None else None
        if rm is None or not callable(getattr(rm, "unlock_pair", None)):
            raise HTTPException(status_code=503, detail="Risk manager unavailable")
        clean_sym = "*" if symbol.strip() in ("*", "_all", "ALL") else symbol.strip().upper()
        if not _PAIR_LOCK_RE.fullmatch(clean_sym):
            raise HTTPException(status_code=400, detail="Invalid symbol format")
        removed = await asyncio.to_thread(rm.unlock_pair, clean_sym)
        _invalidate_ws_cache()
        return {"status": "unlocked", "symbol": clean_sym, "removed": bool(removed)}

    @app.post("/api/v1/risk/cusum/reset")
    async def reset_cusum_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        rm = getattr(executor, "risk_manager", None) if executor is not None else None
        if rm is None or not callable(getattr(rm, "reset_cusum", None)):
            raise HTTPException(status_code=503, detail="Risk manager unavailable")
        cusum_status = await asyncio.to_thread(rm.reset_cusum)
        _invalidate_ws_cache(priority=True)
        if hasattr(state, "add_log"):
            state.add_log("INFO", "CUSUM alpha-decay drift monitor reset via API")
        return {"status": "reset", "cusum": cusum_status}

    @app.post("/api/v1/reconcile")
    async def manual_reconcile_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        if executor is None:
            raise HTTPException(status_code=503, detail="Executor unavailable")
        orders_res = (
            await asyncio.to_thread(executor.reconcile_open_orders)
            if callable(getattr(executor, "reconcile_open_orders", None))
            else {}
        )
        pos_res = (
            await asyncio.to_thread(executor.reconcile_positions_with_exchange)
            if callable(getattr(executor, "reconcile_positions_with_exchange", None))
            else {}
        )
        _invalidate_ws_cache()
        return {"status": "ok", "orders": orders_res, "positions": pos_res}

    @app.get("/api/v1/system/readiness")
    async def system_readiness_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        rc = rest_client or (getattr(executor, "rest_client", None) if executor is not None else None)
        return await asyncio.to_thread(
            evaluate_production_readiness,
            config=config,
            state=state,
            db=db,
            executor=executor,
            rest_client=rc,
        )

    @app.get("/api/v1/system/backups")
    async def list_backups_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        if db is None or not callable(getattr(db, "list_backups", None)):
            return {"backups": []}
        backups = await asyncio.to_thread(db.list_backups)
        return {"backups": backups}

    @app.post("/api/v1/system/backups")
    async def create_backup_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        if db is None or not callable(getattr(db, "create_backup", None)):
            raise HTTPException(status_code=503, detail="Database backup unsupported")
        info = await asyncio.to_thread(db.create_backup)
        _invalidate_ws_cache()
        return {"status": "ok", "backup": info}

    @app.get("/api/v1/system/hardening")
    async def system_hardening_endpoint(_token: str = Depends(require_auth)) -> dict[str, Any]:
        rc = rest_client or (getattr(executor, "rest_client", None) if executor is not None else None)
        weight_snap = (
            rc.rate_limiter.snapshot()
            if rc is not None and callable(getattr(getattr(rc, "rate_limiter", None), "snapshot", None))
            else {"used_weight_1m": 0, "max_weight_1m": 1200, "weight_pct": 0.0}
        )
        order_snap = (
            rc.order_tracker.snapshot()
            if rc is not None and callable(getattr(getattr(rc, "order_tracker", None), "snapshot", None))
            else {"order_count_10s": 0, "max_orders_10s": 100, "order_count_1m": 0, "max_orders_1m": 1200}
        )
        filters_summary: list[dict[str, Any]] = []
        filters_cached_count = 0
        flt_cache = getattr(executor, "filters", None) if executor is not None else None
        if flt_cache is not None and hasattr(flt_cache, "_filters"):
            active_syms = {str(s).upper() for s in (getattr(getattr(config, "exchange", None), "symbols", []) or [])}
            if hasattr(state, "get_monitored_symbols"):
                active_syms.update(str(s).upper() for s in (state.get_monitored_symbols() or []))
            if hasattr(state, "get_positions"):
                active_syms.update(str(p.get("symbol", "")).upper() for p in (state.get_positions() or []) if p.get("symbol"))
            flt_lock = getattr(flt_cache, "_lock", None)
            with (flt_lock if flt_lock is not None else nullcontext()):
                filters_cached_count = len(flt_cache._filters)
                selected = (
                    [(sym, flt_cache._filters[sym]) for sym in sorted(active_syms) if sym in flt_cache._filters]
                    if active_syms
                    else []
                )
                if not selected:
                    selected = sorted(flt_cache._filters.items())[:30]
                for sym, flt in selected:
                    filters_summary.append(
                        {
                            "symbol": sym,
                            "tick_size": str(flt.tick_size),
                            "step_size": str(flt.step_size),
                            "min_qty": str(flt.min_qty),
                            "min_notional": str(flt.min_notional),
                        }
                    )
        storage = (
            await asyncio.to_thread(db.get_storage_health)
            if db is not None and callable(getattr(db, "get_storage_health", None))
            else {"status": "ok", "total_mb": 0.0, "last_write_ms": 0.0, "avg_write_ms": 0.0, "max_write_ms": 0.0}
        )
        return {
            "weight": weight_snap,
            "order_counts": order_snap,
            "filters": filters_summary,
            "filters_cached_count": filters_cached_count,
            "storage_health": storage,
        }

    @app.post("/api/v1/backtest/compare")
    async def backtest_compare_endpoint(
        payload: dict[str, Any] = Body(...),
        _token: str = Depends(require_auth),
    ) -> dict[str, Any]:
        if backtest_lock.locked():
            raise HTTPException(status_code=409, detail="Another backtest is already running")
        from decimal import Decimal
        from scripts.backtest import run_backtest

        use_cache = bool(payload.get("use_cache", False))
        raw_limit = payload.get("limit", 500)
        if raw_limit is None:
            raw_limit = 500
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise HTTPException(status_code=400, detail="limit must be an integer")
        limit = raw_limit
        if not use_cache and not (50 <= limit <= 1000):
            raise HTTPException(status_code=400, detail="limit must be between 50 and 1000")

        async with backtest_lock:
            loaded = await _load_backtest_inputs({**payload, "limit": limit, "include_htf": True})
            candles = loaded["candles"]
            symbol = loaded["symbol"]
            interval = loaded["interval"]

            presets = [
                (
                    "Volatility Breakout",
                    "Short-window upward momentum breakout with volume confirmation and moderate RSI cap",
                    {
                        "gain_threshold_pct": 0.3,
                        "anti_chase_max_atr_dist": 2.5,
                        "min_volume_multiplier": 1.5,
                        "enable_mtf_regime": False,
                        "max_rsi": 75.0,
                    },
                ),
                (
                    "EMA Trend Rider",
                    "Higher-timeframe EMA uptrend continuation breakout with wide ATR allowance",
                    {
                        "gain_threshold_pct": 0.15,
                        "anti_chase_max_atr_dist": 3.5,
                        "min_volume_multiplier": 1.1,
                        "enable_mtf_regime": True,
                        "max_rsi": 82.0,
                    },
                ),
                (
                    "Low-RSI Breakout",
                    "Early upward momentum breakout filtered to non-overbought RSI <= 55",
                    {
                        "gain_threshold_pct": 1.0,
                        "anti_chase_max_atr_dist": 1.5,
                        "min_volume_multiplier": 1.2,
                        "enable_mtf_regime": False,
                        "max_rsi": 55.0,
                    },
                ),
            ]
            comparisons: list[dict[str, Any]] = []
            sym_upper = str(symbol).strip().upper()
            for name, description, st_patch in presets:
                cfg_clone = copy.deepcopy(config)
                cfg_clone.strategy.symbol_overrides = {
                    k: v
                    for k, v in (cfg_clone.strategy.symbol_overrides or {}).items()
                    if str(k).strip().upper() != sym_upper
                }
                for k, v in st_patch.items():
                    if hasattr(cfg_clone.strategy, k):
                        setattr(cfg_clone.strategy, k, v)
                cmp_kwargs = _build_run_backtest_kwargs(loaded, cfg_clone, run_backtest)
                raw_res = await asyncio.to_thread(run_backtest, candles, cfg_clone, **cmp_kwargs)
                clean_res = {
                    k: float(v) if isinstance(v, Decimal) else v
                    for k, v in raw_res.items()
                    if k not in ("trades", "equity_curve", "trade_returns")
                }
                comparisons.append(
                    {
                        "preset": name,
                        "description": description,
                        "params": st_patch,
                        "metrics": clean_res,
                    }
                )

            def _cmp_sort_key(item: dict[str, Any]) -> tuple[float, float]:
                m = item["metrics"]
                net = float(m.get("net_pnl", 0.0) or 0.0)
                pf = m.get("profit_factor")
                pf_val = (float("inf") if net > 0.0 else 0.0) if pf is None else float(pf or 0.0)
                return (net, pf_val)

            comparisons.sort(key=_cmp_sort_key, reverse=True)
            out_cmp: dict[str, Any] = {
                "symbol": symbol,
                "interval": interval,
                "candles": len(candles),
                "use_cache": loaded["use_cache"],
                "comparisons": comparisons,
            }
            if loaded["timeframe_detail"] is not None:
                out_cmp["timeframe_detail"] = loaded["timeframe_detail"]
                out_cmp["detail_candles"] = len(loaded["detail_candles"] or [])
            return out_cmp

    def _build_delta_base_snapshot() -> tuple[dict[str, Any], dict[str, Any]]:
        if isinstance(state, SystemState):
            payload, state_cursor = state.snapshot_readonly()
            payload = _attach_server_meta(payload, include_screener=False)
        else:
            payload = _build_status_payload(readonly=False)
            state_cursor = {}
        payload["frame"] = "full"
        client_meta = {
            "state_cursor": state_cursor,
            "config_version": payload.get("config_version", 1),
            "symbols": list(payload.get("symbols") or []),
            "trading_mode": payload.get("trading_mode"),
            "execution_backend": payload.get("execution_backend"),
            "setup_required": payload.get("setup_required"),
            "has_credentials": payload.get("has_credentials"),
            "paper_trading": payload.get("paper_trading"),
            "armed_for_live_orders": payload.get("armed_for_live_orders"),
            "risk_guards_json": _fast_json_dumps(payload.get("risk_guards")),
            "ws_exec_json": _fast_json_dumps(payload.get("ws_execution")),
            "sys_res_json": _fast_json_dumps(payload.get("system_resources")),
        }
        return payload, client_meta

    def _build_server_delta(client_meta: dict[str, Any]) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
        if not isinstance(state, SystemState):
            return _build_status_payload(readonly=False), client_meta

        state_delta, next_cursor = state.build_delta(client_meta["state_cursor"])
        delta: dict[str, Any] = dict(state_delta) if state_delta is not None else {}
        server_meta = _compute_runtime_meta()
        next_meta = dict(client_meta)
        next_meta["state_cursor"] = next_cursor

        for scalar_key in (
            "symbols",
            "trading_mode",
            "execution_backend",
            "setup_required",
            "has_credentials",
            "paper_trading",
            "armed_for_live_orders",
        ):
            if server_meta[scalar_key] != client_meta.get(scalar_key):
                delta[scalar_key] = server_meta[scalar_key]
                next_meta[scalar_key] = server_meta[scalar_key]

        if server_meta["config_version"] != client_meta.get("config_version"):
            delta["config_version"] = server_meta["config_version"]
            delta["kline_interval"] = server_meta["kline_interval"]
            delta["config"] = _sanitized_config_payload()
            next_meta["config_version"] = server_meta["config_version"]

        for field_name, cache_key in (
            ("risk_guards", "risk_guards_json"),
            ("ws_execution", "ws_exec_json"),
            ("system_resources", "sys_res_json"),
        ):
            encoded = _fast_json_dumps(server_meta[field_name])
            if encoded != client_meta.get(cache_key):
                if server_meta[field_name] is not None:
                    delta[field_name] = server_meta[field_name]
                next_meta[cache_key] = encoded

        if not delta:
            return None, next_meta

        now = time.time()
        delta["frame"] = "delta"
        delta.setdefault("timestamp", now)
        delta.setdefault("uptime_seconds", max(0.0, now - state.started_at))
        return delta, next_meta

    @app.websocket("/ws/stream")
    async def ws_stream(websocket: WebSocket) -> None:
        nonlocal active_ws_clients, ws_hub_loop
        client_ip = websocket.client.host if websocket.client else "unknown"
        origin = websocket.headers.get("origin")
        if origin:
            host_hdr = (websocket.headers.get("host") or "").strip().lower()
            parsed_origin = urllib.parse.urlparse(origin)
            origin_host = parsed_origin.netloc.lower()
            if not origin_host or not host_hdr or origin_host != host_hdr:
                await websocket.close(code=1008)
                return
        limited, _ = auth_limiter.is_limited(client_ip)
        if limited:
            await websocket.close(code=1013, reason="Rate limited")
            return
        if active_ws_clients >= max_ws_clients:
            await websocket.close(code=1013)
            return

        active_ws_clients += 1
        wake_event = asyncio.Event()
        ws_waiters.add(wake_event)
        try:
            ws_hub_loop = asyncio.get_running_loop()
            await websocket.accept()
            try:
                auth_msg = await asyncio.wait_for(websocket.receive_json(), timeout=3.0)
            except Exception:
                auth_limiter.record_failure(client_ip)
                try:
                    await websocket.close(code=1008)
                except Exception:
                    pass
                return
            if (
                not isinstance(auth_msg, dict)
                or auth_msg.get("type") != "auth"
                or not verify_token_value(auth_msg.get("token"), config.bot_admin_token)
            ):
                auth_limiter.record_failure(client_ip)
                try:
                    await websocket.close(code=1008)
                except Exception:
                    pass
                return
            auth_limiter.reset(client_ip)

            delta_mode = (
                str(auth_msg.get("mode") or "full").strip().lower() == "delta"
                and isinstance(state, SystemState)
            )
            push_interval = float(config.server.ws_push_interval_seconds or 0.25)
            payload_ttl = push_interval * 0.8
            heartbeat_interval = max(2.0, push_interval * 4.0)
            send_lock = asyncio.Lock()

            async def _safe_ws_send(text: str) -> None:
                async with send_lock:
                    await asyncio.wait_for(websocket.send_text(text), timeout=2.0)

            async def _ws_ping_reader() -> None:
                last_pong_at = 0.0
                try:
                    while True:
                        raw_msg = await websocket.receive_text()
                        if len(raw_msg) > 8192:
                            await websocket.close(code=1009)
                            return
                        try:
                            msg = json.loads(raw_msg)
                        except Exception:
                            continue
                        if isinstance(msg, dict) and msg.get("type") == "ping":
                            now_mono = time.monotonic()
                            if (now_mono - last_pong_at) < 0.2:
                                continue
                            last_pong_at = now_mono
                            pong_payload = {
                                "type": "pong",
                                "client_sent_at": msg.get("client_sent_at"),
                                "server_time": time.time(),
                                "stream_metrics": throughput_tracker.snapshot(ws_stale=_get_ws_stale()),
                            }
                            await _safe_ws_send(_fast_json_dumps(pong_payload))
                except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError):
                    return
                except Exception:
                    return
                finally:
                    wake_event.set()

            reader_task = asyncio.create_task(_ws_ping_reader())
            try:
                if delta_mode:
                    wake_event.clear()
                    base_payload, client_meta = _build_delta_base_snapshot()
                    await _safe_ws_send(_fast_json_dumps(base_payload))
                    throughput_tracker.record()
                    last_sent_mono = time.monotonic()
                    last_prio_seq = ws_priority_seq
                    while True:
                        if reader_task.done():
                            break
                        try:
                            await asyncio.wait_for(wake_event.wait(), timeout=heartbeat_interval)
                        except asyncio.TimeoutError:
                            pass
                        if reader_task.done():
                            break
                        now_mono = time.monotonic()
                        is_priority = ws_priority_seq != last_prio_seq
                        elapsed = now_mono - last_sent_mono
                        if not is_priority and elapsed < push_interval:
                            await asyncio.sleep(push_interval - elapsed)
                        if reader_task.done():
                            break
                        wake_event.clear()
                        last_prio_seq = ws_priority_seq
                        delta_payload, client_meta = _build_server_delta(client_meta)
                        if delta_payload is not None:
                            await _safe_ws_send(_fast_json_dumps(delta_payload))
                            last_sent_mono = time.monotonic()
                        elif (time.monotonic() - last_sent_mono) >= heartbeat_interval:
                            now = time.time()
                            hb = {
                                "frame": "delta",
                                "timestamp": now,
                                "uptime_seconds": max(0.0, now - state.started_at),
                            }
                            await _safe_ws_send(_fast_json_dumps(hb))
                            last_sent_mono = time.monotonic()
                else:
                    while True:
                        if reader_task.done():
                            break
                        wake_event.clear()
                        await _safe_ws_send(_get_ws_status_text(payload_ttl))
                        try:
                            await asyncio.wait_for(wake_event.wait(), timeout=push_interval)
                        except asyncio.TimeoutError:
                            pass
            except asyncio.TimeoutError:
                logger.warning("WebSocket /ws/stream send timed out; closing connection")
                try:
                    await websocket.close(code=1011)
                except Exception:
                    pass
            except WebSocketDisconnect:
                logger.debug("WebSocket client disconnected from /ws/stream")
            except RuntimeError as exc:
                msg = str(exc).lower()
                if "websocket.close" in msg or "response already completed" in msg:
                    logger.debug("WebSocket closed during send: %s", exc)
                else:
                    logger.warning("WebSocket /ws/stream runtime error: %s", exc)
            except Exception as exc:
                logger.warning("WebSocket /ws/stream error: %s", exc)
            finally:
                reader_task.cancel()
                try:
                    await reader_task
                except BaseException:
                    pass
        finally:
            ws_waiters.discard(wake_event)
            active_ws_clients -= 1
            if not ws_waiters:
                ws_hub_loop = None

    return app
