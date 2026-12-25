"""Low-latency WebSocket API execution engine (official binance-sdk-spot) with REST failover."""

from __future__ import annotations

from collections import deque
import logging
import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional, Union

from binance_common.configuration import ConfigurationWebSocketAPI
from binance_common.constants import SPOT_WS_API_PROD_URL, SPOT_WS_API_TESTNET_URL
from binance_sdk_spot.spot import Spot
from binance_sdk_spot.websocket_api.models import (
    OrderCancelReplaceCancelReplaceModeEnum,
    OrderCancelReplaceSideEnum,
    OrderCancelReplaceTimeInForceEnum,
    OrderCancelReplaceTypeEnum,
    OrderPlaceSideEnum,
    OrderPlaceTimeInForceEnum,
    OrderPlaceTypeEnum,
)

from core.async_bridge import LoopThread
from core.error_taxonomy import classify_binance_error
from core.json_fast import USING_ORJSON
from core.rest_client import BinanceRestClient

logger = logging.getLogger(__name__)

_TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})
_EVENT_TYPE_BY_MODEL = {
    "ExecutionReport": "executionReport",
    "OutboundAccountPosition": "outboundAccountPosition",
}


class WsApiError(Exception):
    """Binance error returned over the WS API (carries .code and optional .data)."""

    def __init__(
        self,
        code: Optional[int],
        msg: str,
        data: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(f"code={code} msg={msg}")
        self.code = code
        self.data = data


class WsRateLimitError(RuntimeError):
    """Non-ambiguous fail-fast error raised when local WS rate-limit budget is exhausted."""


def _generate_client_order_id(prefix: str = "bot") -> str:
    """Generate a unique Binance-compliant clientOrderId (<= 36 chars, [a-zA-Z0-9-_])."""
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def _is_valid_order_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _extract_valid_order_response(resp: Any) -> Optional[dict[str, Any]]:
    """Validate that a WS API response contains a real integer orderId."""
    if not isinstance(resp, dict):
        return None
    if _is_valid_order_id(resp.get("orderId")):
        return resp
    result = resp.get("result")
    if isinstance(result, dict) and _is_valid_order_id(result.get("orderId")):
        return result
    return None


def _extract_valid_cancel_replace_response(resp: Any) -> Optional[dict[str, Any]]:
    """Validate that a WS API cancel-replace response carries cancel/new order outcomes."""
    if not isinstance(resp, dict):
        return None
    if "cancelResult" in resp or "newOrderResult" in resp:
        return resp
    result = resp.get("result")
    if isinstance(result, dict) and ("cancelResult" in result or "newOrderResult" in result):
        return result
    return None


class SpeedExecutionEngine:
    """Executes orders over Binance WS API with instant REST fallback and User Data handling."""

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        rest_client: BinanceRestClient,
        state: Any,
        testnet: bool = True,
        on_execution_report: Optional[Callable[[dict], None]] = None,
        private_key_path: str = "",
        recv_window_ms: int = 5000,
    ) -> None:
        self.rest_client = rest_client
        self.state = state
        self.testnet = testnet
        self.recv_window_ms = recv_window_ms
        self._on_execution_report = on_execution_report

        private_key: Optional[Union[bytes, str]] = None
        if private_key_path:
            key_path = Path(private_key_path)
            private_key = key_path.read_bytes() if key_path.is_file() else private_key_path
        cfg = ConfigurationWebSocketAPI(
            api_key=api_key,
            api_secret=None if private_key else (api_secret or None),
            private_key=private_key,
            stream_url=SPOT_WS_API_TESTNET_URL if testnet else SPOT_WS_API_PROD_URL,
        )
        self._cfg = cfg
        self.client: Optional[Spot] = None
        self._loop: Optional[LoopThread] = None
        self._started = False
        self._closed = False
        self._stale_seconds = 20.0
        self._user_stream_started_at: Optional[float] = None
        self._last_user_event_ts: Optional[float] = None
        self._last_heartbeat_ts: Optional[float] = None
        self._lifecycle_lock = threading.RLock()
        self._metrics_lock = threading.Lock()
        self._latencies_ms: deque[float] = deque(maxlen=50)
        self._ws_orders_ok: int = 0
        self._rest_failovers: int = 0
        self._last_order_latency_ms: Optional[float] = None
        self._dispatch_queue: Optional[queue.Queue[Optional[dict[str, Any]]]] = None
        self._dispatch_thread: Optional[threading.Thread] = None
        self._dispatch_lock = threading.Lock()

    def _ensure_dispatch_worker(self) -> queue.Queue[Optional[dict[str, Any]]]:
        with self._dispatch_lock:
            if (
                self._dispatch_queue is None
                or self._dispatch_thread is None
                or not self._dispatch_thread.is_alive()
            ):
                q: queue.Queue[Optional[dict[str, Any]]] = queue.Queue()

                def _worker(work_q: queue.Queue[Optional[dict[str, Any]]]) -> None:
                    while True:
                        payload = work_q.get()
                        if payload is None:
                            work_q.task_done()
                            break
                        try:
                            cb = self._on_execution_report
                            if cb is not None:
                                cb(payload)
                        except Exception as exc:
                            logger.warning("Error in on_execution_report callback: %s", exc)
                        finally:
                            work_q.task_done()

                t = threading.Thread(
                    target=_worker,
                    args=(q,),
                    name="ws-user-dispatch",
                    daemon=True,
                )
                self._dispatch_queue = q
                self._dispatch_thread = t
                t.start()
            return self._dispatch_queue

    def _stop_dispatch_worker(self) -> None:
        with self._dispatch_lock:
            q = self._dispatch_queue
            t = self._dispatch_thread
            self._dispatch_queue = None
            self._dispatch_thread = None
        if q is not None:
            q.put(None)
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=3.0)

    def _record_ws_success(self, latency_ms: float) -> None:
        with self._metrics_lock:
            self._ws_orders_ok += 1
            self._last_order_latency_ms = round(latency_ms, 2)
            self._latencies_ms.append(latency_ms)

    def _record_rest_failover(self) -> None:
        with self._metrics_lock:
            self._rest_failovers += 1

    def get_metrics(self) -> dict[str, Any]:
        """Return runtime WS execution telemetry (order count, failovers, latency)."""
        with self._metrics_lock:
            avg_ms = (
                round(sum(self._latencies_ms) / len(self._latencies_ms), 2)
                if self._latencies_ms
                else None
            )
            return {
                "ws_started": self._started,
                "ws_closed": self._closed,
                "ws_orders_ok": self._ws_orders_ok,
                "rest_failovers": self._rest_failovers,
                "last_order_latency_ms": self._last_order_latency_ms,
                "avg_order_latency_ms": avg_ms,
                "using_orjson": USING_ORJSON,
                "ws_stale": self.is_user_stream_stale(self._stale_seconds),
            }

    def _observe_ws_rate_limits(self, payload: Any, resp: Any = None) -> None:
        """Feed Binance WS API rateLimits back into the shared WeightGovernor/OrderCountTracker."""
        limits: Any = None
        if isinstance(payload, dict):
            limits = payload.get("rateLimits") or payload.get("rate_limits")
        if limits is None and resp is not None:
            raw_rl = getattr(resp, "rate_limits", None)
            if isinstance(raw_rl, list):
                limits = [
                    item.model_dump(by_alias=True, exclude_none=True)
                    if hasattr(item, "model_dump")
                    else item
                    for item in raw_rl
                ]
        if not isinstance(limits, list) or self.rest_client is None:
            return
        rl = getattr(self.rest_client, "rate_limiter", None)
        ot = getattr(self.rest_client, "order_tracker", None)
        c10s: Optional[int] = None
        c1m: Optional[int] = None
        for item in limits:
            if not isinstance(item, dict):
                continue
            r_type = str(item.get("rateLimitType") or item.get("rate_limit_type") or "").upper()
            interval = str(item.get("interval") or "").upper()
            try:
                interval_num = int(item.get("intervalNum") or item.get("interval_num") or 0)
                raw_count = item.get("count")
                if raw_count is None:
                    continue
                count = int(raw_count)
            except (TypeError, ValueError):
                continue
            if r_type == "REQUEST_WEIGHT" and interval == "MINUTE" and interval_num == 1:
                if rl is not None and callable(getattr(rl, "observe_used_weight", None)):
                    rl.observe_used_weight(count)
            elif r_type == "ORDERS":
                if interval == "SECOND" and interval_num == 10:
                    c10s = count
                elif interval == "MINUTE" and interval_num == 1:
                    c1m = count
        if (c10s is not None or c1m is not None) and ot is not None:
            if callable(getattr(ot, "observe_order_counts", None)):
                ot.observe_order_counts(count_10s=c10s, count_1m=c1m)

    def start(self) -> None:
        with self._lifecycle_lock:
            was_active = self._started
            self._ensure_dispatch_worker()
            loop = LoopThread("ws-api")
            client = Spot(config_ws_api=self._cfg)
            try:
                api = client.websocket_api
                loop.run(api.create_connection(), 15)
                resp = loop.run(api.user_data_stream_subscribe_signature(recv_window=self.recv_window_ms), 15)
                resp.stream.on("message", self._on_user_data)
            except Exception:
                loop.stop()
                if not was_active:
                    self._stop_dispatch_worker()
                raise
            self.client, self._loop = client, loop
            self._closed = False
            api.on_connection("close", lambda *_, c=client: setattr(self, "_closed", True) if self.client is c else None)
            self._started = True
            self._user_stream_started_at = time.monotonic()
            self._last_user_event_ts = None
            self._last_heartbeat_ts = None
            logger.info("Started SpeedExecutionEngine (testnet=%s)", self.testnet)

    def _is_ws_ready(self) -> bool:
        return not self._closed and self._started and self._loop is not None and self.client is not None

    def _ws_data(self, make_coro: Callable[[], Awaitable[Any]]) -> Any:
        """Run an SDK call; raise on any error (WsApiError for Binance rejects, ConnectionError if ambiguous)."""
        if not self._is_ws_ready():
            raise ConnectionError("WS connection closed or unavailable")
        try:
            resp = self._loop.run(make_coro(), 25)
        except ValueError as exc:  # SDK raises this before sending (e.g. no connection)
            raise ConnectionError(str(exc)) from exc
        try:
            data = resp.data()
        except Exception as exc:
            raise ConnectionError(f"unparseable WS response: {exc}") from exc
        if isinstance(data, dict) and "error" in data:
            self._observe_ws_rate_limits(data, resp)
            err = data["error"]
            if isinstance(err, dict) and isinstance(err.get("code"), int):
                err_data = err.get("data") if isinstance(err.get("data"), dict) else None
                raise WsApiError(err["code"], str(err.get("msg", "")), data=err_data)
            raise ConnectionError(f"WS transport error: {err!r}")
        if isinstance(data, str):  # e.g. "Websocket Reconnect"
            raise ConnectionError(f"WS transport: {data}")
        if hasattr(data, "model_dump"):
            data = data.model_dump(by_alias=True, exclude_none=True)
        self._observe_ws_rate_limits(data, resp)
        return data

    @staticmethod
    def _is_ambiguous(exc: Exception) -> bool:
        if isinstance(exc, WsRateLimitError):
            return False
        classified = classify_binance_error(exc)
        duplicate = classified.code == -2010 and "duplicate" in str(exc).lower()
        return classified.phase in ("ambiguous", "accepted") or duplicate

    def _acquire_ws_budget(
        self,
        *,
        weight: int,
        is_order: bool = False,
        priority: Literal["high", "normal"] = "high",
    ) -> None:
        """Reserve shared REST/WS rate-limit weight and order slots before dispatching WS API requests."""
        rc = self.rest_client
        if rc is None:
            return
        rl = getattr(rc, "rate_limiter", None)
        if rl is not None and callable(getattr(rl, "acquire", None)):
            if not rl.acquire(weight=weight, priority=priority):
                raise WsRateLimitError(
                    f"WS rate limit weight budget exhausted (priority={priority}, weight={weight})"
                )
        if is_order:
            ot = getattr(rc, "order_tracker", None)
            if ot is not None and callable(getattr(ot, "acquire", None)):
                if not ot.acquire(count=1):
                    raise WsRateLimitError("WS order count rate limit budget exhausted")

    def _execute_with_failover(
        self,
        action_name: str,
        sym: str,
        client_order_id: str,
        make_coro: Callable[[], Awaitable[Any]],
        rest_call: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        try:
            return self._send_with_failover(action_name, sym, client_order_id, make_coro, rest_call)
        except Exception as exc:
            # Lets the executor look the order up later when its outcome is unknown.
            setattr(exc, "client_order_id", client_order_id)
            raise

    def _send_with_failover(
        self,
        action_name: str,
        sym: str,
        client_order_id: str,
        make_coro: Callable[[], Awaitable[Any]],
        rest_call: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        if not self._is_ws_ready():
            logger.warning("WS engine not ready for %s; failing over to REST", action_name)
            self._record_rest_failover()
            return rest_call()
        t0 = time.perf_counter()
        try:
            self._acquire_ws_budget(weight=1, is_order=True, priority="high")
            resp = self._ws_data(make_coro)
            validated = _extract_valid_order_response(resp)
            if validated is not None:
                self._record_ws_success((time.perf_counter() - t0) * 1000.0)
                return validated
            logger.warning("WS %s returned invalid/missing orderId (%r); probing order before REST", action_name, resp)
            resend_after = None
        except Exception as exc:
            if not self._is_ambiguous(exc):
                raise
            logger.warning("WS %s ambiguous (%s); probing order before REST", action_name, exc)
            is_buy = action_name.startswith(("market_buy", "limit_buy"))
            resend_after = t0 + getattr(self, "recv_window_ms", 0) / 1000.0 if is_buy else None
        self._record_rest_failover()
        try:
            return self._probe_or_rest(sym, client_order_id, rest_call, resend_after)
        except Exception as exc:
            # The request may have reached the exchange, whatever this later error says.
            setattr(exc, "outcome_unknown", True)
            raise

    def _probe_or_rest(self, sym, client_order_id, rest_call, resend_after=None):
        try:
            return self.rest_client.get_order(sym, orig_client_order_id=client_order_id)
        except Exception as probe_exc:
            if classify_binance_error(probe_exc).code != -2013:
                raise
        # A buy sent within recvWindow can still execute, so look again once the window closes.
        remaining = (resend_after or 0.0) - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)
            return self._probe_or_rest(sym, client_order_id, rest_call)
        logger.info("Order %s not found (-2013); sending REST order", client_order_id)
        return rest_call()

    def _place(self, sym: str, side: str, order_type: str, cid: str, **kw: Any) -> Callable[[], Awaitable[Any]]:
        # Strings are passed through untouched (SDK annotates float but serializes str as-is).
        return lambda: self.client.websocket_api.order_place(
            symbol=sym,
            side=OrderPlaceSideEnum(side),
            type=OrderPlaceTypeEnum(order_type),
            new_client_order_id=cid,
            recv_window=self.recv_window_ms,
            **kw,
        )

    def market_buy(
        self,
        symbol: str,
        quote_order_qty: str,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        sym = symbol.upper()
        cid = new_client_order_id or _generate_client_order_id("mb")
        return self._execute_with_failover(
            f"market_buy({sym})",
            sym,
            cid,
            self._place(sym, "BUY", "MARKET", cid, quote_order_qty=quote_order_qty),
            lambda: self.rest_client.new_market_buy(sym, quote_order_qty, new_client_order_id=cid),
        )

    def market_sell(
        self,
        symbol: str,
        quantity: str,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        sym = symbol.upper()
        cid = new_client_order_id or _generate_client_order_id("ms")
        return self._execute_with_failover(
            f"market_sell({sym})",
            sym,
            cid,
            self._place(sym, "SELL", "MARKET", cid, quantity=quantity),
            lambda: self.rest_client.new_market_sell(sym, quantity, new_client_order_id=cid),
        )

    def limit_buy(
        self,
        symbol: str,
        quantity: str,
        price: str,
        time_in_force: str = "GTC",
        post_only: bool = False,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        sym = symbol.upper()
        cid = new_client_order_id or _generate_client_order_id("lb")
        order_type = "LIMIT_MAKER" if post_only else "LIMIT"
        place_kw: dict[str, Any] = {"quantity": quantity, "price": price}
        if not post_only:
            place_kw["time_in_force"] = OrderPlaceTimeInForceEnum(time_in_force.upper())
        return self._execute_with_failover(
            f"limit_buy({sym})",
            sym,
            cid,
            self._place(sym, "BUY", order_type, cid, **place_kw),
            lambda: self.rest_client.new_limit_buy(
                sym,
                quantity,
                price,
                time_in_force=time_in_force,
                post_only=post_only,
                new_client_order_id=cid,
            ),
        )

    def cancel_replace_order(
        self,
        symbol: str,
        cancel_order_id: int,
        side: str,
        order_type: str,
        quantity: str,
        price: str,
        time_in_force: Optional[str] = "GTC",
        stop_price: Optional[str] = None,
        cancel_replace_mode: str = "STOP_ON_FAILURE",
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atomically cancel an existing order and place a replacement via WS API with REST failover."""
        sym = symbol.upper()
        oid = int(cancel_order_id)
        norm_side = side.upper()
        norm_type = order_type.upper()
        cid = new_client_order_id or _generate_client_order_id("cr")

        def _rest_call() -> dict[str, Any]:
            return self.rest_client.cancel_replace_order(
                symbol=sym,
                cancel_order_id=oid,
                side=norm_side,
                order_type=norm_type,
                quantity=quantity,
                price=price,
                time_in_force=time_in_force,
                stop_price=stop_price,
                cancel_replace_mode=cancel_replace_mode,
                new_client_order_id=cid,
            )

        if not self._is_ws_ready():
            logger.warning("WS engine not ready for cancel_replace(%s); failing over to REST", sym)
            self._record_rest_failover()
            return _rest_call()

        ws_kw: dict[str, Any] = {
            "symbol": sym,
            "cancel_replace_mode": OrderCancelReplaceCancelReplaceModeEnum(cancel_replace_mode),
            "side": OrderCancelReplaceSideEnum(norm_side),
            "type": OrderCancelReplaceTypeEnum(norm_type),
            "cancel_order_id": oid,
            "quantity": quantity,
            "price": price,
            "new_client_order_id": cid,
            "recv_window": self.recv_window_ms,
        }
        if norm_type != "LIMIT_MAKER" and time_in_force:
            ws_kw["time_in_force"] = OrderCancelReplaceTimeInForceEnum(time_in_force.upper())
        if stop_price is not None:
            ws_kw["stop_price"] = stop_price

        t0 = time.perf_counter()
        try:
            self._acquire_ws_budget(weight=1, is_order=True, priority="high")
            resp = self._ws_data(lambda: self.client.websocket_api.order_cancel_replace(**ws_kw))
            validated = _extract_valid_cancel_replace_response(resp)
            if validated is not None:
                self._record_ws_success((time.perf_counter() - t0) * 1000.0)
                return validated
            logger.warning(
                "WS cancel_replace(%s) returned invalid response (%r); probing before REST",
                sym,
                resp,
            )
            self._record_rest_failover()
        except Exception as exc:
            if not self._is_ambiguous(exc):
                raise
            logger.warning("WS cancel_replace(%s) ambiguous (%s); probing before REST", sym, exc)
            self._record_rest_failover()

        # Idempotent probe: did the replacement order land?
        try:
            probed_new = self.rest_client.get_order(sym, orig_client_order_id=cid)
            if _extract_valid_order_response(probed_new) is not None:
                cancel_resp: dict[str, Any] = {}
                try:
                    probed_old_after = self.rest_client.get_order(sym, order_id=oid)
                    if isinstance(probed_old_after, dict):
                        cancel_resp = probed_old_after
                except Exception as old_exc:
                    logger.debug(
                        "Best-effort probe of canceled order %s/%s failed after ambiguous cancel_replace: %s",
                        sym,
                        oid,
                        old_exc,
                    )
                return {
                    "cancelResult": "SUCCESS",
                    "newOrderResult": "SUCCESS",
                    "cancelResponse": cancel_resp,
                    "newOrderResponse": probed_new,
                }
        except Exception as probe_exc:
            if classify_binance_error(probe_exc).code != -2013:
                raise

        # Replacement order was not created; check whether the original order is still live.
        probed_old = self.rest_client.get_order(sym, order_id=oid)
        old_status = str(probed_old.get("status", "")).upper()
        if old_status in ("NEW", "PARTIALLY_FILLED"):
            return _rest_call()
        return {
            "cancelResult": "FAILURE",
            "newOrderResult": "NOT_ATTEMPTED",
            "cancelResponse": probed_old,
            "newOrderResponse": {},
        }

    def get_order(
        self,
        symbol: str,
        order_id: Optional[int] = None,
        orig_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Query an order over WS API (order_status) with transparent REST fallback."""
        sym = symbol.upper()
        if self._is_ws_ready():
            ws_kw: dict[str, Any] = {"symbol": sym, "recv_window": self.recv_window_ms}
            if order_id is not None:
                ws_kw["order_id"] = int(order_id)
            if orig_client_order_id:
                ws_kw["orig_client_order_id"] = orig_client_order_id
            try:
                self._acquire_ws_budget(weight=4, is_order=False, priority="normal")
                resp = self._ws_data(lambda: self.client.websocket_api.order_status(**ws_kw))
                validated = _extract_valid_order_response(resp)
                if validated is not None:
                    return validated
            except Exception as exc:
                if not self._is_ambiguous(exc):
                    raise
                logger.warning("WS get_order(%s) ambiguous (%s); falling back to REST", sym, exc)
        return self.rest_client.get_order(
            sym,
            order_id=order_id,
            orig_client_order_id=orig_client_order_id,
        )

    def stop_loss_limit_sell(
        self,
        symbol: str,
        quantity: str,
        stop_price: str,
        price: str,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        sym = symbol.upper()
        cid = new_client_order_id or _generate_client_order_id("sll")
        return self._execute_with_failover(
            f"stop_loss_limit_sell({sym})",
            sym,
            cid,
            self._place(
                sym, "SELL", "STOP_LOSS_LIMIT", cid,
                time_in_force=OrderPlaceTimeInForceEnum.GTC,
                quantity=quantity, stop_price=stop_price, price=price,
            ),
            lambda: self.rest_client.new_stop_loss_limit_sell(sym, quantity, stop_price, price, new_client_order_id=cid),
        )

    def cancel_order(self, symbol: str, order_id: int) -> dict[str, Any]:
        sym = symbol.upper()
        oid = int(order_id)
        if self._is_ws_ready():
            t0 = time.perf_counter()
            try:
                self._acquire_ws_budget(weight=1, is_order=False, priority="high")
                resp = self._ws_data(
                    lambda: self.client.websocket_api.order_cancel(
                        symbol=sym, order_id=oid, recv_window=self.recv_window_ms
                    )
                )
                validated = _extract_valid_order_response(resp)
                if validated is not None:
                    self._record_ws_success((time.perf_counter() - t0) * 1000.0)
                    return validated
                logger.warning("WS cancel_order returned invalid/missing orderId (%r); using REST", resp)
                self._record_rest_failover()
            except Exception as exc:
                if not self._is_ambiguous(exc):
                    raise
                logger.warning("WS cancel_order ambiguous (%s); using REST", exc)
                self._record_rest_failover()
        else:
            self._record_rest_failover()
        return self.rest_client.cancel_order(sym, oid)

    def probe_heartbeat(self) -> bool:
        """Verify live WS API socket via lightweight ping so idle user streams don't false-stale."""
        client, loop = self.client, self._loop
        if self._closed or not self._started or client is None or loop is None:
            return False
        ping_fn = getattr(getattr(client, "websocket_api", None), "ping", None)
        if not callable(ping_fn):
            return False
        try:
            self._acquire_ws_budget(weight=1, is_order=False, priority="normal")
            resp = loop.run(ping_fn(), 5)
            data = resp.data() if hasattr(resp, "data") and callable(resp.data) else resp
            if hasattr(data, "model_dump") and callable(data.model_dump):
                data = data.model_dump(by_alias=True, exclude_none=True)
            self._observe_ws_rate_limits(data, resp)
            if isinstance(data, dict) and "error" in data:
                return False
            self._last_heartbeat_ts = time.monotonic()
            return True
        except Exception as exc:
            logger.debug("WS API heartbeat probe failed: %s", exc)
            return False

    def is_user_stream_stale(
        self,
        max_age_seconds: float,
        now: Optional[float] = None,
    ) -> bool:
        self._stale_seconds = float(max_age_seconds)
        if self._closed:
            return True
        candidates = [
            ts for ts in (self._last_user_event_ts, self._last_heartbeat_ts) if ts is not None
        ]
        ref_ts = max(candidates) if candidates else self._user_stream_started_at
        if ref_ts is None:
            return False
        current = time.monotonic() if now is None else now
        return (current - ref_ts) > max_age_seconds

    def should_rotate(
        self,
        max_age_seconds: float = 23 * 3600,
        now: Optional[float] = None,
    ) -> bool:
        if self._user_stream_started_at is None:
            return False
        current = time.monotonic() if now is None else now
        return (current - self._user_stream_started_at) >= max_age_seconds

    def rotate(self) -> None:
        logger.info("Proactively rotating BinanceWsClient stream (23h lifecycle)")
        with self._lifecycle_lock:
            old_client, old_loop = self.client, self._loop
            try:
                self.start()
            except Exception:
                logger.exception("WebSocket stream rotation failed; retaining previous stream")
                raise
        self._close(old_client, old_loop)

    @staticmethod
    def _close(client: Any, loop: Optional[LoopThread]) -> None:
        if loop is None:
            return
        try:
            if client is not None:
                loop.run(client.websocket_api.close_connection(), 10)
        except Exception as exc:
            logger.warning("Error closing WS connection: %s", exc)
        try:
            loop.stop()
        except Exception as exc:
            logger.warning("Error stopping WS loop: %s", exc)

    def _on_user_data(self, msg: Any) -> None:
        m = getattr(msg, "actual_instance", msg)
        # to_dict() keeps the "e" event-type key (model_dump drops it into additional_properties)
        if hasattr(m, "to_dict"):
            data = m.to_dict()
        else:
            data = m.model_dump(by_alias=True) if hasattr(m, "model_dump") else m
        if not isinstance(data, dict):
            return
        self._last_user_event_ts = time.monotonic()

        payload = data.get("event") if isinstance(data.get("event"), dict) else data
        if not payload.get("e") and type(m).__name__ in _EVENT_TYPE_BY_MODEL:
            payload = dict(payload)
            payload["e"] = _EVENT_TYPE_BY_MODEL[type(m).__name__]
        event_type = payload.get("e")
        if event_type == "executionReport":
            order_id = payload.get("i")
            status = payload.get("X")
            symbol = payload.get("s")
            logger.info(
                "UserData executionReport: symbol=%s orderId=%s status=%s",
                symbol,
                order_id,
                status,
            )
            if self.state is not None and order_id is not None:
                try:
                    oid = int(order_id)
                    norm_status = str(status or "").upper()
                    if norm_status in _TERMINAL_ORDER_STATUSES:
                        self.state.remove_order(oid)
                    else:
                        self.state.upsert_order(
                            oid,
                            {
                                "orderId": oid,
                                "order_id": oid,
                                "symbol": str(symbol or "").upper(),
                                "side": str(payload.get("S", "")).upper(),
                                "type": str(payload.get("o", "")).upper(),
                                "price": payload.get("p"),
                                "origQty": payload.get("q"),
                                "executedQty": payload.get("z"),
                                "status": norm_status,
                            },
                        )
                except (TypeError, ValueError) as exc:
                    logger.warning("Ignoring malformed orderId in executionReport (%r): %s", order_id, exc)
            if self._on_execution_report is not None:
                # Offload off the ws-api event loop thread so callbacks placing protective orders never deadlock LoopThread.run().
                loop_thread = getattr(self._loop, "_t", None)
                on_ws_loop_thread = loop_thread is not None and threading.current_thread() is loop_thread
                worker_alive = self._dispatch_thread is not None and self._dispatch_thread.is_alive()
                if worker_alive or on_ws_loop_thread:
                    q = self._ensure_dispatch_worker()
                    q.put(payload)
                else:
                    try:
                        self._on_execution_report(payload)
                    except Exception as exc:
                        logger.warning("Error in on_execution_report callback: %s", exc)
        elif event_type == "outboundAccountPosition":
            if self.state is not None:
                for item in payload.get("B") or ():
                    asset = item.get("a")
                    free = item.get("f")
                    if asset is not None and free is not None:
                        try:
                            self.state.update_balance(asset, float(free))
                        except (TypeError, ValueError) as exc:
                            logger.warning("Ignoring malformed balance in outboundAccountPosition (%r=%r): %s", asset, free, exc)

    def stop(self) -> None:
        with self._lifecycle_lock:
            client, loop = self.client, self._loop
            self.client = self._loop = None
            self._started = False
            self._closed = False
            self._last_user_event_ts = None
            self._last_heartbeat_ts = None
        self._close(client, loop)
        self._stop_dispatch_worker()
