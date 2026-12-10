from __future__ import annotations

import gzip
import json
import queue
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from core.depth_manager import OrderBookSnapshot
from core.microstructure_observer import MicrostructureObserver
from core.microstructure_recorder import MicrostructureRecorder


class _FakeDepthEngine:
    def __init__(self, symbols, testnet, on_agg_trade):
        self.symbols = list(symbols)
        self.testnet = testnet
        self.on_agg_trade = on_agg_trade
        self.started = False
        self.stopped = False
        self.stale = False

    def update_symbols(self, symbols):
        before = set(self.symbols)
        desired = list(symbols)
        self.symbols = desired
        return [s for s in desired if s not in before], [s for s in before if s not in desired]

    def get_orderbook_snapshot(self, symbol, limit, max_age_seconds, now):
        return OrderBookSnapshot(
            version=3,
            bids=((100.0, 2.0), (99.0, 1.0)),
            asks=((102.0, 1.0), (103.0, 1.0)),
            age_seconds=0.1,
            stale=self.stale,
            exchange_time_ms=1_700_000_000_000,
            received_time_ms=1_700_000_000_100,
        )

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def should_rotate(self):
        return False

    def has_agg_trade_subscription(self, symbol):
        return True

    def force_restart(self):
        pass


class _FakeRecorder:
    def __init__(self, directory):
        self.samples = []
        self.started = False
        self.stopped = False
        self.sample_event = threading.Event()

    def start(self):
        self.started = True

    def record(self, sample):
        self.samples.append(sample)
        self.sample_event.set()
        return True

    def stop(self):
        self.stopped = True


def _trade(trade_id: int) -> dict[str, object]:
    return {
        "a": trade_id,
        "p": "100",
        "q": "1",
        "T": 1_700_000_000_000 + trade_id,
        "m": False,
    }


def _observer(monkeypatch, symbols=("BTCUSDT",)):
    import core.microstructure_observer as observer_module

    monkeypatch.setattr(observer_module, "DepthCacheEngine", _FakeDepthEngine)
    monkeypatch.setattr(observer_module, "MicrostructureRecorder", _FakeRecorder)
    return MicrostructureObserver(list(symbols))


def test_observer_uses_public_mainnet_depth_and_emits_research_snapshot(monkeypatch):
    observer = _observer(monkeypatch)
    observer._on_agg_trade("BTCUSDT", _trade(1))
    sample = observer.snapshot("BTCUSDT")
    assert observer._depth_engine.testnet is False
    assert sample["orderbook_valid"] is True
    assert sample["obi"] is not None
    assert sample["depth_exchange_time_ms"] == 1_700_000_000_000
    assert sample["trade_time_ms"] == 1_700_000_000_001
    assert sample["cvd_60s_valid"] is False
    with pytest.raises(KeyError):
        observer.snapshot("ETHUSDT")


def test_observer_limits_and_updates_symbol_subscriptions(monkeypatch):
    observer = _observer(monkeypatch)
    assert observer.update_symbols(["ethusdt", "BTCUSDT"]) == (
        ["ETHUSDT"],
        [],
    )
    assert observer.symbols == ["ETHUSDT", "BTCUSDT"]
    with pytest.raises(ValueError):
        observer.update_symbols([f"COIN{idx}USDT" for idx in range(11)])
    with pytest.raises(ValueError):
        observer.update_symbols(["BTC/USDT"])


def test_observer_start_samples_and_stops_cleanly(monkeypatch):
    observer = _observer(monkeypatch)
    observer.start()
    assert observer.request_candidate_sample("BTCUSDT", 1_700_000_000_000)
    assert not observer.request_candidate_sample("BTCUSDT", 1_700_000_000_000)
    deadline = time.monotonic() + 1.0
    while (
        not any(sample.get("sample_type") == "candidate" for sample in observer._recorder.samples)
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    assert any(sample.get("sample_type") == "candidate" for sample in observer._recorder.samples)
    candidate = next(sample for sample in observer._recorder.samples if sample["sample_type"] == "candidate")
    assert candidate["candidate_candle_key"] == 1_700_000_000_000
    assert observer._recorder.sample_event.wait(timeout=1.0)
    observer.stop()
    assert observer._depth_engine.started and observer._depth_engine.stopped
    assert observer._recorder.started and observer._recorder.stopped


def test_observer_fails_closed_when_agg_trade_subscription_is_missing(monkeypatch):
    observer = _observer(monkeypatch)
    observer._depth_engine.has_agg_trade_subscription = lambda _symbol: False
    with pytest.raises(RuntimeError, match="aggTrade subscription unavailable"):
        observer.start()
    assert observer._depth_engine.stopped
    assert observer._recorder.started is False


def test_observer_marks_stale_orderbook_features_invalid(monkeypatch):
    observer = _observer(monkeypatch)
    observer._depth_engine.stale = True
    sample = observer.snapshot("BTCUSDT")
    assert sample["depth_stale"] is True
    assert sample["orderbook_valid"] is False
    assert sample["obi"] is None


def test_recorder_writes_gzip_jsonl_and_expires_only_old_partitions(tmp_path):
    old_date = (datetime.now(timezone.utc).date() - timedelta(days=46)).isoformat()
    expired = tmp_path / f"{old_date}.jsonl.gz"
    expired.write_bytes(b"old")
    unrelated = tmp_path / "keep.txt"
    unrelated.write_text("keep", encoding="utf-8")
    recorder = MicrostructureRecorder(tmp_path)
    recorder.start()
    receipt = datetime.now(timezone.utc).isoformat()
    assert recorder.record({"receipt_time_utc": receipt, "sample_type": "periodic"})
    recorder.stop()

    assert not expired.exists()
    assert unrelated.exists()
    partition_date = datetime.fromisoformat(receipt).date().isoformat()
    output = tmp_path / f"{partition_date}.jsonl.gz"
    with gzip.open(output, "rt", encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle]
    assert rows == [{"receipt_time_utc": receipt, "sample_type": "periodic"}]


def test_recorder_counts_disk_write_failures(tmp_path, monkeypatch):
    recorder = MicrostructureRecorder(tmp_path)
    opened = threading.Event()

    def fail_open(*args, **kwargs):
        opened.set()
        raise OSError("disk unavailable")

    monkeypatch.setattr("core.microstructure_recorder.gzip.open", fail_open)
    recorder.start()
    assert recorder.record(
        {"receipt_time_utc": datetime.now(timezone.utc).isoformat()}
    )
    assert opened.wait(timeout=1.0)
    deadline = time.monotonic() + 1.0
    while recorder.dropped_records == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    recorder.stop()
    assert recorder.dropped_records == 1


def test_recorder_queue_overflow_is_non_blocking_and_counted(tmp_path, monkeypatch):
    recorder = MicrostructureRecorder(tmp_path)
    recorder._queue = queue.Queue(maxsize=1)
    started = threading.Event()
    release = threading.Event()

    def hold_writer():
        started.set()
        release.wait(timeout=2.0)

    monkeypatch.setattr(recorder, "_write_loop", hold_writer)
    recorder.start()
    assert started.wait(timeout=1.0)
    sample = {"receipt_time_utc": datetime.now(timezone.utc).isoformat()}
    assert recorder.record(sample)
    assert not recorder.record(sample)
    assert recorder.dropped_records == 1
    release.set()
    recorder.stop()
