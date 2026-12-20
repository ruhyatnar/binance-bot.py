"""Typed contracts for the ML decision engine. Pure data + validation, no I/O."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

PROB_SUM_TOLERANCE = 1e-6
VALID_ACTIONS = ("BUY", "HOLD", "NO_ENTRY")
VALID_PREDICTION_STATUS = ("ok", "stale", "error")
VALID_MODEL_STATUS = ("REJECTED", "RESEARCH_ONLY", "APPROVED_FOR_SHADOW")


def _check_utc(name: str, value: datetime) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset().total_seconds() != 0:
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")


def _check_finite(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")


def _check_probabilities(**probs: float) -> None:
    for name, p in probs.items():
        _check_finite(name, p)
        if not 0.0 <= p <= 1.0:
            raise ValueError(f"{name} must be within [0, 1], got {p!r}")
    if abs(sum(probs.values()) - 1.0) > PROB_SUM_TOLERANCE:
        raise ValueError(f"probabilities must sum to 1 (got {sum(probs.values())!r})")


@dataclass(frozen=True)
class FeatureRow:
    """One row per (symbol, timeframe, candle_close_time); metadata is separate from features."""

    symbol: str
    timeframe: str
    candle_close_time: datetime
    feature_schema_version: str
    feature_names: tuple[str, ...]
    values: tuple[float, ...]

    def __post_init__(self) -> None:
        _check_utc("candle_close_time", self.candle_close_time)
        if not self.symbol or not self.timeframe or not self.feature_schema_version:
            raise ValueError("symbol, timeframe and feature_schema_version are required")
        if len(self.feature_names) != len(self.values) or len(set(self.feature_names)) != len(self.feature_names):
            raise ValueError("feature_names must be unique and match values in length")
        for n, v in zip(self.feature_names, self.values):
            _check_finite(f"feature {n}", v)


@dataclass(frozen=True)
class Prediction:
    symbol: str
    timeframe: str
    feature_time: datetime
    model_id: str
    model_version: str
    probability_up: float
    probability_down: float
    probability_neutral: float
    expected_return_bps: float
    status: str = "ok"

    def __post_init__(self) -> None:
        _check_utc("feature_time", self.feature_time)
        _check_probabilities(
            probability_up=self.probability_up,
            probability_down=self.probability_down,
            probability_neutral=self.probability_neutral,
        )
        _check_finite("expected_return_bps", self.expected_return_bps)
        if self.status not in VALID_PREDICTION_STATUS:
            raise ValueError(f"status must be one of {VALID_PREDICTION_STATUS}")

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["feature_time"] = self.feature_time.isoformat()
        return d


@dataclass(frozen=True)
class ModelMetadata:
    model_id: str
    model_version: str
    status: str
    trained_at: datetime
    git_sha: str
    symbols: tuple[str, ...]
    timeframe: str
    feature_schema_version: str
    feature_names: tuple[str, ...]
    artifact_sha256: str
    params: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_utc("trained_at", self.trained_at)
        if self.status not in VALID_MODEL_STATUS:
            raise ValueError(f"status must be one of {VALID_MODEL_STATUS}")
        if not self.model_id or not self.model_version or not self.symbols or not self.feature_names:
            raise ValueError("model_id, model_version, symbols and feature_names are required")
        if len(self.artifact_sha256) != 64 or any(c not in "0123456789abcdef" for c in self.artifact_sha256):
            raise ValueError("artifact_sha256 must be a lowercase hex SHA-256 digest")


@dataclass(frozen=True)
class Decision:
    """A candidate only. It never places an order; execution stays with the existing pipeline."""

    symbol: str
    timeframe: str
    candle_close_time: datetime
    model_version: str
    action: str = "HOLD"
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_utc("candle_close_time", self.candle_close_time)
        if self.action not in VALID_ACTIONS:
            raise ValueError(f"action must be one of {VALID_ACTIONS}")

    @property
    def idempotency_key(self) -> str:
        return f"{self.symbol}/{self.timeframe}/{self.candle_close_time.isoformat()}/{self.model_version}"
