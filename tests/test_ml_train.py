"""WP3: purged temporal splits, reproducibility, calibration, trading simulation, and artifact integrity."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
pytest.importorskip("sklearn")
pytest.importorskip("lightgbm")
pytest.importorskip("joblib")

from core.history_store import HistoricalKlineStore
from ml.dataset import build_dataset_from_store
from ml.features import LabelConfig
from ml.schemas import ModelMetadata
from ml.train import (
    _iso_to_ms,
    evaluate_saved_model,
    make_purged_temporal_split,
    save_model_artifact,
    simulate_strategy_returns,
    train_and_evaluate,
)
from scripts.ml_train import main as ml_cli_main

IV_MS = 900_000
BASE_OT = 1_735_689_600_000


def _synthetic_klines(n: int = 520, *, seed: int = 42) -> list[dict]:
    rng = np.random.default_rng(seed)
    out = []
    price = 100.0
    for i in range(n):
        ot = BASE_OT + i * IV_MS
        ct = ot + IV_MS - 1
        step = float(rng.normal(0.0, 0.012))
        op = price
        cl = max(1.0, op * (1.0 + step))
        hi = max(op, cl) * (1.0 + abs(float(rng.normal(0.0, 0.004))))
        lo = min(op, cl) * (1.0 - abs(float(rng.normal(0.0, 0.004))))
        vol = float(rng.uniform(20.0, 300.0))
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
        price = cl
    return out


def _build_fixture_dataset(tmp_path: Path, n: int = 520, label_mode: str = "three_class"):
    db_path = tmp_path / f"hist_{label_mode}.db"
    with HistoricalKlineStore(db_path) as store:
        store.upsert_klines("BTCUSDT", "15m", _synthetic_klines(n, seed=1))
        store.upsert_klines("SOLUSDT", "15m", _synthetic_klines(n, seed=2))
        cfg = LabelConfig(horizon_bars=4, fee_bps_per_side=10.0, slippage_bps_per_side=5.0, neutral_threshold_bps=15.0, label_mode=label_mode)
        return build_dataset_from_store(
            store,
            symbols=["BTCUSDT", "SOLUSDT"],
            timeframe="15m",
            label_config=cfg,
            as_of_ms=BASE_OT + (n + 1) * IV_MS,
        )


def test_purged_temporal_split_has_zero_overlap_and_embargo(tmp_path: Path):
    df, _ = _build_fixture_dataset(tmp_path, n=320)
    split = make_purged_temporal_split(df, interval_ms=IV_MS, horizon_bars=4, n_folds=4, holdout_ratio=0.20)
    close_times = df["close_time"].to_numpy(dtype=np.int64)
    end_times = np.asarray([_iso_to_ms(v) for v in df["label_end_time"]], dtype=np.int64)

    # Dev never overlaps holdout in features or label horizon
    assert close_times[split.dev_idx].max() <= split.holdout_start_ms - split.embargo_ms
    assert end_times[split.dev_idx].max() < split.holdout_start_ms
    assert close_times[split.holdout_idx].min() >= split.holdout_start_ms
    assert split.holdout_purged_rows > 0

    for f in split.folds:
        assert close_times[f.train_idx].max() <= f.val_start_ms - f.embargo_ms
        assert end_times[f.train_idx].max() < f.val_start_ms
        assert f.purged_rows > 0
        assert len(set(f.train_idx).intersection(set(f.val_idx))) == 0


def test_non_overlapping_trading_simulation():
    # Two overlapping BTCUSDT signals at t=0 and t=1 (both end at t+2); only t=0 may be taken
    df = pd.DataFrame(
        [
            {"symbol": "BTCUSDT", "open_time": 0, "close_time": 100, "net_forward_return_bps": 100.0, "label_end_time": "2025-01-01T00:00:01+00:00"},
            {"symbol": "BTCUSDT", "open_time": 500, "close_time": 600, "net_forward_return_bps": 500.0, "label_end_time": "2025-01-01T00:00:02+00:00"},
            {"symbol": "BTCUSDT", "open_time": _iso_to_ms("2025-01-01T00:00:02+00:00"), "close_time": _iso_to_ms("2025-01-01T00:00:02+00:00") + 100, "net_forward_return_bps": -50.0, "label_end_time": "2025-01-01T00:00:03+00:00"},
        ]
    )
    proba = np.array([[0.1, 0.1, 0.8], [0.1, 0.1, 0.8], [0.1, 0.1, 0.8]])
    sim = simulate_strategy_returns(df, proba, label_mode="three_class", min_prob_up=0.6, min_prob_margin=0.1)
    assert sim["total_trades"] == 2
    assert sim["mean_return_bps"] == pytest.approx(25.0)
    assert sim["profit_factor"] == pytest.approx(2.0)


def test_train_reproducible_artifact_checksum_and_tamper_rejected(tmp_path: Path):
    df, report = _build_fixture_dataset(tmp_path, n=520)
    r1 = train_and_evaluate(
        df, report, model_names=("logreg", "hist_gb", "lightgbm"), n_folds=4, seed=123, calibrate=True
    )
    r2 = train_and_evaluate(
        df, report, model_names=("logreg", "hist_gb", "lightgbm"), n_folds=4, seed=123, calibrate=True
    )
    assert r1["num_trials"] == 3
    for name in ("logreg", "hist_gb", "lightgbm"):
        assert r1["candidates"][name]["validation_classification"] == r2["candidates"][name]["validation_classification"]
        assert r1["candidates"][name]["holdout_trading"] == r2["candidates"][name]["holdout_trading"]
        assert r1["candidates"][name]["status"] in ("REJECTED", "RESEARCH_ONLY", "APPROVED_FOR_SHADOW")

    # Save immutable artifact and verify metadata schema + checksum
    models_root = tmp_path / "models"
    saved = save_model_artifact(r1, models_root=models_root, model_id="mvp-test", model_version="v1")
    meta = ModelMetadata.from_dict(json.loads(Path(saved["metadata_path"]).read_text(encoding="utf-8")))
    assert meta.artifact_sha256 == hashlib.sha256(Path(saved["artifact_path"]).read_bytes()).hexdigest()
    assert meta.feature_schema_version == report["feature_schema_version"]
    assert "sklearn" in meta.dependency_versions and "lightgbm" in meta.dependency_versions

    # Immutable directory cannot be overwritten, traversal rejected
    with pytest.raises(FileExistsError):
        save_model_artifact(r1, models_root=models_root, model_id="mvp-test", model_version="v1")
    with pytest.raises(ValueError, match="model_id"):
        save_model_artifact(r1, models_root=models_root, model_id="../escape", model_version="v1")

    # Evaluate saved model succeeds, then fails closed when artifact is corrupted
    ev = evaluate_saved_model(saved["model_dir"], df, report)
    assert ev["model_id"] == "mvp-test" and ev["rows"] == len(df)
    Path(saved["artifact_path"]).write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="checksum"):
        evaluate_saved_model(saved["model_dir"], df, report)


def test_cli_train_and_evaluate_end_to_end(tmp_path: Path):
    db_path = tmp_path / "cli.db"
    with HistoricalKlineStore(db_path) as store:
        store.upsert_klines("BTCUSDT", "15m", _synthetic_klines(420, seed=9))
    ds_base = tmp_path / "ds"
    assert ml_cli_main(
        [
            "build-dataset",
            "--db-path", str(db_path),
            "--symbols", "BTCUSDT",
            "--timeframe", "15m",
            "--horizon", "4",
            "--as-of-ms", str(BASE_OT + 421 * IV_MS),
            "--output", str(ds_base),
            "--format", "csv",
        ]
    ) == 0
    ds_csv = str(tmp_path / "ds.csv")
    models_root = tmp_path / "models"
    assert ml_cli_main(
        [
            "train",
            "--dataset", ds_csv,
            "--models-root", str(models_root),
            "--model-id", "cli-smoke",
            "--model-version", "v1",
            "--models", "logreg,lightgbm",
            "--folds", "4",
        ]
    ) == 0
    eval_out = tmp_path / "eval.json"
    assert ml_cli_main(
        [
            "evaluate",
            "--model-dir", str(models_root / "cli-smoke" / "v1"),
            "--dataset", ds_csv,
            "--output", str(eval_out),
        ]
    ) == 0
    assert json.loads(eval_out.read_text(encoding="utf-8"))["model_id"] == "cli-smoke"
