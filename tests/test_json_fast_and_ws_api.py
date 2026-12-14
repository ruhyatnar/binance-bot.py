"""Tests for JSON helpers, extended WS API order methods, rate-limit sync, and backtest detail API."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from core.json_fast import USING_ORJSON, dumps_bytes, dumps_str, loads
from core.rate_limiter import OrderCountTracker, WeightGovernor
from core.state import SystemState
from core.ws_client import SpeedExecutionEngine, WsApiError, WsRateLimitError
from server.app import create_app


def test_json_fast_roundtrip_decimal_and_type_error() -> None:
    assert USING_ORJSON is False
    payload = {"symbol": "BTCUSDT", "price": Decimal("50123.45"), "nested": [1, True, None]}
    raw_bytes = dumps_bytes(payload)
    raw_str = dumps_str(payload)
    assert isinstance(raw_bytes, bytes)
    assert isinstance(raw_str, str)
    assert loads(raw_bytes) == {"symbol": "BTCUSDT", "price": "50123.45", "nested": [1, True, None]}
    assert loads(raw_str) == {"symbol": "BTCUSDT", "price": "50123.45", "nested": [1, True, None]}
    assert loads(memoryview(raw_bytes)) == loads(raw_bytes)
    assert dumps_str({"nested": [float("nan"), float("inf"), -float("inf")]}) == (
        '{"nested":[null,null,null]}'
    )

    with pytest.raises(TypeError):
        dumps_bytes({"bad": {1, 2, 3}})
    with pytest.raises(ValueError, match="Invalid JSON constant"):
        loads('{"price": NaN}')
    with pytest.raises(ValueError, match="outside the finite range"):
        loads('{"price": 1e999}')
    circular: dict[str, object] = {}
    circular["self"] = circular
    with pytest.raises(ValueError, match="Circular reference detected"):
        dumps_str(circular)


def _make_started_ws_engine():
    rest = MagicMock()
    rest.rate_limiter = WeightGovernor()
    rest.order_tracker = OrderCountTracker()
    state = SystemState()
    engine = SpeedExecutionEngine(
        api_key="k", api_secret="s", rest_client=rest, state=state, testnet=True
    )
    engine._started = True
    engine._loop = MagicMock()
    engine.client = MagicMock()
    return engine, rest


def test_ws_engine_limit_buy_syncs_rate_limits_and_tracks_metrics() -> None:
    engine, rest = _make_started_ws_engine()
    resp_obj = MagicMock()
    resp_obj.data.return_value = {
        "result": {"orderId": 12345, "status": "NEW", "symbol": "BTCUSDT"},
        "rateLimits": [
            {"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "count": 42},
            {"rateLimitType": "ORDERS", "interval": "SECOND", "intervalNum": 10, "count": 3},
            {"rateLimitType": "ORDERS", "interval": "MINUTE", "intervalNum": 1, "count": 17},
        ],
    }
    engine._loop.run.return_value = resp_obj

    out = engine.limit_buy("BTCUSDT", "0.01", "50000.00", post_only=True)
    assert out["orderId"] == 12345
    assert rest.rate_limiter._observed_used_weight == 42
    assert rest.order_tracker._observed_10s == 3
    assert rest.order_tracker._observed_1m == 17

    metrics = engine.get_metrics()
    assert metrics["ws_orders_ok"] == 1
    assert metrics["rest_failovers"] == 0
    assert metrics["last_order_latency_ms"] is not None
    assert metrics["using_orjson"] is False


def test_ws_engine_cancel_replace_success_and_ambiguous_probe() -> None:
    engine, rest = _make_started_ws_engine()

    # 1. Direct WS success
    ok_resp = MagicMock()
    ok_resp.data.return_value = {
        "result": {
            "cancelResult": "SUCCESS",
            "newOrderResult": "SUCCESS",
            "cancelResponse": {"orderId": 100, "status": "CANCELED"},
            "newOrderResponse": {"orderId": 101, "status": "NEW"},
        }
    }
    engine._loop.run.return_value = ok_resp
    cr = engine.cancel_replace_order(
        symbol="BTCUSDT",
        cancel_order_id=100,
        side="BUY",
        order_type="LIMIT",
        quantity="0.01",
        price="50010",
    )
    assert cr["cancelResult"] == "SUCCESS"
    assert cr["newOrderResponse"]["orderId"] == 101

    # 2. Ambiguous WS timeout where new order actually landed -> probe finds new order AND old order cancelResponse, NO duplicate REST call!
    engine._loop.run.side_effect = TimeoutError("ws timeout")
    rest.get_order.side_effect = [
        {"orderId": 202, "status": "NEW", "symbol": "BTCUSDT"},
        {"orderId": 101, "status": "CANCELED", "symbol": "BTCUSDT", "executedQty": "0.004", "cummulativeQuoteQty": "200.0"},
    ]
    cr2 = engine.cancel_replace_order(
        symbol="BTCUSDT",
        cancel_order_id=101,
        side="BUY",
        order_type="LIMIT",
        quantity="0.01",
        price="50020",
        new_client_order_id="cr-unique-1",
    )
    assert cr2["newOrderResult"] == "SUCCESS"
    assert cr2["newOrderResponse"]["orderId"] == 202
    assert cr2["cancelResponse"]["orderId"] == 101
    assert cr2["cancelResponse"]["executedQty"] == "0.004"
    rest.cancel_replace_order.assert_not_called()

    # 2b. Best-effort old order probe error falls back to empty cancelResponse cleanly
    rest.get_order.side_effect = [
        {"orderId": 203, "status": "NEW", "symbol": "BTCUSDT"},
        RuntimeError("transient probe error"),
    ]
    cr2b = engine.cancel_replace_order(
        symbol="BTCUSDT",
        cancel_order_id=102,
        side="BUY",
        order_type="LIMIT",
        quantity="0.01",
        price="50025",
        new_client_order_id="cr-unique-2",
    )
    assert cr2b["newOrderResult"] == "SUCCESS"
    assert cr2b["newOrderResponse"]["orderId"] == 203
    assert cr2b["cancelResponse"] == {}
    rest.get_order.side_effect = None
    rest.cancel_replace_order.assert_not_called()

    # 3. Definitive Binance -2021 error surfaces WsApiError with .data intact (no REST retry)
    err_resp = MagicMock()
    err_resp.data.return_value = {
        "error": {
            "code": -2021,
            "msg": "Order cancel-replace partially failed.",
            "data": {"cancelResult": "SUCCESS", "newOrderResult": "FAILURE"},
        }
    }
    engine._loop.run.side_effect = None
    engine._loop.run.return_value = err_resp
    with pytest.raises(WsApiError) as exc_info:
        engine.cancel_replace_order(
            symbol="BTCUSDT",
            cancel_order_id=202,
            side="BUY",
            order_type="LIMIT",
            quantity="0.01",
            price="50030",
        )
    assert exc_info.value.code == -2021
    assert exc_info.value.data == {"cancelResult": "SUCCESS", "newOrderResult": "FAILURE"}


def test_api_backtest_timeframe_detail_and_status_ws_metrics(tmp_path: Path) -> None:
    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=300,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(take_profit_pct=4.0, stop_loss_pct=2.0, trailing_stop_pct=0.0, symbol_cooldown_seconds=0),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "api.db")),
        bot_admin_token="secret-token",
    )
    state = SystemState()
    t0 = 1_700_000_000_000
    m15 = 15 * 60_000
    m1 = 60_000

    rest = MagicMock()
    def _fake_klines(symbol, interval, limit, start_time=None, end_time=None):
        if interval == "15m":
            return [
                [t0 + 0 * m15, "100", "100", "100", "100", "100"],
                [t0 + 1 * m15, "100.5", "100.5", "100.5", "100.5", "100"],
                [t0 + 2 * m15, "103", "103", "103", "103", "100"],
                [t0 + 3 * m15, "102", "108", "100", "102", "100"],
            ]
        return [
            [t0 + 3 * m15 + 1 * m1, "104", "108", "104", "107.5", "50"],
            [t0 + 3 * m15 + 5 * m1, "103", "103", "100", "101", "50"],
        ]

    rest.get_klines.side_effect = _fake_klines
    executor = MagicMock()
    executor.rest_client = rest
    executor.ws_client = MagicMock()
    executor.ws_client.get_metrics.return_value = {
        "ws_started": True,
        "ws_orders_ok": 5,
        "rest_failovers": 0,
        "last_order_latency_ms": 12.4,
        "avg_order_latency_ms": 14.1,
        "using_orjson": False,
    }
    executor.risk_manager = None

    app = create_app(config=cfg, state=state, executor=executor, rest_client=rest)
    headers = {"Authorization": "Bearer secret-token"}

    with TestClient(app) as client:
        st = client.get("/api/v1/status", headers=headers)
        assert st.status_code == 200
        assert st.json()["ws_execution"]["using_orjson"] is False
        assert st.json()["ws_execution"]["ws_orders_ok"] == 5

        # Valid detail backtest resolves TP before SL
        resp = client.post(
            "/api/v1/backtest/run",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "15m", "timeframe_detail": "1m", "limit": 50},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["timeframe_detail"] == "1m"
        assert body["detail_candles"] == 2
        assert body["result"]["trades"][0]["reason"] == "take_profit"

        # Invalid detail >= interval -> 400
        bad1 = client.post(
            "/api/v1/backtest/run",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "5m", "timeframe_detail": "5m", "limit": 50},
        )
        assert bad1.status_code == 400

        # Detail bar budget > 5000 -> 400
        bad2 = client.post(
            "/api/v1/backtest/run",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "1h", "timeframe_detail": "1m", "limit": 200},
        )
        assert bad2.status_code == 400


def test_ws_rate_limit_gate_fails_fast_without_rest_failover() -> None:
    engine, rest = _make_started_ws_engine()
    rest.rate_limiter = MagicMock()
    rest.rate_limiter.acquire.return_value = False
    rest.order_tracker = MagicMock()
    rest.order_tracker.acquire.return_value = True

    with pytest.raises(WsRateLimitError):
        engine.market_buy("BTCUSDT", "25.0")
    rest.rate_limiter.acquire.assert_called_once_with(weight=1, priority="high")
    rest.new_market_buy.assert_not_called()
    rest.get_order.assert_not_called()
    assert engine.get_metrics()["rest_failovers"] == 0

    # Order tracker exhaustion also fails fast on cancel_replace without REST failover
    rest.rate_limiter.acquire.return_value = True
    rest.order_tracker.acquire.return_value = False
    with pytest.raises(WsRateLimitError):
        engine.cancel_replace_order("BTCUSDT", 10, "BUY", "LIMIT", "0.01", "50000")
    rest.cancel_replace_order.assert_not_called()
    rest.get_order.assert_not_called()

    # cancel_order uses weight=1, no order slot; get_order uses weight=4, normal priority
    rest.rate_limiter.acquire.reset_mock()
    rest.order_tracker.acquire.reset_mock()
    rest.rate_limiter.acquire.return_value = False
    with pytest.raises(WsRateLimitError):
        engine.cancel_order("BTCUSDT", 10)
    rest.rate_limiter.acquire.assert_called_once_with(weight=1, priority="high")
    rest.order_tracker.acquire.assert_not_called()
    rest.cancel_order.assert_not_called()

    rest.rate_limiter.acquire.reset_mock()
    with pytest.raises(WsRateLimitError):
        engine.get_order("BTCUSDT", order_id=10)
    rest.rate_limiter.acquire.assert_called_once_with(weight=4, priority="normal")
    rest.get_order.assert_not_called()

