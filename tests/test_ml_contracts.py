"""WP1: ML schemas, config defaults/validation, and the static import ban for ml/."""

from __future__ import annotations

import ast
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from core.config import MLConfig, editable_config_payload, load_config, validate_and_apply_runtime_patch
from ml.schemas import Decision, FeatureRow, ModelMetadata, Prediction

ROOT = Path(__file__).parents[1]
T = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def _pred(**kw):
    base = dict(
        symbol="BTCUSDT", timeframe="1m", feature_time=T, model_id="m", model_version="1",
        probability_up=0.6, probability_down=0.25, probability_neutral=0.15, expected_return_bps=8.2,
    )
    base.update(kw)
    return Prediction(**base)


def test_prediction_valid_and_serializable():
    assert _pred().to_dict()["feature_time"].startswith("2026-01-01T12:00:00")


@pytest.mark.parametrize(
    "kw",
    [
        {"probability_up": float("nan")},
        {"probability_up": 1.2, "probability_down": -0.2},
        {"probability_up": 0.5},  # sum != 1
        {"expected_return_bps": float("inf")},
        {"feature_time": datetime(2026, 1, 1)},  # naive
        {"status": "weird"},
    ],
)
def test_prediction_rejects_invalid(kw):
    with pytest.raises(ValueError):
        _pred(**kw)


def test_feature_row_and_decision_and_metadata():
    FeatureRow("BTCUSDT", "1m", T, "v1", ("a", "b"), (1.0, 2.0))
    with pytest.raises(ValueError):
        FeatureRow("BTCUSDT", "1m", T, "v1", ("a", "a"), (1.0, 2.0))
    with pytest.raises(ValueError):
        FeatureRow("BTCUSDT", "1m", T, "v1", ("a",), (float("nan"),))
    d = Decision("BTCUSDT", "1m", T, "1")
    assert d.action == "HOLD" and d.idempotency_key.endswith("/1")
    with pytest.raises(ValueError):
        Decision("BTCUSDT", "1m", T, "1", action="SELL")
    ok = dict(model_id="m", model_version="1", status="RESEARCH_ONLY", trained_at=T, git_sha="x",
              symbols=("BTCUSDT",), timeframe="1m", feature_schema_version="v1",
              feature_names=("a",), artifact_sha256="0" * 64)
    ModelMetadata(**ok)
    with pytest.raises(ValueError):
        ModelMetadata(**{**ok, "artifact_sha256": "xyz"})


def test_ml_defaults_are_safe():
    ml = MLConfig()
    assert (ml.enabled, ml.shadow_only, ml.allow_entry_signals, ml.fail_closed) == (False, True, False, True)


def _load(tmp_path, ml_section):
    raw = yaml.safe_load((ROOT / "config" / "config.example.yaml").read_text())
    if ml_section is None:
        raw.pop("ml", None)
    else:
        raw["ml"] = ml_section
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw))
    return load_config(str(p))


def test_example_and_legacy_config_load_with_ml_off(tmp_path):
    assert asdict(_load(tmp_path, {}).ml) == asdict(MLConfig())
    cfg = _load(tmp_path, None)  # config files predating the ml section
    assert cfg.ml.enabled is False
    assert editable_config_payload(cfg)["ml"]["shadow_only"] is True


@pytest.mark.parametrize(
    "bad",
    [
        {"fail_closed": False},
        {"model_path": "/etc"},
        {"model_path": "../x"},
        {"min_probability_up": 1.5},
        {"min_probability_margin": 1.0},
        {"prediction_max_age_seconds": 0},
        {"enabled": True},  # no model_id
        {"allow_entry_signals": True},  # while shadow_only / disabled
        {"symbols": "BTCUSDT"},
    ],
)
def test_invalid_ml_config_rejected(tmp_path, bad):
    with pytest.raises(ValueError):
        _load(tmp_path, bad)


def test_runtime_patch_cannot_touch_safety_fields(tmp_path):
    cfg = _load(tmp_path, {})
    for field_name, val in [("enabled", True), ("shadow_only", False), ("allow_entry_signals", True),
                            ("fail_closed", False), ("model_path", "x")]:
        with pytest.raises(ValueError):
            validate_and_apply_runtime_patch(cfg, {"ml": {field_name: val}})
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
