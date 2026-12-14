from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    NotificationConfig,
    RiskConfig,
    ScreenerConfig,
    ServerConfig,
    StrategyConfig,
)
from core.database import DatabaseManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.instance_lock import ModeScopedInstanceLock
from core.notifier import _redact_secret, validate_webhook_url
from core.rate_limiter import OrderCountTracker, WeightGovernor
from core.readiness import evaluate_production_readiness
from core.risk_manager import RiskManager
from core.state import SystemState
from core.telegram_rpc import TelegramRpcHandler, redact_telegram_token
from server.app import create_app


def _make_cfg(
    tmp_path,
    *,
    testnet: bool = True,
    token: str = "test-admin-token-0123456789abcdef012345",
    paper: bool = True,
    binance_api_secret: str = "valid_binance_testnet_secret_xyz789",
) -> AppConfig:
    return AppConfig(
        exchange=ExchangeConfig(testnet=testnet, symbols=["BTCUSDT", "ETHUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(paper_trading=paper, stop_loss_pct=1.5, take_profit_pct=3.0, daily_max_loss_usdt=25.0),
        server=ServerConfig(host="127.0.0.1", port=8000),
        database=DatabaseConfig(path=str(tmp_path / "bot.db")),
        screener=ScreenerConfig(),
        notifications=NotificationConfig(telegram_bot_token="123:tok", telegram_chat_id="999"),
        bot_admin_token=token,
        binance_api_key="valid_binance_testnet_key_abc123",
        binance_api_secret=binance_api_secret,
    )


def test_db_storage_health_and_online_backup_rotation(tmp_path):
    db_path = tmp_path / "audit.db"
    backup_dir = tmp_path / "backups"
    db = DatabaseManager(str(db_path))
    try:
        db.set_risk_state("unit_test_key", {"v": "hello"})
        sh = db.get_storage_health()
        assert sh["status"] == "ok"
        assert sh["write_count"] >= 1
        assert sh["avg_write_ms"] >= 0.0
        assert sh["db_bytes"] > 0

        # Create 4 labeled snapshots with max_keep=2 -> oldest 2 pruned
        created = []
        for idx in range(4):
            info = db.create_backup(backup_dir=backup_dir, max_keep=2, label=f"r{idx}")
            created.append(info)
            # Integrity verification using native sqlite3 check
            chk_conn = sqlite3.connect(info["path"])
            try:
                assert chk_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                val = chk_conn.execute("SELECT value_json FROM risk_state WHERE key = ?", ("unit_test_key",)).fetchone()
                assert val is not None and json.loads(val[0]) == {"v": "hello"}
            finally:
                chk_conn.close()

        listed = db.list_backups(backup_dir=backup_dir)
        assert len(listed) == 2
        assert all(item["filename"].startswith("bot_audit_") for item in listed)
    finally:
        db.close()


def test_ssrf_webhook_validation_blocks_internal_hosts_and_allows_public_https(monkeypatch):
    for bad in [
        "",
        "http://hooks.slack.com/services/a/b",
        "https://localhost/hook",
        "https://sub.localhost/hook",
        "https://printer.local/hook",
        "https://metadata.internal/latest",
        "https://127.0.0.1/hook",
        "https://10.0.0.5/hook",
        "https://192.168.1.10/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/hook",
    ]:
        with pytest.raises(ValueError):
            validate_webhook_url(bad, resolve_dns=False)

    monkeypatch.setattr(
        "core.notifier.socket.getaddrinfo",
        lambda *_a, **_kw: [(2, 1, 6, "", ("127.0.0.1", 443))],
    )
    with pytest.raises(ValueError, match="SSRF blocked"):
        validate_webhook_url("https://rebind.attacker.example/hook", resolve_dns=True)

    monkeypatch.setattr(
        "core.notifier.socket.getaddrinfo",
        lambda *_a, **_kw: [(2, 1, 6, "", ("54.230.1.10", 443))],
    )
    assert (
        validate_webhook_url("https://hooks.slack.com/services/T/B/X", resolve_dns=True)
        == "https://hooks.slack.com/services/T/B/X"
    )
    assert _redact_secret("err calling https://api.telegram.org/botSECRET99/send", "SECRET99") == (
        "err calling https://api.telegram.org/bot[REDACTED]/send"
    )


def test_mode_scoped_instance_lock_exclusion_and_cross_mode_coexistence(tmp_path):
    lock_t1 = ModeScopedInstanceLock(tmp_path, testnet=True)
    lock_t2 = ModeScopedInstanceLock(tmp_path, testnet=True)
    lock_live = ModeScopedInstanceLock(tmp_path, testnet=False)

    lock_t1.acquire()
    try:
        with pytest.raises(RuntimeError, match="already holding lock"):
            lock_t2.acquire()
        # Live lock uses its own lockfile so both testnet and live can coexist safely
        lock_live.acquire()
        lock_live.release()
    finally:
        lock_t1.release()

    # Re-acquirable after release
    lock_t2.acquire()
    lock_t2.release()


def test_rate_limiter_snapshots_and_readiness_scorecard(tmp_path):
    wg = WeightGovernor(max_weight_per_min=1200)
    wg.observe_used_weight(300)
    w_snap = wg.snapshot()
    assert w_snap["used_weight_1m"] == 300
    assert w_snap["max_weight_1m"] == 1200
    assert w_snap["weight_pct"] == 25.0

    ot = OrderCountTracker(max_orders_10s=100, max_orders_1m=1200)
    ot.observe_order_counts(count_10s=4, count_1m=19)
    o_snap = ot.snapshot()
    assert o_snap["order_count_10s"] == 4
    assert o_snap["order_count_1m"] == 19

    cfg = _make_cfg(tmp_path)
    db = DatabaseManager(cfg.database.path)
    bdir = tmp_path / "backups"
    db.create_backup(backup_dir=bdir)

    flt_cache = SymbolFilterCache()
    flt_cache._filters["BTCUSDT"] = SymbolFilters("BTCUSDT", "BTC", "USDT", Decimal("0.01"), Decimal("0.00001"), Decimal("0.00001"), Decimal("5"))
    flt_cache._filters["ETHUSDT"] = SymbolFilters("ETHUSDT", "ETH", "USDT", Decimal("0.01"), Decimal("0.0001"), Decimal("0.0001"), Decimal("5"))
    exec_stub = SimpleNamespace(filters=flt_cache)
    rc_stub = SimpleNamespace(rate_limiter=wg, order_tracker=ot)
    st = SystemState()

    ready = evaluate_production_readiness(
        config=cfg, state=st, db=db, executor=exec_stub, rest_client=rc_stub, backup_dir=bdir
    )
    assert ready["status"] == "READY"
    assert ready["score"] == 100
    assert len(ready["checks"]) == 8

    # Missing signing secret on live testnet paper (non-local broker) triggers BLOCKED
    no_secret_cfg = _make_cfg(tmp_path, binance_api_secret="")
    no_secret_res = evaluate_production_readiness(
        config=no_secret_cfg, state=st, db=db, executor=exec_stub, rest_client=rc_stub, backup_dir=bdir
    )
    assert no_secret_res["status"] == "BLOCKED"

    # Weak token & missing live creds trigger BLOCKED
    bad_cfg = _make_cfg(tmp_path, token="weak", paper=False)
    bad_cfg.binance_api_key = ""
    blocked = evaluate_production_readiness(
        config=bad_cfg, state=st, db=db, executor=exec_stub, rest_client=rc_stub, backup_dir=bdir
    )
    assert blocked["status"] == "BLOCKED"
    assert blocked["score"] < 100
    db.close()


def test_telegram_rpc_all_commands_allowlist_and_two_step_panic(tmp_path):
    now = [100.0]
    cfg = _make_cfg(tmp_path)
    db = DatabaseManager(cfg.database.path)
    st = SystemState()
    st.is_running = True
    st.update_balance("USDT", 150.0)
    st.set_position(
        "BTCUSDT",
        {
            "id": 1,
            "symbol": "BTCUSDT",
            "quantity": Decimal("0.001"),
            "entry_price": Decimal("60000"),
            "stop_loss_price": Decimal("59000"),
            "take_profit_price": Decimal("62000"),
        },
    )
    rm = RiskManager(cfg.risk, st, db=db)

    exec_mock = MagicMock()
    exec_mock.risk_manager = rm
    exec_mock.reconcile_open_orders.return_value = {"checked": 1, "reconciled": 0}
    exec_mock.reconcile_positions_with_exchange.return_value = {"orphan_positions": 0}
    exec_mock.panic_exit_all.return_value = {"canceled_orders": 2, "closed_positions": 1}

    rpc = TelegramRpcHandler(
        bot_token="987654:SECRET_TG_TOKEN",
        allowed_chat_id="555001",
        config=cfg,
        state=st,
        db=db,
        executor=exec_mock,
        risk_manager=rm,
        clock=lambda: now[0],
    )

    assert redact_telegram_token("https://api.telegram.org/bot987654:SECRET_TG_TOKEN/getUpdates", "987654:SECRET_TG_TOKEN") == (
        "https://api.telegram.org/bot[REDACTED]/getUpdates"
    )
    # Unauthorized chat is strictly ignored
    assert rpc.dispatch_command("999999", "/status") == ""
    assert rpc.dispatch_command("555001", "not a slash command") == ""

    assert "/readiness" in rpc.dispatch_command("555001", "/help")
    assert "RUNNING | TESTNET | PAPER" in rpc.dispatch_command("555001", "/status")
    assert "Net Equity (MTM): $210.00" in rpc.dispatch_command("555001", "/balance")
    assert "BTCUSDT" in rpc.dispatch_command("555001", "/positions")
    assert "Daily PnL:" in rpc.dispatch_command("555001", "/profit")

    assert "Locked SOLUSDT for 15m" in rpc.dispatch_command("555001", "/lock SOLUSDT 15 vol_spike")
    assert "SOLUSDT" in rpc.dispatch_command("555001", "/locks")
    assert "Unlocked SOLUSDT" in rpc.dispatch_command("555001", "/unlock SOLUSDT")
    assert "No active pair locks" in rpc.dispatch_command("555001", "/locks")

    assert rpc.dispatch_command("555001", "/pause") == "Bot PAUSED."
    assert st.is_running is False
    assert rpc.dispatch_command("555001", "/resume") == "Bot RUNNING."
    assert st.is_running is True

    assert "Reconcile done:" in rpc.dispatch_command("555001", "/reconcile")
    assert "Readiness Score:" in rpc.dispatch_command("555001", "/readiness")

    # 2-step /panic: expired confirm fails, fresh confirm executes
    assert "not armed" in rpc.dispatch_command("555001", "/panic confirm")
    assert "CONFIRMATION REQUIRED" in rpc.dispatch_command("555001", "/panic")
    now[0] += 35.0
    assert "expired" in rpc.dispatch_command("555001", "/panic confirm")

    assert "CONFIRMATION REQUIRED" in rpc.dispatch_command("555001", "/panic")
    now[0] += 5.0
    panic_reply = rpc.dispatch_command("555001", "/panic confirm")
    assert "PANIC EXECUTED: canceled=2 closed=1" == panic_reply
    exec_mock.panic_exit_all.assert_called_once()
    db.close()


def test_fase4_ops_locks_reconcile_backups_hardening_and_backtest_compare_api(tmp_path):
    cfg = _make_cfg(tmp_path)
    db = DatabaseManager(cfg.database.path)
    st = SystemState()
    rm = RiskManager(cfg.risk, st, db=db)

    flt_cache = SymbolFilterCache()
    flt_cache._filters["BTCUSDT"] = SymbolFilters("BTCUSDT", "BTC", "USDT", Decimal("0.01"), Decimal("0.00001"), Decimal("0.00001"), Decimal("5"))

    exec_mock = MagicMock()
    exec_mock.risk_manager = rm
    exec_mock.filters = flt_cache
    exec_mock.reconcile_open_orders.return_value = {"checked": 0}
    exec_mock.reconcile_positions_with_exchange.return_value = {"orphan_positions": 0}

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    klines = []
    px = 50000.0
    for i in range(60):
        o = px
        c = px + (30.0 if i % 4 else -10.0)
        klines.append(
            {
                "open_time": now_ms + i * 300_000,
                "open": str(o),
                "high": str(max(o, c) + 20.0),
                "low": str(min(o, c) - 20.0),
                "close": str(c),
                "volume": "25.0",
            }
        )
        px = c

    rc = SimpleNamespace(
        rate_limiter=WeightGovernor(1200),
        order_tracker=OrderCountTracker(100, 1200),
        get_klines=lambda *_a, **_kw: klines,
    )

    app = create_app(
        cfg,
        st,
        executor=exec_mock,
        rest_client=rc,
        db=db,
        config_path=str(tmp_path / "config.yaml"),
        env_path=str(tmp_path / ".env"),
    )
    headers = {"Authorization": f"Bearer {cfg.bot_admin_token}"}

    with TestClient(app) as client:
        # Pair Locks CRUD
        r_post = client.post("/api/v1/risk/locks", json={"symbol": "DOGEUSDT", "minutes": 20, "reason": "api_test"}, headers=headers)
        assert r_post.status_code == 200
        assert r_post.json()["lock"]["symbol"] == "DOGEUSDT"

        r_list = client.get("/api/v1/risk/locks", headers=headers)
        assert r_list.status_code == 200
        assert any(lk["symbol"] == "DOGEUSDT" for lk in r_list.json()["locks"])

        r_del = client.delete("/api/v1/risk/locks/DOGEUSDT", headers=headers)
        assert r_del.status_code == 200 and r_del.json()["removed"] is True

        # Manual Reconcile
        r_rec = client.post("/api/v1/reconcile", headers=headers)
        assert r_rec.status_code == 200
        assert r_rec.json()["status"] == "ok"

        # Readiness & Hardening
        r_rdy = client.get("/api/v1/system/readiness", headers=headers)
        assert r_rdy.status_code == 200
        assert 0 <= r_rdy.json()["score"] <= 100
        assert len(r_rdy.json()["checks"]) == 8

        r_hrd = client.get("/api/v1/system/hardening", headers=headers)
        assert r_hrd.status_code == 200
        assert r_hrd.json()["weight"]["max_weight_1m"] == 1200
        assert r_hrd.json()["filters"][0]["symbol"] == "BTCUSDT"
        assert r_hrd.json()["storage_health"]["status"] == "ok"

        # Backups GET/POST (clean up created test backup afterwards via Path if in default dir)
        r_bkp = client.post("/api/v1/system/backups", headers=headers)
        assert r_bkp.status_code == 200
        bkp_path = r_bkp.json()["backup"]["path"]
        assert client.get("/api/v1/system/backups", headers=headers).status_code == 200
        from pathlib import Path
        Path(bkp_path).unlink(missing_ok=True)

        # Backtest 3-Preset Compare
        r_cmp = client.post(
            "/api/v1/backtest/compare",
            json={"symbol": "BTCUSDT", "interval": "5m", "limit": 60},
            headers=headers,
        )
        assert r_cmp.status_code == 200
        cmp_data = r_cmp.json()
        assert cmp_data["candles"] == 60
        assert len(cmp_data["comparisons"]) == 3

        # SSRF blocked on /api/v1/setup/complete
        r_ssrf = client.post(
            "/api/v1/setup/complete",
            json={
                "mode": "testnet_paper",
                "auth_method": "hmac",
                "api_key": "dummy_key",
                "api_secret": "dummy_secret",
                "discord_webhook_url": "http://127.0.0.1:9999/steal",
            },
            headers=headers,
        )
        assert r_ssrf.status_code == 400
        assert "HTTPS" in r_ssrf.json()["detail"] or "SSRF" in r_ssrf.json()["detail"]
    db.close()
