import gzip
import json
from datetime import datetime, timedelta, timezone

from scripts import microstructure_phase3_report as p3


def _row(symbol, t, mid, kind="periodic", obi=0.5):
    return {
        "schema_version": 1, "sample_type": kind, "symbol": symbol,
        "receipt_time_utc": t.isoformat(), "mid": mid, "obi": obi,
        "microprice_delta_bps": 1.0, "orderbook_valid": True, "depth_stale": False,
        "cvd_60s_valid": True, "cvd_60s_imbalance": 0.2,
    }


def _write(tmp_path, hours=10):
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        _row(s, t0 + timedelta(seconds=5 * i), 100 + i * 0.01)
        for s in p3.CORE_SYMBOLS for i in range(hours * 720)
    ]
    rows.sort(key=lambda r: r["receipt_time_utc"])
    with gzip.open(tmp_path / "2026-01-01.jsonl.gz", "wt") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")


def test_periodic_source_never_passes_gate(tmp_path):
    _write(tmp_path)
    report = p3.evaluate(p3.load_samples(tmp_path), "periodic")
    assert report["gate_passed"] is False
    assert report["symbols"]["BTCUSDT"]["events_total"] > 0
    assert report["symbols"]["BTCUSDT"]["B0"]["n"] > 0


def test_candidate_gate_requires_30_days(tmp_path):
    _write(tmp_path)
    report = p3.evaluate(p3.load_samples(tmp_path), "candidate")
    assert report["gate_passed"] is False
    assert any("30 days" in n for n in report["gate_notes"])


def test_corrupt_partition_raises(tmp_path):
    _write(tmp_path)
    path = tmp_path / "2026-01-01.jsonl.gz"
    path.write_bytes(path.read_bytes()[:-50])
    try:
        p3.load_samples(tmp_path)
    except (EOFError, OSError):
        return
    raise AssertionError("truncated gzip must not be silently accepted")
