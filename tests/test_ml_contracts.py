"""WP1: ML schemas, config defaults/validation, and the static import ban for ml/."""

from __future__ import annotations

import ast
from dataclasses import asdict
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest
import yaml

from core.config import MLConfig, editable_config_payload, load_config, validate_and_apply_runtime_patch
from ml.schemas import (
    Decision,
    FeatureRow,
    ModelMetadata,
    Prediction,
    ensure_known_model,
)

ROOT = Path(__file__).parents[1]
T = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
T_DECISION = T + timedelta(seconds=2)
NON_UTC = timezone(timedelta(hours=7))


class _NullOffsetTz(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str:
        return "NULL"


def _pred(**kw):
    base = dict(
        symbol="BTCUSDT",
        timeframe="1m",
        feature_time=T,
        model_id="m",
        model_version="1",
        probability_up=0.6,
        probability_down=0.25,
        probability_neutral=0.15,
        expected_return_bps=8.2,
    )
    base.update(kw)
    return Prediction(**base)


def _meta(**kw):
    base = dict(
        model_id="m",
        model_version="1",
        status="RESEARCH_ONLY",
        trained_at=T,
        git_sha="abc1234",
        symbols=("BTCUSDT",),
        timeframe="1m",
        feature_schema_version="v1",
        feature_names=("ret_1",),
        artifact_sha256="0" * 64,
        params={"max_depth": 3},
        label_spec={"type": "binary", "horizon": 5},
        data_ranges={"train": ["2025-01-01T00:00:00Z", "2025-06-01T00:00:00Z"]},
        dependency_versions={"python": "3.11.18"},
        metrics={"folds": []},
    )
    base.update(kw)
    return ModelMetadata(**base)


def test_prediction_three_class_binary_fail_closed_and_roundtrip():
    p3 = _pred()
    assert Prediction.from_dict(p3.to_dict()) == p3
    assert p3.to_dict()["feature_time"].startswith("2026-01-01T12:00:00")

    p_bin = _pred(probability_up=0.65, probability_down=0.35, probability_neutral=None)
    assert Prediction.from_dict(p_bin.to_dict()) == p_bin

    p_err = Prediction(symbol="BTCUSDT", timeframe="1m", feature_time=T, model_id="m", model_version="1", status="error")
    assert p_err.probability_up is None and Prediction.from_dict(p_err.to_dict()) == p_err

    p_stale = Prediction(
        symbol="BTCUSDT", timeframe="1m", feature_time=T, model_id="m", model_version="1", status="stale"
    )
    assert p_stale.probability_neutral is None and Prediction.from_dict(p_stale.to_dict()) == p_stale


def test_prediction_stale_check():
    p = _pred()
    assert p.is_stale(T + timedelta(seconds=600), max_age_seconds=600) is False
    assert p.is_stale(T + timedelta(seconds=601), max_age_seconds=600) is True
    assert _pred(status="stale").is_stale(T, max_age_seconds=600) is True
    assert Prediction(
        symbol="BTCUSDT", timeframe="1m", feature_time=T, model_id="m", model_version="1", status="error"
    ).is_stale(T, max_age_seconds=600) is True
    with pytest.raises(ValueError):
        p.is_stale(datetime(2026, 1, 1, 12), max_age_seconds=600)
    with pytest.raises(ValueError):
        p.is_stale(T, max_age_seconds=0)


@pytest.mark.parametrize(
    "kw",
    [
        {"probability_up": float("nan")},
        {"probability_up": 1.2, "probability_down": -0.2},
        {"probability_up": 0.5},  # sum != 1
        {"probability_up": None},  # required when status='ok'
        {"probability_up": 0.6, "probability_down": 0.3, "probability_neutral": None},  # binary sum != 1
        {"expected_return_bps": None},
        {"expected_return_bps": float("inf")},
        {"status": "stale", "probability_up": 0.7, "probability_down": None, "probability_neutral": 0.5},
        {"feature_time": datetime(2026, 1, 1)},  # naive
        {"feature_time": datetime(2026, 1, 1, tzinfo=NON_UTC)},
        {"feature_time": datetime(2026, 1, 1, tzinfo=_NullOffsetTz())},
        {"symbol": ""},
        {"timeframe": "   "},
        {"model_id": ""},
        {"model_version": ""},
        {"status": "weird"},
    ],
)
def test_prediction_rejects_invalid(kw):
    with pytest.raises(ValueError):
        _pred(**kw)


def test_feature_row_decision_metadata_and_roundtrip():
    row = FeatureRow("BTCUSDT", "1m", T, "v1", ("a", "b"), (1.0, 2.0))
    assert FeatureRow.from_dict(row.to_dict()) == row
    for bad_args in [
        ("BTCUSDT", "1m", T, "v1", (), ()),
        ("   ", "1m", T, "v1", ("a",), (1.0,)),
        ("BTCUSDT", "1m", T, "v1", ("",), (1.0,)),
        ("BTCUSDT", "1m", T, "v1", ("a", "a"), (1.0, 2.0)),
        ("BTCUSDT", "1m", T, "v1", ("a",), (float("nan"),)),
    ]:
        with pytest.raises(ValueError):
            FeatureRow(*bad_args)

    d1 = Decision("BTCUSDT", "1m", T, T_DECISION, "model-a", "1")
    d2 = Decision("BTCUSDT", "1m", T, T_DECISION, "model-b", "1")
    assert d1.action == "HOLD" and d1.idempotency_key != d2.idempotency_key
    assert d1.idempotency_key.endswith("/model-a/1")
    assert Decision.from_dict(d1.to_dict()) == d1
    for bad_d in [
        dict(symbol="", timeframe="1m", candle_close_time=T, decision_time=T_DECISION, model_id="m", model_version="1"),
        dict(symbol="BTCUSDT", timeframe="1m", candle_close_time=T, decision_time=T_DECISION, model_id="", model_version="1"),
        dict(symbol="BTCUSDT", timeframe="1m", candle_close_time=T, decision_time=datetime(2026, 1, 1), model_id="m", model_version="1"),
        dict(symbol="BTCUSDT", timeframe="1m", candle_close_time=T, decision_time=T_DECISION, model_id="m", model_version="1", action="SELL"),
    ]:
        with pytest.raises(ValueError):
            Decision(**bad_d)

    meta = _meta()
    assert ModelMetadata.from_dict(meta.to_dict()) == meta
    assert meta.label_spec == {"type": "binary", "horizon": 5}
    for bad_m in [
        {"artifact_sha256": "xyz"},
        {"git_sha": ""},
        {"timeframe": ""},
        {"feature_schema_version": ""},
        {"symbols": "BTCUSDT"},  # must be tuple, not string
        {"feature_names": ("a", "a")},
        {"dependency_versions": {"python": ""}},
        {"trained_at": datetime(2026, 1, 1, tzinfo=_NullOffsetTz())},
    ]:
        with pytest.raises(ValueError):
            _meta(**bad_m)


def test_unknown_model_fails_closed():
    registry = {"m": _meta()}
    assert ensure_known_model("m", registry) == registry["m"]
    for bad_id in ("", "   ", "unknown-model"):
        with pytest.raises(ValueError):
            ensure_known_model(bad_id, registry)


def test_ml_defaults_are_safe():
    ml = MLConfig()
    assert (ml.enabled, ml.shadow_only, ml.allow_entry_signals, ml.fail_closed) == (False, True, False, True)


def _load(tmp_path, ml_section):
    raw = yaml.safe_load((ROOT / "config" / "config.example.yaml").read_text())
    if ml_section is None:
        raw.pop("ml", None)
    elif ml_section != "__EXAMPLE__":
        raw["ml"] = ml_section
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw))
    return load_config(str(p), env_path=None)


def test_example_and_legacy_config_load_with_ml_off(tmp_path):
    assert asdict(_load(tmp_path, "__EXAMPLE__").ml) == asdict(MLConfig())
    assert asdict(_load(tmp_path, {}).ml) == asdict(MLConfig())
    cfg = _load(tmp_path, None)  # config files predating the ml section
    assert cfg.ml.enabled is False
    assert editable_config_payload(cfg)["ml"]["shadow_only"] is True


@pytest.mark.parametrize(
    "bad,match",
    [
        ({"fail_closed": False}, "fail_closed"),
        ({"model_path": "/etc"}, "model_path"),
        ({"model_path": "../x"}, "model_path"),
        ({"model_path": "models\\..\\etc"}, "model_path"),
        ({"model_path": "https://evil.com/m"}, "model_path"),
        ({"model_path": "~/secret"}, "model_path"),
        ({"model_path": "C:/models"}, "model_path"),
        ({"model_path": ""}, "model_path"),
        ({"model_path": "   "}, "model_path"),
        ({"model_path": 123}, "model_path"),
        ({"model_id": "../../keys"}, "model_id"),
        ({"model_id": 123}, "model_id"),
        ({"model_id": True}, "model_id"),
        ({"model_id": [1, 2]}, "model_id"),
        ({"timeframe": ""}, "timeframe"),
        ({"timeframe": False}, "timeframe"),
        ({"timeframe": "banana"}, "timeframe"),
        ({"min_probability_up": 1.5}, "min_probability_up"),
        ({"min_probability_margin": 1.0}, "min_probability_margin"),
        ({"prediction_max_age_seconds": 0}, "prediction_max_age_seconds"),
        ({"enabled": True}, "model_id"),
        ({"allow_entry_signals": True}, "allow_entry_signals"),
        ({"symbols": "BTCUSDT"}, "ml.symbols"),
        ({"symbols": [""]}, "ml symbol"),
        ([], "mapping"),
    ],
)
def test_invalid_ml_config_rejected(tmp_path, bad, match):
    with pytest.raises(ValueError, match=match):
        _load(tmp_path, bad)


def test_runtime_patch_cannot_touch_safety_fields(tmp_path):
    cfg = _load(tmp_path, {})
    for field_name, val in [
        ("enabled", True),
        ("enabled", 0),  # bool vs int strictness
        ("shadow_only", False),
        ("allow_entry_signals", True),
        ("fail_closed", False),
        ("fail_closed", 1),  # bool vs int strictness
        ("model_path", "x"),
        ("model_id", "other-model"),
        ("model_id", "../../keys"),
    ]:
        with pytest.raises(ValueError):
            validate_and_apply_runtime_patch(cfg, {"ml": {field_name: val}})
    with pytest.raises(ValueError, match="ml.symbols"):
        validate_and_apply_runtime_patch(cfg, {"ml": {"symbols": None}})
    with pytest.raises(ValueError, match="timeframe"):
        validate_and_apply_runtime_patch(cfg, {"ml": {"timeframe": "banana"}})

    validate_and_apply_runtime_patch(cfg, {"ml": {"enabled": False, "allow_entry_signals": False}})  # no-op ok
    out = validate_and_apply_runtime_patch(cfg, {"ml": {"min_probability_up": 0.7, "symbols": ["btcusdt"]}})
    assert out["ml"]["min_probability_up"] == 0.7 and cfg.ml.symbols == ["BTCUSDT"]
    with pytest.raises(ValueError):
        validate_and_apply_runtime_patch(cfg, {"ml": {"min_probability_up": 2.0}})
    assert cfg.ml.min_probability_up == 0.7  # failed patch left config untouched


FORBIDDEN = ("core.executor", "core.ws_client", "core.rest_client", "binance_sdk_spot")


def test_ml_package_never_imports_order_paths():
    offenders = []
    for path in (ROOT / "ml").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
                mods += [f"{node.module}.{a.name}" for a in node.names]
            offenders += [f"{path.name}: {m}" for m in mods if m.startswith(FORBIDDEN)]
    assert not offenders, offenders
