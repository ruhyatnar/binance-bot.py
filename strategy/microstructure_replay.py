"""Offline alignment and entry gating for microstructure replay."""

from __future__ import annotations

import gzip
import json
import math
import random
import re
import zlib
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

MicrostructureVariant = Literal["B0", "M1", "M2", "M3", "M4"]
_SYMBOL = re.compile(r"^[A-Z0-9]{2,20}$")
_MAX_DEPTH_AGE_MS = 1_000
_MAX_TRADE_AGE_MS = 5_000
_MIN_CANDIDATE_SPACING_MS = 15 * 60 * 1_000


@dataclass(frozen=True)
class MicrostructureSample:
    symbol: str
    receipt_time_ms: int
    sample_type: str
    depth_exchange_time_ms: int | None
    depth_stale: bool
    orderbook_valid: bool
    obi: float | None
    microprice_delta_bps: float | None
    trade_time_ms: int | None
    cvd_60s_valid: bool
    cvd_60s_imbalance: float | None


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str
    sample_receipt_time_ms: int | None = None


@dataclass
class EntryFilterStats:
    candidates: int = 0
    allowed: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    _candidate_times: set[int] = field(default_factory=set, repr=False)

    def reject(self, reason: str) -> None:
        self.rejected[reason] = self.rejected.get(reason, 0) + 1

    def to_dict(self) -> dict[str, Any]:
        independent_candidates = 0
        previous: int | None = None
        for timestamp in sorted(self._candidate_times):
            if previous is None or timestamp - previous >= _MIN_CANDIDATE_SPACING_MS:
                independent_candidates += 1
                previous = timestamp
        return {
            "candidates": self.candidates,
            "independent_candidates": independent_candidates,
            "allowed": self.allowed,
            "rejected": dict(sorted(self.rejected.items())),
        }


def _integer(record: dict[str, Any], key: str, *, optional: bool = False) -> int | None:
    value = record.get(key)
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer" + (" or null" if optional else ""))
    if value < 0:
        raise ValueError(f"{key} must be non-negative")
    return value


def _number(record: dict[str, Any], key: str) -> float | None:
    value = record.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a finite number or null")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{key} must be a finite number or null")
    return number


def _boolean(record: dict[str, Any], key: str) -> bool:
    value = record.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _receipt_time_ms(record: dict[str, Any]) -> int:
    value = record.get("receipt_time_utc")
    if not isinstance(value, str):
        raise ValueError("receipt_time_utc must be an ISO-8601 string")
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("receipt_time_utc is not a valid ISO-8601 timestamp") from exc
    if timestamp.tzinfo is None:
        raise ValueError("receipt_time_utc must include a timezone")
    try:
        return int(timestamp.timestamp() * 1_000)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError("receipt_time_utc is outside the supported range") from exc


def _parse_sample(record: Any, *, source: str) -> MicrostructureSample:
    if not isinstance(record, dict):
        raise ValueError(f"{source}: each JSONL record must be an object")
    schema_version = record.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        raise ValueError(f"{source}: unsupported microstructure schema_version")
    if record.get("market_data_source") != "binance_spot_mainnet":
        raise ValueError(f"{source}: unexpected market_data_source")
    symbol = record.get("symbol")
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
        raise ValueError(f"{source}: invalid symbol")
    sample_type = record.get("sample_type")
    if not isinstance(sample_type, str) or sample_type not in {"periodic", "candidate"}:
        raise ValueError(f"{source}: invalid sample_type")
    obi = _number(record, "obi")
    microprice_delta_bps = _number(record, "microprice_delta_bps")
    cvd_60s_imbalance = _number(record, "cvd_60s_imbalance")
    if obi is not None and not -1.0 <= obi <= 1.0:
        raise ValueError(f"{source}: obi is outside [-1, 1]")
    if cvd_60s_imbalance is not None and not -1.0 <= cvd_60s_imbalance <= 1.0:
        raise ValueError(f"{source}: cvd_60s_imbalance is outside [-1, 1]")
    return MicrostructureSample(
        symbol=symbol,
        receipt_time_ms=_receipt_time_ms(record),
        sample_type=sample_type,
        depth_exchange_time_ms=_integer(record, "depth_exchange_time_ms", optional=True),
        depth_stale=_boolean(record, "depth_stale"),
        orderbook_valid=_boolean(record, "orderbook_valid"),
        obi=obi,
        microprice_delta_bps=microprice_delta_bps,
        trade_time_ms=_integer(record, "trade_time_ms", optional=True),
        cvd_60s_valid=_boolean(record, "cvd_60s_valid"),
        cvd_60s_imbalance=cvd_60s_imbalance,
    )


class MicrostructureSnapshotIndex:
    """Strictly load schema-v1 samples and expose causal as-of feature checks."""

    def __init__(self, samples: list[MicrostructureSample]) -> None:
        # Candidate-triggered snapshots are captured after signal detection; only periodic
        # samples are eligible to filter a replayed entry.
        periodic = [sample for sample in samples if sample.sample_type == "periodic"]
        self._samples: dict[str, list[MicrostructureSample]] = {}
        self._receipt_times: dict[str, list[int]] = {}
        for sample in periodic:
            symbol_samples = self._samples.setdefault(sample.symbol, [])
            if symbol_samples and sample.receipt_time_ms <= symbol_samples[-1].receipt_time_ms:
                reason = (
                    "duplicate"
                    if sample.receipt_time_ms == symbol_samples[-1].receipt_time_ms
                    else "out-of-order"
                )
                raise ValueError(
                    f"{reason} periodic microstructure timestamp for {sample.symbol}"
                )
            symbol_samples.append(sample)
        for symbol, symbol_samples in self._samples.items():
            self._receipt_times[symbol] = [sample.receipt_time_ms for sample in symbol_samples]
        self.record_count = len(samples)
        self.periodic_count = len(periodic)

    @property
    def coverage_by_symbol(self) -> dict[str, dict[str, int]]:
        coverage: dict[str, dict[str, int]] = {}
        for symbol, samples in self._samples.items():
            times = self._receipt_times[symbol]
            coverage[symbol] = {
                "periodic_samples": len(samples),
                "first_receipt_time_ms": times[0],
                "last_receipt_time_ms": times[-1],
                "max_gap_ms": max(
                    (later - earlier for earlier, later in zip(times, times[1:])),
                    default=0,
                ),
            }
        return coverage

    @classmethod
    def from_gzip_jsonl(
        cls,
        paths: list[str | Path],
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> MicrostructureSnapshotIndex:
        if not paths:
            raise ValueError("at least one microstructure JSONL partition is required")
        if start_time_ms is not None and end_time_ms is not None and start_time_ms >= end_time_ms:
            raise ValueError("start_time_ms must be earlier than end_time_ms")
        samples: list[MicrostructureSample] = []
        for raw_path in paths:
            path = Path(raw_path)
            if not path.is_file():
                raise FileNotFoundError(f"microstructure partition not found: {path}")
            try:
                with gzip.open(path, "rt", encoding="utf-8") as stream:
                    for line_number, line in enumerate(stream, start=1):
                        if not line.strip():
                            continue
                        try:
                            record = json.loads(line)
                            sample = _parse_sample(record, source=f"{path}:{line_number}")
                            if (
                                (start_time_ms is None or sample.receipt_time_ms >= start_time_ms)
                                and (end_time_ms is None or sample.receipt_time_ms < end_time_ms)
                            ):
                                samples.append(sample)
                        except (json.JSONDecodeError, ValueError) as exc:
                            raise ValueError(f"invalid telemetry at {path}:{line_number}: {exc}") from exc
            except (EOFError, OSError, UnicodeDecodeError, zlib.error) as exc:
                raise ValueError(f"could not read complete gzip partition {path}: {exc}") from exc
        return cls(samples)

    def decide(
        self,
        symbol: str,
        decision_time_ms: int,
        variant: MicrostructureVariant,
    ) -> GateDecision:
        if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol):
            raise ValueError(f"invalid symbol: {symbol!r}")
        if variant == "B0":
            return GateDecision(True, "baseline")
        if variant not in {"M1", "M2", "M3", "M4"}:
            raise ValueError(f"unknown microstructure variant: {variant}")
        if isinstance(decision_time_ms, bool) or not isinstance(decision_time_ms, int):
            raise ValueError("decision_time_ms must be an integer")
        samples = self._samples.get(symbol)
        if not samples:
            return GateDecision(False, "no_prior_periodic_snapshot")
        times = self._receipt_times[symbol]
        index = bisect_right(times, decision_time_ms) - 1
        if index < 0:
            return GateDecision(False, "no_prior_periodic_snapshot")
        sample = samples[index]
        checks_depth = variant in {"M1", "M2", "M4"}
        checks_cvd = variant in {"M3", "M4"}
        if checks_depth:
            depth_time = sample.depth_exchange_time_ms
            if (
                depth_time is None
                or depth_time > sample.receipt_time_ms
                or depth_time > decision_time_ms
            ):
                return GateDecision(False, "invalid_depth_timestamp", sample.receipt_time_ms)
            depth_age = decision_time_ms - depth_time
            if sample.depth_stale or depth_age > _MAX_DEPTH_AGE_MS:
                return GateDecision(False, "stale_depth", sample.receipt_time_ms)
            if not sample.orderbook_valid:
                return GateDecision(False, "invalid_orderbook", sample.receipt_time_ms)
            if variant in {"M1", "M4"}:
                if sample.obi is None:
                    return GateDecision(False, "missing_obi", sample.receipt_time_ms)
                if sample.obi <= 0:
                    return GateDecision(False, "obi_not_positive", sample.receipt_time_ms)
            if variant in {"M2", "M4"}:
                if sample.microprice_delta_bps is None:
                    return GateDecision(False, "missing_microprice", sample.receipt_time_ms)
                if sample.microprice_delta_bps <= 0:
                    return GateDecision(False, "microprice_not_positive", sample.receipt_time_ms)
        if checks_cvd:
            trade_time = sample.trade_time_ms
            if (
                trade_time is None
                or trade_time > sample.receipt_time_ms
                or trade_time > decision_time_ms
            ):
                return GateDecision(False, "invalid_trade_timestamp", sample.receipt_time_ms)
            if decision_time_ms - trade_time > _MAX_TRADE_AGE_MS:
                return GateDecision(False, "stale_aggtrade", sample.receipt_time_ms)
            if not sample.cvd_60s_valid:
                return GateDecision(False, "invalid_cvd_coverage", sample.receipt_time_ms)
            if sample.cvd_60s_imbalance is None:
                return GateDecision(False, "missing_cvd", sample.receipt_time_ms)
            if sample.cvd_60s_imbalance <= 0:
                return GateDecision(False, "cvd_not_positive", sample.receipt_time_ms)
        return GateDecision(True, "allowed", sample.receipt_time_ms)


class MicrostructureEntryFilter:
    """Callable entry filter with per-run rejection and independent-candidate counts."""

    def __init__(
        self,
        index: MicrostructureSnapshotIndex,
        symbol: str,
        variant: MicrostructureVariant,
        *,
        earliest_decision_time_ms: int | None = None,
    ) -> None:
        if not _SYMBOL.fullmatch(symbol):
            raise ValueError(f"invalid symbol: {symbol!r}")
        if variant not in {"B0", "M1", "M2", "M3", "M4"}:
            raise ValueError(f"unknown microstructure variant: {variant}")
        self.index = index
        self.symbol = symbol
        self.variant = variant
        self.earliest_decision_time_ms = earliest_decision_time_ms
        self.stats = EntryFilterStats()
        self._seen_decision_times: set[int] = set()

    def __call__(self, decision_time_ms: int) -> bool:
        if isinstance(decision_time_ms, bool) or not isinstance(decision_time_ms, int):
            raise ValueError("decision_time_ms must be an integer")
        if (
            self.earliest_decision_time_ms is not None
            and decision_time_ms < self.earliest_decision_time_ms
        ):
            return False
        is_new_candidate = decision_time_ms not in self._seen_decision_times
        if is_new_candidate:
            self._seen_decision_times.add(decision_time_ms)
            self.stats.candidates += 1
            self.stats._candidate_times.add(decision_time_ms)
        decision = self.index.decide(self.symbol, decision_time_ms, self.variant)
        if not decision.allowed and is_new_candidate:
            self.stats.reject(decision.reason)
        elif decision.allowed and is_new_candidate:
            self.stats.allowed += 1
        return decision.allowed


def block_bootstrap_mean_ci(
    values: list[float],
    *,
    block_size: int = 3,
    simulations: int = 1_000,
    seed: int = 42,
) -> dict[str, Any]:
    """Return a deterministic percentile CI from circular contiguous blocks."""
    clean = [float(value) for value in values]
    if any(not math.isfinite(value) for value in clean):
        raise ValueError("bootstrap values must be finite")
    if (
        isinstance(block_size, bool)
        or not isinstance(block_size, int)
        or isinstance(simulations, bool)
        or not isinstance(simulations, int)
        or block_size < 1
        or simulations < 1
    ):
        raise ValueError("block_size and simulations must be positive")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if len(clean) < block_size:
        return {
            "status": "insufficient_data",
            "observations": len(clean),
            "block_size": block_size,
            "simulations": 0,
            "mean": sum(clean) / len(clean) if clean else None,
            "ci_95": None,
        }

    rng = random.Random(seed)
    sample_means: list[float] = []
    count = len(clean)
    for _ in range(simulations):
        sample: list[float] = []
        while len(sample) < count:
            start = rng.randrange(count)
            for offset in range(block_size):
                sample.append(clean[(start + offset) % count])
                if len(sample) == count:
                    break
        sample_means.append(sum(sample) / count)
    sample_means.sort()

    def percentile(fraction: float) -> float:
        position = fraction * (len(sample_means) - 1)
        lower = int(position)
        upper = min(lower + 1, len(sample_means) - 1)
        weight = position - lower
        return sample_means[lower] * (1.0 - weight) + sample_means[upper] * weight

    return {
        "status": "ok",
        "observations": count,
        "block_size": block_size,
        "simulations": simulations,
        "seed": seed,
        "mean": sum(clean) / count,
        "ci_95": [percentile(0.025), percentile(0.975)],
    }
