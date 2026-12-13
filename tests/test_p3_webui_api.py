from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from core.config import AppConfig, DatabaseConfig, ExchangeConfig, RiskConfig, ServerConfig, StrategyConfig
from core.state import SystemState
from server.app import create_app


def test_p3_candles_interval_query_and_webui_asset_cache_consistency(tmp_path: Path) -> None:
    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        strategy=StrategyConfig(kline_interval="5m", kline_limit=50),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
        bot_admin_token="adm-token-p3",
    )
    st = SystemState()
    rc = MagicMock()
    rc.get_klines.return_value = [
        [1_700_000_000_000, "50000", "50100", "49900", "50050", "10.0"],
    ]
    app = create_app(cfg, st, rest_client=rc)
    headers = {"Authorization": "Bearer adm-token-p3"}

    with TestClient(app) as client:
        r_ok = client.get("/api/v1/candles/BTCUSDT?interval=1h", headers=headers)
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["interval"] == "1h"
        assert len(body["candles"]) == 1
        rc.get_klines.assert_called_with("BTCUSDT", "1h", 50)
        # Fetching alternate view interval must not clobber strategy interval candles in state
        assert st.get_candles("BTCUSDT") == []

        r_bad = client.get("/api/v1/candles/BTCUSDT?interval=99x", headers=headers)
        assert r_bad.status_code == 400

    # Asset version cache buster parity (all html/js internal imports share one single ?v=N)
    root = Path(__file__).resolve().parent.parent / "webui"
    found_versions: set[str] = set()
    html_text = (root / "index.html").read_text(encoding="utf-8")
    html_versions = re.findall(r"\?v=(\d+)\b", html_text)
    assert html_versions
    found_versions.update(html_versions)
    for js_file in root.rglob("*.js"):
        if "vendor" in js_file.parts:
            continue
        txt = js_file.read_text(encoding="utf-8")
        js_versions = re.findall(r"\?v=(\d+)\b", txt)
        if js_versions:
            found_versions.update(js_versions)
    assert len(found_versions) == 1, f"Mixed WebUI asset ?v= versions found: {sorted(found_versions)}"


def test_shadow_execution_backend_health_toggle_and_backtest_validate_api(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import patch
    from core.database import DatabaseManager
    from core.executor import OrderLifecycleManager
    from core.filters import SymbolFilterCache
    from core.paper_broker import PaperExecutionBroker, PaperRestProxy
    from core.risk_manager import RiskManager

    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(gain_threshold_pct=2.0, window_seconds=120, min_volume_multiplier=1.0),
        risk=RiskConfig(
            paper_trading=True,
            armed_for_live_orders=False,
            take_profit_pct=4.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
        bot_admin_token="adm-shadow-token",
    )
    st = SystemState()
    st.is_running = False
    db = DatabaseManager(str(tmp_path / "api_shadow.db"))
    try:
        depth = MagicMock()
        depth.get_orderbook.return_value = ([("100", "2.0")], [("100.1", "2.0")])
        filters = SymbolFilterCache()
        broker = PaperExecutionBroker(depth_engine=depth, filters=filters, db=db, state=st, latency_ms=0)
        raw_rest = MagicMock()

        t0 = 1_700_000_000_000
        m5 = 300_000
        synth_candles = []
        px = 100.0
        for i in range(180):
            nxt = px * (1.03 if i % 10 == 4 else 1.001)
            synth_candles.append([t0 + i * m5, f"{px:.4f}", f"{max(px, nxt) * 1.002:.4f}", f"{min(px, nxt) * 0.998:.4f}", f"{nxt:.4f}", "100"])
            px = nxt
        raw_rest.get_klines.return_value = synth_candles

        rest_proxy = PaperRestProxy(raw_rest, broker)
        rm = RiskManager(cfg.risk, st, db)
        ex = OrderLifecycleManager(
            config=cfg,
            ws_client=broker,
            rest_client=rest_proxy,
            filters=filters,
            db=db,
            risk_manager=rm,
            state=st,
        )
        app = create_app(cfg, st, db=db, executor=ex, rest_client=rest_proxy)
        headers = {"Authorization": "Bearer adm-shadow-token"}

        with TestClient(app) as client:
            h = client.get("/api/v1/health").json()
            assert h["testnet"] is False
            assert h["paper_trading"] is True
            assert h["trading_mode"] == "PAPER"
            assert h["execution_backend"] == "shadow_local"
            assert h["setup_required"] is False

            # Shadow mode allows toggle without live Mainnet API keys
            t_resp = client.post("/api/v1/control/toggle", headers=headers)
            assert t_resp.status_code == 200
            assert t_resp.json()["is_running"] is True

            # Validate endpoint runs rolling WFO + DSR + Monte Carlo
            val_resp = client.post(
                "/api/v1/backtest/validate",
                headers=headers,
                json={"symbol": "BTCUSDT", "interval": "5m", "limit": 180, "n_windows": 3, "monte_carlo_runs": 100},
            )
            assert val_resp.status_code == 200
            vbody = val_resp.json()
            assert vbody["symbol"] == "BTCUSDT"
            assert vbody["status"] == "ok"
            assert len(vbody["windows"]) == 3
            assert "wfe" in vbody
            assert "dsr" in vbody and "monte_carlo" in vbody

            # Backtest run with use_cache=true against populated store
            from core.history_store import HistoricalKlineStore
            hist_db = tmp_path / "hist_cache.db"
            with HistoricalKlineStore(hist_db) as hstore:
                hstore.upsert_klines("BTCUSDT", "5m", synth_candles)
            with patch("core.history_store.HistoricalKlineStore", side_effect=lambda *_a, **_kw: HistoricalKlineStore(hist_db)):
                cache_bt = client.post(
                    "/api/v1/backtest/run",
                    headers=headers,
                    json={"symbol": "BTCUSDT", "interval": "5m", "use_cache": True, "days": 30, "limit": 180},
                )
            assert cache_bt.status_code == 200
            assert cache_bt.json()["use_cache"] is True
            assert cache_bt.json()["candles"] == 180
    finally:
        db.close()
