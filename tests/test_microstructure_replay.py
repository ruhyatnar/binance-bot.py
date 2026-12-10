from __future__ import annotations

import gzip
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from scripts.backtest import run_backtest
import scripts.microstructure_replay as replay_mod
from scripts.microstructure_replay import load_replay_manifest, run_replay
from strategy.microstructure_replay import (
    MicrostructureEntryFilter,
    MicrostructureSample,
    MicrostructureSnapshotIndex,
    block_bootstrap_mean_ci,
)
from strategy.validation import run_walk_forward_optimization


def _sample(
    *,
    receipt_ms: int,
    sample_type: str = "periodic",
    depth_ms: int | None = None,
    trade_ms: int | None = None,
    obi: float | None = 0.2,
    microprice_delta_bps: float | None = 0.3,
    cvd_valid: bool = True,
    cvd_imbalance: float | None = 0.2,
    depth_stale: bool = False,
    orderbook_valid: bool = True,
) -> MicrostructureSample:
    return MicrostructureSample(
        symbol="BTCUSDT",
        receipt_time_ms=receipt_ms,
        sample_type=sample_type,
        depth_exchange_time_ms=receipt_ms if depth_ms is None else depth_ms,
        depth_stale=depth_stale,
        orderbook_valid=orderbook_valid,
        obi=obi,
        microprice_delta_bps=microprice_delta_bps,
        trade_time_ms=receipt_ms if trade_ms is None else trade_ms,
        cvd_60s_valid=cvd_valid,
        cvd_60s_imbalance=cvd_imbalance,
    )


def _config() -> AppConfig:
    return AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=120,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
            chase_guard_pct=0.0,
            knife_guard_pct=0.0,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=3.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=1.0,
            symbol_cooldown_seconds=0,
        ),
    )


def _candles() -> list[dict[str, object]]:
    prices = ["100.0", "100.5", "102.5", "104.0", "106.0", "105.0"]
    return [
        {
            "open_time": 1_700_000_000_000 + i * 60_000,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": "100",
        }
        for i, price in enumerate(prices)
    ]


def _record(receipt_time: str, *, sample_type: str = "periodic") -> dict[str, object]:
    stamp_ms = int(datetime.fromisoformat(receipt_time).timestamp() * 1_000)
    return {
        "schema_version": 1,
        "sample_type": sample_type,
        "market_data_source": "binance_spot_mainnet",
        "symbol": "BTCUSDT",
        "receipt_time_utc": receipt_time,
        "depth_exchange_time_ms": stamp_ms,
        "depth_received_time_utc": receipt_time,
        "depth_age_ms": 0.0,
        "depth_stale": False,
        "depth_version": 1,
        "best_bid": 99.0,
        "best_ask": 101.0,
        "mid": 100.0,
        "obi": 0.2,
        "microprice": 100.1,
        "microprice_delta_bps": 0.3,
        "orderbook_valid": True,
        "trade_time_ms": stamp_ms,
        "trade_received_time_utc": receipt_time,
        "cvd_60s_quote": 1.0,
        "cvd_60s_imbalance": 0.2,
        "cvd_60s_valid": True,
        "cvd_300s_quote": 1.0,
        "cvd_300s_imbalance": 0.2,
        "cvd_300s_valid": True,
    }


def test_snapshot_index_uses_causal_periodic_sample_and_checks_freshness() -> None:
    index = MicrostructureSnapshotIndex(
        [
            _sample(receipt_ms=1_000),
            _sample(receipt_ms=1_500, sample_type="candidate", obi=-0.5),
            _sample(receipt_ms=2_000, depth_ms=1_000, obi=-0.2),
        ]
    )

    assert index.decide("BTCUSDT", 1_500, "M1").allowed
    stale = index.decide("BTCUSDT", 2_001, "M1")
    assert stale.allowed is False
    assert stale.reason == "stale_depth"
    latest = index.decide("BTCUSDT", 2_000, "M1")
    assert latest.allowed is False
    assert latest.reason == "obi_not_positive"


def test_snapshot_index_rejects_future_exchange_event() -> None:
    index = MicrostructureSnapshotIndex(
        [_sample(receipt_ms=1_000, depth_ms=1_001)]
    )
    decision = index.decide("BTCUSDT", 1_500, "M1")
    assert decision.allowed is False
    assert decision.reason == "invalid_depth_timestamp"


def test_snapshot_index_rejects_duplicate_and_out_of_order_periodic_samples() -> None:
    sample = _sample(receipt_ms=1_000)
    with pytest.raises(ValueError, match="duplicate periodic"):
        MicrostructureSnapshotIndex([sample, sample])
    with pytest.raises(ValueError, match="out-of-order periodic"):
        MicrostructureSnapshotIndex(
            [_sample(receipt_ms=2_000), _sample(receipt_ms=1_000)]
        )


def test_cvd_filter_requires_fresh_trade_and_valid_window() -> None:
    stale_index = MicrostructureSnapshotIndex(
        [_sample(receipt_ms=10_000, trade_ms=4_000)]
    )
    stale = stale_index.decide("BTCUSDT", 10_000, "M3")
    assert stale.allowed is False
    assert stale.reason == "stale_aggtrade"

    invalid_index = MicrostructureSnapshotIndex(
        [_sample(receipt_ms=10_000, cvd_valid=False)]
    )
    invalid = invalid_index.decide("BTCUSDT", 10_000, "M3")
    assert invalid.allowed is False
    assert invalid.reason == "invalid_cvd_coverage"


def test_block_bootstrap_ci_is_deterministic_and_requires_enough_blocks() -> None:
    first = block_bootstrap_mean_ci([0.1, -0.02, 0.05, 0.03, -0.01], simulations=100)
    second = block_bootstrap_mean_ci([0.1, -0.02, 0.05, 0.03, -0.01], simulations=100)
    assert first == second
    assert first["status"] == "ok"
    assert first["ci_95"][0] <= first["mean"] <= first["ci_95"][1]

    insufficient = block_bootstrap_mean_ci([0.1, -0.02])
    assert insufficient["status"] == "insufficient_data"
    assert insufficient["ci_95"] is None


def test_entry_filter_counts_independent_candidates_and_holdout_only() -> None:
    index = MicrostructureSnapshotIndex([_sample(receipt_ms=10_000_000)])
    gate = MicrostructureEntryFilter(
        index,
        "BTCUSDT",
        "B0",
        earliest_decision_time_ms=10_000_000,
    )

    assert gate(9_000_000) is False
    assert gate(10_000_000) is True
    assert gate(10_000_000 + 5 * 60_000) is True
    assert gate(10_000_000 + 15 * 60_000) is True
    assert gate.stats.to_dict() == {
        "candidates": 3,
        "independent_candidates": 2,
        "allowed": 3,
        "rejected": {},
    }


def test_gzip_loader_validates_schema_and_indexes_periodic_records(tmp_path) -> None:
    path = tmp_path / "samples.jsonl.gz"
    record = _record("2026-12-10T00:00:00+00:00")
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
        stream.write(json.dumps(_record("2026-12-10T00:00:01+00:00", sample_type="candidate")) + "\n")

    index = MicrostructureSnapshotIndex.from_gzip_jsonl([path])
    assert index.record_count == 2
    assert index.periodic_count == 1
    decision_ms = int(datetime.fromisoformat("2026-12-10T00:00:00.500+00:00").timestamp() * 1_000)
    assert index.decide("BTCUSDT", decision_ms, "M4").allowed


def test_gzip_loader_rejects_incomplete_partition(tmp_path) -> None:
    path = tmp_path / "incomplete.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        stream.write(json.dumps(_record("2026-12-10T00:00:00+00:00")) + "\n")
    path.write_bytes(path.read_bytes()[:-4])

    with pytest.raises(ValueError, match="complete gzip partition"):
        MicrostructureSnapshotIndex.from_gzip_jsonl([path])


def test_manifest_requires_passed_phase3_and_separate_30_day_phase4_data(tmp_path) -> None:
    phase3_path = tmp_path / "phase3.json"
    phase3_path.write_text(
        json.dumps({"gate_passed": True, "data_end_ms": 1_700_000_000_000}),
        encoding="utf-8",
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text("test-only: true\n", encoding="utf-8")
    telemetry_path = tmp_path / "telemetry.jsonl.gz"
    with gzip.open(telemetry_path, "wt", encoding="utf-8"):
        pass
    candle_paths = {}
    for symbol in ("BTCUSDT", "SOLUSDT", "XRPUSDT"):
        candle_path = tmp_path / f"{symbol}.json"
        candle_path.write_text("[]", encoding="utf-8")
        candle_paths[symbol] = candle_path.name
    manifest_path = tmp_path / "manifest.json"
    start_ms = 1_700_000_000_000 + 15 * 60_000
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "phase3_report": phase3_path.name,
                "phase4_start_ms": start_ms,
                "phase4_end_ms": start_ms + 30 * 24 * 60 * 60_000,
                "config_file": config_path.name,
                "candle_files": candle_paths,
                "microstructure_files": [telemetry_path.name],
                "output_dir": "reports",
            }
        ),
        encoding="utf-8",
    )

    loaded = load_replay_manifest(manifest_path)
    assert loaded.phase4_start_ms == start_ms
    assert set(loaded.candle_files) == {"BTCUSDT", "SOLUSDT", "XRPUSDT"}


def test_manifest_rejects_phase3_overlap_and_unpassed_gate(tmp_path) -> None:
    phase3_path = tmp_path / "phase3.json"
    phase3_path.write_text(
        json.dumps({"gate_passed": True, "data_end_ms": 1_700_000_000_000}),
        encoding="utf-8",
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text("test-only: true\n", encoding="utf-8")
    telemetry_path = tmp_path / "telemetry.jsonl.gz"
    with gzip.open(telemetry_path, "wt", encoding="utf-8"):
        pass
    candle_paths = {}
    for symbol in ("BTCUSDT", "SOLUSDT", "XRPUSDT"):
        candle_path = tmp_path / f"{symbol}.json"
        candle_path.write_text("[]", encoding="utf-8")
        candle_paths[symbol] = candle_path.name
    manifest_path = tmp_path / "manifest.json"
    start_ms = 1_700_000_000_000
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "phase3_report": phase3_path.name,
                "phase4_start_ms": start_ms,
                "phase4_end_ms": start_ms + 30 * 24 * 60 * 60_000,
                "config_file": config_path.name,
                "candle_files": candle_paths,
                "microstructure_files": [telemetry_path.name],
                "output_dir": "reports",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="disjoint"):
        load_replay_manifest(manifest_path)
    phase3_path.write_text(
        json.dumps({"gate_passed": False, "data_end_ms": 1_700_000_000_000}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="gate_passed=true"):
        load_replay_manifest(manifest_path)


def test_runner_writes_holdout_once_and_reports_insufficient_candidates(
    tmp_path,
    monkeypatch,
) -> None:
    start_ms = 1_700_000_000_000
    end_ms = start_ms + 30 * 24 * 60 * 60_000 + 4 * 60 * 60_000
    phase3_path = tmp_path / "phase3.json"
    phase3_path.write_text(
        json.dumps({"gate_passed": True, "data_end_ms": start_ms - 15 * 60_000}),
        encoding="utf-8",
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text("test-only: true\n", encoding="utf-8")
    candle_files = {}
    for symbol in ("BTCUSDT", "SOLUSDT", "XRPUSDT"):
        candles = []
        for index in range(181):
            open_time = start_ms + index * 4 * 60 * 60_000
            candles.append(
                {
                    "open_time": open_time,
                    "close_time": open_time + 4 * 60 * 60_000 - 1,
                    "open": "100",
                    "high": "100",
                    "low": "100",
                    "close": "100",
                    "volume": "100",
                }
            )
        candle_path = tmp_path / f"{symbol}.json"
        candle_path.write_text(json.dumps(candles), encoding="utf-8")
        candle_files[symbol] = candle_path.name

    telemetry_path = tmp_path / "telemetry.jsonl.gz"
    with gzip.open(telemetry_path, "wt", encoding="utf-8") as stream:
        for symbol in ("BTCUSDT", "SOLUSDT", "XRPUSDT"):
            for timestamp_ms in (start_ms, end_ms - 5_000):
                timestamp = datetime.fromtimestamp(
                    timestamp_ms / 1_000,
                    tz=timezone.utc,
                ).isoformat()
                record = _record(timestamp)
                record["symbol"] = symbol
                stream.write(json.dumps(record) + "\n")

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "phase3_report": phase3_path.name,
                "phase4_start_ms": start_ms,
                "phase4_end_ms": end_ms,
                "config_file": config_path.name,
                "candle_files": candle_files,
                "microstructure_files": [telemetry_path.name],
                "output_dir": "reports/run-001",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(replay_mod, "load_config", lambda *_args, **_kwargs: _config())

    with pytest.raises(ValueError, match="development report is required"):
        run_replay(manifest_path, open_holdout=True)

    development = run_replay(manifest_path)

    assert development["status"] == "development_ready"
    assert (tmp_path / "reports/run-001/development.json").is_file()
    assert not (tmp_path / "reports/run-001/holdout-opened.json").exists()

    original_phase3_report = phase3_path.read_text(encoding="utf-8")
    phase3_path.write_text(
        json.dumps({"gate_passed": True, "data_end_ms": start_ms - 16 * 60_000}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="changed since development"):
        run_replay(manifest_path, open_holdout=True)
    assert not (tmp_path / "reports/run-001/holdout-opened.json").exists()
    phase3_path.write_text(original_phase3_report, encoding="utf-8")

    result = run_replay(manifest_path, open_holdout=True)

    assert result["status"] == "insufficient_candidates"
    assert result["phase4_gate_passed"] is False
    assert result["code_sha256"]["scripts/microstructure_replay.py"]
    aggregate_ci = result["variants"]["B0"]["5"]["holdout"]["aggregate"][
        "daily_return_ci_95"
    ]
    assert aggregate_ci["status"] == "ok"
    assert aggregate_ci["observations"] >= 3
    assert aggregate_ci["mean"] == 0
    assert (tmp_path / "reports/run-001/holdout-opened.json").is_file()
    assert (tmp_path / "reports/run-001/phase4-replay.json").is_file()
    with pytest.raises(ValueError, match="already been opened"):
        run_replay(manifest_path, open_holdout=True)


def test_backtest_entry_filter_is_opt_in_and_receives_bar_close_time() -> None:
    candles = _candles()
    baseline = run_backtest(candles, _config(), fee_rate=Decimal("0.001"))
    no_filter = run_backtest(
        candles,
        _config(),
        fee_rate=Decimal("0.001"),
        entry_filter=None,
    )
    seen: list[int] = []
    blocked = run_backtest(
        candles,
        _config(),
        fee_rate=Decimal("0.001"),
        entry_filter=lambda timestamp: seen.append(timestamp) or False,
    )

    assert no_filter == baseline
    assert baseline["total_trades"] > 0
    assert blocked["total_trades"] == 0
    assert seen
    assert seen[0] == candles[2]["open_time"] + 59_999


def test_walk_forward_passes_entry_filter_and_allows_external_trial_count() -> None:
    base = _config()
    candles = []
    price = 100.0
    start = 1_700_000_000_000
    for index in range(180):
        next_price = price * (1.03 if index % 12 == 4 else 1.001)
        candles.append(
            {
                "open_time": start + index * 60_000,
                "open": str(price),
                "high": str(max(price, next_price) * 1.001),
                "low": str(min(price, next_price) * 0.999),
                "close": str(next_price),
                "volume": "100",
            }
        )
        price = next_price

    result = run_walk_forward_optimization(
        candles,
        base,
        param_grid=[{}],
        n_windows=2,
        entry_filter=lambda _timestamp: False,
        dsr_num_trials=10,
        embargo_ms=15 * 60 * 1_000,
        monte_carlo_runs=10,
    )

    assert result["status"] == "ok"
    assert result["dsr"]["num_trials"] == 10
    assert result["stitched_summary"]["total_trades"] == 0
