"""Binance Spot REST API client with rate-limit backoff and plain-data unwrapping."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import random
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Literal, Optional, Union

from binance_common.configuration import ConfigurationRestAPI
from binance_common.constants import SPOT_REST_API_PROD_URL, SPOT_REST_API_TESTNET_URL
import requests
try:
    from binance_common.errors import NetworkError, RateLimitBanError, ServerError, TooManyRequestsError
except ImportError:  # pragma: no cover
    NetworkError = ()  # type: ignore[misc,assignment]
    RateLimitBanError = ()  # type: ignore[misc,assignment]
    ServerError = ()  # type: ignore[misc,assignment]
    TooManyRequestsError = ()  # type: ignore[misc,assignment]
from binance_sdk_spot.spot import Spot

from core.rate_limiter import OrderCountTracker, WeightGovernor

logger = logging.getLogger(__name__)
_TRANSIENT_BACKOFF_SECONDS = (0.3, 0.8)


def _jitter_backoff(base_delay: float, *, max_delay: float = 60.0) -> float:
    """Apply small upward jitter to exponential backoff to avoid synchronized retries."""
    return min(max_delay, max(0.0, float(base_delay)) * random.uniform(1.0, 1.25))


def _is_transient_rest_error(exc: Exception, status_code: Any) -> bool:
    """Return True only for retryable HTTP 5xx, timeout, or connection errors (never 4xx/418/-1021)."""
    if isinstance(exc, (RateLimitBanError, TooManyRequestsError)) or status_code in (418, 429):
        return False
    if status_code == -1021 or "-1021" in str(exc):
        return False
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        if status_code < 0 or (400 <= status_code < 500):
            return False
        if 500 <= status_code < 600:
            return True
    if isinstance(exc, (ServerError, NetworkError, TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        resp = getattr(exc, "response", None)
        resp_status = getattr(resp, "status_code", None)
        return isinstance(resp_status, int) and 500 <= resp_status < 600
    if isinstance(exc, requests.exceptions.RequestException):
        return True
    return False


def _extract_retry_after(exc: Exception) -> Optional[float]:
    """Extract Retry-After seconds from an exception's attribute or response headers if present."""
    direct = getattr(exc, "retry_after", None)
    if direct is not None:
        try:
            return max(0.0, float(direct))
        except (TypeError, ValueError):
            pass
    headers = getattr(exc, "headers", None)
    if not isinstance(headers, Mapping):
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None
    if not isinstance(headers, Mapping):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


def _to_plain_data(obj: Any) -> Any:
    """Recursively convert Pydantic/SDK response models into plain dicts and lists."""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {k: _to_plain_data(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_plain_data(item) for item in obj]
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_plain_data(obj.to_dict())
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return _to_plain_data(obj.model_dump(by_alias=True))
    if hasattr(obj, "actual_instance"):
        return _to_plain_data(obj.actual_instance)
    return obj


class BinanceRestClient:
    """Thin wrapper around official binance-sdk-spot REST client."""

    def __init__(
        self,
        api_key: str,
        api_secret: str = "",
        private_key_path: Optional[str] = None,
        testnet: bool = True,
        timeout_ms: int = 3000,
        recv_window_ms: int = 5000,
        rate_limiter: Optional[WeightGovernor] = None,
        order_tracker: Optional[OrderCountTracker] = None,
    ) -> None:
        self.testnet = testnet
        self.recv_window_ms = recv_window_ms
        self.rate_limiter = rate_limiter or WeightGovernor()
        self.order_tracker = order_tracker or OrderCountTracker()
        self.base_path = SPOT_REST_API_TESTNET_URL if testnet else SPOT_REST_API_PROD_URL

        private_key: Optional[Union[bytes, str]] = None
        if private_key_path:
            key_path = Path(private_key_path)
            if key_path.is_file():
                private_key = key_path.read_bytes()
            else:
                private_key = private_key_path

        config = ConfigurationRestAPI(
            api_key=api_key,
            api_secret=None if private_key else (api_secret or None),
            base_path=self.base_path,
            timeout=timeout_ms,
            retries=0,
            private_key=private_key,
        )
        self.client = Spot(config_rest_api=config)

    def _call_with_backoff(
        self,
        fn: Callable[..., Any],
        *args: Any,
        max_retries: int = 3,
        weight: int = 1,
        priority: Literal["high", "normal"] = "normal",
        is_order: bool = False,
        retry_transient: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Execute a REST call with rate-limit governor, HTTP 418 fail-fast, HTTP 429 backoff, and optional read-only transient retry."""
        for attempt in range(max_retries):
            if not self.rate_limiter.acquire(weight=weight, priority=priority):
                raise RuntimeError(f"Rate limit budget exhausted (priority={priority}, weight={weight})")
            if is_order and not self.order_tracker.acquire(count=1):
                raise RuntimeError("Order count rate limit budget exhausted")
            try:
                resp = fn(*args, **kwargs)
                headers = getattr(resp, "headers", None)
                if isinstance(headers, Mapping):
                    used = headers.get("X-MBX-USED-WEIGHT-1M") or headers.get("x-mbx-used-weight-1m")
                    if used is not None:
                        try:
                            self.rate_limiter.observe_used_weight(int(used))
                        except (TypeError, ValueError):
                            pass
                    oc_10s = headers.get("X-MBX-ORDER-COUNT-10S") or headers.get("x-mbx-order-count-10s")
                    oc_1m = headers.get("X-MBX-ORDER-COUNT-1M") or headers.get("x-mbx-order-count-1m")
                    if oc_10s is not None or oc_1m is not None:
                        try:
                            self.order_tracker.observe_order_counts(
                                count_10s=int(oc_10s) if oc_10s is not None else None,
                                count_1m=int(oc_1m) if oc_1m is not None else None,
                            )
                        except (TypeError, ValueError):
                            pass
                rate_limits = getattr(resp, "rate_limits", None)
                if isinstance(rate_limits, list):
                    self._observe_sdk_rate_limits(rate_limits)
                data = resp.data() if hasattr(resp, "data") and callable(resp.data) else resp
                return _to_plain_data(data)
            except Exception as exc:
                err_msg = str(exc)
                status_code = getattr(exc, "status_code", None)
                if status_code == -1021 or "-1021" in err_msg:
                    logger.error(
                        "Binance clock drift (-1021) detected! Run chrony/ntp sync immediately: %s",
                        err_msg,
                    )
                if isinstance(exc, RateLimitBanError) or status_code == 418:
                    logger.critical("Binance IP ban (418) encountered: %s", err_msg)
                    raise
                if (isinstance(exc, TooManyRequestsError) or status_code == 429) and not is_order and attempt < max_retries - 1:
                    retry_after = _extract_retry_after(exc)
                    delay = (
                        min(retry_after, 60.0)
                        if retry_after is not None
                        else _jitter_backoff(float(2 ** (attempt + 1)))
                    )
                    logger.warning(
                        "Binance rate limit (429) on attempt %d/%d; backing off %.2fs: %s",
                        attempt + 1,
                        max_retries,
                        delay,
                        err_msg,
                    )
                    time.sleep(delay)
                    continue
                if (
                    retry_transient
                    and not is_order
                    and attempt < max_retries - 1
                    and _is_transient_rest_error(exc, status_code)
                ):
                    base_delay = _TRANSIENT_BACKOFF_SECONDS[min(attempt, len(_TRANSIENT_BACKOFF_SECONDS) - 1)]
                    delay = _jitter_backoff(base_delay)
                    logger.warning(
                        "Transient REST read error on attempt %d/%d; retrying in %.2fs: %s",
                        attempt + 1,
                        max_retries,
                        delay,
                        err_msg,
                    )
                    time.sleep(delay)
                    continue
                raise

        raise RuntimeError("Exhausted retries without returning a response")

    def _observe_sdk_rate_limits(self, rate_limits: list[Any]) -> None:
        c10s: Optional[int] = None
        c1m: Optional[int] = None
        for item in rate_limits:
            raw = item.model_dump(by_alias=True, exclude_none=True) if hasattr(item, "model_dump") else item
            if not isinstance(raw, Mapping):
                continue
            r_type = str(raw.get("rateLimitType") or raw.get("rate_limit_type") or "").upper()
            interval = str(raw.get("interval") or "").upper()
            try:
                interval_num = int(raw.get("intervalNum") or raw.get("interval_num") or 0)
                raw_count = raw.get("count")
                if raw_count is None:
                    continue
                count = int(raw_count)
            except (TypeError, ValueError):
                continue
            if r_type == "REQUEST_WEIGHT" and interval == "MINUTE" and interval_num == 1:
                self.rate_limiter.observe_used_weight(count)
            elif r_type == "ORDERS":
                if interval == "SECOND" and interval_num == 10:
                    c10s = count
                elif interval == "MINUTE" and interval_num == 1:
                    c1m = count
        if c10s is not None or c1m is not None:
            self.order_tracker.observe_order_counts(count_10s=c10s, count_1m=c1m)

    def get_exchange_info(self, symbols: list[str]) -> dict[str, Any]:
        return self._call_with_backoff(
            self.client.rest_api.exchange_info,
            symbols=[s.upper() for s in symbols],
            weight=20,
            retry_transient=True,
        )

    def get_spot_trading_exchange_info(self) -> dict[str, Any]:
        return self._call_with_backoff(
            self.client.rest_api.exchange_info,
            symbol_status="TRADING",
            show_permission_sets=False,
            weight=20,
            retry_transient=True,
        )

    def get_all_24hr_tickers(self) -> list[dict[str, Any]]:
        result = self._call_with_backoff(
            self.client.rest_api.ticker24hr,
            symbol_status="TRADING",
            weight=80,
            retry_transient=True,
        )
        return result if isinstance(result, list) else []

    def get_account(self) -> dict[str, Any]:
        return self._call_with_backoff(
            self.client.rest_api.get_account,
            recv_window=self.recv_window_ms,
            weight=20,
            retry_transient=True,
        )

    def get_klines(
        self,
        symbol: str,
        interval: str = "1m",
        limit: int = 100,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
    ) -> list[Any]:
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "interval": interval,
            "limit": limit,
        }
        if start_time is not None:
            kwargs["start_time"] = int(start_time)
        if end_time is not None:
            kwargs["end_time"] = int(end_time)
        return self._call_with_backoff(
            self.client.rest_api.klines,
            weight=2,
            retry_transient=True,
            **kwargs,
        )

    def get_open_orders(self, symbol: Optional[str] = None) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"recv_window": self.recv_window_ms}
        weight = 80
        if symbol is not None:
            kwargs["symbol"] = symbol.upper()
            weight = 6
        return self._call_with_backoff(
            self.client.rest_api.get_open_orders,
            weight=weight,
            retry_transient=True,
            **kwargs,
        )

    def new_market_buy(
        self,
        symbol: str,
        quote_order_qty: Union[str, float, Decimal],
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "BUY",
            "type": "MARKET",
            "quote_order_qty": quote_order_qty,
            "recv_window": self.recv_window_ms,
        }
        if new_client_order_id:
            kwargs["new_client_order_id"] = new_client_order_id
        return self._call_with_backoff(self.client.rest_api.new_order, priority="high", is_order=True, **kwargs)

    def new_market_sell(
        self,
        symbol: str,
        quantity: Union[str, float, Decimal],
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "SELL",
            "type": "MARKET",
            "quantity": quantity,
            "recv_window": self.recv_window_ms,
        }
        if new_client_order_id:
            kwargs["new_client_order_id"] = new_client_order_id
        return self._call_with_backoff(self.client.rest_api.new_order, priority="high", is_order=True, **kwargs)

    def new_limit_buy(
        self,
        symbol: str,
        quantity: Union[str, float, Decimal],
        price: Union[str, float, Decimal],
        time_in_force: str = "GTC",
        post_only: bool = False,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "BUY",
            "type": "LIMIT_MAKER" if post_only else "LIMIT",
            "quantity": quantity,
            "price": price,
            "recv_window": self.recv_window_ms,
        }
        if not post_only:
            kwargs["time_in_force"] = time_in_force.upper()
        if new_client_order_id:
            kwargs["new_client_order_id"] = new_client_order_id
        return self._call_with_backoff(self.client.rest_api.new_order, priority="high", is_order=True, **kwargs)

    def new_limit_sell(
        self,
        symbol: str,
        quantity: Union[str, float, Decimal],
        price: Union[str, float, Decimal],
        time_in_force: str = "GTC",
        post_only: bool = False,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "SELL",
            "type": "LIMIT_MAKER" if post_only else "LIMIT",
            "quantity": quantity,
            "price": price,
            "recv_window": self.recv_window_ms,
        }
        if not post_only:
            kwargs["time_in_force"] = time_in_force.upper()
        if new_client_order_id:
            kwargs["new_client_order_id"] = new_client_order_id
        return self._call_with_backoff(self.client.rest_api.new_order, priority="high", is_order=True, **kwargs)

    def cancel_replace_order(
        self,
        symbol: str,
        cancel_order_id: int,
        side: str,
        order_type: str,
        quantity: Union[str, float, Decimal],
        price: Union[str, float, Decimal],
        time_in_force: Optional[str] = "GTC",
        stop_price: Optional[Union[str, float, Decimal]] = None,
        cancel_replace_mode: str = "STOP_ON_FAILURE",
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        from binance_sdk_spot.rest_api.models import (
            OrderCancelReplaceCancelReplaceModeEnum,
            OrderCancelReplaceSideEnum,
            OrderCancelReplaceTimeInForceEnum,
            OrderCancelReplaceTypeEnum,
        )

        norm_type = order_type.upper()
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": OrderCancelReplaceSideEnum(side.upper()),
            "type": OrderCancelReplaceTypeEnum(norm_type),
            "cancel_replace_mode": OrderCancelReplaceCancelReplaceModeEnum(cancel_replace_mode),
            "cancel_order_id": int(cancel_order_id),
            "quantity": quantity,
            "price": price,
            "recv_window": self.recv_window_ms,
        }
        if norm_type != "LIMIT_MAKER" and time_in_force:
            kwargs["time_in_force"] = OrderCancelReplaceTimeInForceEnum(time_in_force.upper())
        if stop_price is not None:
            kwargs["stop_price"] = stop_price
        if new_client_order_id:
            kwargs["new_client_order_id"] = new_client_order_id
        return self._call_with_backoff(
            self.client.rest_api.order_cancel_replace,
            priority="high",
            is_order=True,
            **kwargs,
        )

    def new_stop_loss_limit_sell(
        self,
        symbol: str,
        quantity: Union[str, float, Decimal],
        stop_price: Union[str, float, Decimal],
        price: Union[str, float, Decimal],
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": "SELL",
            "type": "STOP_LOSS_LIMIT",
            "time_in_force": "GTC",
            "quantity": quantity,
            "stop_price": stop_price,
            "price": price,
            "recv_window": self.recv_window_ms,
        }
        if new_client_order_id:
            kwargs["new_client_order_id"] = new_client_order_id
        return self._call_with_backoff(self.client.rest_api.new_order, priority="high", is_order=True, **kwargs)

    def cancel_order(self, symbol: str, order_id: int) -> dict[str, Any]:
        return self._call_with_backoff(
            self.client.rest_api.delete_order,
            symbol=symbol.upper(),
            order_id=int(order_id),
            recv_window=self.recv_window_ms,
            priority="high",
        )

    def get_order(
        self,
        symbol: str,
        order_id: Optional[int] = None,
        orig_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "recv_window": self.recv_window_ms,
        }
        if order_id is not None:
            kwargs["order_id"] = int(order_id)
        if orig_client_order_id:
            kwargs["orig_client_order_id"] = orig_client_order_id
        return self._call_with_backoff(
            self.client.rest_api.get_order,
            weight=4,
            retry_transient=True,
            **kwargs,
        )

    def get_my_trades(
        self,
        symbol: str,
        *,
        order_id: Optional[int] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "symbol": symbol.upper(),
            "limit": max(1, min(1000, int(limit))),
            "recv_window": self.recv_window_ms,
        }
        if order_id is not None:
            kwargs["order_id"] = int(order_id)
        result = self._call_with_backoff(
            self.client.rest_api.my_trades,
            weight=20,
            retry_transient=True,
            **kwargs,
        )
        return result if isinstance(result, list) else []

    def get_server_time(self) -> dict[str, Any]:
        return self._call_with_backoff(self.client.rest_api.time, weight=1, retry_transient=True)

    def test_new_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "type": order_type.upper(),
            "recv_window": self.recv_window_ms,
            **kwargs,
        }
        weight = 20 if params.get("compute_commission_rates") else 1
        return self._call_with_backoff(
            self.client.rest_api.order_test,
            weight=weight,
            **params,
        )

    def check_clock_offset(self) -> Optional[int]:
        """Measure exchange server time offset (ms) and warn if drift threatens recvWindow."""
        try:
            local_ms = int(time.time() * 1000)
            srv = self.get_server_time()
            server_ms = int((srv or {}).get("serverTime", local_ms))
            offset_ms = server_ms - local_ms
            if abs(offset_ms) > max(1000, self.recv_window_ms // 2):
                logger.warning(
                    "Significant system clock offset vs Binance (%+dms, recvWindow=%dms)",
                    offset_ms,
                    self.recv_window_ms,
                )
            return offset_ms
        except Exception as exc:
            logger.debug("Clock offset probe failed: %s", exc)
            return None

    def close(self) -> None:
        """Close the underlying HTTP session/client without triggering lazy rest_api creation."""
        if self.client is None:
            return
        client_dict = getattr(self.client, "__dict__", {})
        rest_api_inst = client_dict.get("_rest_api") or client_dict.get("rest_api")
        if rest_api_inst is None and not isinstance(self.client, Spot):
            rest_api_inst = getattr(self.client, "rest_api", None)
        objs: list[Any] = []
        if not isinstance(self.client, Spot) or "close" in client_dict or "_session" in client_dict or "session" in client_dict:
            objs.append(self.client)
        if rest_api_inst is not None:
            objs.append(rest_api_inst)
        for obj in objs:
            close_fn = getattr(obj, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
                return
            session = getattr(obj, "session", None) or getattr(obj, "_session", None)
            if session is not None and callable(getattr(session, "close", None)):
                try:
                    session.close()
                except Exception:
                    pass
                return
