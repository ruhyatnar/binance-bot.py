"""Tests for authenticated live config editor (API + atomic YAML persistence)."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    MLConfig,
    RiskConfig,
    ServerConfig,
    ScreenerConfig,
    StrategyConfig,
    load_config,
    validate_and_apply_runtime_patch,
)
from core.state import SystemState
from server.app import create_app


def test_config_example_is_complete_and_credential_free() -> None:
    config_path = Path(__file__).parents[1] / "config" / "config.example.yaml"
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    sections = {
        "exchange": ExchangeConfig,
        "strategy": StrategyConfig,
        "risk": RiskConfig,
        "server": ServerConfig,
        "database": DatabaseConfig,
    }
    for section, config_type in sections.items():
        expected = {field.name for field in fields(config_type)}
        assert expected <= set(raw[section])

    assert set(raw["notifications"]) == {"cooldown_seconds"}
    assert {field.name for field in fields(ScreenerConfig)} <= set(raw["screener"])
    assert {field.name for field in fields(MLConfig)} <= set(raw["ml"])
    config = load_config(str(config_path), env_path=None)
    assert config.risk.paper_trading is True
    assert config.risk.armed_for_live_orders is False
    assert config.ml.enabled is False
    assert config.ml.shadow_only is True
    assert config.ml.allow_entry_signals is False
    assert config.ml.fail_closed is True
    assert config.risk.take_profit_pct == 5.0
    assert config.risk.trailing_activation_pct == 1.2
    assert config.notifications.cooldown_seconds == 30.0


def _make_config(token: str = "test-admin-token") -> AppConfig:
    return AppConfig(
        exchange=ExchangeConfig(),
        strategy=StrategyConfig(),
        risk=RiskConfig(take_profit_pct=5.0, stop_loss_pct=1.5),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
        bot_admin_token=token,
    )


def test_patch_config_rejects_disallowed_or_invalid_fields(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text("risk:\n  take_profit_pct: 5.0\n  stop_loss_pct: 1.5\n", encoding="utf-8")

    cfg = _make_config()
    state = SystemState()
    app = create_app(config=cfg, state=state, config_path=str(yaml_path))
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-admin-token"}

    # Unauthenticated request must be rejected
    unauth = client.get("/api/v1/config")
    assert unauth.status_code in (401, 403)

    # Credentials are never editable through the config API.
    resp_disallowed = client.patch(
        "/api/v1/config",
        json={"notifications": {"telegram_bot_token": "must-not-be-editable"}},
        headers=headers,
    )
    assert resp_disallowed.status_code in (400, 422)

    # Invalid negative stop_loss_pct
    resp_invalid = client.patch(
        "/api/v1/config",
        json={"risk": {"stop_loss_pct": -1.0}},
        headers=headers,
    )
    assert resp_invalid.status_code in (400, 422)


def test_patch_config_updates_runtime_and_writes_yaml_atomically(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text("risk:\n  take_profit_pct: 5.0\n  stop_loss_pct: 1.5\n", encoding="utf-8")

    cfg = _make_config()
    state = SystemState()
    app = create_app(config=cfg, state=state, config_path=str(yaml_path))
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-admin-token"}

    cfg.binance_api_key = "private-api-key"
    cfg.binance_api_secret = "private-api-secret"
    cfg.notifications.telegram_bot_token = "private-telegram-token"

    # GET /api/v1/config returns every non-secret config section only
    get_resp = client.get("/api/v1/config", headers=headers)
    assert get_resp.status_code == 200
    get_data = get_resp.json()
    for section in ("exchange", "strategy", "risk", "server", "database", "notifications", "screener"):
        assert section in get_data
    for forbidden in ("bot_admin_token", "binance_api_key", "binance_api_secret"):
        assert forbidden not in get_data
    assert get_data["notifications"] == {"cooldown_seconds": 30.0}

    # PATCH /api/v1/config updates runtime and writes YAML atomically
    patch_resp = client.patch(
        "/api/v1/config",
        json={"risk": {"take_profit_pct": 6.0}},
        headers=headers,
    )
    assert patch_resp.status_code == 200
    assert cfg.risk.take_profit_pct == 6.0

    live_patch = {"risk": {"paper_trading": False, "armed_for_live_orders": True}}
    needs_confirmation = client.patch("/api/v1/config", json=live_patch, headers=headers)
    assert needs_confirmation.status_code == 400
    confirmed = client.patch(
        "/api/v1/config",
        json={**live_patch, "confirm_live_trading": True},
        headers=headers,
    )
    assert confirmed.status_code == 200
    assert cfg.risk.paper_trading is False
    assert cfg.risk.armed_for_live_orders is True

    infra_patch = client.patch(
        "/api/v1/config",
        json={
            "exchange": {"symbols": ["ethusdt"]},
            "server": {"port": 8001},
            "notifications": {"cooldown_seconds": 12.5},
        },
        headers=headers,
    )
    assert infra_patch.status_code == 200
    assert infra_patch.json()["exchange"]["symbols"] == ["ETHUSDT"]
    assert infra_patch.json()["notifications"]["cooldown_seconds"] == 12.5
    assert set(infra_patch.json()["restart_required"]) == {
        "exchange.symbols",
        "server.port",
        "notifications.cooldown_seconds",
    }

    persisted = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert persisted["risk"]["take_profit_pct"] == 6.0
    assert persisted["exchange"]["symbols"] == ["ETHUSDT"]
    assert persisted["server"]["port"] == 8001
    assert persisted["notifications"] == {"cooldown_seconds": 12.5}
    assert "telegram_bot_token" not in persisted["notifications"]


def test_patch_config_offloads_save_to_worker_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import server.app as app_mod

    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text("risk:\n  take_profit_pct: 3.0\n  stop_loss_pct: 1.5\n", encoding="utf-8")

    cfg = _make_config()
    app = create_app(config=cfg, state=SystemState(), config_path=str(yaml_path))
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-admin-token"}

    real_save = app_mod.save_config_atomic
    ran_on_event_loop: list[bool] = []

    def _spy_save(c: AppConfig, path: str) -> None:
        try:
            asyncio.get_running_loop()
            ran_on_event_loop.append(True)
        except RuntimeError:
            ran_on_event_loop.append(False)
        real_save(c, path)

    monkeypatch.setattr(app_mod, "save_config_atomic", _spy_save)

    resp = client.patch(
        "/api/v1/config",
        json={"risk": {"take_profit_pct": 5.5}},
        headers=headers,
    )
    assert resp.status_code == 200
    assert ran_on_event_loop == [False]


def test_load_config_reads_all_strategy_and_risk_fields(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"]},
                "strategy": {
                    "enable_mtf_regime": False,
                    "chase_guard_pct": 1.25,
                    "knife_guard_pct": 2.75,
                },
                "risk": {
                    "sizing_mode": "fixed_usdt",
                    "max_slippage_pct": 0.45,
                    "max_trades_per_day": 12,
                    "max_loss_streak": 4,
                    "rolling_drawdown_limit_usdt": 150.0,
                    "enable_exchange_stop_loss": True,
                    "enable_orphan_adoption": True,
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(str(yaml_path), env_path=None)

    assert cfg.strategy.enable_mtf_regime is False
    assert cfg.strategy.chase_guard_pct == 1.25
    assert cfg.strategy.knife_guard_pct == 2.75
    assert cfg.risk.sizing_mode == "fixed_usdt"
    assert cfg.risk.max_slippage_pct == 0.45
    assert cfg.risk.max_trades_per_day == 12
    assert cfg.risk.max_loss_streak == 4
    assert cfg.risk.rolling_drawdown_limit_usdt == 150.0
    assert cfg.risk.enable_exchange_stop_loss is True
    assert cfg.risk.enable_orphan_adoption is True


def test_ws_stale_seconds_and_safety_arming_load_and_patch(tmp_path):
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"], "ws_stale_seconds": 12.5},
                "risk": {
                    "paper_trading": False,
                    "armed_for_live_orders": True,
                    "max_order_notional_usdt": 250.0,
                    "enable_order_test_preflight": False,
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(str(yaml_path), env_path=None)
    assert cfg.exchange.ws_stale_seconds == 12.5
    assert cfg.risk.paper_trading is False
    assert cfg.risk.armed_for_live_orders is True
    assert cfg.risk.max_order_notional_usdt == 250.0
    assert cfg.risk.enable_order_test_preflight is False

    # sizing_mode accepts fixed_usdt and fixed_fractional
    validate_and_apply_runtime_patch(cfg, {"risk": {"sizing_mode": "fixed_usdt"}})
    assert cfg.risk.sizing_mode == "fixed_usdt"
    validate_and_apply_runtime_patch(cfg, {"risk": {"sizing_mode": "fixed_fractional"}})
    assert cfg.risk.sizing_mode == "fixed_fractional"

    validate_and_apply_runtime_patch(cfg, {"risk": {"armed_for_live_orders": False}})
    assert cfg.risk.armed_for_live_orders is False


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("btc_crash_drop_pct", -0.5),
        ("btc_crash_window_seconds", -10),
        ("btc_crash_stale_seconds", -1),
        ("pair_daily_max_loss_usdt", -5.0),
    ],
)
def test_negative_btc_crash_and_pair_daily_loss_rejected_startup_and_patch(
    tmp_path: Path, field_name: str, bad_value: float | int
) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"]},
                "risk": {field_name: bad_value},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=field_name):
        load_config(str(yaml_path), env_path=None)

    cfg = _make_config()
    with pytest.raises(ValueError, match=field_name):
        validate_and_apply_runtime_patch(cfg, {"risk": {field_name: bad_value}})


@pytest.mark.parametrize(
    ("stop_loss_pct", "take_profit_pct"),
    [
        (3.0, 3.0),
        (4.0, 3.0),
    ],
)
def test_load_config_rejects_stop_loss_gte_take_profit(
    tmp_path: Path, stop_loss_pct: float, take_profit_pct: float
) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"]},
                "risk": {
                    "stop_loss_pct": stop_loss_pct,
                    "take_profit_pct": take_profit_pct,
                },
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="stop_loss_pct"):
        load_config(str(yaml_path), env_path=None)


def test_trailing_stop_zero_and_request_timeout_sec_validation(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"], "request_timeout_sec": 5.5},
                "risk": {"trailing_stop_pct": 0.0},
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(str(yaml_path), env_path=None)
    assert cfg.exchange.request_timeout_sec == 5.5
    assert cfg.risk.trailing_stop_pct == 0.0

    bad_timeout = tmp_path / "bad_timeout.yaml"
    bad_timeout.write_text(
        yaml.safe_dump({"exchange": {"symbols": ["BTCUSDT"], "request_timeout_sec": 0.0}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="request_timeout_sec"):
        load_config(str(bad_timeout), env_path=None)


def test_get_config_includes_symbol_overrides_and_arming_for_patch_roundtrip(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from core.state import SystemState
    from server.app import create_app

    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(yaml.safe_dump({"exchange": {"symbols": ["BTCUSDT"]}}), encoding="utf-8")
    cfg = load_config(str(yaml_path), env_path=None)
    cfg.bot_admin_token = "test-token"

    app = create_app(
        state=SystemState(),
        db=None,
        config=cfg,
        config_path=str(yaml_path),
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-token"}

    get_resp = client.get("/api/v1/config", headers=headers)
    assert get_resp.status_code == 200
    data = get_resp.json()
    assert "symbol_overrides" in data["strategy"]
    assert "armed_for_live_orders" in data["risk"]

    data["risk"].pop("utc_session_windows", None)
    patch_resp = client.patch("/api/v1/config", json=data, headers=headers)
    assert patch_resp.status_code == 200
    assert patch_resp.json()["status"] == "updated"


def test_newly_exposed_yaml_fields_and_strict_bounds(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {
                    "symbols": ["BTCUSDT"],
                    "engine_poll_interval_seconds": 0.25,
                    "kline_refresh_interval_seconds": 15.0,
                    "htf_refresh_interval_seconds": 45.0,
                    "reconcile_interval_seconds": 20.0,
                },
                "strategy": {
                    "mtf_slope_bars": 3,
                    "knife_guard_lookback_bars": 12,
                    "anti_chase_ema_period": 10,
                    "atr_expansion_sma_period": 25,
                    "rsi_period": 7,
                    "atr_period": 10,
                    "volume_lookback_bars": 15,
                    "symbol_overrides": {"btcusdt": {"gain_threshold_pct": 1.25}},
                },
                "risk": {
                    "trailing_rsi_exhaustion_threshold": 0.0,
                    "trailing_rsi_tighten_factor": 0.75,
                    "estimated_fee_rate_pct": 0.075,
                    "rolling_drawdown_window_trades": 25,
                },
                "notifications": {"cooldown_seconds": 12.5},
                "screener": {
                    "ema_fast_period": 10,
                    "ema_slow_period": 30,
                    "adx_period": 10,
                    "rsi_period": 9,
                    "atr_period": 10,
                    "atr_score_min_pct": 0.3,
                    "atr_score_max_pct": 4.0,
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(str(yaml_path), env_path=None)
    assert cfg.exchange.engine_poll_interval_seconds == 0.25
    assert cfg.exchange.kline_refresh_interval_seconds == 15.0
    assert cfg.exchange.htf_refresh_interval_seconds == 45.0
    assert cfg.exchange.reconcile_interval_seconds == 20.0
    assert cfg.strategy.mtf_slope_bars == 3
    assert cfg.strategy.knife_guard_lookback_bars == 12
    assert cfg.strategy.anti_chase_ema_period == 10
    assert cfg.strategy.atr_expansion_sma_period == 25
    assert cfg.strategy.rsi_period == 7
    assert cfg.strategy.atr_period == 10
    assert cfg.strategy.volume_lookback_bars == 15
    assert cfg.strategy.symbol_overrides == {"BTCUSDT": {"gain_threshold_pct": 1.25}}
    assert cfg.risk.trailing_rsi_exhaustion_threshold == 0.0
    assert cfg.risk.trailing_rsi_tighten_factor == 0.75
    assert cfg.risk.estimated_fee_rate_pct == 0.075
    assert cfg.risk.rolling_drawdown_window_trades == 25
    assert cfg.notifications.cooldown_seconds == 12.5
    assert cfg.screener.ema_fast_period == 10
    assert cfg.screener.ema_slow_period == 30
    assert cfg.screener.atr_score_max_pct == 4.0

    # Runtime validation catches invalid intervals, bounds, and cross-field inversions
    invalid_patches = [
        {"strategy": {"kline_interval": "5min"}},
        {"strategy": {"kline_limit": 501}},
        {"strategy": {"rsi_period": 1}},
        {"strategy": {"symbol_overrides": {"BTCUSDT": {"unknown_key": 1}}}},
        {"risk": {"trailing_rsi_tighten_factor": 1.2}},
        {"risk": {"stop_loss_pct": 100.0, "take_profit_pct": 110.0}},
        {"screener": {"ema_fast_period": 40, "ema_slow_period": 20}},
        {"screener": {"atr_score_min_pct": 6.0, "atr_score_max_pct": 5.0}},
    ]
    for bad_patch in invalid_patches:
        with pytest.raises(ValueError):
            validate_and_apply_runtime_patch(cfg, bad_patch)

    bad_poll = tmp_path / "bad_poll.yaml"
    bad_poll.write_text(
        yaml.safe_dump({"exchange": {"symbols": ["BTCUSDT"], "engine_poll_interval_seconds": 0.01}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="engine_poll_interval_seconds"):
        load_config(str(bad_poll), env_path=None)


def test_phase1_shadow_and_strategy_parity_config_fields_and_bounds(tmp_path: Path) -> None:
    yaml_path = tmp_path / "phase1_cfg.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"]},
                "strategy": {
                    "min_window_coverage_ratio": 0.5,
                    "chase_guard_allow_breakout": True,
                },
                "risk": {
                    "shadow_initial_usdt": 500.0,
                    "shadow_latency_ms": 150,
                    "shadow_maker_fee_pct": 0.08,
                    "shadow_taker_fee_pct": 0.1,
                    "shadow_db_path": "data/custom_shadow.db",
                    "local_paper_broker_on_testnet": True,
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(str(yaml_path), env_path=None)
    assert cfg.strategy.min_window_coverage_ratio == 0.5
    assert cfg.strategy.chase_guard_allow_breakout is True
    assert cfg.risk.shadow_initial_usdt == 500.0
    assert cfg.risk.shadow_latency_ms == 150
    assert cfg.risk.shadow_maker_fee_pct == 0.08
    assert cfg.risk.shadow_taker_fee_pct == 0.1
    assert cfg.risk.shadow_db_path == "data/custom_shadow.db"
    assert cfg.risk.local_paper_broker_on_testnet is True

    for bad_patch in (
        {"strategy": {"min_window_coverage_ratio": 1.2}},
        {"risk": {"shadow_initial_usdt": 0.0}},
        {"risk": {"shadow_latency_ms": 6000}},
        {"risk": {"shadow_maker_fee_pct": 5.5}},
    ):
        with pytest.raises(ValueError):
            validate_and_apply_runtime_patch(cfg, bad_patch)

    # Configuration that is initialized during startup is editable and saved for restart.
    validate_and_apply_runtime_patch(
        cfg,
        {
            "risk": {
                "shadow_db_path": "data/other.db",
                "local_paper_broker_on_testnet": False,
                "shadow_initial_usdt": 750.0,
            }
        },
    )
    assert cfg.risk.shadow_initial_usdt == 750.0
    assert cfg.risk.shadow_db_path == "data/other.db"
    assert cfg.risk.local_paper_broker_on_testnet is False


def test_phase2_config_fields_and_bounds(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config_p2.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {
                    "symbols": ["BTCUSDT"],
                    "enable_ws_klines": False,
                },
                "risk": {
                    "trailing_amend_step_pct": 0.4,
                    "sl_mode": "atr",
                    "atr_sl_multiplier": 1.5,
                    "atr_tp_multiplier": 3.0,
                    "sizing_mode": "fractional_kelly",
                    "kelly_fraction": 0.25,
                    "kelly_min_trades": 30,
                    "target_volatility_pct": 1.2,
                    "include_unrealized_in_daily_loss": True,
                    "rolling_drawdown_reset_daily": False,
                    "enforce_readiness_arming_gate": True,
                    "min_shadow_soak_trades": 30,
                    "cusum_enabled": True,
                    "cusum_action": "throttle",
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(str(yaml_path), env_path=None)
    assert cfg.exchange.enable_ws_klines is False
    assert cfg.risk.sl_mode == "atr"
    assert cfg.risk.sizing_mode == "fractional_kelly"
    assert cfg.risk.kelly_fraction == 0.25
    assert cfg.risk.min_shadow_soak_trades == 30

    for bad_patch in (
        {"risk": {"kelly_fraction": 0.5}},
        {"risk": {"kelly_min_trades": 5}},
        {"risk": {"sl_mode": "atr", "atr_sl_multiplier": 3.0, "atr_tp_multiplier": 2.5}},
        {"risk": {"cusum_threshold_h": 6.0, "cusum_hard_threshold_h": 4.0}},
        {"risk": {"cusum_action": "invalid"}},
    ):
        with pytest.raises(ValueError):
            validate_and_apply_runtime_patch(cfg, bad_patch)

    validate_and_apply_runtime_patch(
        cfg,
        {
            "risk": {
                "enforce_readiness_arming_gate": True,
                "min_shadow_soak_trades": 30,
                "sizing_mode": "volatility_targeted",
                "target_volatility_pct": 1.5,
            }
        },
    )
    assert cfg.risk.sizing_mode == "volatility_targeted"
    assert cfg.risk.target_volatility_pct == 1.5


def test_patch_config_marks_risk_paper_trading_restart_required(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump({"exchange": {"symbols": ["BTCUSDT"]}, "risk": {"paper_trading": True}}),
        encoding="utf-8",
    )
    cfg = _make_config()
    cfg.risk.paper_trading = True
    cfg.risk.armed_for_live_orders = False
    app = create_app(config=cfg, state=SystemState(), config_path=str(yaml_path))
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-admin-token"}

    # Switching paper_trading True -> False (disarmed) marks risk.paper_trading as restart_required
    resp = client.patch(
        "/api/v1/config",
        json={"risk": {"paper_trading": False}},
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "risk.paper_trading" in body["restart_required"]
    assert cfg.risk.paper_trading is False

    # Switching back False -> True also marks risk.paper_trading as restart_required
    resp2 = client.patch(
        "/api/v1/config",
        json={"risk": {"paper_trading": True}},
        headers=headers,
    )
    assert resp2.status_code == 200
    assert "risk.paper_trading" in resp2.json()["restart_required"]
    assert cfg.risk.paper_trading is True

    # Unchanged paper_trading does NOT emit spurious restart_required
    resp3 = client.patch(
        "/api/v1/config",
        json={"risk": {"paper_trading": True}},
        headers=headers,
    )
    assert resp3.status_code == 200
    assert "risk.paper_trading" not in resp3.json()["restart_required"]


def test_w3_1_grid_tp_reachability_and_trailing_activation_validation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Legacy unreachable Grid TP warns on load_config; runtime patches touching exit geometry raise ValueError."""
    # Default RiskConfig & config.example.yaml are coherent and disarmed
    defaults = RiskConfig()
    assert defaults.take_profit_pct == 5.0
    assert defaults.trailing_activation_pct == 1.2
    assert defaults.armed_for_live_orders is False

    # Legacy config with unreachable Grid TP (4.5% net + 0.2% round-trip fee = 4.7% gross > 4.5% TP):
    # load_config boots cleanly (non-fatal) while emitting a loud warning!
    legacy_yaml = tmp_path / "legacy_grid.yaml"
    legacy_yaml.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"]},
                "risk": {
                    "take_profit_pct": 4.5,
                    "stop_loss_pct": 1.5,
                    "grid_tp_enabled": True,
                    "estimated_fee_rate_pct": 0.1,
                    "grid_tp_steps": [
                        {"target_pct": 2.2, "sell_share_pct": 50.0},
                        {"target_pct": 4.5, "sell_share_pct": 50.0},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    caplog.clear()
    with caplog.at_level("WARNING", logger="core.config"):
        legacy_cfg = load_config(str(legacy_yaml), env_path=None)
    assert legacy_cfg.risk.take_profit_pct == 4.5
    assert any("grid_tp_steps" in rec.message and "unreachable" in rec.message for rec in caplog.records)

    # Unrelated runtime patch on a legacy unreachable config still succeeds (emitting warning, not HTTP 400)
    caplog.clear()
    with caplog.at_level("WARNING", logger="core.config"):
        unrelated = validate_and_apply_runtime_patch(legacy_cfg, {"risk": {"max_open_positions": 3}})
    assert unrelated["risk"]["max_open_positions"] == 3
    assert any("grid_tp_steps" in rec.message and "unreachable" in rec.message for rec in caplog.records)

    # Runtime patches explicitly touching exit-geometry keys MUST reject unreachable Grid TP combos
    cfg = _make_config()
    with pytest.raises(ValueError, match="grid_tp_steps.*unreachable"):
        validate_and_apply_runtime_patch(cfg, {"risk": {"take_profit_pct": 4.0}})
    with pytest.raises(ValueError, match="grid_tp_steps.*unreachable"):
        validate_and_apply_runtime_patch(
            cfg,
            {
                "risk": {
                    "grid_tp_steps": [
                        {"target_pct": 2.5, "sell_share_pct": 50.0},
                        {"target_pct": 4.9, "sell_share_pct": 50.0},
                    ]
                }
            },
        )
    with pytest.raises(ValueError, match="grid_tp_steps.*unreachable"):
        validate_and_apply_runtime_patch(cfg, {"risk": {"estimated_fee_rate_pct": 0.5}})

    # Dynamic ATR TP (sl_mode="atr" with atr_tp_multiplier > 0) bypasses static take_profit_pct -> allowed cleanly!
    atr_yaml = tmp_path / "atr_grid.yaml"
    atr_yaml.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"]},
                "risk": {
                    "sl_mode": "atr",
                    "atr_sl_multiplier": 1.5,
                    "atr_tp_multiplier": 3.0,
                    "take_profit_pct": 4.5,
                    "stop_loss_pct": 1.5,
                    "grid_tp_enabled": True,
                    "estimated_fee_rate_pct": 0.1,
                },
            }
        ),
        encoding="utf-8",
    )
    caplog.clear()
    with caplog.at_level("WARNING", logger="core.config"):
        atr_cfg = load_config(str(atr_yaml), env_path=None)
    assert atr_cfg.risk.sl_mode == "atr"
    assert not any("grid_tp_steps" in rec.message for rec in caplog.records)

    # Disabling grid_tp_enabled allows lower take_profit_pct cleanly
    patched = validate_and_apply_runtime_patch(
        cfg, {"risk": {"grid_tp_enabled": False, "take_profit_pct": 3.0}}
    )
    assert patched["risk"]["take_profit_pct"] == 3.0

    # trailing_activation_pct == 0.0 with trailing_stop_pct < stop_loss_pct warns without raising
    warn_yaml = tmp_path / "warn_trail.yaml"
    warn_yaml.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"]},
                "risk": {
                    "take_profit_pct": 5.0,
                    "stop_loss_pct": 1.5,
                    "trailing_stop_pct": 1.0,
                    "trailing_activation_pct": 0.0,
                },
            }
        ),
        encoding="utf-8",
    )
    caplog.clear()
    with caplog.at_level("WARNING", logger="core.config"):
        loaded = load_config(str(warn_yaml), env_path=None)
    assert loaded.risk.trailing_activation_pct == 0.0
    assert any("trailing_activation_pct" in rec.message for rec in caplog.records)


def test_w4_2_config_example_production_baseline_and_default_soak(tmp_path: Path) -> None:
    cfg = load_config("config/config.example.yaml", env_path=None)

    # Preserve non-negotiable safety & template defaults
    assert cfg.exchange.testnet is True
    assert cfg.risk.paper_trading is True
    assert cfg.risk.armed_for_live_orders is False
    assert cfg.risk.take_profit_pct == 5.0
    assert cfg.risk.trailing_activation_pct == 1.2
    assert cfg.notifications.cooldown_seconds == 30.0

    # Verify W4.2 production regime/quality filter baseline
    assert cfg.strategy.enable_mtf_regime is True
    assert cfg.strategy.anti_chase_max_atr_dist == 2.5
    assert cfg.strategy.candle_min_close_strength == 0.55
    assert cfg.strategy.candle_min_body_ratio == 0.35
    assert cfg.strategy.max_bar_gap_multiplier == 1.5
    assert cfg.strategy.max_fee_to_target_pct == 20.0
    assert cfg.strategy.min_window_coverage_ratio == 0.5
    assert cfg.risk.min_shadow_soak_trades == 30
    assert cfg.risk.enable_exchange_stop_loss is True
    assert cfg.risk.btc_crash_drop_pct == 3.0

    # Dataclass & load_config fallback default to 30, while explicit 0 opt-out still works
    assert RiskConfig().min_shadow_soak_trades == 30
    minimal_yaml = tmp_path / "minimal.yaml"
    minimal_yaml.write_text("exchange:\n  symbols: [BTCUSDT]\n", encoding="utf-8")
    assert load_config(str(minimal_yaml), env_path=None).risk.min_shadow_soak_trades == 30

    opt_out_yaml = tmp_path / "opt_out.yaml"
    opt_out_yaml.write_text(
        "exchange:\n  symbols: [BTCUSDT]\nrisk:\n  min_shadow_soak_trades: 0\n",
        encoding="utf-8",
    )
    assert load_config(str(opt_out_yaml), env_path=None).risk.min_shadow_soak_trades == 0




