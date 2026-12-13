"""Offline integrated replay for the Phase 4 microstructure evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from core.config import load_config
from scripts.backtest import _load_candles, run_backtest
from strategy.microstructure_replay import (
    MicrostructureEntryFilter,
    MicrostructureSnapshotIndex,
    MicrostructureVariant,
    block_bootstrap_mean_ci,
)
from strategy.validation import deflated_sharpe_ratio, run_walk_forward_optimization

_DAY_MS = 24 * 60 * 60 * 1_000
_MIN_PHASE_DAYS = 30
_MIN_INDEPENDENT_CANDIDATES = 300
_EMBARGO_MS = 15 * 60 * 1_000
_VARIANTS: tuple[MicrostructureVariant, ...] = ("B0", "M1", "M2", "M3", "M4")
_SLIPPAGE_BPS = (Decimal("5"), Decimal("10"))
_FEE_RATE = Decimal("0.001")
_CORE_SYMBOLS = {"BTCUSDT", "SOLUSDT", "XRPUSDT"}
_CODE_FILES = (
    "core/config.py",
    "scripts/backtest.py",
    "scripts/microstructure_replay.py",
    "strategy/microstructure_replay.py",
    "strategy/trade_policy.py",
    "strategy/validation.py",
)


@dataclass(frozen=True)
class ReplayManifest:
    config_file: Path
    phase3_report: Path
    phase3_data_end_ms: int
    phase4_start_ms: int
    phase4_end_ms: int
    candle_files: dict[str, Path]
    htf_candle_files: dict[str, Path]
    detail_candle_files: dict[str, Path]
    telemetry_files: list[Path]
    output_dir: Path
    simulate_grid_tp: bool
    simulate_limit_entry: bool


class _CandidateCounter:
    def __init__(self) -> None:
        self.timestamps: set[int] = set()

    def __call__(self, decision_time_ms: int) -> bool:
        self.timestamps.add(decision_time_ms)
        return True

    @property
    def independent_count(self) -> int:
        count = 0
        previous: int | None = None
        for timestamp in sorted(self.timestamps):
            if previous is None or timestamp - previous >= _EMBARGO_MS:
                count += 1
                previous = timestamp
        return count


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read {label} JSON {path}: {exc}") from exc
    if not isinstance(result, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return result


def _required_int(data: dict[str, Any], key: str, label: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label}.{key} must be an integer")
    return value


def _resolve_file(base_dir: Path, value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty path string")
    path = (base_dir / value).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{label} not found: {path}")
    return path


def load_replay_manifest(path: str | Path) -> ReplayManifest:
    manifest_path = Path(path).resolve()
    data = _read_json(manifest_path, "replay manifest")
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise ValueError("unsupported replay manifest schema_version")
    base_dir = manifest_path.parent
    phase3_report = _resolve_file(base_dir, data.get("phase3_report"), "phase3_report")
    phase3 = _read_json(phase3_report, "Phase 3 report")
    if phase3.get("gate_passed") is not True:
        raise ValueError("Phase 3 report does not declare gate_passed=true")
    phase3_data_end_ms = _required_int(phase3, "data_end_ms", "Phase 3 report")
    phase4_start_ms = _required_int(data, "phase4_start_ms", "manifest")
    phase4_end_ms = _required_int(data, "phase4_end_ms", "manifest")
    if phase4_end_ms <= phase4_start_ms:
        raise ValueError("phase4_end_ms must be later than phase4_start_ms")
    if phase4_start_ms < phase3_data_end_ms + _EMBARGO_MS:
        raise ValueError("Phase 4 data must be disjoint from Phase 3 with a 15-minute gap")
    if phase4_end_ms - phase4_start_ms < _MIN_PHASE_DAYS * _DAY_MS:
        raise ValueError(f"Phase 4 data range must cover at least {_MIN_PHASE_DAYS} days")

    raw_candles = data.get("candle_files")
    if not isinstance(raw_candles, dict) or set(raw_candles) != _CORE_SYMBOLS:
        raise ValueError("candle_files must map BTCUSDT, SOLUSDT, and XRPUSDT to paths")
    candle_files = {
        symbol: _resolve_file(base_dir, raw_candles[symbol], f"candle_files.{symbol}")
        for symbol in sorted(_CORE_SYMBOLS)
    }

    def optional_candle_files(key: str) -> dict[str, Path]:
        raw_files = data.get(key, {})
        if not isinstance(raw_files, dict):
            raise ValueError(f"{key} must be an object mapping symbols to paths")
        if raw_files and set(raw_files) != _CORE_SYMBOLS:
            raise ValueError(f"{key} must contain all three core symbols when provided")
        return {
            symbol: _resolve_file(base_dir, raw_files[symbol], f"{key}.{symbol}")
            for symbol in sorted(raw_files)
        }

    htf_candle_files = optional_candle_files("htf_candle_files")
    detail_candle_files = optional_candle_files("detail_candle_files")

    simulate_grid_tp = data.get("simulate_grid_tp", False)
    simulate_limit_entry = data.get("simulate_limit_entry", False)
    if not isinstance(simulate_grid_tp, bool) or not isinstance(simulate_limit_entry, bool):
        raise ValueError("simulate_grid_tp and simulate_limit_entry must be booleans")

    raw_telemetry = data.get("microstructure_files")
    if not isinstance(raw_telemetry, list) or not raw_telemetry:
        raise ValueError("microstructure_files must be a non-empty list of completed gzip partitions")
    telemetry_files = [
        _resolve_file(base_dir, item, "microstructure_files[]")
        for item in raw_telemetry
    ]
    if len(set(telemetry_files)) != len(telemetry_files):
        raise ValueError("microstructure_files must not contain duplicate paths")
    config_file = _resolve_file(base_dir, data.get("config_file"), "config_file")

    raw_output_dir = data.get("output_dir")
    if not isinstance(raw_output_dir, str) or not raw_output_dir.strip():
        raise ValueError("output_dir must be a non-empty path string")
    output_dir = (base_dir / raw_output_dir).resolve()
    return ReplayManifest(
        config_file=config_file,
        phase3_report=phase3_report,
        phase3_data_end_ms=phase3_data_end_ms,
        phase4_start_ms=phase4_start_ms,
        phase4_end_ms=phase4_end_ms,
        candle_files=candle_files,
        htf_candle_files=htf_candle_files,
        detail_candle_files=detail_candle_files,
        telemetry_files=telemetry_files,
        output_dir=output_dir,
        simulate_grid_tp=simulate_grid_tp,
        simulate_limit_entry=simulate_limit_entry,
    )


def _candle_open_ms(candle: dict[str, Any]) -> int:
    value = candle.get("open_time")
    return _parse_candle_timestamp(value, "open_time")


def _parse_candle_timestamp(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"candle {field} must be an integer timestamp")
    try:
        timestamp = int(value)
    except ValueError as exc:
        raise ValueError(f"candle {field} must be an integer timestamp") from exc
    if timestamp < 0:
        raise ValueError(f"candle {field} must be non-negative")
    return timestamp


def _candle_close_ms(candle: dict[str, Any], next_open_ms: int | None) -> int:
    value = candle.get("close_time")
    if value is not None:
        return _parse_candle_timestamp(value, "close_time")
    open_time = _candle_open_ms(candle)
    return max(open_time, (next_open_ms - 1) if next_open_ms is not None else open_time)


def _close_time_at(candles: list[dict[str, Any]], index: int) -> int:
    open_time = _candle_open_ms(candles[index])
    if index + 1 < len(candles):
        next_open = _candle_open_ms(candles[index + 1])
    elif index > 0:
        next_open = open_time + (open_time - _candle_open_ms(candles[index - 1]))
    else:
        next_open = open_time + 1
    return _candle_close_ms(candles[index], next_open)


def _load_phase4_candles(path: Path, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    raw = _load_candles(path)
    if not raw or any(not isinstance(candle, dict) for candle in raw):
        raise ValueError(f"candle input must be a non-empty list of objects: {path}")
    open_times = [_candle_open_ms(candle) for candle in raw]
    if any(current <= previous for previous, current in zip(open_times, open_times[1:])):
        raise ValueError(f"candle open_time values must be strictly increasing in {path}")
    selected = [
        candle
        for index, (candle, timestamp) in enumerate(zip(raw, open_times))
        if start_ms <= timestamp < end_ms and _close_time_at(raw, index) < end_ms
    ]
    if len(selected) < 100:
        raise ValueError(f"too few Phase 4 candles in configured time range: {path}")
    first_ms = _candle_open_ms(selected[0])
    last_ms = _close_time_at(selected, len(selected) - 1)
    if last_ms - first_ms < _MIN_PHASE_DAYS * _DAY_MS:
        raise ValueError(f"candle input does not cover 30 days within the Phase 4 range: {path}")
    selected_open_times = [_candle_open_ms(candle) for candle in selected]
    intervals = [
        later - earlier
        for earlier, later in zip(selected_open_times, selected_open_times[1:])
    ]
    typical_interval_ms = sorted(intervals)[len(intervals) // 2] if intervals else 0
    if first_ms - start_ms > typical_interval_ms:
        raise ValueError(f"candle input starts too late for the Phase 4 range: {path}")
    if end_ms - last_ms > max(1, typical_interval_ms):
        raise ValueError(f"candle input ends too early for the Phase 4 range: {path}")
    return selected


def _load_auxiliary_candles(path: Path) -> list[dict[str, Any]]:
    raw = _load_candles(path)
    if not raw or any(not isinstance(candle, dict) for candle in raw):
        raise ValueError(f"auxiliary candle input must be a non-empty list of objects: {path}")
    open_times = [_candle_open_ms(candle) for candle in raw]
    if any(current <= previous for previous, current in zip(open_times, open_times[1:])):
        raise ValueError(f"auxiliary candle open_time values must be strictly increasing in {path}")
    return raw


def _split_candles(
    candles: list[dict[str, Any]],
    split_time_ms: int,
) -> tuple[list[dict[str, Any]], int]:
    development = [
        candle
        for index, candle in enumerate(candles)
        if _close_time_at(candles, index) < split_time_ms - _EMBARGO_MS
    ]
    holdout_start_ms = split_time_ms + _EMBARGO_MS
    if len(development) < 100 or not any(
        _candle_open_ms(candle) >= holdout_start_ms for candle in candles
    ):
        raise ValueError("insufficient candles after applying the Phase 4 embargo")
    return development, holdout_start_ms


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {str(key): _to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(item) for item in value]
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(
            json.dumps(_to_jsonable(payload), indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _aggregate_holdout(
    results: dict[str, dict[str, Any]],
    *,
    initial_capital: float,
    trial_count: int,
    start_time_ms: int,
    end_time_ms: int,
) -> dict[str, Any]:
    trades = [
        trade
        for result in results.values()
        for trade in result.get("trades", [])
    ]
    trades.sort(key=lambda trade: int(trade["exit_time"]))
    equity = initial_capital
    peak = initial_capital
    max_drawdown = 0.0
    max_drawdown_pct = 0.0
    exits_by_time: dict[int, float] = {}
    for trade in trades:
        exit_time = int(trade["exit_time"])
        exits_by_time[exit_time] = exits_by_time.get(exit_time, 0.0) + float(trade["pnl"])
    for pnl in exits_by_time.values():
        equity += pnl
        peak = max(peak, equity)
        drawdown = peak - equity
        max_drawdown = max(max_drawdown, drawdown)
        if peak > 0:
            max_drawdown_pct = max(max_drawdown_pct, drawdown / peak * 100.0)
    pnls = [float(trade["pnl"]) for trade in trades]
    per_trade_returns = [pnl / max(1e-12, initial_capital) for pnl in pnls]
    daily_returns = _daily_return_series(
        trades,
        start_time_ms=start_time_ms,
        end_time_ms=end_time_ms,
        initial_capital=initial_capital,
    )
    dsr = deflated_sharpe_ratio(per_trade_returns, num_trials=trial_count)
    return {
        "total_trades": len(trades),
        "net_pnl": sum(pnls),
        "expectancy": sum(pnls) / len(pnls) if pnls else 0.0,
        "max_drawdown": max_drawdown,
        "max_drawdown_pct": max_drawdown_pct,
        "dsr": dsr,
        "daily_return_ci_95": block_bootstrap_mean_ci(daily_returns),
    }


def _daily_return_series(
    trades: list[dict[str, Any]],
    *,
    start_time_ms: int,
    end_time_ms: int,
    initial_capital: float,
) -> list[float]:
    if start_time_ms >= end_time_ms:
        raise ValueError("holdout start must be earlier than its end")
    if not initial_capital > 0:
        raise ValueError("initial_capital must be positive")

    start_day = datetime.fromtimestamp(start_time_ms / 1_000, tz=timezone.utc).date()
    end_day = datetime.fromtimestamp((end_time_ms - 1) / 1_000, tz=timezone.utc).date()
    pnl_by_day: dict[str, float] = {}
    day = start_day
    while day <= end_day:
        pnl_by_day[day.isoformat()] = 0.0
        day += timedelta(days=1)

    for trade in trades:
        exit_time_ms = int(trade["exit_time"])
        if not start_time_ms <= exit_time_ms < end_time_ms:
            raise ValueError("holdout trade exit falls outside the configured holdout range")
        day_key = datetime.fromtimestamp(
            exit_time_ms / 1_000,
            tz=timezone.utc,
        ).date().isoformat()
        pnl_by_day[day_key] += float(trade["pnl"])
    return [
        pnl_by_day[day_key] / initial_capital
        for day_key in sorted(pnl_by_day)
    ]


def run_replay(
    manifest_path: str | Path,
    *,
    open_holdout: bool = False,
) -> dict[str, Any]:
    manifest = load_replay_manifest(manifest_path)
    marker = manifest.output_dir / "holdout-opened.json"
    if marker.exists():
        raise ValueError(f"Phase 4 holdout has already been opened: {marker}")
    development_path = manifest.output_dir / "development.json"
    frozen_development = (
        _read_json(development_path, "development report")
        if open_holdout and development_path.is_file()
        else None
    )
    if open_holdout and frozen_development is None:
        raise ValueError(
            "development report is required before opening the Phase 4 holdout"
        )
    config = load_config(str(manifest.config_file), env_path=None)
    candles_by_symbol = {
        symbol: _load_phase4_candles(path, manifest.phase4_start_ms, manifest.phase4_end_ms)
        for symbol, path in manifest.candle_files.items()
    }
    index = MicrostructureSnapshotIndex.from_gzip_jsonl(
        manifest.telemetry_files,
        start_time_ms=manifest.phase4_start_ms - 5_000,
        end_time_ms=manifest.phase4_end_ms,
    )
    if index.periodic_count == 0:
        raise ValueError("no periodic microstructure samples in the Phase 4 range")
    htf_candles = {
        symbol: _load_auxiliary_candles(path)
        for symbol, path in manifest.htf_candle_files.items()
    }
    detail_candles = {
        symbol: _load_auxiliary_candles(path)
        for symbol, path in manifest.detail_candle_files.items()
    }
    coverage = index.coverage_by_symbol
    for symbol in _CORE_SYMBOLS:
        symbol_coverage = coverage.get(symbol)
        if symbol_coverage is None:
            raise ValueError(f"no periodic microstructure data for {symbol}")
        if symbol_coverage["first_receipt_time_ms"] > manifest.phase4_start_ms + 5_000:
            raise ValueError(f"microstructure coverage starts too late for {symbol}")
        if symbol_coverage["last_receipt_time_ms"] < manifest.phase4_end_ms - 5_000:
            raise ValueError(f"microstructure coverage ends too early for {symbol}")

    development: dict[str, list[dict[str, Any]]] = {}
    holdout_start: dict[str, int] = {}
    split_time_ms = manifest.phase4_start_ms + int(
        (manifest.phase4_end_ms - manifest.phase4_start_ms) * 0.8
    )
    for symbol, candles in candles_by_symbol.items():
        development[symbol], holdout_start[symbol] = _split_candles(candles, split_time_ms)

    output = {
        "schema_version": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "phase3_report": manifest.phase3_report.name,
        "phase3_data_end_ms": manifest.phase3_data_end_ms,
        "phase4_range": {
            "start_ms": manifest.phase4_start_ms,
            "end_ms": manifest.phase4_end_ms,
        },
        "input_sha256": {
            "manifest": _sha256_file(Path(manifest_path).resolve()),
            "phase3_report": _sha256_file(manifest.phase3_report),
            "candles": {
                symbol: _sha256_file(path)
                for symbol, path in manifest.candle_files.items()
            },
            "htf_candles": {
                symbol: _sha256_file(path)
                for symbol, path in manifest.htf_candle_files.items()
            },
            "detail_candles": {
                symbol: _sha256_file(path)
                for symbol, path in manifest.detail_candle_files.items()
            },
            "microstructure": {
                str(path): _sha256_file(path)
                for path in manifest.telemetry_files
            },
            "strategy_and_risk_config": hashlib.sha256(
                json.dumps(
                    _to_jsonable({
                        "strategy": asdict(config.strategy),
                        "risk": asdict(config.risk),
                    }),
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            ).hexdigest(),
        },
        "code_sha256": {
            relative_path: _sha256_file(Path(__file__).resolve().parents[1] / relative_path)
            for relative_path in _CODE_FILES
        },
        "fee_rate_per_side": str(_FEE_RATE),
        "slippage_scenarios_bps_per_side": [float(value) for value in _SLIPPAGE_BPS],
        "simulate_grid_tp": manifest.simulate_grid_tp,
        "simulate_limit_entry": manifest.simulate_limit_entry,
        "microstructure_records": index.record_count,
        "periodic_microstructure_records": index.periodic_count,
        "microstructure_coverage_by_symbol": coverage,
        "symbols": {},
        "status": "development",
        "phase4_gate_passed": False,
    }
    if open_holdout:
        if frozen_development.get("status") != "development_ready":
            raise ValueError("development report is not ready to open the holdout")
        if (
            frozen_development.get("input_sha256") != output["input_sha256"]
            or frozen_development.get("code_sha256") != output["code_sha256"]
        ):
            raise ValueError(
                "replay inputs or code changed since development; rerun development"
            )

    dev_candidate_counters: dict[str, dict[str, _CandidateCounter]] = {
        symbol: {str(slippage): _CandidateCounter() for slippage in _SLIPPAGE_BPS}
        for symbol in candles_by_symbol
    }
    development_results: dict[str, dict[str, Any]] = {}
    for symbol in sorted(candles_by_symbol):
        development_results[symbol] = {}
        for slippage in _SLIPPAGE_BPS:
            slip_key = str(slippage)
            development_results[symbol][slip_key] = {}
            for variant in _VARIANTS:
                if variant == "B0":
                    entry_filter = dev_candidate_counters[symbol][slip_key]
                else:
                    entry_filter = MicrostructureEntryFilter(index, symbol, variant)
                result = run_walk_forward_optimization(
                    development[symbol],
                    config,
                    param_grid=[{}],
                    n_windows=4,
                    is_ratio=0.7,
                    objective="calmar",
                    warmup_bars=60,
                    symbol=symbol,
                    htf_candles=htf_candles.get(symbol),
                    detail_candles=detail_candles.get(symbol),
                    fee_rate=_FEE_RATE,
                    slippage_bps=slippage,
                    simulate_grid_tp=manifest.simulate_grid_tp,
                    simulate_limit_entry=manifest.simulate_limit_entry,
                    entry_filter=entry_filter,
                    dsr_num_trials=len(_VARIANTS) * 4,
                    embargo_ms=_EMBARGO_MS,
                )
                if isinstance(entry_filter, MicrostructureEntryFilter):
                    result["entry_filter_stats"] = entry_filter.stats.to_dict()
                else:
                    result["candidate_counter"] = {
                        "independent_candidates": entry_filter.independent_count
                    }
                development_results[symbol][slip_key][variant] = result
                if result.get("status") != "ok":
                    output["status"] = "insufficient_development_data"
                    output["symbols"] = {
                        item: {"development": development_results[item]}
                        for item in development_results
                    }
                    _write_json(manifest.output_dir / "development.json", output)
                    return output

    primary_slip_key = str(Decimal("5"))
    output["symbols"] = {
        symbol: {
            "independent_candidates_development": dev_candidate_counters[symbol].get(
                primary_slip_key, next(iter(dev_candidate_counters[symbol].values()))
            ).independent_count,
            "development": development_results[symbol],
        }
        for symbol in sorted(candles_by_symbol)
    }
    output["status"] = "development_ready"
    _write_json(development_path, output)

    if not open_holdout:
        return output

    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with marker.open("x", encoding="utf-8") as stream:
            json.dump(
                {
                    "opened_at_utc": datetime.now(timezone.utc).isoformat(),
                    "manifest": Path(manifest_path).resolve().name,
                },
                stream,
            )
            stream.write("\n")
    except FileExistsError as exc:
        raise ValueError(f"Phase 4 holdout has already been opened: {marker}") from exc

    holdout_results: dict[str, dict[str, dict[str, Any]]] = {
        variant: {str(slippage): {} for slippage in _SLIPPAGE_BPS}
        for variant in _VARIANTS
    }
    holdout_counters_by_slippage: dict[str, dict[str, _CandidateCounter]] = {
        str(slippage): {symbol: _CandidateCounter() for symbol in candles_by_symbol}
        for slippage in _SLIPPAGE_BPS
    }
    for symbol in sorted(candles_by_symbol):
        for slippage in _SLIPPAGE_BPS:
            slip_key = str(slippage)
            for variant in _VARIANTS:
                if variant == "B0":
                    counter = holdout_counters_by_slippage[slip_key][symbol]

                    def entry_filter(
                        timestamp: int,
                        *,
                        earliest: int = holdout_start[symbol],
                        counter: _CandidateCounter = counter,
                    ) -> bool:
                        if timestamp < earliest:
                            return False
                        return counter(timestamp)
                else:
                    entry_filter = MicrostructureEntryFilter(
                        index,
                        symbol,
                        variant,
                        earliest_decision_time_ms=holdout_start[symbol],
                    )
                result = run_backtest(
                    candles_by_symbol[symbol],
                    config,
                    fee_rate=_FEE_RATE,
                    slippage_bps=slippage,
                    symbol=symbol,
                    htf_candles=htf_candles.get(symbol),
                    detail_candles=detail_candles.get(symbol),
                    simulate_grid_tp=manifest.simulate_grid_tp,
                    simulate_limit_entry=manifest.simulate_limit_entry,
                    entry_filter=entry_filter,
                )
                if isinstance(entry_filter, MicrostructureEntryFilter):
                    result["entry_filter_stats"] = entry_filter.stats.to_dict()
                else:
                    result["candidate_counter"] = {
                        "independent_candidates": holdout_counters_by_slippage[slip_key][symbol].independent_count
                    }
                result["symbol"] = symbol
                result["dsr"] = deflated_sharpe_ratio(
                    [
                        float(trade["pnl"]) / max(1e-12, float(config.risk.order_quote_usdt))
                        for trade in result.get("trades", [])
                    ],
                    num_trials=len(_VARIANTS),
                )
                daily_returns = _daily_return_series(
                    result.get("trades", []),
                    start_time_ms=holdout_start[symbol],
                    end_time_ms=manifest.phase4_end_ms,
                    initial_capital=float(config.risk.order_quote_usdt),
                )
                result["daily_return_ci_95"] = block_bootstrap_mean_ci(
                    daily_returns,
                )
                holdout_results[variant][slip_key][symbol] = result

    primary_counters = holdout_counters_by_slippage.get(
        primary_slip_key, next(iter(holdout_counters_by_slippage.values()))
    )
    independent_counts = {
        symbol: primary_counters[symbol].independent_count
        for symbol in sorted(candles_by_symbol)
    }

    report_variants: dict[str, Any] = {}
    baseline_by_slippage: dict[str, dict[str, Any]] = {}
    for slippage in _SLIPPAGE_BPS:
        key = str(slippage)
        slip_indep_count = sum(
            holdout_counters_by_slippage[key][symbol].independent_count
            for symbol in candles_by_symbol
        )
        baseline_by_slippage[key] = _aggregate_holdout(
            holdout_results["B0"][key],
            initial_capital=float(config.risk.order_quote_usdt) * len(candles_by_symbol),
            trial_count=len(_VARIANTS),
            start_time_ms=min(holdout_start.values()),
            end_time_ms=manifest.phase4_end_ms,
        )
        for variant in _VARIANTS:
            aggregate = _aggregate_holdout(
                holdout_results[variant][key],
                initial_capital=float(config.risk.order_quote_usdt) * len(candles_by_symbol),
                trial_count=len(_VARIANTS),
                start_time_ms=min(holdout_start.values()),
                end_time_ms=manifest.phase4_end_ms,
            )
            per_symbol_wfe = [
                float(development_results[symbol][key][variant].get("wfe", 0.0))
                for symbol in sorted(candles_by_symbol)
            ]
            wfe = sum(per_symbol_wfe) / len(per_symbol_wfe) if per_symbol_wfe else 0.0
            gate_passed = bool(
                variant != "B0"
                and slip_indep_count >= _MIN_INDEPENDENT_CANDIDATES
                and wfe >= 0.5
                and aggregate["dsr"]["dsr_probability"] > 0
                and aggregate["expectancy"] > 0
                and aggregate["max_drawdown_pct"] <= baseline_by_slippage[key]["max_drawdown_pct"]
            )
            report_variants.setdefault(variant, {})[key] = {
                "development": {
                    symbol: development_results[symbol][key][variant]
                    for symbol in sorted(candles_by_symbol)
                },
                "holdout": {
                    "per_symbol": holdout_results[variant][key],
                    "aggregate": aggregate,
                },
                "mean_wfe": wfe,
                "independent_candidate_count": slip_indep_count,
                "gate_passed": gate_passed if slippage == Decimal("5") else None,
            }

    output["independent_candidates_by_symbol"] = independent_counts
    output["variants"] = report_variants
    output["status"] = (
        "insufficient_candidates"
        if sum(independent_counts.values()) < _MIN_INDEPENDENT_CANDIDATES
        else "complete"
    )
    output["phase4_gate_passed"] = any(
        report_variants[variant]["5"]["gate_passed"]
        for variant in _VARIANTS
        if variant != "B0"
    )
    _write_json(manifest.output_dir / "phase4-replay.json", output)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, help="path to a Phase 4 replay manifest")
    parser.add_argument(
        "--open-holdout",
        action="store_true",
        help="open the holdout once, after a matching development report exists",
    )
    args = parser.parse_args(argv)
    try:
        result = run_replay(args.manifest, open_holdout=args.open_holdout)
    except (FileNotFoundError, OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(_to_jsonable(result), indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
