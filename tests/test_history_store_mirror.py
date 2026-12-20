"""Unit tests for Mainnet public kline mirror fallback in core/history_store.py."""

from __future__ import annotations

import ssl
from unittest.mock import MagicMock, patch

import httpx
import pytest

import core.history_store as hs
from core.history_store import _default_kline_batch_fetcher

_SAMPLE_KLINE = [[1_700_000_000_000, "100", "101", "99", "100.5", "10", 1_700_000_299_999]]


def _ok_response(url: str) -> httpx.Response:
    return httpx.Response(200, json=_SAMPLE_KLINE, request=httpx.Request("GET", url))


def test_mainnet_primary_success_does_not_call_mirror() -> None:
    called_urls: list[str] = []
    client = MagicMock()

    def _get(url: str) -> httpx.Response:
        called_urls.append(url)
        return _ok_response(url)

    client.get.side_effect = _get
    rows = _default_kline_batch_fetcher("BTCUSDT", "5m", 1000, 2000, testnet=False, client=client)

    assert rows == _SAMPLE_KLINE
    assert len(called_urls) == 1
    assert called_urls[0].startswith("https://api.binance.com/api/v3/klines?")
    assert not any("data-api.binance.vision" in u for u in called_urls)


@pytest.mark.parametrize(
    "connect_exc",
    [
        httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
        httpx.ConnectTimeout("connect timed out"),
        ssl.SSLError("TLS handshake hijack"),
        ConnectionError("connection reset"),
    ],
)
def test_mainnet_connect_or_tls_error_falls_back_to_data_api_mirror(connect_exc: Exception) -> None:
    called_urls: list[str] = []
    sleeps: list[float] = []
    client = MagicMock()

    def _get(url: str) -> httpx.Response:
        called_urls.append(url)
        if url.startswith("https://api.binance.com/"):
            raise connect_exc
        return _ok_response(url)

    client.get.side_effect = _get
    with patch("core.history_store.time.sleep", side_effect=lambda s: sleeps.append(s)):
        rows = _default_kline_batch_fetcher("BTCUSDT", "5m", 1000, 2000, testnet=False, client=client)

    assert rows == _SAMPLE_KLINE
    assert sleeps == []
    assert len(called_urls) == 2
    assert called_urls[0].startswith("https://api.binance.com/api/v3/klines?")
    assert called_urls[1].startswith("https://data-api.binance.vision/api/v3/klines?")


@pytest.mark.parametrize("status_code", [400, 418])
def test_mainnet_http_400_or_418_does_not_hop_mirrors(status_code: int) -> None:
    called_urls: list[str] = []
    client = MagicMock()

    def _get(url: str) -> httpx.Response:
        called_urls.append(url)
        return httpx.Response(status_code, request=httpx.Request("GET", url))

    client.get.side_effect = _get
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        _default_kline_batch_fetcher("BTCUSDT", "5m", 1000, 2000, testnet=False, client=client)

    assert exc_info.value.response.status_code == status_code
    assert len(called_urls) == 1
    assert called_urls[0].startswith("https://api.binance.com/api/v3/klines?")
    assert not any("data-api.binance.vision" in u for u in called_urls)


def test_testnet_connect_error_never_falls_back_to_mainnet_or_mirror() -> None:
    called_urls: list[str] = []
    client = MagicMock()

    def _get(url: str) -> httpx.Response:
        called_urls.append(url)
        raise httpx.ConnectError("testnet unreachable")

    client.get.side_effect = _get
    with patch("core.history_store.time.sleep"):
        with pytest.raises(httpx.ConnectError):
            _default_kline_batch_fetcher(
                "BTCUSDT", "5m", 1000, 2000, testnet=True, client=client, max_retries=2
            )

    assert len(called_urls) == 2
    assert all(u.startswith("https://testnet.binance.vision/api/v3/klines?") for u in called_urls)
    assert not any("data-api.binance.vision" in u or "api.binance.com" in u for u in called_urls)


def test_owned_client_enforces_verify_true() -> None:
    fake_client = MagicMock()
    fake_client.get.side_effect = lambda url: _ok_response(url)
    cm = MagicMock()
    cm.__enter__.return_value = fake_client
    cm.__exit__.return_value = False

    with patch.object(hs.httpx, "Client", return_value=cm) as client_cls:
        rows = _default_kline_batch_fetcher("BTCUSDT", "5m", 1000, 2000, testnet=False)

    assert rows == _SAMPLE_KLINE
    client_cls.assert_called_once_with(timeout=15.0, verify=True)
