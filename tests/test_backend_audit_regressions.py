from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.config import AppConfig, DatabaseConfig, ExchangeConfig, RiskConfig, ServerConfig, StrategyConfig
from core.database import DatabaseManager
from core.depth_manager import DepthCacheEngine
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.readiness import evaluate_production_readiness
from core.risk_manager import RiskManager
from core.state import SystemState
from core.telegram_rpc import TelegramRpcHandler
from core.ws_client import SpeedExecutionEngine
import main as main_mod


def _make_filters(symbol: str = "BTCUSDT", base: str = "BTC", quote: str = "USDT") -> SymbolFilterCache:
    filters = SymbolFilterCache(rest_client=None)
    filters._filters[symbol] = SymbolFilters(
        symbol=symbol,
        base_asset=base,
        quote_asset=quote,
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        min_notional=Decimal("5.0"),
        quote_precision=2,
    )
    filters._loaded = True
    return filters


def _make_config(
    tmp_path: Path,
    *,
    paper_trading: bool = True,
    testnet: bool = True,
    armed_for_live_orders: bool = False,
    api_key: str = "test_key",
    api_secret: str = "test_secret",
    private_key_path: str = "",
    risk_overrides: dict | None = None,
) -> AppConfig:
    rk_kwargs: dict = {
        "order_quote_usdt": 100.0,
        "take_profit_pct": 5.0,
        "stop_loss_pct": 2.0,
        "daily_max_loss_usdt": 500.0,
        "max_open_positions": 2,
        "symbol_cooldown_seconds": 0,
        "max_slippage_pct": 1.0,
        "paper_trading": paper_trading,
        "armed_for_live_orders": armed_for_live_orders,
        "enforce_readiness_arming_gate": False,
        "enable_exchange_stop_loss": True,
    }
    if risk_overrides:
        rk_kwargs.update(risk_overrides)
    rk = RiskConfig(**rk_kwargs)
    return AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"], testnet=testnet),
        strategy=StrategyConfig(),
        risk=rk,
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "bot.db")),
        binance_api_key=api_key,
        binance_api_secret=api_secret,
        binance_private_key_path=private_key_path or None,
        bot_admin_token="a" * 36,
    )


def _make_executor(
    tmp_path: Path,
    *,
    paper_trading: bool = True,
    risk_overrides: dict | None = None,
) -> tuple[OrderLifecycleManager, SystemState, DatabaseManager, MagicMock, MagicMock]:
    cfg = _make_config(tmp_path, paper_trading=paper_trading, risk_overrides=risk_overrides)
    state = SystemState()
    state.is_running = True
    db = DatabaseManager(cfg.database.path)
    filters = _make_filters()
    risk = RiskManager(cfg.risk, state, db)
    ws_client = MagicMock()
    rest_client = MagicMock()
    rest_client.get_account.return_value = {
        "balances": [{"asset": "USDT", "free": "1000.0"}, {"asset": "BTC", "free": "10.0"}]
    }
    executor = OrderLifecycleManager(
        config=cfg,
        state=state,
        db=db,
        rest_client=rest_client,
        ws_client=ws_client,
        filters=filters,
        risk_manager=risk,
    )
    return executor, state, db, ws_client, rest_client


def test_ws_rotate_keeps_old_stream_alive_when_start_fails() -> None:
    engine = SpeedExecutionEngine(
        api_key="k", api_secret="s", rest_client=MagicMock(), state=SystemState(), testnet=True
    )
    old_client = MagicMock()
    old_loop = MagicMock()
    engine.client = old_client
    engine._loop = old_loop
    engine._started = True
    engine._closed = False
    engine.start = MagicMock(side_effect=RuntimeError("ws handshake failed"))
    engine._close = MagicMock()

    with pytest.raises(RuntimeError, match="ws handshake failed"):
        engine.rotate()

    engine._close.assert_not_called()
    assert engine.client is old_client
    assert engine._loop is old_loop


def test_readiness_credentials_support_ed25519_and_require_secret_in_live(tmp_path: Path) -> None:
    pem = tmp_path / "ed25519.pem"
    pem.write_text("-----BEGIN PRIVATE KEY-----\ndummy\n-----END PRIVATE KEY-----\n", encoding="utf-8")
    state = SystemState()
    db = DatabaseManager(str(tmp_path / "rdy.db"))
    rest = MagicMock()
    rest.rate_limiter.snapshot.return_value = {"weight_pct": 1.0, "used_weight_1m": 12, "max_weight_1m": 1200}

    cfg_missing = _make_config(
        tmp_path, paper_trading=False, testnet=False, api_secret="", private_key_path=""
    )
    r_missing = evaluate_production_readiness(config=cfg_missing, state=state, db=db, rest_client=rest)
    cred_fail = next(c for c in r_missing["checks"] if c["id"] == "credentials")
    assert cred_fail["status"] == "FAIL"

    cfg_ed = _make_config(
        tmp_path, paper_trading=False, testnet=False, api_secret="", private_key_path=str(pem)
    )
    r_ed = evaluate_production_readiness(config=cfg_ed, state=state, db=db, rest_client=rest)
    cred_pass = next(c for c in r_ed["checks"] if c["id"] == "credentials")
    assert cred_pass["status"] == "PASS"
    db.close()


def test_telegram_rpc_resume_supports_ed25519_and_shadow_paper(tmp_path: Path) -> None:
    pem = tmp_path / "ed25519.pem"
    pem.write_text("dummy", encoding="utf-8")
    state = SystemState()
    state.is_running = False

    # 1. Live mode with Ed25519 key file (no HMAC secret) -> allowed
    cfg_ed = _make_config(
        tmp_path, paper_trading=False, testnet=False, api_secret="", private_key_path=str(pem)
    )
    rpc_ed = TelegramRpcHandler(bot_token="tok", allowed_chat_id="100", config=cfg_ed, state=state)
    res_ed = rpc_ed.dispatch_command("100", "/resume", user_id="100")
    assert res_ed == "Bot RUNNING."
    assert state.is_running is True

    # 2. Live mode missing both HMAC secret and private key file -> rejected
    state.is_running = False
    cfg_bad = _make_config(
        tmp_path, paper_trading=False, testnet=False, api_secret="", private_key_path=""
    )
    rpc_bad = TelegramRpcHandler(bot_token="tok", allowed_chat_id="100", config=cfg_bad, state=state)
    res_bad = rpc_bad.dispatch_command("100", "/resume", user_id="100")
    assert "missing" in res_bad.lower() and state.is_running is False

    # 3. Paper shadow broker without Binance keys -> allowed
    cfg_paper = _make_config(tmp_path, paper_trading=True, api_key="", api_secret="")
    shadow_exec = SimpleNamespace(ws_client=SimpleNamespace(is_paper_broker=True))
    rpc_paper = TelegramRpcHandler(
        bot_token="tok", allowed_chat_id="100", config=cfg_paper, state=state, executor=shadow_exec
    )
    res_paper = rpc_paper.dispatch_command("100", "/resume", user_id="100")
    assert res_paper == "Bot RUNNING."
    assert state.is_running is True


def test_trading_engine_loop_skips_stale_btc_and_static_depth_ticks(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path)
        state = SystemState()
        state.is_running = False
        state.set_symbol_sets(["BTCUSDT"], [], ["BTCUSDT"])

        class _StaticDepth(DepthCacheEngine):
            def __init__(self) -> None:
                self._call = 0

            def get_orderbook_with_version(self, symbol: str):
                self._call += 1
                # Identical version across ticks -> only first tick has depth_changed=True
                return 42, [("50000.0", "1.0")], [("50002.0", "1.0")]

            def is_stale(self, symbol: str, max_age_seconds: float) -> bool:
                return True  # Stale feed must NOT feed update_btc_price

        depth_engine = _StaticDepth()
        risk_mgr = MagicMock()
        executor = SimpleNamespace(
            risk_manager=risk_mgr,
            get_active_symbols=lambda: set(),
            on_price_tick=MagicMock(),
            check_pending_orders=MagicMock(return_value={}),
            has_pending_entries=MagicMock(return_value=False),
            maybe_cleanup=MagicMock(),
        )
        ws_client = SimpleNamespace(
            is_paper_broker=True,
            has_open_orders=MagicMock(return_value=True),
            on_depth_tick=MagicMock(),
            is_user_stream_stale=MagicMock(return_value=False),
            should_rotate=MagicMock(return_value=False),
        )
        scanner = MagicMock()
        rest_client = MagicMock()
        shutdown_event = asyncio.Event()

        async def _stop_after_two_loops() -> None:
            while depth_engine._call < 2:
                await asyncio.sleep(0.01)
            shutdown_event.set()

        killer = asyncio.create_task(_stop_after_two_loops())
        await main_mod.trading_engine_loop(
            config=cfg,
            depth_engine=depth_engine,
            rest_client=rest_client,
            scanner=scanner,
            executor=executor,
            state=state,
            shutdown_event=shutdown_event,
            has_creds=False,
            ws_client=ws_client,
        )
        await killer

        risk_mgr.update_btc_price.assert_not_called()
        assert ws_client.on_depth_tick.call_count == 1

    asyncio.run(_run())


def test_executor_get_symbol_assets_infers_non_usdt_quote(tmp_path: Path) -> None:
    executor, _state, db, _ws, _rest = _make_executor(tmp_path)
    try:
        assert executor._get_symbol_assets("ETHBTC") == ("ETH", "BTC")
        assert executor._get_symbol_assets("SOLFDUSD") == ("SOL", "FDUSD")
    finally:
        db.close()


def test_executor_cancel_all_pending_transient_vs_2011_partial_fill(tmp_path: Path) -> None:
    executor, state, db, ws, rest = _make_executor(
        tmp_path, risk_overrides={"entry_order_type": "LIMIT_MAKER"}
    )
    try:
        # Case 1: transient failure keeps pending order registered
        state.update_depth("BTCUSDT", [["100.00", "5.0"]], [["100.05", "5.0"]])
        ws.limit_buy.return_value = {
            "orderId": 101,
            "clientOrderId": "cid-101",
            "status": "NEW",
            "type": "LIMIT_MAKER",
            "origQty": "1.00",
            "executedQty": "0",
            "cummulativeQuoteQty": "0",
        }
        assert executor.open_position("BTCUSDT", 100.02) is None
        ws.cancel_order.side_effect = RuntimeError("transient network error")
        assert executor.cancel_all_pending_entries() == 0
        assert executor.has_pending_entries() is True

        # Case 2: -2011 probe finds partial fill -> promotes OPEN position instead of dropping
        ws.cancel_order.side_effect = RuntimeError("-2011 Unknown order")
        rest.get_order.return_value = {
            "orderId": 101,
            "status": "FILLED",
            "executedQty": "1.00",
            "cummulativeQuoteQty": "100.00",
        }
        executor.cancel_all_pending_entries()
        assert executor.has_pending_entries() is False
        pos = state.get_position("BTCUSDT")
        assert pos is not None
        assert pos["quantity"] == pytest.approx(1.0)
    finally:
        db.close()


def test_executor_execution_report_audit_price_and_open_pos_strategy_metadata(tmp_path: Path) -> None:
    executor, state, db, ws, _rest = _make_executor(tmp_path)
    try:
        ws.market_buy.return_value = {
            "orderId": 201,
            "status": "FILLED",
            "type": "MARKET",
            "origQty": "1.00",
            "executedQty": "1.00",
            "cummulativeQuoteQty": "100.00",
            "fills": [{"price": "100.00", "qty": "1.00", "commission": "0.10", "commissionAsset": "USDT"}],
        }
        pos = executor.open_position("BTCUSDT", 100.0, strategy_id="mtf_rider", regime_tag="bull_trend")
        assert pos is not None
        assert pos["strategy_id"] == "mtf_rider"
        assert pos["regime_tag"] == "bull_trend"
        assert state.get_position("BTCUSDT")["strategy_id"] == "mtf_rider"

        executor.handle_execution_report(
            {
                "i": 202,
                "s": "BTCUSDT",
                "S": "BUY",
                "o": "LIMIT",
                "p": "100.00",
                "q": "1.00",
                "z": "1.00",
                "Z": "99.50",
                "X": "FILLED",
                "c": "cid-202",
            }
        )
        rows = db.get_recent_trade_audit(limit=10)
        rec = next(r for r in rows if r["order_id"] == "202")
        assert rec["price"] == pytest.approx(99.50)
    finally:
        db.close()


def test_executor_grid_partial_tp_partial_protective_fill_keeps_remaining_open(tmp_path: Path) -> None:
    executor, state, db, ws, rest = _make_executor(
        tmp_path,
        risk_overrides={
            "grid_tp_enabled": True,
            "grid_tp_steps": [
                {"target_pct": 1.0, "sell_share_pct": 25.0},
                {"target_pct": 3.0, "sell_share_pct": 75.0},
            ],
            "enable_exchange_stop_loss": True,
        },
    )
    try:
        ws.market_buy.return_value = {
            "orderId": 301,
            "status": "FILLED",
            "type": "MARKET",
            "origQty": "1.00",
            "executedQty": "1.00",
            "cummulativeQuoteQty": "100.00",
            "fills": [],
        }
        ws.stop_loss_limit_sell.return_value = {"orderId": 9001, "status": "NEW"}
        pos = executor.open_position("BTCUSDT", 100.0)
        assert pos is not None and pos["protective_order_id"] == 9001

        # Protective stop partially fills 0.30 (>= 0.25 grid slice, < 1.00 full position!)
        rest.cancel_order.return_value = {
            "orderId": 9001,
            "status": "CANCELED",
            "executedQty": "0.30",
            "cummulativeQuoteQty": "30.30",
            "fills": [],
        }
        ws.stop_loss_limit_sell.return_value = {"orderId": 9002, "status": "NEW"}
        ws.market_sell.reset_mock()

        out = executor.on_price_tick("BTCUSDT", 101.5)
        assert out is not None and out["partial"] is True
        cur = state.get_position("BTCUSDT")
        assert cur is not None
        assert cur["quantity"] == pytest.approx(0.70)
        assert len(db.get_open_positions()) == 1
        ws.market_sell.assert_not_called()
    finally:
        db.close()


def test_executor_partial_exit_subtracts_sell_qty_after_protective_partial(tmp_path: Path) -> None:
    executor, state, db, ws, rest = _make_executor(
        tmp_path,
        risk_overrides={"enable_exchange_stop_loss": True, "stop_loss_pct": 5.0},
    )
    try:
        ws.market_buy.return_value = {
            "orderId": 401,
            "status": "FILLED",
            "type": "MARKET",
            "origQty": "1.00",
            "executedQty": "1.00",
            "cummulativeQuoteQty": "100.00",
            "fills": [{"price": "100.00", "qty": "1.00", "commission": "1.00", "commissionAsset": "USDT"}],
        }
        ws.stop_loss_limit_sell.return_value = {"orderId": 9101, "status": "NEW"}
        pos = executor.open_position("BTCUSDT", 100.0)
        assert pos is not None and pos["entry_fee_usdt"] == pytest.approx(1.00)

        # Protective stop partially filled 0.20, leaving sell_qty=0.80
        rest.cancel_order.return_value = {
            "orderId": 9101,
            "status": "CANCELED",
            "executedQty": "0.20",
            "cummulativeQuoteQty": "19.60",
            "fills": [],
        }
        # Fallback market sell only fills 0.30 of the 0.80 -> 0.50 MUST remain!
        ws.market_sell.return_value = {
            "orderId": 402,
            "status": "PARTIALLY_FILLED",
            "type": "MARKET",
            "origQty": "0.80",
            "executedQty": "0.30",
            "cummulativeQuoteQty": "29.40",
            "fills": [],
        }
        res = executor._close_manual_sync(pos["id"])
        assert res is not None and res["partial"] is True
        cur = state.get_position("BTCUSDT")
        assert cur is not None
        assert cur["quantity"] == pytest.approx(0.50)
        assert cur["entry_fee_usdt"] == pytest.approx(0.50)
    finally:
        db.close()


def test_recorder_commits_complete_gzip_member_before_stop(tmp_path: Path) -> None:
    import gzip
    import json
    import time
    from datetime import datetime, timezone

    from core.microstructure_recorder import MicrostructureRecorder

    recorder = MicrostructureRecorder(tmp_path)
    recorder.start()
    try:
        ts = datetime.now(timezone.utc).isoformat()
        assert recorder.record({"receipt_time_utc": ts, "sample_type": "periodic"})
        gz_path = tmp_path / f"{ts[:10]}.jsonl.gz"
        deadline = time.monotonic() + 2.0
        rows = []
        while time.monotonic() < deadline:
            if gz_path.exists() and gz_path.stat().st_size > 0:
                try:
                    with gzip.open(gz_path, "rt", encoding="utf-8") as handle:
                        rows = [json.loads(line) for line in handle]
                    if rows:
                        break
                except (EOFError, OSError):
                    pass
            time.sleep(0.02)
        assert len(rows) == 1
        assert rows[0]["sample_type"] == "periodic"
    finally:
        recorder.stop()


def test_walk_forward_stitched_curve_is_strictly_ascending(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import strategy.validation as val_mod

    cfg = _make_config(tmp_path)
    base_ms = 1_700_000_000_000
    candles = [
        {
            "open_time": base_ms + i * 60_000,
            "close_time": base_ms + i * 60_000 + 59_999,
            "open": "100",
            "high": "101",
            "low": "99",
            "close": "100",
            "volume": "10",
        }
        for i in range(60)
    ]

    # Inject multiple OOS trades exiting within the exact same second + exact last candle time
    same_sec_ms = base_ms + 59 * 60_000 + 250

    def _fake_backtest(slice_candles, cand_cfg, **kwargs):
        return {
            "total_trades": 2,
            "wins": 2,
            "losses": 0,
            "net_pnl": 5.0,
            "gross_pnl": 5.0,
            "profit_factor": 2.0,
            "max_drawdown": 0.0,
            "max_drawdown_pct": 0.0,
            "trade_returns": [0.02, 0.03],
            "trades": [
                {"entry_time": same_sec_ms - 500, "exit_time": same_sec_ms - 100, "pnl": 2.0},
                {"entry_time": same_sec_ms - 400, "exit_time": same_sec_ms, "pnl": 3.0},
            ],
        }

    monkeypatch.setattr(val_mod, "run_backtest", _fake_backtest)
    wfo = val_mod.run_walk_forward_optimization(
        candles,
        cfg,
        param_grid=[{}],
        n_windows=2,
        is_ratio=0.5,
        warmup_bars=0,
        monte_carlo_runs=50,
    )
    curve = wfo["stitched_equity_curve"]
    times = [pt["time"] for pt in curve]
    assert times == sorted(set(times))


def test_microstructure_replay_isolates_dev_and_holdout_candidate_counts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import gzip
    import json
    import scripts.microstructure_replay as replay_mod

    p3 = tmp_path / "phase3.json"
    p3.write_text(json.dumps({"gate_passed": True, "data_end_ms": 1_700_000_000_000}), encoding="utf-8")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text("exchange:\n  symbols: [BTCUSDT, SOLUSDT, XRPUSDT]\n", encoding="utf-8")
    t0 = 1_700_000_000_000 + 16 * 60_000
    day_ms = 86_400_000
    hour_ms = 3_600_000
    t_holdout_sample = t0 + 28 * day_ms
    t_end = t0 + 31 * day_ms
    candle_files = {}
    for sym in ("BTCUSDT", "SOLUSDT", "XRPUSDT"):
        p = tmp_path / f"{sym}.json"
        p.write_text(
            json.dumps([{"open_time": t0 + i * hour_ms, "close": "100"} for i in range(31 * 24)]),
            encoding="utf-8",
        )
        candle_files[sym] = str(p.name)

    from datetime import datetime, timezone

    tel_path = tmp_path / "2023-11-14.jsonl.gz"
    with gzip.open(tel_path, "wt", encoding="utf-8") as fh:
        for ts_ms in (t0, t_end - 1_000):
            ts_iso = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat()
            for sym in ("BTCUSDT", "SOLUSDT", "XRPUSDT"):
                fh.write(
                    json.dumps({
                        "schema_version": 1,
                        "market_data_source": "binance_spot_mainnet",
                        "symbol": sym,
                        "receipt_time_utc": ts_iso,
                        "sample_type": "periodic",
                        "depth_stale": False,
                        "orderbook_valid": True,
                        "obi": 0.2,
                        "microprice_delta_bps": 1.0,
                        "cvd_60s_valid": True,
                        "cvd_60s_imbalance": 0.1,
                    })
                    + "\n"
                )

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "phase3_report": str(p3.name),
            "phase4_start_ms": t0,
            "phase4_end_ms": t_end,
            "candle_files": candle_files,
            "microstructure_files": [str(tel_path.name)],
            "config_file": str(cfg_path.name),
            "output_dir": "out",
        }),
        encoding="utf-8",
    )

    def _fake_wfo(dev_candles, cfg, **kwargs):
        ef = kwargs.get("entry_filter")
        if callable(ef):
            ef(t0 + 60_000)
            ef(t0 + 20 * 60_000)
        return {"status": "ok", "wfe": 0.8}

    def _fake_bt(candles, cfg, **kwargs):
        ef = kwargs.get("entry_filter")
        if callable(ef):
            ef(t_holdout_sample)
        return {"trades": [], "total_trades": 0, "net_pnl": 0.0, "max_drawdown_pct": 0.0}

    monkeypatch.setattr(replay_mod, "run_walk_forward_optimization", _fake_wfo)
    monkeypatch.setattr(replay_mod, "run_backtest", _fake_bt)

    dev_report = replay_mod.run_replay(manifest)
    assert dev_report["symbols"]["BTCUSDT"]["independent_candidates_development"] == 2
    report = replay_mod.run_replay(manifest, open_holdout=True)
    assert report["symbols"]["BTCUSDT"]["independent_candidates_development"] == 2
    assert report["independent_candidates_by_symbol"] == {
        "BTCUSDT": 1,
        "SOLUSDT": 1,
        "XRPUSDT": 1,
    }


def test_server_candles_setup_and_compare_audit_fixes(tmp_path: Path, monkeypatch) -> None:
    import yaml
    from fastapi.testclient import TestClient

    from core.config import load_config
    from server.app import create_app

    cfg = load_config("config/config.yaml")
    cfg.bot_admin_token = "tok-" + ("x" * 32)
    cfg.binance_api_key = "your_binance_api_key_here"
    cfg.binance_api_secret = "your_binance_api_secret_here"
    cfg.binance_private_key_path = None
    cfg.exchange.testnet = True
    cfg.exchange.symbols = ["BTCUSDT"]
    cfg.strategy.kline_interval = "5m"
    cfg.strategy.kline_limit = 60
    cfg.risk.paper_trading = False
    cfg.database.path = str(tmp_path / "srv.db")

    state = SystemState()
    shadow_exec = SimpleNamespace(ws_client=SimpleNamespace(is_paper_broker=True))
    captured_htf_limits: list[int] = []

    def _fake_get_klines(sym: str, iv: str, lim: int = 100):
        if iv == "15m":
            captured_htf_limits.append(lim)
        base = 1_700_000_000_000
        step = 900_000 if iv == "15m" else 300_000
        return [
            [base + i * step, "100", "101", "99", "100.5", "10", base + (i + 1) * step - 1]
            for i in range(int(lim))
        ]

    rest = SimpleNamespace(get_klines=_fake_get_klines)
    tmp_env = tmp_path / ".env"
    tmp_env.write_text("TELEGRAM_BOT_TOKEN=old-tg\nDISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/1/a\n", encoding="utf-8")
    tmp_cfg = tmp_path / "config.yaml"
    tmp_cfg.write_text(yaml.safe_dump({"exchange": {"testnet": True}, "risk": {"paper_trading": False}}), encoding="utf-8")

    app = create_app(
        config=cfg,
        state=state,
        executor=shadow_exec,
        rest_client=rest,
        config_path=str(tmp_cfg),
        env_path=str(tmp_env),
    )
    headers = {"Authorization": f"Bearer {cfg.bot_admin_token}"}
    with TestClient(app) as client:
        # 1. candles_endpoint must NOT overwrite live state candles with UI-normalized dicts
        r_c = client.get("/api/v1/candles/BTCUSDT?interval=5m", headers=headers)
        assert r_c.status_code == 200
        assert len(r_c.json()["candles"]) == 60
        assert state.get_candles("BTCUSDT") == []

        # 2. setup_status aligns shadow setup_required=False and distinct testnet_live mode
        r_st = client.get("/api/v1/setup/status", headers=headers)
        assert r_st.status_code == 200
        assert r_st.json()["setup_required"] is False
        assert r_st.json()["mode"] == "testnet_live"

        # 3. setup_complete preserves empty optional strings and clears individual channel via clear_discord
        r_cmp_setup = client.post(
            "/api/v1/setup/complete",
            headers=headers,
            json={
                "mode": "testnet_paper",
                "auth_method": "hmac",
                "api_key": "NEW_KEY_1234",
                "api_secret": "NEW_SEC_5678",
                "telegram_bot_token": "",
                "clear_discord": True,
            },
        )
        assert r_cmp_setup.status_code == 200
        env_text = tmp_env.read_text(encoding="utf-8")
        assert "DISCORD_WEBHOOK_URL=\n" in env_text
        assert "TELEGRAM_BOT_TOKEN=old-tg" in env_text

        # 4. backtest/compare scales HTF limit from base span, passes htf_candles, strips trade_returns,
        #    and sorts infinite profit_factor (None) with net_pnl > 0 cleanly.
        seen_calls: list[dict] = []

        def _fake_run_bt(candles, cfg_obj, **kwargs):
            seen_calls.append({"strategy": cfg_obj.strategy, "kwargs": kwargs})
            if cfg_obj.strategy.enable_mtf_regime:
                return {"total_trades": 2, "net_pnl": 10.0, "profit_factor": None, "trade_returns": [0.1]}
            return {"total_trades": 2, "net_pnl": 10.0, "profit_factor": 2.0, "trade_returns": [0.1]}

        import scripts.backtest as bt_mod

        monkeypatch.setattr(bt_mod, "run_backtest", _fake_run_bt)
        r_cmp = client.post(
            "/api/v1/backtest/compare",
            headers=headers,
            json={"symbol": "BTCUSDT", "interval": "5m", "limit": 900, "fee_rate_pct": 0.05, "slippage_bps": 3},
        )
        assert r_cmp.status_code == 200
        body = r_cmp.json()
        # 900 * 5m = 300 * 15m + warmup (~62) > old hardcoded ~70 cap!
        assert captured_htf_limits and captured_htf_limits[-1] >= 350
        assert body["comparisons"][0]["preset"] == "EMA Trend Rider"
        assert "trade_returns" not in body["comparisons"][0]["metrics"]
        assert any(c["kwargs"].get("htf_candles") is not None for c in seen_calls)
        assert float(seen_calls[0]["kwargs"]["fee_rate"]) == pytest.approx(0.0005)
        assert float(seen_calls[0]["kwargs"]["slippage_bps"]) == pytest.approx(3.0)


def test_setup_wizard_does_not_echo_admin_token_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.check_env_drift import parse_env_file
    from scripts.setup_wizard import main as wizard_main

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.example").write_text(
        "BINANCE_API_KEY=your_api_key_here\n"
        "BINANCE_API_SECRET=your_api_secret_here\n"
        "BOT_ADMIN_TOKEN=your_bot_admin_token_here\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "config.yaml"
    cfg.write_text("exchange:\n  testnet: true\nrisk:\n  paper_trading: true\n", encoding="utf-8")

    rc = wizard_main(["--webui-only", "--env", str(tmp_path / ".env"), "--config", str(cfg)])
    assert rc == 0
    token = parse_env_file(tmp_path / ".env")["BOT_ADMIN_TOKEN"]
    captured = capsys.readouterr()
    assert token not in captured.out
    assert token[:8] not in captured.out


def test_microstructure_collector_logs_dropped_symbols_above_ten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import sys

    import scripts.run_microstructure_collector as collector_mod

    started: list[list[str]] = []

    class _FakeObserver:
        def __init__(self, symbols: list[str], data_directory: str) -> None:
            self.symbols = list(symbols)
            self.dropped_records = 0

        def start(self) -> None:
            started.append(self.symbols)

        def stop(self) -> None:
            return None

    class _ImmediateStopEvent:
        def set(self) -> None:
            return None

        def wait(self, _timeout: float | None = None) -> bool:
            return True

    syms = [f"SYM{i}USDT" for i in range(12)]
    monkeypatch.setattr(collector_mod, "MicrostructureObserver", _FakeObserver)
    monkeypatch.setattr(collector_mod.threading, "Event", _ImmediateStopEvent)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_microstructure_collector.py",
            "--symbols",
            ",".join(syms),
            "--duration-days",
            "0.01",
            "--data-directory",
            str(tmp_path / "micro"),
        ],
    )

    with caplog.at_level(logging.WARNING, logger="microstructure_collector"):
        rc = collector_mod.main()

    assert rc == 0
    assert started == [syms[:10]]
    assert "dropping" in caplog.text.lower()
    assert "SYM10USDT" in caplog.text
    assert "SYM11USDT" in caplog.text


def test_main_on_config_updated_sets_kline_refresh_event_for_ws_klines(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    import main as main_mod

    safe_cfg = SimpleNamespace(
        server=SimpleNamespace(host="127.0.0.1", port=8000),
        bot_admin_token="a" * 64,
        database=SimpleNamespace(path=":memory:"),
        binance_api_key="",
        binance_api_secret="",
        binance_private_key_path=None,
        exchange=SimpleNamespace(
            testnet=True,
            recv_window_ms=5000,
            request_timeout_sec=1.0,
            symbols=["BTCUSDT"],
            enable_ws_klines=True,
            enable_microstructure_observer=False,
        ),
        strategy=SimpleNamespace(kline_interval="1m", htf_interval="15m"),
        risk=SimpleNamespace(paper_trading=False, enforce_readiness_arming_gate=False),
        screener=SimpleNamespace(enabled=False),
        notifications=SimpleNamespace(
            telegram_bot_token="",
            telegram_chat_id="",
            discord_webhook_url="",
            alert_webhook_url="",
            cooldown_seconds=60,
        ),
    )
    captured: dict[str, object] = {}

    def _fake_create_app(**kwargs):
        captured["on_config_updated"] = kwargs["on_config_updated"]
        return MagicMock()

    async def _fake_kline_loop(**kwargs):
        captured["kline_refresh_event"] = kwargs["kline_refresh_event"]
        await kwargs["shutdown_event"].wait()

    async def _fake_idle_loop(**kwargs):
        await kwargs["shutdown_event"].wait()

    class _FakeServer:
        def __init__(self, _uv_cfg) -> None:
            self.should_exit = False

        async def serve(self) -> None:
            await asyncio.sleep(0)
            ev = captured["kline_refresh_event"]
            cb = captured["on_config_updated"]
            assert not ev.is_set()
            cb({"exchange.enable_ws_klines"})
            await asyncio.sleep(0)
            captured["event_was_set"] = ev.is_set()

    with (
        patch.object(main_mod, "load_config", return_value=safe_cfg),
        patch.object(main_mod, "DatabaseManager", return_value=MagicMock()),
        patch.object(main_mod, "BinanceRestClient", return_value=MagicMock()),
        patch.object(main_mod, "DepthCacheEngine", return_value=MagicMock()),
        patch.object(main_mod, "SpeedExecutionEngine", return_value=MagicMock()),
        patch.object(main_mod, "OrderLifecycleManager", return_value=MagicMock()),
        patch.object(main_mod, "create_app", side_effect=_fake_create_app),
        patch.object(main_mod, "kline_refresh_loop", side_effect=_fake_kline_loop),
        patch.object(main_mod, "trading_engine_loop", side_effect=_fake_idle_loop),
        patch.object(main_mod, "reconcile_loop", side_effect=_fake_idle_loop),
        patch.object(main_mod, "screener_loop", side_effect=_fake_idle_loop),
        patch.object(main_mod.uvicorn, "Server", _FakeServer),
    ):
        rc = asyncio.run(main_mod.run_bot())

    assert rc == 0
    assert captured.get("event_was_set") is True
