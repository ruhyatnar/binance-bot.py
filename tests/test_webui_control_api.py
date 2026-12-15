from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from core.config import AppConfig, load_config, validate_and_apply_runtime_patch
from core.database import DatabaseManager as Database
from core.state import SystemState as BotState
from server.app import create_app


def _make_test_app(tmp_path: Path):
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    cfg.database.path = str(tmp_path / "test.db")
    cfg.exchange.symbols = ["BTCUSDT"]

    db = Database(cfg.database.path)

    state = BotState()

    executor = MagicMock()
    executor.ws_client = MagicMock()
    executor.rest_client = MagicMock()
    executor.notifier = MagicMock()

    async def _fake_close_manual(position_id: int):
        return {
            "position_id": position_id,
            "symbol": "BTCUSDT",
            "status": "CLOSED",
            "order": {"orderId": 101, "status": "FILLED"},
        }

    executor.close_position_manual = MagicMock(side_effect=_fake_close_manual)
    executor.update_position_stops = MagicMock(
        return_value={
            "position_id": 1,
            "symbol": "BTCUSDT",
            "stop_loss_price": 49000.0,
            "take_profit_price": 55000.0,
        }
    )
    executor.ws_client.cancel_order = MagicMock(
        return_value={"orderId": 999, "symbol": "BTCUSDT", "status": "CANCELED"}
    )
    executor.rest_client.get_klines = MagicMock(
        return_value=[
            [1700000000000, "50000", "50100", "49900", "50050", "10.0"],
            [1700000060000, "50050", "50200", "50000", "50150", "12.0"],
        ]
    )

    app = create_app(
        config=cfg,
        state=state,
        db=db,
        executor=executor,
        config_path=str(tmp_path / "config.yaml"),
    )
    return app, db, cfg, executor


def test_webui_control_endpoints(tmp_path: Path, monkeypatch):
    app, db, _cfg, executor = _make_test_app(tmp_path)
    headers = {"Authorization": "Bearer test-secret-token"}

    with db, TestClient(app) as client:
        # Unauthenticated request is rejected
        assert client.get("/api/v1/audit-orders").status_code == 401

        # 1. Close position (with idempotency)
        r = client.post(
            "/api/v1/positions/1/close",
            headers={**headers, "Idempotency-Key": "close-1"},
        )
        assert r.status_code == 200
        assert r.json()["status"] == "CLOSED"
        r2 = client.post(
            "/api/v1/positions/1/close",
            headers={**headers, "Idempotency-Key": "close-1"},
        )
        assert r2.status_code == 200
        assert executor.close_position_manual.call_count == 1

        # 2. Update position stops
        r = client.patch(
            "/api/v1/positions/1/stops",
            headers={**headers, "Idempotency-Key": "stops-1"},
            json={"stop_loss_price": 49000.0, "take_profit_price": 55000.0},
        )
        assert r.status_code == 200
        assert r.json()["stop_loss_price"] == 49000.0

        # 3. Cancel order
        r = client.delete(
            "/api/v1/orders/BTCUSDT/999",
            headers={**headers, "Idempotency-Key": "cancel-1"},
        )
        assert r.status_code == 200
        assert r.json()["status"] == "canceled"
        executor.ws_client.cancel_order.assert_called_once_with("BTCUSDT", 999)

        # 4. System doctor & 5. System preflight (subprocesses mocked hermetically)
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="OK", stderr=""),
        )
        r = client.post("/api/v1/system/doctor", headers=headers)
        assert r.status_code == 200
        assert r.json()["ok"] is True

        r = client.post("/api/v1/system/preflight", headers=headers)
        assert r.status_code == 200
        assert r.json()["ok"] is True

        # 6. Test notification
        r = client.post("/api/v1/system/test-notification", headers=headers)
        assert r.status_code == 200
        assert r.json()["sent"] is True
        executor.notifier.notify.assert_called_once()

        # 7. Audit orders
        db.upsert_trade_audit(
            order_id="12345",
            symbol="BTCUSDT",
            side="BUY",
            order_type="MARKET",
            price=50000.0,
            quantity=0.01,
            executed_qty=0.01,
            status="FILLED",
        )
        r = client.get("/api/v1/audit-orders?limit=10", headers=headers)
        assert r.status_code == 200
        assert len(r.json()["orders"]) == 1
        assert r.json()["orders"][0]["order_id"] == "12345"

        # 8. Backtest run
        monkeypatch.setattr(
            "scripts.backtest.run_backtest",
            lambda candles, config: {
                "total_trades": 1,
                "wins": 1,
                "losses": 0,
                "win_rate_pct": Decimal("100"),
                "gross_pnl": Decimal("10.5"),
                "net_pnl": Decimal("10.0"),
                "max_drawdown": Decimal("0"),
                "profit_factor": Decimal("999"),
            },
        )
        r = client.post(
            "/api/v1/backtest/run",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "1m", "limit": 2},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["candles"] == 2
        assert body["result"]["total_trades"] == 1
        assert body["result"]["net_pnl"] == 10.0

        # 8b. Backtest forwards optional fee_rate_pct and slippage_bps & rejects negative values
        captured_kw: dict = {}

        def _capture_bt(candles, config, **kwargs):
            captured_kw.update(kwargs)
            return {"total_trades": 0, "net_pnl": Decimal("0")}

        monkeypatch.setattr("scripts.backtest.run_backtest", _capture_bt)
        r_bt = client.post(
            "/api/v1/backtest/run",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "1m", "limit": 2, "fee_rate_pct": 0.05, "slippage_bps": 2.0},
        )
        assert r_bt.status_code == 200
        assert captured_kw["fee_rate"] == Decimal("0.05") / Decimal("100")
        assert captured_kw["slippage_bps"] == Decimal("2.0")

        r_bad_bt = client.post(
            "/api/v1/backtest/run",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "1m", "limit": 2, "fee_rate": -0.01},
        )
        assert r_bad_bt.status_code == 400


def test_runtime_patch_session_windows_and_symbol_overrides():
    cfg = load_config("config/config.example.yaml", env_path=None)
    updated = validate_and_apply_runtime_patch(
        cfg,
        {
            "risk": {"utc_session_windows": ["08:00-12:00", "13:30-17:00"]},
            "strategy": {"symbol_overrides": {"ethusdt": {"gain_threshold_pct": 1.8}}},
        },
    )
    assert updated["risk"]["utc_session_windows"] == ["08:00-12:00", "13:30-17:00"]
    assert updated["strategy"]["symbol_overrides"] == {"ETHUSDT": {"gain_threshold_pct": 1.8}}

    try:
        validate_and_apply_runtime_patch(
            cfg,
            {"strategy": {"symbol_overrides": {"ETHUSDT": {"ema_fast": 5}}}},
        )
        assert False, "Expected ValueError for unknown symbol_overrides field"
    except ValueError as exc:
        assert "symbol_overrides" in str(exc)

    validate_and_apply_runtime_patch(cfg, {"risk": {"armed_for_live_orders": True}})
    assert cfg.risk.armed_for_live_orders is True


def test_test_notification_with_real_notifier_manager(tmp_path: Path):
    from core.notifier import NotifierManager

    app, db, _cfg, executor = _make_test_app(tmp_path)
    headers = {"Authorization": "Bearer test-secret-token"}

    try:
        # No providers configured -> sent: False
        executor.notifier = NotifierManager([])
        with TestClient(app) as client:
            r = client.post("/api/v1/system/test-notification", headers=headers)
            assert r.status_code == 200
            assert r.json() == {"sent": False, "detail": "No notification providers configured"}

            # With a provider -> sent: True and provider.send called with 3 args (title, message, level)
            provider = MagicMock()
            executor.notifier = NotifierManager([provider])
            r = client.post("/api/v1/system/test-notification", headers=headers)
            assert r.status_code == 200
            assert r.json() == {"sent": True, "detail": "Test notification dispatched"}
            provider.send.assert_called_once_with(
                "webui_test",
                "Binance Bot WebUI",
                "Test notification from Binance Bot WebUI",
                "INFO",
            )
    finally:
        db.close()


def test_audit_orders_when_db_is_none(tmp_path: Path):
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    app = create_app(config=cfg, state=BotState(), db=None, executor=None)
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        r = client.get("/api/v1/audit-orders", headers=headers)
        assert r.status_code == 200
        assert r.json() == {"orders": []}


def test_backtest_run_rest_client_fallback_and_trades(tmp_path: Path):
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    cfg.exchange.symbols = ["BTCUSDT"]

    fallback_rest = MagicMock()
    fallback_rest.get_klines = MagicMock(
        return_value=[
            [1700000000000, "50000", "50100", "49900", "50050", "10.0"],
            [1700000060000, "50050", "50200", "50000", "50150", "12.0"],
        ]
    )
    app = create_app(config=cfg, state=BotState(), db=None, executor=None, rest_client=fallback_rest)
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        r = client.post(
            "/api/v1/backtest/run",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "1m", "limit": 2},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["candles"] == 2
        assert isinstance(body["result"]["trades"], list)
        fallback_rest.get_klines.assert_called_once_with("BTCUSDT", "1m", 2)


def test_favicon_and_logs_endpoints(tmp_path: Path):
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    state = BotState()
    state.add_log("INFO", "hello info")
    state.add_log("WARNING", "hello warn")
    state.add_log("ERROR", "hello error")

    app = create_app(config=cfg, state=state, db=None, executor=None)
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        fav = client.get("/favicon.ico")
        assert fav.status_code in (200, 204)

        assert client.get("/api/v1/logs").status_code == 401
        r_all = client.get("/api/v1/logs?limit=10", headers=headers)
        assert r_all.status_code == 200
        assert len(r_all.json()["logs"]) == 3

        r_warn = client.get("/api/v1/logs?limit=10&level=warning", headers=headers)
        assert r_warn.status_code == 200
        logs = r_warn.json()["logs"]
        assert len(logs) == 1
        assert logs[0]["level"] == "WARNING"
        assert logs[0]["message"] == "hello warn"


def test_system_doctor_passes_skip_port_and_config(tmp_path: Path, monkeypatch):
    import subprocess

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("exchange:\n  testnet: true\n", encoding="utf-8")

    captured_cmd: list[str] = []

    def _fake_run(cmd, **kwargs):
        captured_cmd.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    app = create_app(config=cfg, state=BotState(), config_path=str(cfg_file))
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        r = client.post("/api/v1/system/doctor", headers=headers)
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert "--skip-port" in captured_cmd
        assert "--config" in captured_cmd
        assert str(cfg_file) in captured_cmd


def test_screener_refresh_cooldown_and_status_config_payload(tmp_path: Path):
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    state = BotState()
    state.set_screener_snapshot({"enabled": True, "mode": "DYNAMIC", "active_symbols": ["ETHUSDT"]})

    calls = {"count": 0}

    async def _on_refresh():
        calls["count"] += 1
        snap = {"enabled": True, "mode": "DYNAMIC", "active_symbols": ["SOLUSDT"]}
        state.set_screener_snapshot(snap)
        return snap

    app = create_app(
        config=cfg,
        state=state,
        on_screener_refresh=_on_refresh,
    )
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        assert client.post("/api/v1/screener/refresh").status_code == 401

        r_cfg = client.get("/api/v1/config", headers=headers)
        assert r_cfg.status_code == 200
        assert "screener" in r_cfg.json()

        r1 = client.post("/api/v1/screener/refresh", headers=headers)
        assert r1.status_code == 200
        assert r1.json()["status"] == "refreshed"
        assert r1.json()["screener"]["active_symbols"] == ["SOLUSDT"]
        assert calls["count"] == 1

        # Second call within 15s cooldown returns 429
        r2 = client.post("/api/v1/screener/refresh", headers=headers)
        assert r2.status_code == 429

        r_status = client.get("/api/v1/status", headers=headers)
        assert r_status.status_code == 200
        assert r_status.json()["screener"]["active_symbols"] == ["SOLUSDT"]


def test_status_endpoint_exposes_active_circuit_breakers(tmp_path: Path):
    from core.risk_manager import RiskManager

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    cfg.risk.daily_max_loss_usdt = 1.0
    state = BotState()
    state.set_daily_pnl(-3.25)

    executor = MagicMock()
    executor.risk_manager = RiskManager(cfg.risk, state)
    executor.ws_client = None

    app = create_app(
        config=cfg,
        state=state,
        executor=executor,
        config_path=str(tmp_path / "config.yaml"),
    )
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        r_status = client.get("/api/v1/status", headers=headers)
        assert r_status.status_code == 200
        guards = r_status.json()["risk_guards"]
        assert guards["circuit_breaker_active"] is True
        assert guards["daily_loss_breaker_active"] is True
        assert guards["daily_pnl"] == -3.25
        assert guards["daily_max_loss_usdt"] == 1.0
        assert any(b["code"] == "daily_loss_circuit_breaker" for b in guards["active_breakers"])


def test_update_position_stops_endpoint_maps_unprotected_to_502_and_filled_to_404(tmp_path: Path):
    app, db, _cfg, executor = _make_test_app(tmp_path)
    headers = {"Authorization": "Bearer test-secret-token"}

    try:
        with TestClient(app) as client:
            executor.update_position_stops.side_effect = RuntimeError(
                "Exchange protective stop could not be re-armed; position is unprotected"
            )
            r_unprot = client.patch(
                "/api/v1/positions/1/stops",
                headers=headers,
                json={"stop_loss_price": 49000.0},
            )
            assert r_unprot.status_code == 502
            assert "unprotected" in r_unprot.json()["detail"].lower()

            executor.update_position_stops.side_effect = LookupError(
                "Position already closed while updating stop-loss"
            )
            r_filled = client.patch(
                "/api/v1/positions/1/stops",
                headers=headers,
                json={"stop_loss_price": 49000.0},
            )
            assert r_filled.status_code == 404
            assert "already closed" in r_filled.json()["detail"].lower()

            executor.update_position_stops.side_effect = RuntimeError("Order already in flight for BTCUSDT")
            r_inflight = client.patch(
                "/api/v1/positions/1/stops",
                headers=headers,
                json={"stop_loss_price": 49000.0},
            )
            assert r_inflight.status_code == 409
    finally:
        db.close()


def test_w3_5_backtest_compare_preset_sanity_and_symbol_overrides_isolation(
    tmp_path: Path, monkeypatch
):
    """backtest/compare uses accurate Low-RSI Breakout preset and isolates per-symbol overrides."""
    import scripts.backtest as bt_mod
    from strategy.scanner import get_effective_strategy

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    cfg.exchange.symbols = ["BTCUSDT", "ETHUSDT"]
    # Configure aggressive per-symbol override on BTCUSDT that would mask presets if not stripped!
    cfg.strategy.symbol_overrides = {
        "BTCUSDT": {"gain_threshold_pct": 9.9, "max_rsi": 99.0},
        "ETHUSDT": {"gain_threshold_pct": 7.7},
    }

    fallback_rest = MagicMock()
    fallback_rest.get_klines = MagicMock(
        return_value=[
            [1700000000000 + i * 300_000, "100", "101", "99", "100.5", "10.0"]
            for i in range(60)
        ]
    )

    observed_effective: list[tuple[float, float, dict]] = []

    def _spy_run_backtest(candles, cfg_obj, **kwargs):
        eff = get_effective_strategy(cfg_obj.strategy, kwargs.get("symbol"))
        observed_effective.append(
            (eff.gain_threshold_pct, eff.max_rsi, dict(cfg_obj.strategy.symbol_overrides))
        )
        return {"total_trades": 1, "net_pnl": 1.0, "profit_factor": 1.5, "trade_returns": [0.01]}

    monkeypatch.setattr(bt_mod, "run_backtest", _spy_run_backtest)
    app = create_app(config=cfg, state=BotState(), db=None, executor=None, rest_client=fallback_rest)
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        r = client.post(
            "/api/v1/backtest/compare",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "5m", "limit": 60},
        )
        assert r.status_code == 200
        body = r.json()
        preset_names = {c["preset"] for c in body["comparisons"]}
        assert "Mean Reversion Dip" not in preset_names
        assert preset_names == {"Volatility Breakout", "EMA Trend Rider", "Low-RSI Breakout"}

        low_rsi = next(c for c in body["comparisons"] if c["preset"] == "Low-RSI Breakout")
        assert low_rsi["params"]["gain_threshold_pct"] == 1.0
        assert low_rsi["params"]["max_rsi"] == 55.0
        assert "breakout" in low_rsi["description"].lower()

        # Every preset ran with BTCUSDT stripped from symbol_overrides (while preserving ETHUSDT & live config!)
        assert len(observed_effective) == 3
        for gain, max_rsi, overrides in observed_effective:
            assert "BTCUSDT" not in overrides
            assert "ETHUSDT" in overrides
            assert gain != 9.9
            assert max_rsi != 99.0
        assert "BTCUSDT" in cfg.strategy.symbol_overrides


def test_w4_3_backtest_validate_endpoint_embargo_dsr_and_gate(tmp_path: Path, monkeypatch):
    """POST /api/v1/backtest/validate validates & forwards embargo_bars, dsr_num_trials, objective and returns validation_gate."""
    import strategy.validation as val_mod

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    fallback_rest = MagicMock()
    fallback_rest.get_klines = MagicMock(
        return_value=[
            [1700000000000 + i * 300_000, "100", "101", "99", "100.5", "10.0"]
            for i in range(120)
        ]
    )

    captured: dict = {}

    def _spy_wfo(candles, cfg_obj, **kwargs):
        captured.update(kwargs)
        return {
            "status": "ok",
            "candles": len(candles),
            "embargo_ms": kwargs.get("embargo_ms", 0),
            "windows": [{"window": i + 1} for i in range(4)],
            "wfe": 0.9,
            "stitched_summary": {"total_trades": 35, "net_pnl": 15.0, "profit_factor": 1.5},
            "stitched_equity_curve": [],
            "dsr": {"dsr_probability": 0.95, "num_trials": kwargs.get("dsr_num_trials") or 1},
            "monte_carlo": {},
            "plateau_score_pct": 80.0,
        }

    monkeypatch.setattr(val_mod, "run_walk_forward_optimization", _spy_wfo)
    app = create_app(config=cfg, state=BotState(), db=None, executor=None, rest_client=fallback_rest)
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        ok_resp = client.post(
            "/api/v1/backtest/validate",
            headers=headers,
            json={
                "symbol": "BTCUSDT",
                "interval": "5m",
                "limit": 120,
                "n_windows": 4,
                "monte_carlo_runs": 100,
                "embargo_bars": 3,
                "dsr_num_trials": 20,
                "objective": "sharpe",
            },
        )
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        assert captured["embargo_ms"] == 3 * 300_000
        assert captured["dsr_num_trials"] == 20
        assert captured["objective"] == "sharpe"
        assert body["embargo_ms"] == 3 * 300_000
        assert body["validation_gate"]["passed"] is True
        assert all(body["validation_gate"]["checks"].values())

        for bad_payload in (
            {"symbol": "BTCUSDT", "embargo_bars": -1},
            {"symbol": "BTCUSDT", "embargo_bars": True},
            {"symbol": "BTCUSDT", "embargo_bars": 501},
            {"symbol": "BTCUSDT", "dsr_num_trials": 0},
            {"symbol": "BTCUSDT", "dsr_num_trials": True},
            {"symbol": "BTCUSDT", "dsr_num_trials": 100001},
            {"symbol": "BTCUSDT", "objective": "profit_factor"},
        ):
            bad_resp = client.post("/api/v1/backtest/validate", headers=headers, json=bad_payload)
            assert bad_resp.status_code == 400, f"Expected 400 for {bad_payload}, got {bad_resp.status_code}"


def test_w4_6_patch_config_requires_confirm_for_soak_lowering_and_mainnet_stop_disable(tmp_path: Path):
    """PATCH /api/v1/config requires confirm_live_trading when lowering shadow soak or disabling mainnet exchange stop."""
    cfg_path = tmp_path / "config.yaml"
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    cfg.exchange.testnet = True
    cfg.risk.min_shadow_soak_trades = 30
    cfg.risk.enable_exchange_stop_loss = True
    app = create_app(config=cfg, state=BotState(), config_path=str(cfg_path))
    headers = {"Authorization": "Bearer test-secret-token"}

    with TestClient(app) as client:
        # 1. Lowering min_shadow_soak_trades without confirm -> 400
        r_low_block = client.patch(
            "/api/v1/config",
            headers=headers,
            json={"risk": {"min_shadow_soak_trades": 5}},
        )
        assert r_low_block.status_code == 400
        assert cfg.risk.min_shadow_soak_trades == 30

        # 2. Lowering min_shadow_soak_trades WITH confirm_live_trading=True -> 200
        r_low_ok = client.patch(
            "/api/v1/config",
            headers=headers,
            json={"risk": {"min_shadow_soak_trades": 5}, "confirm_live_trading": True},
        )
        assert r_low_ok.status_code == 200
        assert cfg.risk.min_shadow_soak_trades == 5

        # 3. Raising min_shadow_soak_trades does NOT require live confirmation
        r_raise_ok = client.patch(
            "/api/v1/config",
            headers=headers,
            json={"risk": {"min_shadow_soak_trades": 20}},
        )
        assert r_raise_ok.status_code == 200
        assert cfg.risk.min_shadow_soak_trades == 20

        # 4. Disabling enable_exchange_stop_loss on Testnet does NOT require live confirmation
        r_testnet_stop = client.patch(
            "/api/v1/config",
            headers=headers,
            json={"risk": {"enable_exchange_stop_loss": False}},
        )
        assert r_testnet_stop.status_code == 200
        assert cfg.risk.enable_exchange_stop_loss is False

        # Switch to Mainnet + exchange stop enabled (with confirmation)
        r_mainnet = client.patch(
            "/api/v1/config",
            headers=headers,
            json={
                "exchange": {"testnet": False},
                "risk": {"enable_exchange_stop_loss": True},
                "confirm_live_trading": True,
            },
        )
        assert r_mainnet.status_code == 200
        assert cfg.exchange.testnet is False
        assert cfg.risk.enable_exchange_stop_loss is True

        # 5. Disabling enable_exchange_stop_loss on Mainnet without confirm -> 400
        r_mainnet_stop_block = client.patch(
            "/api/v1/config",
            headers=headers,
            json={"risk": {"enable_exchange_stop_loss": False}},
        )
        assert r_mainnet_stop_block.status_code == 400
        assert cfg.risk.enable_exchange_stop_loss is True

        # 6. Disabling enable_exchange_stop_loss on Mainnet WITH confirm -> 200
        r_mainnet_stop_ok = client.patch(
            "/api/v1/config",
            headers=headers,
            json={"risk": {"enable_exchange_stop_loss": False}, "confirm_live_trading": True},
        )
        assert r_mainnet_stop_ok.status_code == 200
        assert cfg.risk.enable_exchange_stop_loss is False

