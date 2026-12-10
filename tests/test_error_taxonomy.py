"""Unit tests for error phase taxonomy, WS failover probing, and net-fee PnL."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.error_taxonomy import classify_binance_error
from core.executor import OrderLifecycleManager
from core.ws_client import SpeedExecutionEngine


class _FakeBinanceError(Exception):
    def __init__(self, code: int, message: str = "Binance error") -> None:
        self.code = code
        super().__init__(f"APIError(code={code}): {message}")


def test_classify_duplicate_client_order_id_is_accepted() -> None:
    err = _FakeBinanceError(-2026, "Order was already placed")
    classified = classify_binance_error(err)
    assert classified.code == -2026
    assert classified.phase == "accepted"
    assert classified.retryable is False


def test_classify_timeout_is_ambiguous_not_blindly_retryable() -> None:
    err = TimeoutError("WS request timed out")
    classified = classify_binance_error(err)
    assert classified.phase == "ambiguous"
    assert classified.retryable is False


def test_classify_unknown_order_2011_is_rejected() -> None:
    err = _FakeBinanceError(-2011, "Unknown order sent.")
    classified = classify_binance_error(err)
    assert classified.code == -2011
    assert classified.phase == "rejected"


def test_ws_failover_probes_order_on_ambiguous_error_instead_of_double_send() -> None:
    rest_client = MagicMock()
    rest_client.get_order.return_value = {
        "symbol": "BTCUSDT",
        "orderId": 12345,
        "clientOrderId": "cid-123",
        "status": "FILLED",
        "executedQty": "0.01",
    }

    engine = SpeedExecutionEngine(
        api_key="k",
        api_secret="s",
        rest_client=rest_client,
        state=SimpleNamespace(),
        testnet=True,
    )
    engine.client = MagicMock()
    engine.client.websocket_api.order_place = AsyncMock(side_effect=TimeoutError("WS timeout"))
    engine._loop = SimpleNamespace(run=lambda coro, timeout: asyncio.run(coro), stop=MagicMock())
    engine._started = True

    res = engine.market_buy("BTCUSDT", Decimal("0.01"), new_client_order_id="cid-123")

    assert res["status"] == "FILLED"
    rest_client.get_order.assert_called_once_with("BTCUSDT", orig_client_order_id="cid-123")
    rest_client.new_market_buy.assert_not_called()


def test_net_realized_pnl_deducts_quote_commission() -> None:
    manager = OrderLifecycleManager.__new__(OrderLifecycleManager)
    net_pnl, total_fee = manager._compute_net_realized_pnl(
        entry_price=Decimal("100"),
        exit_price=Decimal("105"),
        executed_qty=Decimal("2"),
        entry_fee_usdt=Decimal("0.20"),
        exit_fills=[{"commission": "0.21", "commissionAsset": "USDT"}],
        quote_asset="USDT",
    )
    assert total_fee == Decimal("0.41")
    assert net_pnl == Decimal("9.59")
