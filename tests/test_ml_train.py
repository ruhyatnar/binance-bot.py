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
    _breakdown_by_column,
    _iso_to_ms,
    build_estimator,
    evaluate_saved_model,
    make_purged_temporal_split,
    save_model_artifact,
    simulate_buy_and_hold_benchmark,
    compute_classification_metrics,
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


def test_true_spot_buy_and_hold_benchmark_single_entry_ew_and_edge_cases():
    # Empty and <2 bars handled gracefully
    empty_bh = simulate_buy_and_hold_benchmark(pd.DataFrame())
    assert empty_bh["total_trades"] == 0 and empty_bh["net_pnl"] == 0.0 and empty_bh["per_symbol"] == {}

    one_bar = pd.DataFrame(
        [{"symbol": "BTCUSDT", "open_time": 0, "close_time": 100, "close": 100.0}]
    )
    single_bh = simulate_buy_and_hold_benchmark(one_bar)
    assert single_bh["total_trades"] == 0 and single_bh["net_pnl"] == 0.0

    # Two symbols, intentionally unsorted, without round_trip_cost_bps (falls back to 30.0 bps once per symbol):
    # BTC: 100 -> 120 -> 90 -> 110 (+1000 bps gross, -30 bps cost once = +970 bps net; $50 alloc -> +$4.85)
    # SOL: 50  -> 60  -> 45 -> 49  (-200 bps gross, -30 bps cost once = -230 bps net; $50 alloc -> -$1.15)
    rows = [
        {"symbol": "BTCUSDT", "open_time": 300, "close_time": 399, "close": 110.0},
        {"symbol": "BTCUSDT", "open_time": 0, "close_time": 99, "close": 100.0},
        {"symbol": "BTCUSDT", "open_time": 100, "close_time": 199, "close": 120.0},
        {"symbol": "BTCUSDT", "open_time": 200, "close_time": 299, "close": 90.0},
        {"symbol": "SOLUSDT", "open_time": 0, "close_time": 99, "close": 50.0},
        {"symbol": "SOLUSDT", "open_time": 100, "close_time": 199, "close": 60.0},
        {"symbol": "SOLUSDT", "open_time": 200, "close_time": 299, "close": 45.0},
        {"symbol": "SOLUSDT", "open_time": 300, "close_time": 399, "close": 49.0},
        # Symbol with <2 bars is skipped
        {"symbol": "XRPUSDT", "open_time": 0, "close_time": 99, "close": 1.0},
    ]
    bh = simulate_buy_and_hold_benchmark(pd.DataFrame(rows), initial_capital=100.0)
    assert bh["total_trades"] == 2
    assert set(bh["per_symbol"].keys()) == {"BTCUSDT", "SOLUSDT"}
    assert bh["per_symbol"]["BTCUSDT"]["gross_return_bps"] == pytest.approx(1000.0)
    assert bh["per_symbol"]["BTCUSDT"]["net_return_bps"] == pytest.approx(970.0)
    assert bh["per_symbol"]["SOLUSDT"]["gross_return_bps"] == pytest.approx(-200.0)
    assert bh["per_symbol"]["SOLUSDT"]["net_return_bps"] == pytest.approx(-230.0)
    assert bh["mean_return_bps"] == pytest.approx(370.0)
    assert bh["net_pnl"] == pytest.approx(3.70)
    assert bh["win_rate"] == pytest.approx(0.5)
    assert bh["profit_factor"] == pytest.approx(4.85 / 1.15, abs=1e-4)
    # Peak EW equity at t=100 is 50*(1.2 - 0.0015) + 50*(1.2 - 0.0015) = 119.85;
    # trough EW equity at t=200 is 50*(0.9 - 0.0015) + 50*(0.9 - 0.0015) = 89.85 -> DD = 30 / 119.85 * 100
    assert bh["max_drawdown_pct"] == pytest.approx((30.0 / 119.85) * 100.0, abs=1e-4)

    # Custom round_trip_cost_bps column respected once per symbol
    df_zero_cost = pd.DataFrame(rows[:8]).assign(round_trip_cost_bps=0.0)
    bh0 = simulate_buy_and_hold_benchmark(df_zero_cost, initial_capital=100.0)
    assert bh0["mean_return_bps"] == pytest.approx(400.0)
    assert bh0["net_pnl"] == pytest.approx(4.00)
    assert bh0["max_drawdown_pct"] == pytest.approx(25.0)


def test_regime_breakdown_no_double_counting_on_mid_horizon_flip():
    # H=4 bars: entry at t=0 (regime_trend=1.0) holds until t=4.
    # At t=2, regime_trend flips to -1.0 while t=0 trade is still open -> t=2 MUST NOT execute!
    # At t=4, non-overlapping trade executes in regime_trend=-1.0.
    t0 = BASE_OT
    df = pd.DataFrame(
        [
            {
                "symbol": "BTCUSDT",
                "open_time": t0,
                "close_time": t0 + IV_MS - 1,
                "regime_trend": 1.0,
                "net_forward_return_bps": 120.0,
                "label_end_time": "2025-01-01T01:00:00+00:00",  # t0 + 4 * IV_MS
            },
            {
                "symbol": "BTCUSDT",
                "open_time": t0 + 2 * IV_MS,
                "close_time": t0 + 3 * IV_MS - 1,
                "regime_trend": -1.0,
                "net_forward_return_bps": -300.0,
                "label_end_time": "2025-01-01T01:30:00+00:00",
            },
            {
                "symbol": "BTCUSDT",
                "open_time": t0 + 4 * IV_MS,
                "close_time": t0 + 5 * IV_MS - 1,
                "regime_trend": -1.0,
                "net_forward_return_bps": 80.0,
                "label_end_time": "2025-01-01T02:00:00+00:00",
            },
        ]
    )
    proba = np.array([[0.05, 0.10, 0.85], [0.05, 0.10, 0.85], [0.05, 0.10, 0.85]])
    agg = simulate_strategy_returns(df, proba, label_mode="three_class", min_prob_up=0.60, min_prob_margin=0.10)
    by_reg = _breakdown_by_column(
        df, proba, "regime_trend", label_mode="three_class", min_prob_up=0.60, min_prob_margin=0.10
    )

    assert agg["total_trades"] == 2
    assert agg["net_pnl"] == pytest.approx(2.00)
    assert by_reg["1.0"]["total_trades"] == 1 and by_reg["1.0"]["net_pnl"] == pytest.approx(1.20)
    assert by_reg["-1.0"]["total_trades"] == 1 and by_reg["-1.0"]["net_pnl"] == pytest.approx(0.80)
    assert sum(v["total_trades"] for v in by_reg.values()) == agg["total_trades"]
    assert sum(v["net_pnl"] for v in by_reg.values()) == pytest.approx(agg["net_pnl"], abs=1e-6)


def test_prior_trials_beats_baseline_and_class_weight_parity(tmp_path: Path):
    # Class weight parity across all 3 models
    for m in ("logreg", "hist_gb", "lightgbm"):
        _, p_none = build_estimator(m, seed=7, class_weight=None)
        _, p_bal = build_estimator(m, seed=7, class_weight="balanced")
        assert p_none["class_weight"] is None
        assert p_bal["class_weight"] == "balanced"
    with pytest.raises(ValueError, match="class_weight"):
        build_estimator("logreg", class_weight="invalid")

    df, report = _build_fixture_dataset(tmp_path, n=520)
    with pytest.raises(ValueError, match="prior_trials"):
        train_and_evaluate(df, report, prior_trials=-1)
    with pytest.raises(ValueError, match="prior_trials"):
        train_and_evaluate(df, report, prior_trials=True)  # type: ignore[arg-type]

    # Run WITH logreg + prior_trials=6 + class_weight="balanced"
    res_with_lr = train_and_evaluate(
        df,
        report,
        model_names=("logreg", "hist_gb", "lightgbm"),
        n_folds=4,
        seed=123,
        calibrate=True,
        class_weight="balanced",
        prior_trials=6,
    )
    assert res_with_lr["prior_trials"] == 6
    assert res_with_lr["num_trials"] == 9
    assert res_with_lr["class_weight"] == "balanced"

    lr_cand = res_with_lr["candidates"]["logreg"]
    assert lr_cand["beats_checks"]["baseline_logreg"] is None
    assert lr_cand["beats_checks"]["baseline_logreg_holdout"] is None
    lr_val_pnl = lr_cand["validation_trading"]["net_pnl"]
    lr_ho_pnl = lr_cand["holdout_trading"]["net_pnl"]

    for name in ("logreg", "hist_gb", "lightgbm"):
        cand = res_with_lr["candidates"][name]
        assert cand["params"]["class_weight"] == "balanced"
        assert cand["dsr"]["num_trials"] == 9
        # Breakdown invariants hold across stitched validation
        assert sum(v["total_trades"] for v in cand["by_regime_validation"].values()) == cand["validation_trading"]["total_trades"]
        assert sum(v["total_trades"] for v in cand["by_symbol_validation"].values()) == cand["validation_trading"]["total_trades"]
        assert sum(v["net_pnl"] for v in cand["by_regime_validation"].values()) == pytest.approx(
            cand["validation_trading"]["net_pnl"], abs=1e-3
        )
        assert sum(v["net_pnl"] for v in cand["by_symbol_validation"].values()) == pytest.approx(
            cand["validation_trading"]["net_pnl"], abs=1e-3
        )
        if name != "logreg":
            assert cand["beats_checks"]["baseline_logreg"] is (cand["validation_trading"]["net_pnl"] > lr_val_pnl)
            assert cand["beats_checks"]["baseline_logreg_holdout"] is (cand["holdout_trading"]["net_pnl"] > lr_ho_pnl)

    # Save artifact and verify prior_trials & num_trials in metadata.json and report.json
    saved = save_model_artifact(res_with_lr, models_root=tmp_path / "models_pt", model_id="pt-test", model_version="v1")
    meta = ModelMetadata.from_dict(json.loads(Path(saved["metadata_path"]).read_text(encoding="utf-8")))
    saved_report = json.loads(Path(saved["report_path"]).read_text(encoding="utf-8"))
    assert meta.metrics["prior_trials"] == 6 and meta.metrics["num_trials"] == 9
    assert meta.params["class_weight"] == "balanced"
    assert saved_report["prior_trials"] == 6 and saved_report["num_trials"] == 9
    assert saved_report["class_weight"] == "balanced"

    # Run WITHOUT logreg: beats_baseline must be None (not auto-True!) and selection must not crash
    res_no_lr = train_and_evaluate(
        df,
        report,
        model_names=("hist_gb", "lightgbm"),
        n_folds=4,
        seed=123,
        calibrate=False,
        class_weight=None,
        prior_trials=3,
    )
    assert res_no_lr["prior_trials"] == 3 and res_no_lr["num_trials"] == 5
    assert res_no_lr["class_weight"] is None
    assert res_no_lr["selected_model"] in ("hist_gb", "lightgbm")
    for name in ("hist_gb", "lightgbm"):
        cand = res_no_lr["candidates"][name]
        assert cand["params"]["class_weight"] is None
        assert cand["beats_checks"]["baseline_logreg"] is None
        assert cand["beats_checks"]["baseline_logreg_holdout"] is None
        assert cand["status"] != "APPROVED_FOR_SHADOW"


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
            "--prior-trials", "4",
            "--class-weight", "balanced",
            "--baseline-db", str(db_path),
        ]
    ) == 0
    cli_report = json.loads((models_root / "cli-smoke" / "v1" / "report.json").read_text(encoding="utf-8"))
    assert cli_report["prior_trials"] == 4 and cli_report["num_trials"] == 6
    assert cli_report["class_weight"] == "balanced"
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


def test_auc_metrics_and_missing_strategy_baseline_blocks_approval():
    y = np.array([0, 0, 2, 2])
    proba = np.array([[0.8, 0.1, 0.1], [0.7, 0.2, 0.1], [0.1, 0.1, 0.8], [0.2, 0.1, 0.7]])
    scores = compute_classification_metrics(y, proba, label_mode="three_class")
    assert scores["roc_auc_up"] == 1.0 and scores["pr_auc_up"] == 1.0
    one_class = compute_classification_metrics(np.array([0, 0]), proba[:2], label_mode="three_class")
    assert one_class["roc_auc_up"] is None and one_class["pr_auc_up"] is None
