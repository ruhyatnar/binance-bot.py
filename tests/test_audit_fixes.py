import asyncio
from decimal import Decimal
import errno
import sys
from pathlib import Path
from types import SimpleNamespace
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
    app, db, *_ = _make_test_app(tmp_path)
    with db, TestClient(app) as client:
        r = client.patch("/api/v1/config", json=patch, headers=H)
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
        with DatabaseManager(str(tmp_path / f"{stop}.db")) as db:
            rdy = evaluate_production_readiness(config=cfg, db=db)
        return next(c for c in rdy["checks"] if c["id"] == "risk_guards")["status"]

    assert risk_check(False) == "FAIL"
    assert risk_check(True) == "PASS"


def test_ws_origin_requires_host_and_1009_releases_slot(tmp_path):
    from core.config import load_config
    from core.state import SystemState
    from server.app import create_app

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "test-secret-token"
    cfg.server.max_ws_clients = 1
    cfg.server.ws_push_interval_seconds = 5.0
    app = create_app(config=cfg, state=SystemState(), config_path=str(tmp_path / "config.yaml"))

    with TestClient(app) as client:
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/stream", headers={"origin": "http://testserver", "host": ""}) as ws:
                ws.receive_text()

        with client.websocket_connect("/ws/stream") as ws:
            ws.send_json({"type": "auth", "token": "test-secret-token"})
            ws.receive_text()
            ws.send_text("x" * 9000)

        with client.websocket_connect("/ws/stream") as ws2:
            ws2.send_json({"type": "auth", "token": "test-secret-token"})
            assert "is_running" in ws2.receive_text()


def test_stops_validation_and_patch_config_rollback(tmp_path):
    app, db, cfg, ex = _make_test_app(tmp_path)
    with db, TestClient(app) as client:
        for bad in ({}, {"stop_loss_price": 0}, {"take_profit_price": -10}):
            assert client.patch("/api/v1/positions/1/stops", json=bad, headers=H).status_code == 400
        ex.update_position_stops.assert_not_called()

        orig_tp = cfg.risk.take_profit_pct
        with mock.patch("server.app.save_config_atomic", side_effect=OSError("disk full")):
            res = client.patch(
                "/api/v1/config",
                json={"risk": {"take_profit_pct": orig_tp + 2.0}},
                headers=H,
            )
        assert res.status_code == 500
        assert cfg.risk.take_profit_pct == orig_tp


def test_keygen_path_traversal_setup_null_sections_and_research_empty(tmp_path):
    from scripts.keygen import generate_ed25519_keypair
    from scripts.setup_wizard import save_setup_config_atomic
    from scripts import strategy_research

    for bad in ("", "../evil", "a/b", "a\\b", ".", ".."):
        with pytest.raises(ValueError):
            generate_ed25519_keypair(tmp_path, name=bad)

    cfg = tmp_path / "config.yaml"
    cfg.write_text("exchange: null\nrisk: null\nserver: null\n", encoding="utf-8")
    save_setup_config_atomic(cfg, testnet=True, paper_trading=True, armed_for_live_orders=False, host="127.0.0.1", port=8000)
    text = cfg.read_text(encoding="utf-8")
    assert "testnet: true" in text and "port: 8000" in text

    assert strategy_research.trades("donchian_55_20", []) == []
    rep = strategy_research.evaluate({"BTCUSDT": []})
    assert rep["strategies"]["donchian_55_20"]["symbols"]["BTCUSDT"]["passes"] is False


def test_ai_analyst_kills_subprocess_on_cancellation():
    from server import ai_analyst

    proc = mock.MagicMock()
    proc.returncode = None
    proc.wait = mock.AsyncMock(return_value=-9)

    async def _hang():
        await asyncio.sleep(10)

    proc.communicate = _hang

    async def _run():
        with mock.patch("asyncio.create_subprocess_exec", new=mock.AsyncMock(return_value=proc)):
            task = asyncio.create_task(ai_analyst.run_agy("hello"))
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(_run())
    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


def test_executor_ws_multifill_commissions_and_sync_audit_preserved(tmp_path):
    from core.config import RiskConfig, load_config
    from core.database import DatabaseManager
    from core.executor import OrderLifecycleManager
    from core.risk_manager import RiskManager
    from core.state import SystemState

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.risk = RiskConfig(**{**cfg.risk.__dict__, "entry_order_type": "MARKET"})
    db = DatabaseManager(str(tmp_path / "exec.db"))
    try:
        st = SystemState()
        filters = mock.MagicMock()
        filters.round_price.side_effect = lambda _s, p: p
        filters.round_qty.side_effect = lambda _s, q: q
        filters.is_valid_order.return_value = (True, "")
        filters.format_decimal.side_effect = lambda d: str(d)
        filters.get_base_asset.side_effect = lambda sym: sym.replace("USDT", "")
        ex = OrderLifecycleManager(
            config=cfg,
            ws_client=mock.MagicMock(),
            rest_client=mock.MagicMock(),
            filters=filters,
            db=db,
            risk_manager=RiskManager(cfg.risk, st),
            state=st,
        )

        # Multi-fill WS executionReports accumulate unique tradeId commissions
        for tid, comm, qty, cum_q, status in (
            (1, "0.05", "0.5", "0.5", "PARTIALLY_FILLED"),
            (1, "0.05", "0.5", "0.5", "PARTIALLY_FILLED"),
            (2, "0.07", "0.5", "1.0", "FILLED"),
        ):
            ex.handle_execution_report(
                {
                    "i": 901,
                    "s": "BTCUSDT",
                    "S": "SELL",
                    "o": "STOP_LOSS_LIMIT",
                    "p": "100",
                    "q": "1.0",
                    "l": qty,
                    "z": cum_q,
                    "Z": str(Decimal(cum_q) * Decimal("100")),
                    "X": status,
                    "x": "TRADE",
                    "t": tid,
                    "n": comm,
                    "N": "USDT",
                    "c": "sl-901",
                }
            )
        row_901 = next(r for r in db.get_recent_trade_audit(10) if r["order_id"] == "901")
        assert row_901["fee_usdt"] == pytest.approx(0.12)

        # Sync-audited order keeps sync TCA metrics when trailing WS executionReport arrives
        sync_tca = {
            "fee_usdt": 0.25,
            "fee_asset": "USDT",
            "realized_slippage_bps": 1.5,
            "is_maker": 0,
            "arrival_mid_price": 100.0,
            "spread_bps": 2.0,
        }
        db.upsert_trade_audit(
            order_id="902",
            symbol="BTCUSDT",
            side="BUY",
            order_type="MARKET",
            price=100.0,
            quantity=1.0,
            executed_qty=1.0,
            status="FILLED",
            cummulative_quote_qty=100.0,
            **sync_tca,
        )
        ex._record_sync_audit("902", sync_tca)
        ex.handle_execution_report(
            {
                "i": 902,
                "s": "BTCUSDT",
                "S": "BUY",
                "o": "MARKET",
                "p": "100",
                "q": "1.0",
                "l": "0.1",
                "z": "1.0",
                "Z": "100.0",
                "X": "FILLED",
                "x": "TRADE",
                "t": 99,
                "n": "0.02",
                "N": "USDT",
                "m": True,
                "c": "buy-902",
            }
        )
        row_902 = next(r for r in db.get_recent_trade_audit(10) if r["order_id"] == "902")
        assert row_902["fee_usdt"] == pytest.approx(0.25)
        assert row_902["realized_slippage_bps"] == pytest.approx(1.5)
        assert row_902["is_maker"] == 0
    finally:
        db.close()


def test_risk_cusum_zero_ws_closed_failover_htf_cow_and_telegram_panic():
    from core.config import RiskConfig, load_config
    from core.risk_manager import RiskManager
    from core.state import SystemState
    from core.telegram_rpc import TelegramRpcHandler
    from core.ws_client import SpeedExecutionEngine
    from main import _compute_volume_stats, _make_ws_kline_handler

    rm = RiskManager(RiskConfig(cusum_slack_k=0.0, cusum_hard_threshold_h=0.0), SystemState())
    assert rm.cusum_monitor.slack_k == 0.0
    assert rm.cusum_monitor.hard_threshold_h == 0.0

    flt = SimpleNamespace(round_qty=lambda _s, q: q)
    assert rm.calculate_net_sell_qty("BTCUSDT", Decimal("1.0"), [{"commissionAsset": "BTC"}], "BTC", flt) == Decimal("1.0")

    rest = mock.MagicMock()
    rest.get_order.return_value = {"orderId": 1, "status": "FILLED"}
    engine = SpeedExecutionEngine("k", "s", rest, SystemState(), testnet=True)
    engine._started = True
    engine._closed = True
    engine._loop = mock.MagicMock()
    engine.client = mock.MagicMock()
    assert engine.get_order("BTCUSDT", order_id=1)["status"] == "FILLED"
    engine._loop.run.assert_not_called()

    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.strategy.kline_interval = "1m"
    cfg.strategy.mtf_kline_interval = "15m"
    htf_cache: dict[str, list[Decimal]] = {}
    handler = _make_ws_kline_handler(cfg, SystemState(), {}, htf_cache)
    handler("BTCUSDT", "15m", {"open_time": 1000, "close": "101"}, True)
    snap_ref = htf_cache["BTCUSDT"]
    handler("BTCUSDT", "15m", {"open_time": 2000, "close": "102"}, True)
    assert snap_ref == [Decimal("101")]
    assert htf_cache["BTCUSDT"] == [Decimal("101"), Decimal("102")]
    assert _compute_volume_stats([{"volume": None}, {"volume": None}, {"volume": None}]) == (0.0, 0.0)

    rpc = TelegramRpcHandler(
        bot_token="tok",
        allowed_chat_id="123",
        config=cfg,
        state=SystemState(),
        executor=None,
    )
    assert "confirm" in rpc.dispatch_command("123", "/panic").lower()
    assert rpc.dispatch_command("123", "/panic confirm") == "Executor unavailable."


def test_frontend_ai_analyze_preauth_disabled_and_live_guard_prompt():
    html = Path("webui/index.html").read_text(encoding="utf-8")
    ws_js = Path("webui/js/modules/ws.js").read_text(encoding="utf-8")
    drawer_js = Path("webui/js/modules/config-drawer.js").read_text(encoding="utf-8")
    tables_js = Path("webui/js/modules/tables.js").read_text(encoding="utf-8")
    assert 'id="btn-ai-analyze" disabled' in html
    assert '"btn-ai-analyze"' in ws_js
    assert "loosensLiveGuard" in drawer_js and "confirm_live_trading" in drawer_js
    assert "lowersShadowSoak" in drawer_js and "disablesMainnetExchangeStop" in drawer_js
    assert "min_shadow_soak_trades" in drawer_js and "enable_exchange_stop_loss" in drawer_js
    assert 'rawStatus === "CASH"' in tables_js
    assert '"badge-paused"' in tables_js
    assert "Cash mode (no uptrends)" in tables_js
    assert "Cash mode active — no uptrend candidates (new entries paused)" in tables_js


def test_database_manager_context_manager_failed_init_and_backup_cleanup(tmp_path):
    import sqlite3
    from core.database import DatabaseManager

    # 1. Context manager opens and cleanly closes SQLite connection
    ctx_path = tmp_path / "ctx_mgr.db"
    with DatabaseManager(str(ctx_path)) as db:
        assert db._conn is not None
        raw_conn = db._conn
    assert db._conn is None
    with pytest.raises(sqlite3.ProgrammingError):
        raw_conn.execute("SELECT 1")

    # 2. Failed _initialize closes the underlying connection instead of leaking
    orig_connect = sqlite3.connect
    captured_init_conns: list[sqlite3.Connection] = []

    def _spy_init_connect(*args, **kwargs):
        conn = orig_connect(*args, **kwargs)
        captured_init_conns.append(conn)
        return conn

    with (
        mock.patch("core.database.sqlite3.connect", side_effect=_spy_init_connect),
        mock.patch.object(DatabaseManager, "_initialize", side_effect=RuntimeError("schema init boom")),
    ):
        with pytest.raises(RuntimeError, match="schema init boom"):
            DatabaseManager(str(tmp_path / "failed_init.db"))
    assert len(captured_init_conns) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        captured_init_conns[0].execute("SELECT 1")

    # 3. create_backup closes src_ro even if opening dst_conn fails
    bdir = tmp_path / "backups"
    with DatabaseManager(str(tmp_path / "backup_src.db")) as db:
        captured_ro_conns: list[sqlite3.Connection] = []
        calls = {"n": 0}

        def _fail_second_connect(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                conn = orig_connect(*args, **kwargs)
                captured_ro_conns.append(conn)
                return conn
            raise sqlite3.OperationalError("simulated dst open failure")

        with mock.patch("core.database.sqlite3.connect", side_effect=_fail_second_connect):
            with pytest.raises(sqlite3.OperationalError, match="simulated dst open failure"):
                db.create_backup(backup_dir=bdir)

        assert len(captured_ro_conns) == 1
        with pytest.raises(sqlite3.ProgrammingError):
            captured_ro_conns[0].execute("SELECT 1")
        assert list(bdir.glob("*.tmp")) == []
