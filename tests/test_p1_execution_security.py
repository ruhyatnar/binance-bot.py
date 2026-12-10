from __future__ import annotations

import os
import stat
import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from core.config import AppConfig, DatabaseConfig, ExchangeConfig, RiskConfig, ServerConfig, StrategyConfig
from core.database import DatabaseManager
from core.depth_manager import DepthCacheEngine
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.notifier import NotifierManager, validate_webhook_url
from core.rate_limiter import WeightGovernor
from core.risk_manager import RiskManager
from core.state import SystemState
from core.telegram_rpc import TelegramRpcHandler
from scripts.keygen import generate_ed25519_keypair
from server.app import create_app
from server.auth import AuthFailureLimiter, verify_token_value


def test_p1_filters_percent_multiplier_down_and_quote_precision() -> None:
    cache = SymbolFilterCache()
    cache.load_from_exchange_info(
        {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "quotePrecision": 2,
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01", "minPrice": "1.0", "maxPrice": "1000000"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "100"},
                        {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.01", "minQty": "0.01", "maxQty": "50"},
                        {"filterType": "NOTIONAL", "minNotional": "10", "maxNotional": "100000"},
                        {
                            "filterType": "PERCENT_PRICE_BY_SIDE",
                            "bidMultiplierUp": "1.2",
                            "bidMultiplierDown": "0.8",
                            "askMultiplierUp": "1.1",
                            "askMultiplierDown": "0.9",
                        },
                    ],
                }
            ]
        }
    )
    f = cache.get_filters("BTCUSDT")
    assert f is not None
    assert f.ask_multiplier_down == Decimal("0.9")
    assert f.bid_multiplier_down == Decimal("0.8")
    assert f.market_step_size == Decimal("0.01")
    assert cache.round_quote_qty("BTCUSDT", Decimal("25.6789")) == Decimal("25.67")
    clamped = cache.clamp_stop_limit_price("BTCUSDT", Decimal("100"), Decimal("80"))
    assert clamped == Decimal("90.00")
    ok_market_qty, _ = cache.is_valid_order("BTCUSDT", Decimal("100"), Decimal("0.005"), order_type="MARKET")
    assert ok_market_qty is False


def test_p1_depth_rejects_crossed_book_and_rate_limiter_default_6000() -> None:
    engine = DepthCacheEngine(["BTCUSDT"], testnet=True)
    # Crossed frame & non-finite frame must be rejected cleanly
    engine._on_depth("BTCUSDT", {"bids": [["50001", "1"]], "asks": [["50000", "1"]], "lastUpdateId": 1})
    assert engine.get_orderbook("BTCUSDT") == ([], [])
    engine._on_depth("BTCUSDT", {"bids": [["NaN", "1"]], "asks": [["50000", "1"]], "lastUpdateId": 2})
    assert engine.get_orderbook("BTCUSDT") == ([], [])
    # Valid frame accepted
    engine._on_depth("BTCUSDT", {"bids": [["49999", "1"]], "asks": [["50000", "1"]], "lastUpdateId": 3})
    bids, asks = engine.get_orderbook("BTCUSDT")
    assert len(bids) == 1 and len(asks) == 1

    gov = WeightGovernor()
    assert gov.max_weight_per_min == 6000
    gov.observe_used_weight(5990)
    assert gov.snapshot()["used_weight_1m"] == 5990
    assert gov.acquire(200, priority="high", timeout_s=0.05) is False


def test_p1_db_consumed_helper_and_executor_drain(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    db = DatabaseManager(str(tmp_path / "p1.db"))
    try:
        buy_ts = datetime.now(timezone.utc).isoformat()
        assert db.is_buy_consumed_by_position_or_exit("BTCUSDT", buy_ts) is False
        db.create_position("BTCUSDT", 50000.0, 0.01, 50000.0, 49000.0, 52000.0)
        assert db.is_buy_consumed_by_position_or_exit("BTCUSDT", buy_ts) is True
    finally:
        db.close()

    cfg = AppConfig(exchange=ExchangeConfig(symbols=["BTCUSDT"]), strategy=StrategyConfig(), risk=RiskConfig(), server=ServerConfig(), database=DatabaseConfig(path=":memory:"))
    st = SystemState()
    db_mem = DatabaseManager(":memory:")
    rm = RiskManager(cfg.risk, st, db=db_mem)
    flt = SymbolFilterCache()
    flt._filters["BTCUSDT"] = SymbolFilters("BTCUSDT", "BTC", "USDT", Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("5"))
    ex = OrderLifecycleManager(cfg, MagicMock(), MagicMock(), flt, db_mem, rm, st)
    assert ex.wait_in_flight_drain(timeout=0.5) is True
    db_mem.close()


def test_p1_auth_ssrf_telegram_keygen_and_server_hardening(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "keys").mkdir()
    monkeypatch.delenv("BOT_ENABLE_OPENAPI", raising=False)

    assert verify_token_value(12345, "secret") is False  # type: ignore[arg-type]
    assert verify_token_value(None, "secret") is False

    with pytest.raises(ValueError, match="SSRF blocked"):
        validate_webhook_url("https://100.64.0.1/hook", resolve_dns=False)

    priv, pub, _ = generate_ed25519_keypair(out_dir=tmp_path / "keys", name="binance_ed25519")
    assert stat.S_IMODE(priv.stat().st_mode) == 0o600
    assert pub.is_file()

    delivered = []
    class FakeProv:
        def send(self, event, title, message, level="INFO"):
            delivered.append((event, title))

    mgr = NotifierManager([FakeProv()], cooldown_seconds=0.0)
    mgr.notify_async("e1", "t1", "m1")
    deadline = time.monotonic() + 2.0
    while not delivered and time.monotonic() < deadline:
        time.sleep(0.01)
    assert delivered == [("e1", "t1")]

    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "srv.db")),
        bot_admin_token="adm-secret",
        binance_api_key="real_api_key_1234",
        binance_api_secret="real_secret_5678",
    )
    st = SystemState()
    db = DatabaseManager(cfg.database.path)
    env_p = tmp_path / ".env"
    env_p.write_text("BOT_ADMIN_TOKEN=adm-secret\nTELEGRAM_BOT_TOKEN=tg-old\n", encoding="utf-8")
    cfg_p = tmp_path / "config.yaml"
    cfg_p.write_text("exchange:\n  testnet: true\nrisk:\n  paper_trading: true\n", encoding="utf-8")
    app = create_app(cfg, st, db=db, config_path=str(cfg_p), env_path=str(env_p))
    headers = {"Authorization": "Bearer adm-secret"}
    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404

        # Path traversal blocked on setup test-connection
        r_tc = client.post(
            "/api/v1/setup/test-connection",
            headers=headers,
            json={"auth_method": "ed25519", "api_key": "k", "private_key_path": "/etc/passwd"},
        )
        assert r_tc.status_code == 200
        assert r_tc.json()["ok"] is False

        # Empty telegram fields in setup/complete do not wipe existing TELEGRAM_BOT_TOKEN
        r_sc = client.post(
            "/api/v1/setup/complete",
            headers=headers,
            json={"mode": "testnet_paper", "auth_method": "hmac", "api_key": "k1", "api_secret": "s1", "telegram_bot_token": ""},
        )
        assert r_sc.status_code == 200
        assert "TELEGRAM_BOT_TOKEN=tg-old" in env_p.read_text(encoding="utf-8")

        # Cross-origin WS rejected without triggering rate limit
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/stream", headers={"Origin": "https://evil.example"}):
                pass
        with client.websocket_connect("/ws/stream") as ws:
            ws.send_json({"type": "auth", "token": "adm-secret"})
            assert "is_running" in ws.receive_json()

    # Telegram RPC enforces allowed_user_ids, stale age, and lock minutes cap
    now_wall = [1000.0]
    rm = RiskManager(cfg.risk, st, db=db)
    rpc = TelegramRpcHandler(
        bot_token="tg",
        allowed_chat_id="100",
        allowed_user_ids=["200"],
        config=cfg,
        state=st,
        risk_manager=rm,
        wall_clock=lambda: now_wall[0],
    )
    assert rpc.dispatch_command("100", "/status", user_id="999") == ""
    assert rpc.dispatch_command("100", "/status", user_id="200", msg_date=800.0) == ""
    assert "Invalid minutes" in rpc.dispatch_command("100", "/lock BTCUSDT nan", user_id="200", msg_date=995.0)
    assert "Invalid minutes" in rpc.dispatch_command("100", "/lock BTCUSDT 999999", user_id="200", msg_date=995.0)
    db.close()
