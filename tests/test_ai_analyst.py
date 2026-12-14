from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from core.config import AppConfig, DatabaseConfig, ExchangeConfig, RiskConfig, ServerConfig, StrategyConfig
from core.state import SystemState
from server import ai_analyst
from server.app import create_app

HEADERS = {"Authorization": "Bearer adm-token-ai"}


def _app():
    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
        bot_admin_token="adm-token-ai",
    )
    db = MagicMock()
    db.get_performance_metrics.return_value = {"total_trades": 1, "equity_curve": [1, 2, 3]}
    db.get_closed_positions.return_value = [
        {
            "symbol": "BTCUSDT",
            "entry_price": 50000.0,
            "quantity": 0.01,
            "realized_pnl": -1.0,
            "fee_usdt": 0.05,
            "status": "CLOSED",
            "exit_reason": "stop_loss",
            "opened_at": "2026-01-01T00:00:00Z",
            "closed_at": "2026-01-01T00:05:00Z",
            "strategy_id": "volatility_v1",
            "regime_tag": "trend",
            "api_key": "SECRET",
        }
    ]
    return create_app(cfg, SystemState(), db=db)


def test_prompt_excludes_equity_curve_and_unlisted_trade_fields():
    prompt = ai_analyst.build_prompt(
        {"trading_mode": "PAPER"},
        {"total_trades": 1, "equity_curve": [9]},
        [
            {
                "symbol": "X",
                "realized_pnl": 2.5,
                "fee_usdt": 0.02,
                "quantity": 0.5,
                "status": "CLOSED",
                "opened_at": "2026-01-01T00:00:00Z",
                "strategy_id": "volatility_v1",
                "regime_tag": "bull",
                "api_key": "SECRET",
            }
        ],
        "",
    )
    assert "equity_curve" not in prompt and "SECRET" not in prompt and "untrusted" in prompt
    for field in ("realized_pnl", "fee_usdt", "quantity", "status", "opened_at", "strategy_id", "regime_tag"):
        assert field in prompt


def test_analyze_requires_auth_and_reports_missing_agy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ai_analyst, "agy_available", lambda: False)
    with TestClient(_app()) as client:
        assert client.post("/api/v1/ai/analyze").status_code in (401, 403)
        assert client.post("/api/v1/ai/analyze", headers=HEADERS).status_code == 503


def test_analyze_returns_redacted_output_and_validates_focus(monkeypatch: pytest.MonkeyPatch):
    seen: list[str] = []

    async def fake_run(prompt: str) -> str:
        seen.append(prompt)
        return "ok adm-token-ai"

    monkeypatch.setattr(ai_analyst, "agy_available", lambda: True)
    monkeypatch.setattr(ai_analyst, "run_agy", fake_run)
    with TestClient(_app()) as client:
        assert client.post("/api/v1/ai/analyze", headers=HEADERS, json={"focus": "x" * 301}).status_code == 400
        res = client.post("/api/v1/ai/analyze", headers=HEADERS, json={"focus": "drawdown"})
        assert res.status_code == 200
        assert res.json()["analysis"] == "ok [REDACTED]"
        assert "drawdown" in seen[0] and "SECRET" not in seen[0]
        assert '"realized_pnl": -1.0' in seen[0]
        assert '"strategy_id": "volatility_v1"' in seen[0]
