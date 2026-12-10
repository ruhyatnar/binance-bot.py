from unittest.mock import MagicMock

from core.depth_manager import DepthCacheEngine
from core.executor import OrderLifecycleManager
from core.ws_client import SpeedExecutionEngine


def test_depth_engine_detects_stale_stream():
    engine = DepthCacheEngine(["BTCUSDT"])
    engine._last_update_ts["BTCUSDT"] = 100.0
    assert engine.is_stale("BTCUSDT", max_age_seconds=20.0, now=110.0) is False
    assert engine.is_stale("BTCUSDT", max_age_seconds=20.0, now=125.0) is True


def test_pre_trade_slippage_guard_rejects_thin_orderbook():
    config = MagicMock()
    config.risk.max_slippage_pct = 0.5  # 0.5%
    config.risk.sizing_mode = "fixed"
    config.risk.order_quote_usdt = 50.0

    state = MagicMock()
    state.get_depth.return_value = {
        "bids": [[100.0, 10.0]],
        "asks": [[100.0, 0.05], [105.0, 10.0]],  # 5 USDT at 100, rest at 105 -> >4% slippage
    }

    ws_client = MagicMock()
    risk_manager = MagicMock()
    risk_manager.can_open_position.return_value = (True, "ok")

    filters = MagicMock()
    filters.is_valid_order.return_value = (True, "ok")

    executor = OrderLifecycleManager(
        config=config,
        rest_client=MagicMock(),
        ws_client=ws_client,
        db=MagicMock(),
        state=state,
        filters=filters,
        risk_manager=risk_manager,
    )

    pos = executor.open_position(symbol="BTCUSDT", mid_price=100.0)
    assert pos is None
    ws_client.market_buy.assert_not_called()


def test_depth_engine_stale_after_start_with_zero_updates(monkeypatch):
    engine = DepthCacheEngine(["BTCUSDT"])
    monkeypatch.setattr("core.depth_manager.Spot", MagicMock())
    monkeypatch.setattr("core.depth_manager.LoopThread", MagicMock())
    monkeypatch.setattr("core.depth_manager.time.monotonic", lambda: 100.0)

    engine.start()
    assert engine.is_stale("BTCUSDT", max_age_seconds=10.0, now=105.0) is False
    assert engine.is_stale("BTCUSDT", max_age_seconds=10.0, now=115.0) is True


def test_ws_client_user_stream_stale_after_start_with_zero_events(monkeypatch):
    engine = SpeedExecutionEngine(
        api_key="k",
        api_secret="s",
        rest_client=MagicMock(),
        state=MagicMock(),
        testnet=True,
    )
    monkeypatch.setattr("core.ws_client.LoopThread", MagicMock())
    monkeypatch.setattr("core.ws_client.Spot", MagicMock())
    monkeypatch.setattr("core.ws_client.time.monotonic", lambda: 200.0)

    engine.start()
    assert engine.is_user_stream_stale(max_age_seconds=10.0, now=205.0) is False
    assert engine.is_user_stream_stale(max_age_seconds=10.0, now=215.0) is True
