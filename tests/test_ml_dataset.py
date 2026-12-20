"""WP2: reproducible dataset builder, quality report, parquet fallback, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")

from core.history_store import HistoricalKlineStore
from ml.dataset import build_dataset_from_store, has_pyarrow, save_dataset
from ml.features import (
    FEATURE_NAMES_BASE,
    FEATURE_NAMES_WITH_BTC,
    FEATURE_SCHEMA_VERSION_BTC,
    LabelConfig,
    METADATA_COLUMNS,
)
from scripts.ml_train import main as ml_cli_main

IV_MS = 900_000  # 15m
BASE_OT = 1_735_689_600_000  # 2025-01-01T00:00:00Z


def _make_klines(n: int, *, base_price: float = 100.0, seed: int = 1) -> list[dict]:
    rng = np.random.default_rng(seed)
    out = []
    p = base_price
    for i in range(n):
        ot = BASE_OT + i * IV_MS
        ct = ot + IV_MS - 1
        op = p
        cl = max(1.0, op * (1.0 + float(rng.normal(0.0, 0.008))))
        hi = max(op, cl) * (1.0 + abs(float(rng.normal(0.0, 0.002))))
        lo = min(op, cl) * (1.0 - abs(float(rng.normal(0.0, 0.002))))
        vol = float(rng.uniform(50.0, 500.0))
        out.append(
            {
                "open_time": ot,
                "close_time": ct,
                "open": f"{op:.6f}",
                "high": f"{hi:.6f}",
                "low": f"{lo:.6f}",
                "close": f"{cl:.6f}",
                "volume": f"{vol:.4f}",
            }
        )
        p = cl
    return out


def test_build_dataset_filters_unclosed_invalid_gaps_and_is_reproducible(tmp_path: Path):
    db_path = tmp_path / "hist.db"
    btc = _make_klines(120, base_price=50000.0, seed=10)
    sol = _make_klines(120, base_price=150.0, seed=20)

    # Inject a gap into SOL (drop index 95) and an invalid bar (high < low) at index 90
    sol_dirty = [dict(r) for i, r in enumerate(sol) if i != 95]
    sol_dirty[90]["high"] = "1.0"
    sol_dirty[90]["low"] = "9999.0"

    # Last bar (119) is unclosed relative to as_of_ms at bar 118 close_time
    as_of_ms = btc[118]["close_time"]

    with HistoricalKlineStore(db_path) as store:
        store.upsert_klines("BTCUSDT", "15m", btc)
        store.upsert_klines("SOLUSDT", "15m", sol_dirty)

        cfg = LabelConfig(horizon_bars=4, fee_bps_per_side=10.0, slippage_bps_per_side=5.0, neutral_threshold_bps=20.0)
        df1, r1 = build_dataset_from_store(
            store,
            symbols=["BTCUSDT", "SOLUSDT"],
            timeframe="15m",
            label_config=cfg,
            include_btc_context=True,
            as_of_ms=as_of_ms,
        )
        df2, r2 = build_dataset_from_store(
            store,
            symbols=["BTCUSDT", "SOLUSDT"],
            timeframe="15m",
            label_config=cfg,
            include_btc_context=True,
            as_of_ms=as_of_ms,
        )

    assert r1["dataset_sha256"] == r2["dataset_sha256"]
    pd.testing.assert_frame_equal(df1, df2)
    assert r1["feature_schema_version"] == FEATURE_SCHEMA_VERSION_BTC
    assert set(FEATURE_NAMES_WITH_BTC).isdisjoint(set(METADATA_COLUMNS))
    assert r1["per_symbol"]["BTCUSDT"]["unclosed_dropped"] == 1
    assert r1["per_symbol"]["SOLUSDT"]["unclosed_dropped"] == 1
    assert r1["per_symbol"]["SOLUSDT"]["invalid_rows_dropped"] == 1
    assert r1["per_symbol"]["SOLUSDT"]["gap_count"] >= 1
    assert r1["per_symbol"]["SOLUSDT"]["gap_invalidated_labels"] >= 1
    assert df1["close_time"].max() <= as_of_ms
    assert df1["label"].notna().all()


def test_save_dataset_fallback_and_cli_build_dataset(tmp_path: Path):
    db_path = tmp_path / "hist.db"
    with HistoricalKlineStore(db_path) as store:
        store.upsert_klines("BTCUSDT", "15m", _make_klines(100, base_price=40000.0, seed=5))
        as_of_ms = BASE_OT + 100 * IV_MS

        df, report = build_dataset_from_store(
            store,
            symbols=["BTCUSDT"],
            timeframe="15m",
            label_config=LabelConfig(horizon_bars=4),
            as_of_ms=as_of_ms,
        )

    if not has_pyarrow():
        with pytest.raises(RuntimeError, match="pyarrow"):
            save_dataset(df, report, tmp_path / "out.parquet", file_format="parquet")

    out_path = tmp_path / "ds_out"
    rc = ml_cli_main(
        [
            "build-dataset",
            "--db-path",
            str(db_path),
            "--symbols",
            "BTCUSDT",
            "--timeframe",
            "15m",
            "--horizon",
            "4",
            "--as-of-ms",
            str(as_of_ms),
            "--output",
            str(out_path),
            "--format",
            "auto",
        ]
    )
    assert rc == 0
    expected_csv = tmp_path / ("ds_out.parquet" if has_pyarrow() else "ds_out.csv")
    assert expected_csv.is_file()
    report_file = Path(str(expected_csv) + ".report.json")
    loaded = json.loads(report_file.read_text(encoding="utf-8"))
    assert loaded["dataset_sha256"] == report["dataset_sha256"]
    assert loaded["feature_names"] == list(FEATURE_NAMES_BASE)
    assert loaded["total_rows"] == len(df)
    if not has_pyarrow():
        assert loaded["parquet_fallback_to_csv"] is True
        # Second build produces byte-identical CSV
        out2 = tmp_path / "ds_out2.csv"
        save_dataset(df, report, out2, file_format="csv")
        assert out2.read_bytes() == expected_csv.read_bytes()


def test_empty_dataset_keeps_label_columns(tmp_path: Path):
    db_path = tmp_path / "empty.db"
    with HistoricalKlineStore(db_path) as store:
        df, report = build_dataset_from_store(
            store,
            symbols=["BTCUSDT"],
            timeframe="15m",
            as_of_ms=BASE_OT + IV_MS,
        )
    assert len(df) == 0
    assert report["total_rows"] == 0
    assert "label" in df.columns and "net_forward_return_bps" in df.columns
