import errno
import sys
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, "tests")
from test_webui_control_api import _make_test_app  # noqa: E402

H = {"Authorization": "Bearer test-secret-token"}


def test_setup_config_fallback_writes_in_place(tmp_path):
    from scripts.setup_wizard import save_setup_config_atomic

    cfg = tmp_path / "config.yaml"
    cfg.write_text(Path("config/config.example.yaml").read_text())

    def denied(*_a, **_k):
        raise PermissionError(errno.EACCES, "read-only dir")

    with mock.patch("os.replace", denied):
        save_setup_config_atomic(cfg, testnet=True, paper_trading=True, armed_for_live_orders=False)
    assert "testnet: true" in cfg.read_text()


@pytest.mark.parametrize(
    "patch",
    [{"exchange": {"testnet": False}}, {"risk": {"enforce_readiness_arming_gate": False}}],
)
def test_patch_config_needs_confirm_for_live_guard_changes(tmp_path, patch):
    app, *_ = _make_test_app(tmp_path)
    r = TestClient(app).patch("/api/v1/config", json=patch, headers=H)
    assert r.status_code == 400, r.text


def test_readiness_blocks_live_mainnet_without_exchange_stop(tmp_path):
    from core.config import AppConfig, DatabaseConfig, ExchangeConfig, RiskConfig, ServerConfig, StrategyConfig
    from core.database import DatabaseManager
    from core.readiness import evaluate_production_readiness

    def risk_check(stop):
        cfg = AppConfig(
            exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
            risk=RiskConfig(paper_trading=False, armed_for_live_orders=True, order_quote_usdt=25.0,
                            enable_exchange_stop_loss=stop),
            strategy=StrategyConfig(), server=ServerConfig(), database=DatabaseConfig(path=str(tmp_path / "x.db")),
            bot_admin_token="A" * 40,
        )
        rdy = evaluate_production_readiness(config=cfg, db=DatabaseManager(str(tmp_path / f"{stop}.db")))
        return next(c for c in rdy["checks"] if c["id"] == "risk_guards")["status"]

    assert risk_check(False) == "FAIL"
    assert risk_check(True) == "PASS"
