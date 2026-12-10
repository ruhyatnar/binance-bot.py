"""Tests for local SQLite WAL HistoricalKlineStore and CLI download-data."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import main
from core.history_store import HistoricalKlineStore, interval_to_ms


def test_history_store_wal_idempotent_upsert_and_range_queries(tmp_path: Path) -> None:
    db_file = tmp_path / "hist.db"
    with HistoricalKlineStore(db_file) as store:
        mode = store._conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        raw_rows = [
            [60_000, "100", "102", "99", "101", "10.0", 119_999],
            [0, "99", "100", "98", "100", "8.0", 59_999],
            [120_000, "101", "103", "100", "102", "15.0", 179_999],
        ]
        inserted = store.upsert_klines("btcusdt", "1m", raw_rows)
        assert inserted == 3

        # Duplicate open_time overwrites cleanly instead of duplicating
        store.upsert_klines(
            "BTCUSDT",
            "1m",
            [{"open_time": 60_000, "close_time": 119_999, "open": "100", "high": "105", "low": "99", "close": "104", "volume": "22.0"}],
        )
        cov = store.get_coverage("BTCUSDT", "1m")
        assert cov == {"count": 3, "min_open_time": 0, "max_open_time": 120_000}

        loaded = store.load_klines("BTCUSDT", "1m")
        assert [c["open_time"] for c in loaded] == [0, 60_000, 120_000]
        assert loaded[1]["close"] == "104"
        assert loaded[1]["close_time"] == 119_999

        # Tail limit returns most recent N in chronological order
        recent = store.load_klines("BTCUSDT", "1m", limit=2)
        assert [c["open_time"] for c in recent] == [60_000, 120_000]

        # Window filter
        ranged = store.load_klines("BTCUSDT", "1m", start_ms=60_000, end_ms=120_000)
        assert [c["open_time"] for c in ranged] == [60_000, 120_000]


def test_history_store_incremental_sync_fetches_only_missing_gaps(tmp_path: Path) -> None:
    calls: list[tuple[int, int]] = []
    iv_ms = interval_to_ms("5m")

    def fake_fetcher(sym: str, iv: str, start_ms: int, end_ms: int) -> list[list[object]]:
        calls.append((start_ms, end_ms))
        out = []
        t = ((start_ms + iv_ms - 1) // iv_ms) * iv_ms if start_ms % iv_ms != 0 else start_ms
        while t <= end_ms:
            out.append([t, "100", "101", "99", "100.5", "50", t + iv_ms - 1])
            t += iv_ms
        return out

    with HistoricalKlineStore(tmp_path / "inc.db") as store:
        base_start = 10 * iv_ms
        base_end = 15 * iv_ms
        res1 = store.sync_from_binance(
            "SOLUSDT",
            "5m",
            start_ms=base_start,
            end_ms=base_end,
            sleep_sec=0.0,
            fetcher=fake_fetcher,
        )
        assert res1["stored"] == 6
        assert len(calls) == 1

        # Re-syncing identical range should do 0 fetches
        res2 = store.sync_from_binance(
            "SOLUSDT",
            "5m",
            start_ms=base_start,
            end_ms=base_end,
            sleep_sec=0.0,
            fetcher=fake_fetcher,
        )
        assert res2["fetched"] == 0
        assert res2["total"] == 6
        assert len(calls) == 1

        # Extending both head and tail only fetches missing head & missing tail
        res3 = store.sync_from_binance(
            "SOLUSDT",
            "5m",
            start_ms=5 * iv_ms,
            end_ms=20 * iv_ms,
            sleep_sec=0.0,
            fetcher=fake_fetcher,
        )
        assert len(calls) == 3
        assert res3["total"] == 16


def test_cli_download_data_subcommand(tmp_path: Path, capsys) -> None:
    db_file = tmp_path / "cli_hist.db"
    assert main.cli_main(["--help"]) == 0
    assert "download-data" in capsys.readouterr().out

    with patch("core.history_store.fetch_public_klines") as fetch_mock:
        fetch_mock.return_value = [
            {
                "open_time": 1_700_000_000_000,
                "close_time": 1_700_000_299_999,
                "open": "100",
                "high": "101",
                "low": "99",
                "close": "100.5",
                "volume": "10",
            }
        ]
        rc = main.cli_main(
            [
                "download-data",
                "--symbols",
                "BTCUSDT,ETHUSDT",
                "--interval",
                "5m",
                "--htf-interval",
                "15m",
                "--days",
                "2",
                "--db-path",
                str(db_file),
            ]
        )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["results"]["BTCUSDT"]["5m"]["total"] == 1
    assert out["results"]["ETHUSDT"]["15m"]["total"] == 1
    assert fetch_mock.call_count == 4


def test_fetch_public_klines_reuses_single_httpx_client() -> None:
    from unittest.mock import MagicMock
    import core.history_store as hs

    clients_created: list[MagicMock] = []
    iv_ms = interval_to_ms("1m")
    t0 = 1_700_000_000_000

    class _FakeResp:
        def __init__(self, data):
            self.content = json.dumps(data).encode("utf-8")

        def raise_for_status(self) -> None:
            return None

    def _make_client(**_kwargs):
        inst = MagicMock()
        call_idx = {"n": 0}

        def _get(_url: str):
            idx = call_idx["n"]
            call_idx["n"] += 1
            if idx == 0:
                rows = [[t0 + i * iv_ms, "100", "101", "99", "100", "10", t0 + (i + 1) * iv_ms - 1] for i in range(1000)]
                return _FakeResp(rows)
            return _FakeResp([[t0 + 1000 * iv_ms, "100", "101", "99", "100", "10", t0 + 1001 * iv_ms - 1]])

        inst.get.side_effect = _get
        clients_created.append(inst)
        return inst

    with patch.object(hs.httpx, "Client", side_effect=_make_client):
        rows = hs.fetch_public_klines(
            "BTCUSDT",
            "1m",
            start_ms=t0,
            end_ms=t0 + 1005 * iv_ms,
            sleep_sec=0.0,
        )

    assert len(rows) == 1001
    assert len(clients_created) == 1
    assert clients_created[0].get.call_count == 2
    clients_created[0].close.assert_called_once()
