import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.rate_limiter import OrderCountTracker, WeightGovernor
from core.rest_client import BinanceRestClient


def test_high_priority_uses_reserved_lane_when_normal_is_throttled():
    gov = WeightGovernor(max_weight_per_min=100, soft_limit_ratio=0.8, high_priority_reserve=20)
    # Normal ceiling = 60; consume 60
    assert gov.acquire(60, priority="normal", timeout_s=0.05) is True
    assert gov.acquire(10, priority="normal", timeout_s=0.05) is False
    # High priority still allowed up to soft limit (80)
    assert gov.acquire(15, priority="high", timeout_s=0.05) is True


def test_weight_governor_default_soft_limit_ratio_is_0_7():
    gov = WeightGovernor()
    assert gov.soft_limit_ratio == 0.7


def test_order_count_tracker_80_percent_ceiling():
    tracker = OrderCountTracker(max_orders_10s=10, max_orders_1m=100, soft_limit_ratio=0.8)
    # 80% of 10 = 8
    assert tracker.acquire(8, timeout_s=0.05) is True
    assert tracker.acquire(1, timeout_s=0.05) is False

    tracker2 = OrderCountTracker(max_orders_10s=100, max_orders_1m=10, soft_limit_ratio=0.8)
    tracker2.observe_order_counts(count_10s=2, count_1m=8)
    assert tracker2.acquire(1, timeout_s=0.05) is False


def test_rest_client_429_respects_retry_after():
    client = BinanceRestClient(api_key="k", api_secret="s", testnet=True)
    err = RuntimeError("HTTP 429 Too Many Requests")
    err.headers = {"Retry-After": "3"}  # type: ignore[attr-defined]
    err.status_code = 429  # type: ignore[attr-defined]

    ok_resp = SimpleNamespace(
        headers={"X-MBX-USED-WEIGHT-1M": "10", "X-MBX-ORDER-COUNT-10S": "1", "X-MBX-ORDER-COUNT-1M": "5"},
        data=lambda: {"serverTime": 123456789},
    )
    fn = MagicMock(side_effect=[err, ok_resp])

    with patch("core.rest_client.time.sleep") as mock_sleep:
        res = client._call_with_backoff(fn, max_retries=2, weight=1)

    assert res == {"serverTime": 123456789}
    mock_sleep.assert_called_once_with(3.0)


def test_rest_client_endpoint_weights_and_methods():
    client = BinanceRestClient(api_key="k", api_secret="s", testnet=True)
    client.rate_limiter = MagicMock(wraps=client.rate_limiter)
    client.client = MagicMock()
    client.client.rest_api.get_account.return_value = SimpleNamespace(headers={}, data=lambda: {"balances": []})
    client.client.rest_api.exchange_info.return_value = SimpleNamespace(headers={}, data=lambda: {"symbols": []})
    client.client.rest_api.get_open_orders.return_value = SimpleNamespace(headers={}, data=lambda: [])
    client.client.rest_api.get_order.return_value = SimpleNamespace(headers={}, data=lambda: {"orderId": 1})
    client.client.rest_api.klines.return_value = SimpleNamespace(headers={}, data=lambda: [])
    client.client.rest_api.time.return_value = SimpleNamespace(headers={}, data=lambda: {"serverTime": 1000})
    client.client.rest_api.order_test.return_value = SimpleNamespace(headers={}, data=lambda: {})

    client.get_account()
    client.get_exchange_info(["btcusdt"])
    client.get_open_orders()
    client.get_order("btcusdt", order_id=1)
    client.get_klines("btcusdt")
    assert client.get_server_time() == {"serverTime": 1000}
    assert client.test_new_order("btcusdt", "buy", "market", quote_order_qty="10") == {}

    weights = [call.kwargs["weight"] for call in client.rate_limiter.acquire.call_args_list]
    assert weights == [20, 20, 80, 4, 2, 1, 1]

    client.close()
    client.client.close.assert_called_once()


def test_weight_governor_condition_wakes_on_observe_used_weight():
    gov = WeightGovernor(max_weight_per_min=100, soft_limit_ratio=0.8, high_priority_reserve=20)
    # Normal ceiling = 60; saturate via observed header
    gov.observe_used_weight(55)
    results = []

    def worker():
        results.append(gov.acquire(10, priority="normal", timeout_s=2.0))

    t = threading.Thread(target=worker)
    t.start()
    time.sleep(0.05)
    assert results == []  # still waiting

    # Lower observed weight frees headroom and notifies waiting thread
    gov.observe_used_weight(10)
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert results == [True]


def test_rest_client_test_new_order_calls_real_sdk_order_test_method():
    client = BinanceRestClient(api_key="k", api_secret="s", testnet=True)
    client.rate_limiter = MagicMock(wraps=client.rate_limiter)
    client.client = MagicMock()
    client.client.rest_api.order_test.return_value = SimpleNamespace(headers={}, data=lambda: {"ok": True})

    res = client.test_new_order("btcusdt", "buy", "market", quote_order_qty="10")
    assert res == {"ok": True}
    client.client.rest_api.order_test.assert_called_once()
    assert client.rate_limiter.acquire.call_args_list[-1].kwargs["weight"] == 1

    res_comm = client.test_new_order(
        "btcusdt",
        "buy",
        "market",
        quote_order_qty="10",
        compute_commission_rates=True,
    )
    assert res_comm == {"ok": True}
    assert client.rate_limiter.acquire.call_args_list[-1].kwargs["weight"] == 20
