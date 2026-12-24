"""Doctor must really query Mainnet API key permissions (gap #12) and fail closed."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
import requests

from core.rest_client import BinanceRestClient
from scripts import doctor


def _check(payload, *, status: int = 200, testnet: bool = False):
    """Run the check through the real SDK; only the HTTP transport is faked."""
    resp = requests.Response()
    resp.status_code = status
    resp.headers["Content-Type"] = "application/json"
    resp._content = json.dumps(payload).encode()
    client = BinanceRestClient(api_key="k" * 16, api_secret="s" * 16, testnet=testnet)
    with patch("requests.Session.request", return_value=resp) as http:
        try:
            return doctor.check_api_key_restrictions(client, is_testnet=testnet), http
        finally:
            client.close()


def test_mainnet_queries_signed_api_restrictions_endpoint() -> None:
    (ok, msg), http = _check({"enableReading": True, "enableWithdrawals": False})
    assert (ok, msg) == (True, "withdrawals disabled")
    assert http.call_args.kwargs["method"] == "GET"
    assert http.call_args.kwargs["url"] == "https://api.binance.com/sapi/v1/account/apiRestrictions"
    query = http.call_args.kwargs["params"]
    assert "recvWindow=5000" in query and "timestamp=" in query and "signature=" in query


def test_mainnet_fails_when_withdrawals_enabled() -> None:
    (ok, msg), _ = _check({"enableWithdrawals": True})
    assert ok is False
    assert "withdrawals enabled" in msg


@pytest.mark.parametrize("payload", [{}, [], {"enableWithdrawals": "false"}])
def test_mainnet_fails_when_permission_cannot_be_verified(payload) -> None:
    (ok, msg), _ = _check(payload)
    assert ok is False
    assert "could not verify" in msg


def test_http_error_is_raised_for_the_caller_to_report_as_failure() -> None:
    with pytest.raises(Exception, match="Invalid API-key"):
        _check({"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}, status=401)


def test_testnet_and_missing_key_skip_without_request() -> None:
    (ok, msg), http = _check({}, testnet=True)
    assert ok is True and "testnet" in msg
    http.assert_not_called()

    client = BinanceRestClient(api_key="", testnet=False)
    with patch("requests.Session.request") as http:
        ok, msg = doctor.check_api_key_restrictions(client, is_testnet=False, has_api_key=False)
    assert ok is True and "no API key" in msg
    http.assert_not_called()
