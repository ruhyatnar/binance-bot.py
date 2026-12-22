from unittest.mock import MagicMock, patch
import pytest

from core.rest_client import BinanceRestClient, _extract_retry_after
from core.ws_client import SpeedExecutionEngine


class _ExcWithRetryAfter(Exception):
    def __init__(self, msg: str, retry_after=None, status_code=None, headers=None):
        super().__init__(msg)
        self.retry_after = retry_after
        self.status_code = status_code
        self.headers = headers


def test_extract_retry_after_prefers_attribute_over_headers():
    exc = _ExcWithRetryAfter(
        "rate limited",
        retry_after="7.5",
        headers={"Retry-After": "2"},
    )
    assert _extract_retry_after(exc) == 7.5


def test_extract_retry_after_falls_back_to_headers():
    exc = _ExcWithRetryAfter("rate limited", retry_after=None, headers={"retry-after": "3"})
    assert _extract_retry_after(exc) == 3.0


def test_call_with_backoff_detects_418_via_status_code():
    client = BinanceRestClient.__new__(BinanceRestClient)
    client.rate_limiter = MagicMock()
    client.rate_limiter.acquire.return_value = True
    client.order_tracker = MagicMock()

    fn = MagicMock(side_effect=_ExcWithRetryAfter("ip banned", status_code=418))
    with pytest.raises(_ExcWithRetryAfter):
        client._call_with_backoff(fn, max_retries=3)
    assert fn.call_count == 1


def test_call_with_backoff_detects_429_via_status_code_and_retries():
    client = BinanceRestClient.__new__(BinanceRestClient)
    client.rate_limiter = MagicMock()
    client.rate_limiter.acquire.return_value = True
    client.order_tracker = MagicMock()

    ok_resp = MagicMock()
    ok_resp.headers = {}
    ok_resp.data.return_value = {"ok": True}

    fn = MagicMock(
        side_effect=[
            _ExcWithRetryAfter("too many requests", retry_after=0.1, status_code=429),
            ok_resp,
        ]
    )
    with patch("core.rest_client.time.sleep") as mock_sleep:
        result = client._call_with_backoff(fn, max_retries=3)

    assert result == {"ok": True}
    assert fn.call_count == 2
    mock_sleep.assert_called_once_with(0.1)


def test_call_with_backoff_applies_jitter_without_retry_after():
    client = BinanceRestClient.__new__(BinanceRestClient)
    client.rate_limiter = MagicMock()
    client.rate_limiter.acquire.return_value = True
    client.order_tracker = MagicMock()

    ok_resp = MagicMock()
    ok_resp.headers = {}
    ok_resp.data.return_value = {"ok": True}

    fn = MagicMock(
        side_effect=[
            _ExcWithRetryAfter("too many requests", retry_after=None, status_code=429),
            ok_resp,
        ]
    )
    with patch("core.rest_client.random.uniform", return_value=1.2) as mock_rand, patch(
        "core.rest_client.time.sleep"
    ) as mock_sleep:
        result = client._call_with_backoff(fn, max_retries=3)

    assert result == {"ok": True}
    mock_rand.assert_called_once_with(1.0, 1.25)
    mock_sleep.assert_called_once_with(2.4)


def _make_ws_engine() -> SpeedExecutionEngine:
    engine = SpeedExecutionEngine(
        api_key="k", api_secret="s", rest_client=MagicMock(), state=MagicMock(), testnet=True
    )
    engine._on_user_data = MagicMock()
    return engine


def test_ws_start_and_stop_reset_last_user_event_ts():
    engine = _make_ws_engine()
    engine._last_user_event_ts = 123.45

    with patch("core.ws_client.LoopThread") as mock_loop_cls, patch("core.ws_client.Spot") as mock_spot:
        mock_loop = mock_loop_cls.return_value
        engine.start()
        assert engine._last_user_event_ts is None
        assert engine._started is True
        mock_spot.return_value.websocket_api.user_data_stream_subscribe_signature.assert_called_once()

        engine._last_user_event_ts = 456.78
        engine.stop()
        assert engine._last_user_event_ts is None
        assert engine._started is False and engine.client is None
        mock_spot.return_value.websocket_api.close_connection.assert_called_once()
        mock_loop.stop.assert_called_once()


def test_is_user_stream_stale_by_closed_flag_and_age():
    engine = _make_ws_engine()
    engine._last_user_event_ts = None
    engine._user_stream_started_at = 100.0
    assert engine.is_user_stream_stale(max_age_seconds=10.0, now=105.0) is False
    assert engine.is_user_stream_stale(max_age_seconds=10.0, now=500.0) is True

    engine._last_user_event_ts = 495.0
    assert engine.is_user_stream_stale(max_age_seconds=10.0, now=500.0) is False

    engine._closed = True
    assert engine.is_user_stream_stale(max_age_seconds=10.0, now=500.0) is True
