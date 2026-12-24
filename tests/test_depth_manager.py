from unittest.mock import MagicMock

import pytest

from binance_sdk_spot.websocket_streams.models import PartialBookDepthResponse

from core.depth_manager import DepthCacheEngine

PAYLOAD = {
    "lastUpdateId": 1,
    "bids": [["100.5", "1.0"], ["100.4", "2.0"]],
    "asks": [["100.6", "3.0"], ["100.7", "4.0"]],
}


def _engine():
    e = DepthCacheEngine(["BTCUSDT"])
    e._started_at = 0.0
    return e


def test_on_depth_real_model_and_stale(monkeypatch):
    e = _engine()
    monkeypatch.setattr("core.depth_manager.time.monotonic", lambda: 100.0)
    e._on_depth("BTCUSDT", PartialBookDepthResponse.from_dict(PAYLOAD))
    bids, asks = e.get_orderbook("btcusdt", limit=1)
    assert bids == [[100.5, 1.0]] and asks == [[100.6, 3.0]]
    assert e.is_stale("BTCUSDT", 20.0, now=110.0) is False
    assert e.is_stale("BTCUSDT", 20.0, now=125.0) is True
    assert e.get_orderbook("ETHUSDT") == ([], [])


def test_orderbook_snapshot_includes_age_and_marks_missing_or_stale_book():
    e = _engine()
    e._on_depth("BTCUSDT", PAYLOAD)
    snapshot = e.get_orderbook_snapshot("BTCUSDT", now=e._last_update_ts["BTCUSDT"] + 0.5)
    assert snapshot.version == 1
    assert snapshot.age_seconds == pytest.approx(0.5)
    assert not snapshot.stale
    assert e.get_orderbook_snapshot("BTCUSDT", now=e._last_update_ts["BTCUSDT"] + 1.1).stale
    missing = e.get_orderbook_snapshot("ETHUSDT", now=10.0)
    assert missing.stale and missing.age_seconds is None


def test_orderbook_snapshot_preserves_event_and_receipt_timestamps():
    e = _engine()
    payload = {**PAYLOAD, "E": 1_700_000_000_123}
    e._on_depth("BTCUSDT", PartialBookDepthResponse.from_dict(payload))
    snapshot = e.get_orderbook_snapshot("BTCUSDT")
    assert snapshot.exchange_time_ms == 1_700_000_000_123
    assert snapshot.received_time_ms is not None


def test_update_symbols_add_remove():
    e = _engine()
    e._conn, e._loop = MagicMock(), MagicMock()
    handle = MagicMock()
    e._handles["BTCUSDT"] = handle
    agg_handle = MagicMock()
    e._agg_trade_handles["BTCUSDT"] = agg_handle
    e._loop.run.return_value = handle
    assert e.update_symbols(["ethusdt"]) == (["ETHUSDT"], ["BTCUSDT"])
    assert "ETHUSDT" in e._handles and "BTCUSDT" not in e._handles
    assert "BTCUSDT" not in e._agg_trade_handles
    agg_handle.unsubscribe.assert_called_once()
    handle.on.assert_called_once()
    e.stop()


def test_agg_trade_subscription_dispatches_callback():
    received = []
    e = DepthCacheEngine(["BTCUSDT"], on_agg_trade=lambda symbol, msg: received.append((symbol, msg)))
    e._conn, e._loop = MagicMock(), MagicMock()
    handle = MagicMock()
    e._loop.run.return_value = handle
    e._subscribe_agg_trade("BTCUSDT")
    callback = handle.on.call_args.args[1]
    callback({"a": 7})
    assert received == [("BTCUSDT", {"a": 7})]
