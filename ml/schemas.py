"""Typed contracts for the ML decision engine. Pure data + validation, no I/O."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Mapping

PROB_SUM_TOLERANCE = 1e-6
VALID_ACTIONS = ("BUY", "HOLD", "NO_ENTRY")
VALID_PREDICTION_STATUS = ("ok", "stale", "error")
VALID_MODEL_STATUS = ("REJECTED", "RESEARCH_ONLY", "APPROVED_FOR_SHADOW")


def _check_non_empty_str(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _check_utc(name: str, value: datetime) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")
    offset = value.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")


def _parse_utc(name: str, value: Any) -> datetime:
    if isinstance(value, datetime):
        _check_utc(name, value)
        return value
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be an ISO-8601 UTC datetime string")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    parsed = datetime.fromisoformat(text)
    _check_utc(name, parsed)
    return parsed


def _check_finite(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")


def _check_probabilities(
    *,
    status: str,
    probability_up: float | None,
    probability_down: float | None,
    probability_neutral: float | None,
) -> None:
    probs = {
        "probability_up": probability_up,
        "probability_down": probability_down,
        "probability_neutral": probability_neutral,
    }
    if status == "ok":
        if probability_up is None or probability_down is None:
            raise ValueError("probability_up and probability_down are required when status='ok'")
    present: list[float] = []
    for name, p in probs.items():
        if p is None:
            continue
        _check_finite(name, p)
        if not 0.0 <= p <= 1.0:
            raise ValueError(f"{name} must be within [0, 1], got {p!r}")
        present.append(float(p))
    if probability_up is not None and probability_down is not None:
        if abs(sum(present) - 1.0) > PROB_SUM_TOLERANCE:
            raise ValueError(f"probabilities must sum to 1 (got {sum(present)!r})")
    elif sum(present) > 1.0 + PROB_SUM_TOLERANCE:
        raise ValueError(f"probabilities must not exceed 1 (got {sum(present)!r})")


def _check_str_tuple(name: str, value: Any, *, non_empty: bool = True, unique: bool = False) -> None:
    if not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple of strings")
    if non_empty and not value:
        raise ValueError(f"{name} must not be empty")
    for item in value:
        _check_non_empty_str(f"{name} item", item)
    if unique and len(set(value)) != len(value):
        raise ValueError(f"{name} must contain unique items")


def _to_str_tuple(name: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list or tuple of strings")
    return tuple(value)


def _check_dict(name: str, value: Any) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a dict")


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
        _check_non_empty_str("symbol", self.symbol)
        _check_non_empty_str("timeframe", self.timeframe)
        _check_non_empty_str("feature_schema_version", self.feature_schema_version)
        _check_str_tuple("feature_names", self.feature_names, non_empty=True, unique=True)
        if not isinstance(self.values, tuple) or len(self.feature_names) != len(self.values):
            raise ValueError("values must be a tuple matching feature_names in length")
        for n, v in zip(self.feature_names, self.values):
            _check_finite(f"feature {n}", v)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "candle_close_time": self.candle_close_time.isoformat(),
            "feature_schema_version": self.feature_schema_version,
            "feature_names": list(self.feature_names),
            "values": list(self.values),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FeatureRow:
        raw_values = data["values"]
        if not isinstance(raw_values, (list, tuple)):
            raise ValueError("values must be a list or tuple of finite numbers")
        return cls(
            symbol=data["symbol"],
            timeframe=data["timeframe"],
            candle_close_time=_parse_utc("candle_close_time", data["candle_close_time"]),
            feature_schema_version=data["feature_schema_version"],
            feature_names=_to_str_tuple("feature_names", data["feature_names"]),
            values=tuple(raw_values),
        )


@dataclass(frozen=True)
class Prediction:
    symbol: str
    timeframe: str
    feature_time: datetime
    model_id: str
    model_version: str
    probability_up: float | None = None
    probability_down: float | None = None
    probability_neutral: float | None = None
    expected_return_bps: float | None = None
    status: str = "ok"

    def __post_init__(self) -> None:
        _check_non_empty_str("symbol", self.symbol)
        _check_non_empty_str("timeframe", self.timeframe)
        _check_utc("feature_time", self.feature_time)
        _check_non_empty_str("model_id", self.model_id)
        _check_non_empty_str("model_version", self.model_version)
        if self.status not in VALID_PREDICTION_STATUS:
            raise ValueError(f"status must be one of {VALID_PREDICTION_STATUS}")
        _check_probabilities(
            status=self.status,
            probability_up=self.probability_up,
            probability_down=self.probability_down,
            probability_neutral=self.probability_neutral,
        )
        if self.status == "ok":
            if self.expected_return_bps is None:
                raise ValueError("expected_return_bps is required when status='ok'")
            _check_finite("expected_return_bps", self.expected_return_bps)
        elif self.expected_return_bps is not None:
            _check_finite("expected_return_bps", self.expected_return_bps)

    def is_stale(self, now: datetime, max_age_seconds: int | float) -> bool:
        """Return True when marked stale/error or older than max_age_seconds."""
        _check_utc("now", now)
        _check_finite("max_age_seconds", max_age_seconds)
        if max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be > 0")
        if self.status in ("stale", "error"):
            return True
        return (now - self.feature_time).total_seconds() > max_age_seconds

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["feature_time"] = self.feature_time.isoformat()
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Prediction:
        return cls(
            symbol=data["symbol"],
            timeframe=data["timeframe"],
            feature_time=_parse_utc("feature_time", data["feature_time"]),
            model_id=data["model_id"],
            model_version=data["model_version"],
            probability_up=data.get("probability_up"),
            probability_down=data.get("probability_down"),
            probability_neutral=data.get("probability_neutral"),
            expected_return_bps=data.get("expected_return_bps"),
            status=data.get("status", "ok"),
        )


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
    label_spec: dict[str, Any] = field(default_factory=dict)
    data_ranges: dict[str, Any] = field(default_factory=dict)
    dependency_versions: dict[str, str] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_utc("trained_at", self.trained_at)
        if self.status not in VALID_MODEL_STATUS:
            raise ValueError(f"status must be one of {VALID_MODEL_STATUS}")
        _check_non_empty_str("model_id", self.model_id)
        _check_non_empty_str("model_version", self.model_version)
        _check_non_empty_str("git_sha", self.git_sha)
        _check_non_empty_str("timeframe", self.timeframe)
        _check_non_empty_str("feature_schema_version", self.feature_schema_version)
        _check_str_tuple("symbols", self.symbols, non_empty=True, unique=True)
        _check_str_tuple("feature_names", self.feature_names, non_empty=True, unique=True)
        if (
            not isinstance(self.artifact_sha256, str)
            or len(self.artifact_sha256) != 64
            or any(c not in "0123456789abcdef" for c in self.artifact_sha256)
        ):
            raise ValueError("artifact_sha256 must be a lowercase hex SHA-256 digest")
        for field_name in ("params", "label_spec", "data_ranges", "dependency_versions", "metrics"):
            _check_dict(field_name, getattr(self, field_name))
        for dep_name, dep_ver in self.dependency_versions.items():
            _check_non_empty_str("dependency_versions key", dep_name)
            _check_non_empty_str(f"dependency_versions[{dep_name!r}]", dep_ver)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["trained_at"] = self.trained_at.isoformat()
        d["symbols"] = list(self.symbols)
        d["feature_names"] = list(self.feature_names)
        return d

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ModelMetadata:
        return cls(
            model_id=data["model_id"],
            model_version=data["model_version"],
            status=data["status"],
            trained_at=_parse_utc("trained_at", data["trained_at"]),
            git_sha=data["git_sha"],
            symbols=_to_str_tuple("symbols", data["symbols"]),
            timeframe=data["timeframe"],
            feature_schema_version=data["feature_schema_version"],
            feature_names=_to_str_tuple("feature_names", data["feature_names"]),
            artifact_sha256=data["artifact_sha256"],
            params=dict(data.get("params", {})),
            label_spec=dict(data.get("label_spec", {})),
            data_ranges=dict(data.get("data_ranges", {})),
            dependency_versions=dict(data.get("dependency_versions", {})),
            metrics=dict(data.get("metrics", {})),
        )


def ensure_known_model(model_id: str, registry: Mapping[str, ModelMetadata]) -> ModelMetadata:
    """Fail closed when a model_id is missing or unknown in the loaded metadata map."""
    _check_non_empty_str("model_id", model_id)
    if model_id not in registry:
        raise ValueError(f"Unknown model_id: {model_id!r}")
    return registry[model_id]


@dataclass(frozen=True)
class Decision:
    """A candidate only. It never places an order; execution stays with the existing pipeline."""

    symbol: str
    timeframe: str
    candle_close_time: datetime
    decision_time: datetime
    model_id: str
    model_version: str
    action: str = "HOLD"
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_non_empty_str("symbol", self.symbol)
        _check_non_empty_str("timeframe", self.timeframe)
        _check_utc("candle_close_time", self.candle_close_time)
        _check_utc("decision_time", self.decision_time)
        _check_non_empty_str("model_id", self.model_id)
        _check_non_empty_str("model_version", self.model_version)
        if self.action not in VALID_ACTIONS:
            raise ValueError(f"action must be one of {VALID_ACTIONS}")
        _check_str_tuple("reasons", self.reasons, non_empty=False, unique=False)

    @property
    def idempotency_key(self) -> str:
        return (
            f"{self.symbol}/{self.timeframe}/{self.candle_close_time.isoformat()}"
            f"/{self.model_id}/{self.model_version}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "candle_close_time": self.candle_close_time.isoformat(),
            "decision_time": self.decision_time.isoformat(),
            "model_id": self.model_id,
            "model_version": self.model_version,
            "action": self.action,
            "reasons": list(self.reasons),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Decision:
        return cls(
            symbol=data["symbol"],
            timeframe=data["timeframe"],
            candle_close_time=_parse_utc("candle_close_time", data["candle_close_time"]),
            decision_time=_parse_utc("decision_time", data["decision_time"]),
            model_id=data["model_id"],
            model_version=data["model_version"],
            action=data.get("action", "HOLD"),
            reasons=_to_str_tuple("reasons", data.get("reasons", ())),
        )
