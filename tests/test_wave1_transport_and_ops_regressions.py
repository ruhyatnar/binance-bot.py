"""Regression tests for Wave 1 transport, data, risk, readiness, server, and main-loop fixes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from binance_common.errors import BadRequestError, RateLimitBanError
from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.websockets import WebSocketDisconnect
import yaml

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
    load_config,
)
from core.database import DatabaseManager
from core.depth_manager import DepthCacheEngine
from core.filters import SymbolFilterCache, SymbolFilters
from core.history_store import HistoricalKlineStore, _default_kline_batch_fetcher
from core.paper_broker import USING_ORJSON, PaperExecutionBroker
from core.rate_limiter import OrderCountTracker, WeightGovernor
from core.readiness import evaluate_production_readiness
from core.rest_client import BinanceRestClient
from core.risk_manager import RiskManager
from core.state import SystemState
from core.validation_report import strategy_fingerprint
from core.telegram_rpc import TelegramRpcHandler
from core.ws_client import SpeedExecutionEngine
import main as main_module
from scripts import soak_watchdog
from server.app import create_app
from strategy import validation as val_mod
from strategy.scanner import VolatilityDetector


def test_ws_rotate_concurrent_serializes_and_preserves_old_on_failure() -> None:
    engine = SpeedExecutionEngine("k", "s", MagicMock(), SystemState(), testnet=True)
    initial_client = MagicMock()
    initial_loop = MagicMock()
    engine.client = initial_client
    engine._loop = initial_loop
    engine._started = True

    created: list[tuple[MagicMock, MagicMock]] = []
    closed: list[tuple[object, object]] = []
    entered_first = threading.Event()
    release_first = threading.Event()

    def _fake_start() -> None:
        with engine._lifecycle_lock:
            idx = len(created)
            if idx == 0:
                entered_first.set()
                release_first.wait(timeout=2.0)
            c = MagicMock(name=f"client_{idx}")
            l = MagicMock(name=f"loop_{idx}")
            created.append((c, l))
            engine.client = c
            engine._loop = l
            engine._started = True

    engine.start = _fake_start  # type: ignore[method-assign]
    engine._close = lambda c, l: closed.append((c, l))  # type: ignore[assignment]

    errors: list[BaseException] = []
    t1 = threading.Thread(target=lambda: _run_catch(engine.rotate, errors))
    t2 = threading.Thread(target=lambda: _run_catch(engine.rotate, errors))
    t1.start()
    assert entered_first.wait(timeout=2.0)
    t2.start()
    time.sleep(0.05)
    release_first.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)

    assert not errors
    assert len(created) == 2
    # Both initial_stream and first rotated stream were closed; only final stream stays active
    assert (initial_client, initial_loop) in closed
    assert created[0] in closed
    assert created[1] not in closed
    assert engine.client is created[1][0]
    assert engine._loop is created[1][1]

    # Failure in start() during rotate preserves existing active stream
    prev_client, prev_loop = engine.client, engine._loop
    closed.clear()

    def _fail_start() -> None:
        raise RuntimeError("ws start failed")

    engine.start = _fail_start  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="ws start failed"):
        engine.rotate()
    assert engine.client is prev_client
    assert engine._loop is prev_loop
    assert closed == []


def _run_catch(fn, errors: list[BaseException]) -> None:
    try:
        fn()
    except BaseException as exc:  # pragma: no cover - diagnostic helper
        errors.append(exc)


def test_ws_probe_heartbeat_deducts_weight_and_observes_rate_limits() -> None:
    wg = WeightGovernor(max_weight_per_min=1200)
    rest = SimpleNamespace(rate_limiter=wg, order_tracker=OrderCountTracker(100, 1200))
    engine = SpeedExecutionEngine("k", "s", rest, SystemState(), testnet=True)
    engine._started = True
    engine._closed = False

    ping_resp = MagicMock()
    ping_resp.data.return_value = {
        "status": 200,
        "rateLimits": [{"rateLimitType": "REQUEST_WEIGHT", "interval": "MINUTE", "intervalNum": 1, "count": 42}],
    }
    fake_ws_api = MagicMock()
    fake_ws_api.ping.return_value = "coro"
    engine.client = SimpleNamespace(websocket_api=fake_ws_api)
    engine._loop = SimpleNamespace(run=lambda coro, timeout=5: ping_resp)

    assert engine.probe_heartbeat() is True
    assert wg.snapshot()["used_weight_1m"] == 42


def test_depth_force_restart_concurrent_does_not_leak_or_block_readers() -> None:
    engine = DepthCacheEngine(["BTCUSDT"], testnet=True)
    engine._books["BTCUSDT"] = (((100.0, 1.0),), ((101.0, 1.0),))

    active_starts = 0
    max_concurrent = 0
    start_count = 0
    stop_count = 0
    first_in_start = threading.Event()
    allow_first_start = threading.Event()
    guard = threading.Lock()

    def _fake_stop() -> None:
        nonlocal stop_count
        with engine._lifecycle_lock:
            stop_count += 1

    def _fake_start() -> None:
        nonlocal active_starts, max_concurrent, start_count
        with engine._lifecycle_lock:
            with guard:
                active_starts += 1
                max_concurrent = max(max_concurrent, active_starts)
                start_count += 1
                idx = start_count
            if idx == 1:
                first_in_start.set()
                allow_first_start.wait(timeout=2.0)
            with guard:
                active_starts -= 1

    engine.stop = _fake_stop  # type: ignore[method-assign]
    engine.start = _fake_start  # type: ignore[method-assign]

    t1 = threading.Thread(target=engine.force_restart)
    t2 = threading.Thread(target=engine.force_restart)
    t1.start()
    assert first_in_start.wait(timeout=2.0)
    t2.start()

    # Book reader (_lock) must remain unblocked while _lifecycle_lock is held
    bids, asks = engine.get_orderbook("BTCUSDT")
    assert bids == [[100.0, 1.0]] and asks == [[101.0, 1.0]]

    allow_first_start.set()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert max_concurrent == 1
    assert stop_count == 2
    assert start_count == 2


def test_rest_client_transient_retry_reads_only_and_fail_fast_mutating_and_4xx() -> None:
    client = BinanceRestClient.__new__(BinanceRestClient)
    client.testnet = True
    client.recv_window_ms = 5000
    client.rate_limiter = MagicMock()
    client.rate_limiter.acquire.return_value = True
    client.order_tracker = MagicMock()
    client.order_tracker.acquire.return_value = True

    class _Http503Error(RuntimeError):
        status_code = 503

    read_fn = MagicMock(
        side_effect=[_Http503Error("bad gateway"), TimeoutError("read timed out"), {"orderId": 7, "status": "NEW"}]
    )
    client.client = SimpleNamespace(rest_api=SimpleNamespace(get_order=read_fn))
    with patch("core.rest_client.time.sleep") as mock_sleep:
        res = client.get_order("BTCUSDT", order_id=7)
    assert res == {"orderId": 7, "status": "NEW"}
    assert read_fn.call_count == 3
    assert mock_sleep.call_count == 2

    # 4xx and 418 must fail fast even on read calls
    client.client = SimpleNamespace(
        rest_api=SimpleNamespace(get_order=MagicMock(side_effect=BadRequestError("bad", status_code=400)))
    )
    with pytest.raises(BadRequestError):
        client.get_order("BTCUSDT", order_id=7)
    assert client.client.rest_api.get_order.call_count == 1

    client.client = SimpleNamespace(
        rest_api=SimpleNamespace(get_order=MagicMock(side_effect=RateLimitBanError("banned", status_code=418)))
    )
    with pytest.raises(RateLimitBanError):
        client.get_order("BTCUSDT", order_id=7)
    assert client.client.rest_api.get_order.call_count == 1

    # Mutating order call must NEVER retry transient 5xx
    mutating = MagicMock(side_effect=_Http503Error("server error"))
    with pytest.raises(_Http503Error):
        client._call_with_backoff(mutating, is_order=True, retry_transient=True)
    assert mutating.call_count == 1


def test_history_store_interior_gap_backfill_fetcher_retry_and_shadow_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    shadow_db = DatabaseManager(str(tmp_path / "bot_shadow_testnet.db"))
    try:
        shadow_db.set_risk_state("k", {"v": 1})
        bkp = shadow_db.create_backup()
        assert Path(bkp["path"]).parent == (tmp_path / "data" / "backups" / "shadow").resolve()
        listed = shadow_db.list_backups()
        assert len(listed) == 1
        assert listed[0]["filename"].startswith("bot_audit_")
    finally:
        shadow_db.close()

    # PaperExecutionBroker metrics expose using_orjson boolean
    flt = SymbolFilterCache()
    broker = PaperExecutionBroker(depth_engine=MagicMock(), filters=flt)
    assert broker.get_metrics()["using_orjson"] is USING_ORJSON

    # Interior gap backfill in sync_from_binance
    store = HistoricalKlineStore(tmp_path / "hist.db")
    try:
        base_ms = 1_700_000_040_000
        iv_ms = 60_000

        def _bar(idx: int) -> dict[str, object]:
            ot = base_ms + idx * iv_ms
            return {
                "open_time": ot,
                "close_time": ot + iv_ms - 1,
                "open": "100",
                "high": "101",
                "low": "99",
                "close": "100.5",
                "volume": "10",
            }

        # Seed bars 0, 1 and 4, 5 — leaving interior gap at bars 2, 3
        store.upsert_klines("BTCUSDT", "1m", [_bar(0), _bar(1), _bar(4), _bar(5)])
        requested_ranges: list[tuple[int, int]] = []

        def _fetcher(_sym: str, _iv: str, s_ms: int, e_ms: int) -> list[dict[str, object]]:
            requested_ranges.append((s_ms, e_ms))
            return [_bar(idx) for idx in range(6) if s_ms <= (base_ms + idx * iv_ms) <= e_ms]

        rep = store.sync_from_binance(
            "BTCUSDT",
            "1m",
            start_ms=base_ms,
            end_ms=base_ms + 5 * iv_ms,
            sleep_sec=0.0,
            fetcher=_fetcher,
        )
        assert rep["stored"] >= 2
        bars = store.load_klines("BTCUSDT", "1m")
        assert [b["open_time"] for b in bars] == [base_ms + i * iv_ms for i in range(6)]
        assert any(s == base_ms + 2 * iv_ms and e == base_ms + 4 * iv_ms - 1 for s, e in requested_ranges)
    finally:
        store.close()

    # _default_kline_batch_fetcher 429 (Retry-After) & 5xx retry
    resp_429 = httpx.Response(429, headers={"Retry-After": "0.1"}, request=httpx.Request("GET", "https://x"))
    resp_502 = httpx.Response(502, request=httpx.Request("GET", "https://x"))
    resp_ok = httpx.Response(200, json=[[1, "1", "2", "0.5", "1.5", "10", 59999]], request=httpx.Request("GET", "https://x"))
    fake_client = MagicMock()
    fake_client.get.side_effect = [resp_429, resp_502, resp_ok]
    sleeps: list[float] = []
    with patch("core.history_store.time.sleep", side_effect=lambda s: sleeps.append(s)):
        out = _default_kline_batch_fetcher("BTCUSDT", "1m", 0, 60_000, client=fake_client, max_retries=3)
    assert len(out) == 1
    assert sleeps == [0.1, 1.0]


def test_risk_manager_partial_legs_accumulate_and_flush_once(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "risk.db"))
    try:
        cfg = RiskConfig(
            paper_trading=True,
            max_loss_streak=2,
            rolling_drawdown_limit_usdt=10.0,
            pair_daily_max_loss_usdt=4.5,
            cusum_enabled=True,
            cusum_min_trades=1,
            order_quote_usdt=100.0,
        )
        st = SystemState()
        rm = RiskManager(cfg, st, db=db)

        # Two partial losing legs must not trigger rolling drawdown or increment loss streak twice
        now_ts = time.time()
        rm.record_trade_result("BTCUSDT", Decimal("-2.0"), now=now_ts, is_partial=True, notional_usdt=40.0)
        rm.record_trade_result("BTCUSDT", Decimal("-1.5"), now=now_ts + 1.0, is_partial=True, notional_usdt=30.0)
        assert rm._rolling_pnl_history == []
        assert rm._loss_streak == 0

        # Reload from DB -> pending partial PnL survives restart
        rm_reloaded = RiskManager(cfg, SystemState(), db=db)
        assert rm_reloaded._pending_partial_pnl["BTCUSDT"] == pytest.approx(-3.5)
        assert rm_reloaded._pending_partial_notional["BTCUSDT"] == pytest.approx(70.0)

        # Final close flushes combined -5.0 once (also trips pair_daily_max_loss_usdt=4.5)
        rm_reloaded.record_trade_result("BTCUSDT", Decimal("-1.5"), now=now_ts + 2.0, is_partial=False, notional_usdt=30.0)
        assert rm_reloaded._rolling_pnl_history == [-5.0]
        assert rm_reloaded._loss_streak == 1
        assert "BTCUSDT" in rm_reloaded._pair_quarantined
        assert "BTCUSDT" not in rm_reloaded._pending_partial_pnl
    finally:
        db.close()


def _stamp_soak_trades(shadow_db_path: Path, cfg: AppConfig) -> None:
    """Mark seeded shadow trades as produced by the strategy under test."""
    with sqlite3.connect(shadow_db_path) as conn:
        conn.execute("UPDATE positions SET strategy_hash = ?", (strategy_fingerprint(cfg),))
    conn.close()


def test_readiness_shadow_soak_counts_distinct_completed_trade_groups(tmp_path: Path) -> None:
    shadow_db_path = tmp_path / "bot_shadow_mainnet.db"
    shadow_db = DatabaseManager(str(shadow_db_path))
    try:
        # Group A: 2 CLOSED_PARTIAL rows + 1 CLOSED row -> counts as 1 completed trade group
        p1 = shadow_db.create_position("BTCUSDT", 100.0, 3.0, 100.0, 98.0, 105.0, trade_group_id="grp_a")
        shadow_db.record_grid_partial_leg(
            position_id=p1, symbol="BTCUSDT", entry_price=100.0, sold_qty=1.0, remaining_qty=2.0,
            remaining_entry_fee_usdt=0.0, realized_pnl=1.0, fee_usdt=0.0, exit_reason="grid_1",
            trade_group_id="grp_a", executed_grid_steps_json="[0]", high_water_mark=102.0,
            stop_loss_price=98.0, take_profit_price=105.0,
        )
        shadow_db.record_grid_partial_leg(
            position_id=p1, symbol="BTCUSDT", entry_price=100.0, sold_qty=1.0, remaining_qty=1.0,
            remaining_entry_fee_usdt=0.0, realized_pnl=1.5, fee_usdt=0.0, exit_reason="grid_2",
            trade_group_id="grp_a", executed_grid_steps_json="[0,1]", high_water_mark=103.0,
            stop_loss_price=98.0, take_profit_price=105.0,
        )
        shadow_db.close_position(p1, realized_pnl=2.0, status="CLOSED", exit_reason="take_profit")

        # Group B: has 1 CLOSED_PARTIAL row AND still OPEN parent -> excluded until fully closed
        p2 = shadow_db.create_position("ETHUSDT", 200.0, 2.0, 200.0, 195.0, 210.0, trade_group_id="grp_b")
        shadow_db.record_grid_partial_leg(
            position_id=p2, symbol="ETHUSDT", entry_price=200.0, sold_qty=1.0, remaining_qty=1.0,
            remaining_entry_fee_usdt=0.0, realized_pnl=1.0, fee_usdt=0.0, exit_reason="grid_1",
            trade_group_id="grp_b", executed_grid_steps_json="[0]", high_water_mark=202.0,
            stop_loss_price=195.0, take_profit_price=210.0,
        )
    finally:
        shadow_db.close()

    main_db = DatabaseManager(str(tmp_path / "main.db"))
    try:
        cfg = AppConfig(
            exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
            strategy=StrategyConfig(),
            risk=RiskConfig(
                paper_trading=False,
                enable_exchange_stop_loss=True,
                min_shadow_soak_trades=2,
                shadow_db_path=str(shadow_db_path),
            ),
            server=ServerConfig(),
            database=DatabaseConfig(path=str(tmp_path / "main.db")),
            bot_admin_token="A" * 40,
            binance_api_key="real-key",
            binance_api_secret="real-secret",
        )
        flt = SymbolFilterCache()
        flt._filters["BTCUSDT"] = SymbolFilters("BTCUSDT", "BTC", "USDT", Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("5"))
        _stamp_soak_trades(shadow_db_path, cfg)
        res = evaluate_production_readiness(
            config=cfg, state=SystemState(), db=main_db, executor=SimpleNamespace(filters=flt),
        )
        cred_chk = next(c for c in res["checks"] if c["id"] == "credentials")
        assert cred_chk["status"] == "FAIL"
        assert "1/2 closed trades" in cred_chk["detail"]
    finally:
        main_db.close()


def test_scanner_bar_gap_wfo_plateau_mean_and_tca_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Scanner honors candles[-1]["has_bar_gap"] is True
    detector = VolatilityDetector(
        StrategyConfig(
            gain_threshold_pct=1.0,
            window_seconds=120,
            min_volume_multiplier=1.0,
            max_spread_pct=1.0,
            max_bar_gap_multiplier=2.0,
        )
    )
    candles = [
        {"open_time": 60_000, "open": "100", "high": "100.5", "low": "99.5", "close": "100", "volume": "10"},
        {"open_time": 120_000, "open": "100", "high": "102", "low": "100", "close": "102", "volume": "20", "has_bar_gap": True},
    ]
    detector.evaluate(
        symbol="BTCUSDT",
        best_bid=100.0,
        best_ask=100.05,
        latest_volume=20.0,
        avg_volume=10.0,
        timestamp=1000.0,
        completed_closes=[Decimal("100"), Decimal("100")],
        candles=candles,
    )
    triggered, metrics = detector.evaluate(
        symbol="BTCUSDT",
        best_bid=102.0,
        best_ask=102.1,
        latest_volume=20.0,
        avg_volume=10.0,
        timestamp=1010.0,
        completed_closes=[Decimal("100"), Decimal("102")],
        candles=candles,
    )
    assert triggered is False
    assert metrics["reason"] == "bar_gap_detected"

    # 2. WFO plateau_score_pct averages across all folds
    wfo_candles = [
        {
            "open_time": 1_700_000_000_000 + i * 60_000,
            "close_time": 1_700_000_000_000 + (i + 1) * 60_000 - 1,
            "open": "100",
            "high": "101",
            "low": "99",
            "close": "100.5",
            "volume": "10",
        }
        for i in range(120)
    ]
    calls = {"idx": 0}

    def _fake_bt(slice_candles, _cfg, **_kwargs):
        calls["idx"] += 1
        # Fold 0 IS has 2 combos (calls 1,2 -> positive -> 100%), OOS (call 3), Fold 1 IS (calls 4,5 -> negative -> 0%)
        is_fold0_is = calls["idx"] in (1, 2)
        pnl = 10.0 if is_fold0_is else -5.0
        ts_ms = int(slice_candles[-1]["open_time"])
        return {
            "total_trades": 1,
            "net_pnl": pnl,
            "trades": [{"pnl": pnl, "entry_time": ts_ms, "exit_time": ts_ms}],
            "trade_returns": [0.05 if pnl > 0 else -0.02],
        }

    monkeypatch.setattr(val_mod, "run_backtest", _fake_bt)
    base_cfg = load_config("config/config.example.yaml", env_path=None)
    wfo_res = val_mod.run_walk_forward_optimization(
        wfo_candles,
        base_cfg,
        param_grid=[{"gain_threshold_pct": 1.0}, {"gain_threshold_pct": 2.0}],
        n_windows=2,
        warmup_bars=0,
        monte_carlo_runs=10,
    )
    assert wfo_res["plateau_score_pct"] == pytest.approx(50.0)

    # 3. DatabaseManager.get_tca_summary(limit=1) excludes older positions outside audit cutoff
    db = DatabaseManager(str(tmp_path / "tca.db"))
    try:
        old_ts = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        new_ts = datetime.now(timezone.utc).isoformat()
        conn = db._require_conn()
        with db._write_tx():
            conn.execute(
                """
                INSERT INTO positions (symbol, entry_price, quantity, high_water_mark, stop_loss_price,
                                       take_profit_price, status, realized_pnl, fee_usdt, opened_at, closed_at)
                VALUES ('BTCUSDT', 100, 1, 100, 98, 105, 'CLOSED', 999.0, 1.0, ?, ?)
                """,
                (old_ts, old_ts),
            )
            conn.execute(
                """
                INSERT INTO positions (symbol, entry_price, quantity, high_water_mark, stop_loss_price,
                                       take_profit_price, status, realized_pnl, fee_usdt, opened_at, closed_at)
                VALUES ('BTCUSDT', 100, 1, 100, 98, 105, 'CLOSED', 12.0, 0.2, ?, ?)
                """,
                (new_ts, new_ts),
            )
            conn.execute(
                """
                INSERT INTO trade_audit (timestamp, order_id, symbol, side, order_type, price, quantity,
                                         executed_qty, status, fee_usdt)
                VALUES (?, 'old-1', 'BTCUSDT', 'BUY', 'MARKET', 100, 1, 1, 'FILLED', 0.1)
                """,
                (old_ts,),
            )
            conn.execute(
                """
                INSERT INTO trade_audit (timestamp, order_id, symbol, side, order_type, price, quantity,
                                         executed_qty, status, fee_usdt)
                VALUES (?, 'new-2', 'BTCUSDT', 'BUY', 'MARKET', 100, 1, 1, 'FILLED', 0.2)
                """,
                (new_ts,),
            )
        tca = db.get_tca_summary(limit=1)
        assert tca["sample_orders"] == 1
        assert tca["net_pnl_usdt"] == pytest.approx(12.0)
        assert tca["total_fees_usdt"] == pytest.approx(0.2)
    finally:
        db.close()


def test_security_and_ops_hardening_yaml_bool_telegram_group_app_lifespan_and_watchdog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. load_config rejects YAML bool for int/float fields
    bad_int_cfg = tmp_path / "bad_int.yaml"
    bad_int_cfg.write_text(yaml.safe_dump({"exchange": {"symbols": ["BTCUSDT"], "recv_window_ms": True}}), encoding="utf-8")
    with pytest.raises(ValueError, match="recv_window_ms"):
        load_config(str(bad_int_cfg), env_path=None)

    bad_float_cfg = tmp_path / "bad_float.yaml"
    bad_float_cfg.write_text(yaml.safe_dump({"exchange": {"symbols": ["BTCUSDT"]}, "risk": {"stop_loss_pct": False}}), encoding="utf-8")
    with pytest.raises(ValueError, match="stop_loss_pct"):
        load_config(str(bad_float_cfg), env_path=None)

    # 2. Negative group chat_id requires explicit TELEGRAM_ALLOWED_USER_IDS
    cfg = load_config("config/config.example.yaml", env_path=None)
    st = SystemState()
    rpc_no_users = TelegramRpcHandler(bot_token="tok", allowed_chat_id="-100123456", config=cfg, state=st)
    assert rpc_no_users.dispatch_command("-100123456", "/status", user_id="42") == ""

    rpc_with_users = TelegramRpcHandler(
        bot_token="tok", allowed_chat_id="-100123456", allowed_user_ids="42", config=cfg, state=st
    )
    assert rpc_with_users.dispatch_command("-100123456", "/status", user_id="99") == ""
    assert "TESTNET" in rpc_with_users.dispatch_command("-100123456", "/status", user_id="42")

    # 3. create_app unregisters _signal_ws change listener on lifespan exit
    cfg.bot_admin_token = "tok-" + ("a" * 32)
    app = create_app(config=cfg, state=st, config_path=str(tmp_path / "cfg.yaml"))
    assert len(st._change_listeners) == 1
    with TestClient(app):
        assert len(st._change_listeners) == 1
    assert len(st._change_listeners) == 0

    # 4. soak_watchdog loads .env BOT_ADMIN_TOKEN and detects stale signal_diagnostics
    env_file = tmp_path / ".env"
    env_file.write_text("BOT_ADMIN_TOKEN=watchdog_secret_token\n", encoding="utf-8")
    monkeypatch.delenv("BOT_ADMIN_TOKEN", raising=False)
    seen_tokens: list[str] = []
    tick = {"n": 0}

    def _fake_fetch(url: str, token: str, timeout: float = 5.0):
        seen_tokens.append(token)
        if url.endswith("/health"):
            return {"status": "ok", "uptime_seconds": float(tick["n"])}
        tick["n"] += 1
        return {
            "is_running": True,
            "uptime_seconds": float(tick["n"]),
            "signal_diagnostics": {
                "BTCUSDT": {"updated_at": time.time() - 500.0},
            },
        }

    monkeypatch.setattr(soak_watchdog, "_fetch_json", _fake_fetch)
    rep = soak_watchdog.run_watchdog(
        "http://127.0.0.1:8000",
        duration_hours=0.00001,
        interval_seconds=0.0,
        stall_threshold=1,
        env_path=env_file,
    )
    assert seen_tokens and all(t == "watchdog_secret_token" for t in seen_tokens)
    assert rep["stalls"] >= 1
    assert rep["healthy"] is False


def test_server_wave1_boot_id_testnet_live_1013_and_shadow_restart_keys(tmp_path: Path) -> None:
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.bot_admin_token = "tok-" + ("b" * 32)
    cfg.binance_api_key = "EXISTING_API_KEY_123456"
    cfg.binance_api_secret = "EXISTING_SECRET_7890"
    cfg.exchange.testnet = True
    cfg.risk.paper_trading = False
    cfg.screener.enabled = True
    cfg.screener.scan_interval_minutes = 7

    tmp_env = tmp_path / ".env"
    tmp_env.write_text("BINANCE_API_KEY=EXISTING_API_KEY_123456\nBINANCE_API_SECRET=EXISTING_SECRET_7890\n", encoding="utf-8")
    tmp_cfg = tmp_path / "config.yaml"
    tmp_cfg.write_text(Path("config/config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")

    st = SystemState()
    st.set_screener_snapshot({"enabled": True, "mode": "DYNAMIC", "active_symbols": ["BTCUSDT"]})

    app = create_app(
        config=cfg,
        state=st,
        config_path=str(tmp_cfg),
        env_path=str(tmp_env),
        on_restart_requested=lambda: None,
    )
    headers = {"Authorization": f"Bearer {cfg.bot_admin_token}"}

    with TestClient(app) as client:
        h = client.get("/api/v1/health").json()
        assert isinstance(h.get("boot_id"), str) and len(h["boot_id"]) >= 8

        ss = client.get("/api/v1/setup/status", headers=headers).json()
        assert ss["has_api_secret"] is True
        assert ss["mode"] == "testnet_live"

        # Blank credentials preserve existing saved secrets and support testnet_live mode
        sc = client.post(
            "/api/v1/setup/complete",
            headers=headers,
            json={"mode": "testnet_live", "auth_method": "hmac", "api_key": "", "api_secret": ""},
        )
        assert sc.status_code == 200
        sc_body = sc.json()
        assert sc_body["boot_id"] == h["boot_id"]
        assert sc_body["mode"] == "testnet_live"
        saved_yaml = yaml.safe_load(tmp_cfg.read_text(encoding="utf-8"))
        assert saved_yaml["exchange"]["testnet"] is True
        assert saved_yaml["risk"]["paper_trading"] is False
        assert "BINANCE_API_KEY=EXISTING_API_KEY_123456" in tmp_env.read_text(encoding="utf-8")

        # Status includes screener scan_interval_minutes & enabled
        status_json = client.get("/api/v1/status", headers=headers).json()
        assert status_json["screener"]["scan_interval_minutes"] == 7
        assert status_json["screener"]["enabled"] is True

        # Shadow startup keys trigger restart_required
        p_cfg = client.patch(
            "/api/v1/config",
            headers=headers,
            json={"risk": {"shadow_initial_usdt": 2500.0, "shadow_latency_ms": 50}},
        )
        assert p_cfg.status_code == 200
        assert set(p_cfg.json()["restart_required"]) >= {"risk.shadow_initial_usdt", "risk.shadow_latency_ms"}

        # Rate-limited /ws/stream closes with 1013 (not 1008)
        for _ in range(12):
            with pytest.raises(WebSocketDisconnect) as ws_exc:
                with client.websocket_connect("/ws/stream") as ws:
                    ws.send_json({"type": "auth", "token": "bad-token"})
                    ws.receive_text()
            if ws_exc.value.code == 1013:
                break
        else:
            pytest.fail("Expected WS close code 1013 after exceeding auth rate limit")


def test_main_htf_lock_overrides_mtf_disabled_and_run_bot_preload_shadow_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config("config/config.example.yaml", env_path=None)
    cfg.exchange.symbols = ["BTCUSDT", "ETHUSDT"]
    cfg.strategy.kline_interval = "1m"
    cfg.strategy.enable_mtf_regime = False
    cfg.strategy.mtf_kline_interval = "15m"
    cfg.strategy.symbol_overrides = {
        "ETHUSDT": {"enable_mtf_regime": True, "mtf_kline_interval": "5m", "mtf_ema_period": 20}
    }

    assert set(main_module._resolve_ws_kline_intervals(cfg)) == {"1m", "5m"}

    # Shared htf_lock + htf_last_open_ts prevent duplicate bar append across REST & WS
    htf_cache: dict[str, list[Decimal]] = {}
    htf_lock = threading.Lock()
    htf_last_open_ts: dict[tuple[str, str], int] = {}
    rest = MagicMock()
    rest.get_klines.return_value = [
        [1_000_000, "100", "101", "99", "100", "10", 1_299_999],
        [1_300_000, "100", "102", "100", "101", "10", 1_599_999],
        [1_600_000, "101", "103", "101", "102", "10", 1_899_999],  # open candle dropped by _refresh_htf_closes
    ]
    main_module._refresh_htf_closes(rest, cfg, htf_cache, ["ETHUSDT"], htf_lock, htf_last_open_ts)
    rest.get_klines.assert_called_once_with(symbol="ETHUSDT", interval="5m", limit=60)
    assert htf_cache["ETHUSDT"] == [Decimal("100"), Decimal("101")]

    st = SystemState()
    handler = main_module._make_ws_kline_handler(cfg, st, {}, htf_cache, htf_lock, htf_last_open_ts)
    # Same open_time as latest REST closed bar updates in-place instead of appending duplicate
    handler("ETHUSDT", "5m", {"open_time": 1_300_000, "close": "101.5"}, True)
    assert htf_cache["ETHUSDT"] == [Decimal("100"), Decimal("101.5")]
    # Newer closed bar appends cleanly
    handler("ETHUSDT", "5m", {"open_time": 1_600_000, "close": "102.5"}, True)
    assert htf_cache["ETHUSDT"] == [Decimal("100"), Decimal("101.5"), Decimal("102.5")]

    # trading_engine_loop: when mtf_enabled=False, passes primary completed_closes (NOT stale htf_closes_cache)
    # + combines screener_high_24h + computes ATR target_profit_pct
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.01)
    loop_cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"], ws_stale_seconds=30.0),
        strategy=StrategyConfig(enable_mtf_regime=False, atr_period=3, correlation_guard_enabled=False),
        risk=RiskConfig(
            paper_trading=True, sl_mode="atr", atr_sl_multiplier=1.5, atr_tp_multiplier=3.0,
            stop_loss_pct=1.5, take_profit_pct=3.0,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "eng.db")),
    )
    st_loop = SystemState()
    st_loop.is_running = True
    st_loop.set_candles(
        "BTCUSDT",
        [
            {"open_time": 500, "high": "101", "low": "97", "close": "99"},
            {"open_time": 1000, "high": "102", "low": "98", "close": "100"},
            {"open_time": 2000, "high": "104", "low": "99", "close": "103"},
            {"open_time": 3000, "high": "105", "low": "101", "close": "104"},
            {"open_time": 4000, "high": "106", "low": "102", "close": "105"},
        ],
    )
    st_loop.set_screener_snapshot(
        {"enabled": True, "mode": "DYNAMIC", "candidates": [{"symbol": "BTCUSDT", "high_24h": 150.0}]}
    )
    depth_eng = MagicMock()
    depth_eng.get_orderbook.return_value = ([["105.0", "1.0"]], [["105.2", "1.0"]])
    depth_eng.is_stale.return_value = False
    captured_eval: dict[str, object] = {}

    def _capture_eval(**kwargs):
        captured_eval.update(kwargs)
        return False, {"reason": "ok", "gain_pct": 0.0, "volume_ratio": 0.0, "spread_pct": 0.0, "checks": []}

    scanner_mock = MagicMock()
    scanner_mock.evaluate.side_effect = _capture_eval
    exec_mock = MagicMock()
    exec_mock.state = st_loop

    async def _run_engine_once() -> None:
        shut = asyncio.Event()

        async def _stop() -> None:
            for _ in range(50):
                if captured_eval:
                    break
                await asyncio.sleep(0.01)
            shut.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=loop_cfg,
                depth_engine=depth_eng,
                rest_client=MagicMock(),
                scanner=scanner_mock,
                executor=exec_mock,
                state=st_loop,
                shutdown_event=shut,
                has_creds=True,
                volume_stats_cache={"BTCUSDT": (10.0, 5.0)},
                htf_closes_cache={"BTCUSDT": [Decimal("999")]},
            ),
            _stop(),
        )

    asyncio.run(_run_engine_once())
    assert captured_eval["completed_closes"] == [Decimal("99"), Decimal("100"), Decimal("103"), Decimal("104")]
    assert captured_eval["high_24h"] == Decimal("150.0")
    assert captured_eval["target_profit_pct"] is not None and captured_eval["target_profit_pct"] != Decimal("3.0")

    # run_bot(): shadow DB isolation on testnet, HTF preload on startup, and uvicorn graceful drain
    shadow_cfg = load_config("config/config.example.yaml", env_path=None)
    shadow_cfg.bot_admin_token = "tok-" + ("s" * 32)
    shadow_cfg.exchange.testnet = True
    shadow_cfg.exchange.symbols = ["BTCUSDT"]
    shadow_cfg.strategy.enable_mtf_regime = True
    shadow_cfg.strategy.mtf_kline_interval = "15m"
    shadow_cfg.risk.paper_trading = True
    shadow_cfg.risk.local_paper_broker_on_testnet = True
    shadow_cfg.database.path = str(tmp_path / "main.db")

    seen_db_paths: list[str] = []
    seen_kline_ivs: list[str] = []
    server_events: list[str] = []

    class _FakeDb:
        def __init__(self, path: str) -> None:
            seen_db_paths.append(path)

        def get_storage_health(self):
            return {"status": "ok"}

        def get_risk_state(self, _k, default=None):
            return default

        def close(self) -> None:
            pass

    class _FakeRest:
        def __init__(self, **_kw) -> None:
            pass

        def get_klines(self, symbol: str, interval: str, limit: int = 100):
            seen_kline_ivs.append(interval)
            return [[1000, "100", "101", "99", "100", "10", 1999], [2000, "100", "102", "100", "101", "10", 2999]]

        def check_clock_offset(self) -> float:
            return 0.0

        def close(self) -> None:
            pass

    class _DrainServer:
        def __init__(self, _uv_cfg) -> None:
            self.should_exit = False

        async def serve(self) -> None:
            while not self.should_exit:
                await asyncio.sleep(0.01)
            server_events.append("drained")

    async def _fast_idle(**kwargs) -> None:
        await asyncio.sleep(0.02)

    monkeypatch.setattr(main_module, "load_config", lambda *a, **kw: shadow_cfg)
    monkeypatch.setattr(main_module, "DatabaseManager", _FakeDb)
    monkeypatch.setattr(main_module, "BinanceRestClient", _FakeRest)
    monkeypatch.setattr("core.paper_broker.PaperExecutionBroker", MagicMock())
    monkeypatch.setattr(main_module, "DepthCacheEngine", MagicMock())
    monkeypatch.setattr(main_module, "ModeScopedInstanceLock", MagicMock())
    monkeypatch.setattr(main_module, "OrderLifecycleManager", MagicMock())
    monkeypatch.setattr(main_module, "create_app", lambda **kw: MagicMock())
    monkeypatch.setattr(main_module, "trading_engine_loop", _fast_idle)
    monkeypatch.setattr(main_module, "kline_refresh_loop", _fast_idle)
    monkeypatch.setattr(main_module, "reconcile_loop", _fast_idle)
    monkeypatch.setattr(main_module, "screener_loop", _fast_idle)
    monkeypatch.setattr(main_module.uvicorn, "Server", _DrainServer)
    monkeypatch.setattr(main_module.SymbolFilterCache, "load", lambda self, syms: None)

    rc = asyncio.run(main_module.run_bot())
    assert rc == 0
    assert seen_db_paths == ["data/bot_shadow_testnet.db"]
    assert "15m" in seen_kline_ivs
    assert server_events == ["drained"]


def test_iter2_setup_test_connection_saved_creds_and_mtf_override_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.config import validate_and_apply_runtime_patch

    # 1. mtf_kline_interval allowed in strategy.symbol_overrides (load_config + runtime patch)
    cfg_yaml = tmp_path / "mtf_ov.yaml"
    cfg_yaml.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT", "ETHUSDT"]},
                "strategy": {"symbol_overrides": {"ethusdt": {"mtf_kline_interval": "5m"}}},
            }
        ),
        encoding="utf-8",
    )
    loaded = load_config(str(cfg_yaml), env_path=None)
    assert loaded.strategy.symbol_overrides["ETHUSDT"]["mtf_kline_interval"] == "5m"

    validate_and_apply_runtime_patch(
        loaded, {"strategy": {"symbol_overrides": {"BTCUSDT": {"mtf_kline_interval": "1h"}}}}
    )
    assert loaded.strategy.symbol_overrides["BTCUSDT"]["mtf_kline_interval"] == "1h"

    with pytest.raises(ValueError, match="mtf_kline_interval"):
        validate_and_apply_runtime_patch(
            loaded, {"strategy": {"symbol_overrides": {"BTCUSDT": {"mtf_kline_interval": "bad_tf"}}}}
        )

    # 2. POST /api/v1/setup/test-connection falls back to saved credentials when omitted/blank
    loaded.bot_admin_token = "tok-" + ("c" * 32)
    loaded.binance_api_key = "SAVED_KEY_123456"
    loaded.binance_api_secret = "SAVED_SECRET_654321"
    captured: list[dict[str, object]] = []

    class _FakeRestClient:
        def __init__(self, **kwargs) -> None:
            captured.append(kwargs)

        def get_server_time(self) -> dict[str, int]:
            return {"serverTime": int(time.time() * 1000)}

        def get_account(self) -> dict[str, object]:
            return {"canTrade": True, "balances": [{"asset": "USDT", "free": "42.0"}]}

        def close(self) -> None:
            pass

    monkeypatch.setattr("server.app.BinanceRestClient", _FakeRestClient)
    app = create_app(config=loaded, state=SystemState(), config_path=str(cfg_yaml), env_path=str(tmp_path / ".env"))
    headers = {"Authorization": f"Bearer {loaded.bot_admin_token}"}
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/setup/test-connection",
            headers=headers,
            json={"mode": "testnet_paper", "auth_method": "hmac", "api_key": "", "api_secret": ""},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["usdt_balance"] == "42.0"
        assert captured[-1]["api_key"] == "SAVED_KEY_123456"
        assert captured[-1]["api_secret"] == "SAVED_SECRET_654321"

        # Without saved or request credentials, returns clear api_key error
        loaded.binance_api_key = ""
        loaded.binance_api_secret = ""
        res_empty = client.post(
            "/api/v1/setup/test-connection",
            headers=headers,
            json={"mode": "testnet_paper", "auth_method": "hmac"},
        )
        assert res_empty.status_code == 200
        assert res_empty.json()["ok"] is False
        assert "api_key" in res_empty.json()["error"]


def test_w1_1_stale_depth_recovers_pinned_btc_and_paused_bot() -> None:
    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["ETHUSDT"], ws_stale_seconds=5.0, engine_poll_interval_seconds=0.05),
        strategy=StrategyConfig(enable_mtf_regime=False),
        risk=RiskConfig(btc_crash_drop_pct=3.0),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
    )
    state = SystemState()
    # Bot is PAUSED and has_creds=False; SOLUSDT is a pinned open position outside entry_set; BTCUSDT is outside entry_set
    state.is_running = False
    state.set_symbol_sets(
        entry_symbols=["ETHUSDT"],
        pinned_symbols=["SOLUSDT", "BTCUSDT"],
        monitored_symbols=["ETHUSDT", "SOLUSDT", "BTCUSDT"],
    )
    state.set_position("SOLUSDT", {"id": 1, "symbol": "SOLUSDT", "quantity": 1.0, "entry_price": 100.0, "status": "OPEN"})

    resubscribed: list[str] = []

    class _FakeStaleDepth:
        def __init__(self) -> None:
            self.resubscribe_symbol = self._resubscribe

        def _resubscribe(self, sym: str) -> bool:
            resubscribed.append(sym)
            return True

        def get_orderbook(self, sym: str):
            return [[100.0, 1.0]], [[100.5, 1.0]]

        def is_stale(self, sym: str, max_age_seconds: float) -> bool:
            return sym in ("SOLUSDT", "BTCUSDT", "ETHUSDT")

        def force_restart(self) -> None:
            pass

    scanner = MagicMock()
    executor = MagicMock()
    executor.state = state
    executor.risk_manager = RiskManager(cfg.risk, state)
    executor.has_pending_entries.return_value = False

    async def _run() -> None:
        shut = asyncio.Event()

        async def _stop() -> None:
            for _ in range(50):
                if {"SOLUSDT", "BTCUSDT", "ETHUSDT"} <= set(resubscribed):
                    break
                await asyncio.sleep(0.01)
            shut.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=cfg,
                depth_engine=_FakeStaleDepth(),  # type: ignore[arg-type]
                rest_client=MagicMock(),
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shut,
                has_creds=False,
                external_kline_refresh=True,
            ),
            _stop(),
        )

    asyncio.run(_run())
    assert {"SOLUSDT", "BTCUSDT", "ETHUSDT"} <= set(resubscribed)
    # Paused & stale -> no new entry opened or scanned
    scanner.evaluate.assert_not_called()
    executor.open_position.assert_not_called()


def test_w1_4_external_kline_refresh_preserves_htf_cache_on_hot_reload_and_locks_volume_stats() -> None:
    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"], engine_poll_interval_seconds=0.05),
        strategy=StrategyConfig(enable_mtf_regime=True, mtf_kline_interval="15m", kline_interval="1m"),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
    )
    state = SystemState()
    state.is_running = False
    state.set_symbol_sets(["BTCUSDT"], [], ["BTCUSDT"])

    htf_lock = threading.Lock()
    vol_lock = threading.Lock()
    htf_cache: dict[str, list[Decimal]] = {"BTCUSDT": [Decimal("50000")] * 60}
    htf_last_ts: dict[tuple[str, str], int] = {("BTCUSDT", "15m"): 1_700_000_900_000}
    vol_cache: dict[str, tuple[float, float]] = {"BTCUSDT": (12.0, 6.0)}
    cfg_event = asyncio.Event()
    cfg_event.set()

    seen_eval = threading.Event()
    depth = MagicMock()
    depth.get_orderbook.return_value = ([[50000.0, 1.0]], [[50001.0, 1.0]])
    depth.is_stale.return_value = False
    scanner = MagicMock()

    def _eval(**kwargs):
        seen_eval.set()
        return False, {"reason": "ok", "gain_pct": 0.0, "volume_ratio": 0.0, "spread_pct": 0.0, "checks": []}

    scanner.evaluate.side_effect = _eval
    executor = MagicMock()
    executor.state = state
    executor.has_pending_entries.return_value = False

    async def _run() -> None:
        shut = asyncio.Event()

        async def _stop() -> None:
            for _ in range(50):
                if seen_eval.is_set() and not cfg_event.is_set():
                    break
                await asyncio.sleep(0.01)
            shut.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=cfg,
                depth_engine=depth,
                rest_client=MagicMock(),
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shut,
                has_creds=False,
                volume_stats_cache=vol_cache,
                config_refresh_event=cfg_event,
                external_kline_refresh=True,
                htf_closes_cache=htf_cache,
                htf_lock=htf_lock,
                htf_last_open_ts=htf_last_ts,
                volume_stats_lock=vol_lock,
            ),
            _stop(),
        )

    asyncio.run(_run())
    # Single owner rule: trading_engine_loop MUST NOT wipe htf_closes_cache when external_kline_refresh=True
    assert not cfg_event.is_set()
    assert len(htf_cache["BTCUSDT"]) == 60
    assert htf_last_ts[("BTCUSDT", "15m")] == 1_700_000_900_000

    # Verify WS kline handler updates volume_stats_cache under volume_stats_lock without error
    on_kline = main_module._make_ws_kline_handler(
        cfg,
        state,
        vol_cache,
        htf_cache,
        htf_lock=htf_lock,
        htf_last_open_ts=htf_last_ts,
        volume_stats_lock=vol_lock,
    )
    on_kline("BTCUSDT", "1m", {"open_time": 1_700_000_000_000, "close": 50000.0, "volume": 25.0}, True)
    with vol_lock:
        assert "BTCUSDT" in vol_cache


def test_w4_6_readiness_shadow_soak_pnl_gate_and_mainnet_shadow_progress(tmp_path: Path) -> None:
    """W4.6: Live Mainnet requires both min shadow trade count AND positive realized PnL; Mainnet Shadow reports progress."""
    shadow_db_path = tmp_path / "shadow_w46.db"
    main_db_path = tmp_path / "main_w46.db"
    flt = SymbolFilterCache()
    flt._filters["BTCUSDT"] = SymbolFilters(
        "BTCUSDT", "BTC", "USDT", Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("5")
    )

    def _build_cfg(*, paper_trading: bool, min_soak: int, api_key: str = "real-key", api_secret: str = "real-secret") -> AppConfig:
        return AppConfig(
            exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
            strategy=StrategyConfig(),
            risk=RiskConfig(
                paper_trading=paper_trading,
                enable_exchange_stop_loss=True,
                min_shadow_soak_trades=min_soak,
                shadow_db_path=str(shadow_db_path),
            ),
            server=ServerConfig(),
            database=DatabaseConfig(path=str(main_db_path)),
            bot_admin_token="A" * 40,
            binance_api_key=api_key,
            binance_api_secret=api_secret,
        )

    # Seed 2 completed trade groups with NEGATIVE net PnL (-5.0)
    sdb = DatabaseManager(str(shadow_db_path))
    try:
        p1 = sdb.create_position("BTCUSDT", 100.0, 1.0, 100.0, 95.0, 110.0, trade_group_id="g1")
        sdb.close_position(p1, realized_pnl=2.0, status="CLOSED", exit_reason="TP")
        p2 = sdb.create_position("BTCUSDT", 100.0, 1.0, 100.0, 95.0, 110.0, trade_group_id="g2")
        sdb.close_position(p2, realized_pnl=-7.0, status="CLOSED", exit_reason="SL")
    finally:
        sdb.close()

    mdb = DatabaseManager(str(main_db_path))
    try:
        _stamp_soak_trades(shadow_db_path, _build_cfg(paper_trading=False, min_soak=2))
        # 1. Live Mainnet fails when count is met (2/2) but net PnL <= 0
        res_neg = evaluate_production_readiness(
            config=_build_cfg(paper_trading=False, min_soak=2),
            state=SystemState(),
            db=mdb,
            executor=SimpleNamespace(filters=flt),
        )
        assert len(res_neg["checks"]) == 9
        assert sum(c["weight"] for c in res_neg["checks"]) == 100
        cred_neg = next(c for c in res_neg["checks"] if c["id"] == "credentials")
        assert cred_neg["status"] == "FAIL"
        assert "non-positive net PnL" in cred_neg["detail"]
        assert res_neg["live_arming_allowed"] is False

        # Add a winning 3rd completed group (+17.5 -> completed net PnL = +12.50)
        # Plus an INCOMPLETE open group with a closed losing partial (-50.0) that must NOT count
        sdb2 = DatabaseManager(str(shadow_db_path))
        try:
            p3 = sdb2.create_position("BTCUSDT", 100.0, 1.0, 100.0, 95.0, 120.0, trade_group_id="g3")
            sdb2.close_position(p3, realized_pnl=17.5, status="CLOSED", exit_reason="TP")
            p_open_part = sdb2.create_position("BTCUSDT", 100.0, 0.5, 100.0, 95.0, 120.0, trade_group_id="g_open")
            sdb2.close_position(p_open_part, realized_pnl=-50.0, status="CLOSED_PARTIAL", exit_reason="GRID_TP")
            sdb2.create_position("BTCUSDT", 100.0, 0.5, 100.0, 95.0, 120.0, trade_group_id="g_open")
        finally:
            sdb2.close()

        _stamp_soak_trades(shadow_db_path, _build_cfg(paper_trading=False, min_soak=2))
        # 2. Live Mainnet passes with 3/2 completed groups and +12.50 USDT net PnL
        res_pos = evaluate_production_readiness(
            config=_build_cfg(paper_trading=False, min_soak=2),
            state=SystemState(),
            db=mdb,
            executor=SimpleNamespace(filters=flt),
        )
        cred_pos = next(c for c in res_pos["checks"] if c["id"] == "credentials")
        assert cred_pos["status"] == "PASS"
        assert "3/2" in cred_pos["detail"]
        assert "+12.50 USDT" in cred_pos["detail"]

        # 3. Mainnet Shadow (testnet=False, paper_trading=True) stays PASS and surfaces soak progress + PnL
        res_shadow = evaluate_production_readiness(
            config=_build_cfg(paper_trading=True, min_soak=30, api_key="", api_secret=""),
            state=SystemState(),
            db=mdb,
            executor=SimpleNamespace(filters=flt),
        )
        assert len(res_shadow["checks"]) == 9
        cred_shadow = next(c for c in res_shadow["checks"] if c["id"] == "credentials")
        assert cred_shadow["status"] == "PASS"
        assert "3/30" in cred_shadow["detail"]
        assert "+12.50 USDT" in cred_shadow["detail"]

        # 4. min_shadow_soak_trades=0 is not an opt-out on Live Mainnet
        res_optout = evaluate_production_readiness(
            config=_build_cfg(paper_trading=False, min_soak=0),
            state=SystemState(),
            db=mdb,
            executor=SimpleNamespace(filters=flt),
        )
        cred_optout = next(c for c in res_optout["checks"] if c["id"] == "credentials")
        assert cred_optout["status"] == "FAIL"
    finally:
        mdb.close()
