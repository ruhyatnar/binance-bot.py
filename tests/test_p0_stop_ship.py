from __future__ import annotations

import asyncio
from decimal import Decimal
import logging
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from binance_common.errors import BadRequestError, RateLimitBanError, TooManyRequestsError
import pytest
from requests.structures import CaseInsensitiveDict

from core.async_bridge import LoopThread
from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from core.database import DatabaseManager
from core.error_taxonomy import classify_binance_error
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.rest_client import BinanceRestClient
from core.risk_manager import RiskManager
from core.state import SystemState
from core.ws_client import SpeedExecutionEngine
import main as main_module
from scripts.setup_wizard import validate_env_value, write_env_atomic


def test_loop_thread_stop_waits_for_pending_task_cancellation() -> None:
    loop = LoopThread("test-loop-shutdown")
    task_started = threading.Event()
    task_finalized = threading.Event()

    async def _pending() -> None:
        task_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            task_finalized.set()

    future = asyncio.run_coroutine_threadsafe(_pending(), loop.loop)
    try:
        assert task_started.wait(timeout=1)
        loop.stop()
        loop.stop()

        assert task_finalized.is_set()
        assert future.cancelled()
        assert not loop._t.is_alive()
        assert loop.loop.is_closed()
    finally:
        loop.stop()


def test_p0_trading_engine_loop_triggered_entry_does_not_raise_nameerror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.01)

    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"], ws_stale_seconds=30.0),
        strategy=StrategyConfig(correlation_guard_enabled=True),
        risk=RiskConfig(paper_trading=True, stop_loss_pct=1.5, take_profit_pct=3.0),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "loop.db")),
    )
    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["50000.0", "1.0"]], [["50005.0", "1.0"]])
    depth_engine.is_stale.return_value = False

    scanner = MagicMock()
    scanner.evaluate.return_value = (True, {"reason": "triggered", "gain_pct": 1.0, "volume_ratio": 2.0, "spread_pct": 0.01, "checks": []})

    state = SystemState()
    state.is_running = True
    state.set_candles(
        "BTCUSDT",
        [
            {"open_time": 1000, "close": "49000", "high": "49500"},
            {"open_time": 2000, "close": "50000", "high": "50100"},
        ],
    )
    executor = MagicMock()
    executor.state = state
    executor.risk_manager.can_open_position.return_value = (True, "ok")
    executor.has_pending_entries.return_value = False

    async def _run() -> None:
        shutdown = asyncio.Event()

        async def _stop() -> None:
            for _ in range(50):
                if executor.open_position.called:
                    break
                await asyncio.sleep(0.01)
            shutdown.set()

        await asyncio.gather(
            main_module.trading_engine_loop(
                config=cfg,
                depth_engine=depth_engine,
                rest_client=MagicMock(),
                scanner=scanner,
                executor=executor,
                state=state,
                shutdown_event=shutdown,
                has_creds=True,
                volume_stats_cache={"BTCUSDT": (10.0, 5.0)},
            ),
            _stop(),
        )

    asyncio.run(_run())
    executor.open_position.assert_called_once()
    call_args, call_kwargs = executor.open_position.call_args
    assert call_args == ("BTCUSDT", 50002.5)
    assert call_kwargs["signal_price"] == 50002.5
    assert isinstance(call_kwargs["decision_ts_ms"], int) and call_kwargs["decision_ts_ms"] > 0
    assert call_kwargs["strategy_id"] == "volatility_v1"
    assert call_kwargs["regime_tag"] is None


def test_p0_cancel_replace_clears_stale_terminal_status(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "cr.db"))
    state = SystemState()
    state.update_depth("BTCUSDT", [["100.00", "5.0"]], [["100.10", "5.0"]])
    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            max_open_positions=1,
            take_profit_pct=3.0,
            stop_loss_pct=1.5,
            paper_trading=False,
            armed_for_live_orders=True,
            enable_order_test_preflight=False,
            enable_exchange_stop_loss=False,
            entry_order_type="LIMIT",
            limit_order_timeout_seconds=10,
            limit_order_max_reprices=3,
            limit_order_max_chase_pct=2.0,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "cr.db")),
    )
    filters = SymbolFilterCache()
    filters._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        min_notional=Decimal("10"),
    )
    rest = MagicMock()
    rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "10.0", "locked": "0.0"}]}
    ws = MagicMock()
    ws.limit_buy.return_value = {
        "orderId": 1001,
        "clientOrderId": "lb-1001",
        "status": "NEW",
        "type": "LIMIT",
        "origQty": "1.0",
        "executedQty": "0",
        "cummulativeQuoteQty": "0",
    }
    executor = OrderLifecycleManager(
        config=cfg,
        ws_client=ws,
        rest_client=rest,
        filters=filters,
        db=db,
        risk_manager=RiskManager(cfg.risk, state, db=db),
        state=state,
    )
    executor.open_position("BTCUSDT", 100.0)
    placed_at = executor._pending_entries["BTCUSDT"]["placed_at"]

    # Price moves so reprice runs
    state.update_depth("BTCUSDT", [["100.20", "5.0"]], [["100.25", "5.0"]])

    def _cancel_replace_with_ws_canceled(**kwargs):
        # Simulate Binance emitting executionReport CANCELED for old_oid while in_flight
        executor.handle_execution_report(
            {
                "e": "executionReport",
                "s": "BTCUSDT",
                "i": 1001,
                "S": "BUY",
                "o": "LIMIT",
                "X": "CANCELED",
                "q": "1.0",
                "z": "0",
                "Z": "0",
            }
        )
        return {
            "cancelResult": "SUCCESS",
            "newOrderResult": "SUCCESS",
            "cancelResponse": {"orderId": 1001, "status": "CANCELED", "executedQty": "0", "cummulativeQuoteQty": "0"},
            "newOrderResponse": {"orderId": 1002, "clientOrderId": "cr-1002", "status": "NEW", "type": "LIMIT", "origQty": "1.0", "executedQty": "0", "cummulativeQuoteQty": "0"},
        }

    ws.cancel_replace_order.side_effect = _cancel_replace_with_ws_canceled
    res = executor.check_pending_orders(now=placed_at + 12.0)
    assert res["repriced"] == 1
    assert executor._pending_entries["BTCUSDT"]["order_id"] == 1002
    assert "terminal_status" not in executor._pending_entries["BTCUSDT"]

    # Next immediate tick must NOT settle/pop new_oid=1002!
    res2 = executor.check_pending_orders(now=placed_at + 12.5)
    assert res2 == {"checked": 0, "repriced": 0, "promoted": 0, "canceled": 0}
    assert "BTCUSDT" in executor._pending_entries
    db.close()


def test_p0_on_price_tick_db_error_does_not_leak_in_flight(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "inflight.db"))
    state = SystemState()
    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            max_open_positions=1,
            take_profit_pct=2.0,
            stop_loss_pct=1.0,
            trailing_stop_pct=1.0,
            paper_trading=True,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "inflight.db")),
    )
    filters = SymbolFilterCache()
    filters._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        min_notional=Decimal("10"),
    )
    rest = MagicMock()
    rest.get_account.return_value = {"balances": [{"asset": "BTC", "free": "1.0", "locked": "0.0"}]}
    ws = MagicMock()
    ws.market_sell.return_value = {
        "orderId": 777,
        "clientOrderId": "s-777",
        "status": "FILLED",
        "type": "MARKET",
        "executedQty": "1.0",
        "cummulativeQuoteQty": "103.0",
        "fills": [],
    }
    executor = OrderLifecycleManager(
        config=cfg,
        ws_client=ws,
        rest_client=rest,
        filters=filters,
        db=db,
        risk_manager=RiskManager(cfg.risk, state, db=db),
        state=state,
    )
    pos_id = db.create_position("BTCUSDT", 100.0, 1.0, 100.0, 99.0, 102.0)
    state.set_position(
        "BTCUSDT",
        {
            "id": pos_id,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 1.0,
            "high_water_mark": 100.0,
            "stop_loss_price": 99.0,
            "take_profit_price": 102.0,
            "status": "OPEN",
        },
    )
    executor.db.update_position = MagicMock(side_effect=RuntimeError("database is locked"))
    # First tick triggers HWM update (raises inside non-fatal persist) without exit -> no leak
    executor.on_price_tick("BTCUSDT", 101.0, 101.0)
    assert "BTCUSDT" not in executor._in_flight_symbols
    # High price triggers TP exit AND HWM DB update -> exit succeeds & _in_flight_symbols stays clean
    res = executor.on_price_tick("BTCUSDT", 103.0, 103.0)
    assert res is not None
    assert "BTCUSDT" not in executor._in_flight_symbols
    db.close()


def test_p0_ws_execution_report_offloaded_no_deadlock() -> None:
    loop = LoopThread("test-ws-offload")
    rest = MagicMock()
    state = SystemState()

    async def _echo():
        return "ok-from-loop"

    callback_results: list[str] = []

    def _cb(payload: dict) -> None:
        callback_results.append(loop.run(_echo(), timeout=2.0))

    engine = SpeedExecutionEngine(
        api_key="k",
        api_secret="s",
        rest_client=rest,
        state=state,
        on_execution_report=_cb,
    )
    engine._loop = loop
    engine._ensure_dispatch_worker()
    try:
        # Must refuse same-thread call instead of deadlocking
        with pytest.raises(RuntimeError, match="Deadlock prevented"):
            loop.run(
                asyncio.sleep(0) if False else _call_same_thread(loop),  # type: ignore[arg-type]
                timeout=1.0,
            )

        # Invoke _on_user_data directly FROM inside LoopThread's own event loop thread!
        async def _emit() -> None:
            engine._on_user_data(
                {"e": "executionReport", "s": "BTCUSDT", "i": 10, "X": "FILLED"}
            )

        loop.run(_emit(), timeout=2.0)
        engine._dispatch_queue.join()
        assert callback_results == ["ok-from-loop"]
    finally:
        engine._stop_dispatch_worker()
        loop.stop()


async def _call_same_thread(loop: LoopThread) -> None:
    async def _noop() -> None:
        return None

    loop.run(_noop(), timeout=0.5)


def test_p0_error_taxonomy_and_rest_client_sdk_errors() -> None:
    err_2013 = BadRequestError("Order does not exist.", status_code=-2013)
    c_2013 = classify_binance_error(err_2013)
    assert c_2013.code == -2013
    assert c_2013.phase == "rejected"

    err_1006 = BadRequestError("Unexpected response.", status_code=-1006)
    c_1006 = classify_binance_error(err_1006)
    assert c_1006.code == -1006
    assert c_1006.phase == "ambiguous"

    client = BinanceRestClient.__new__(BinanceRestClient)
    client.rate_limiter = MagicMock()
    client.rate_limiter.acquire.return_value = True
    client.order_tracker = MagicMock()

    ok_resp = MagicMock()
    ok_resp.headers = CaseInsensitiveDict({"X-MBX-USED-WEIGHT-1M": "42", "X-MBX-ORDER-COUNT-10S": "3"})
    ok_resp.rate_limits = None
    ok_resp.data.return_value = {"ok": True}

    fn = MagicMock(
        side_effect=[
            TooManyRequestsError("limit", status_code=-1003, retry_after=0),
            ok_resp,
        ]
    )
    with patch("core.rest_client.time.sleep") as mock_sleep:
        assert client._call_with_backoff(fn, max_retries=2) == {"ok": True}
    mock_sleep.assert_called_once()
    client.rate_limiter.observe_used_weight.assert_called_once_with(42)
    client.order_tracker.observe_order_counts.assert_called_once_with(count_10s=3, count_1m=None)

    fn_ban = MagicMock(side_effect=RateLimitBanError("banned", status_code=-1003, retry_after=60))
    with pytest.raises(RateLimitBanError):
        client._call_with_backoff(fn_ban, max_retries=3)
    assert fn_ban.call_count == 1


def test_p0_log_redaction_and_unicode_env_injection_blocked(tmp_path: Path) -> None:
    state = SystemState()
    root = logging.getLogger()
    existing_state_handlers = [h for h in root.handlers if isinstance(h, main_module.StateLogHandler)]
    for h in existing_state_handlers:
        root.removeHandler(h)
    try:
        main_module.configure_logging(state)
        assert logging.getLogger("httpx").level == logging.WARNING

        logging.getLogger("test.redact").info(
            "HTTP Request: GET https://api.telegram.org/bot123456:ABCDEF_SECRET_TOKEN_XYZ/getUpdates"
        )
        logs = state.snapshot()["logs"]
        assert logs
        assert "ABCDEF_SECRET_TOKEN_XYZ" not in logs[-1]["message"]
        assert "[REDACTED]" in logs[-1]["message"]
    finally:
        for h in [h for h in root.handlers if isinstance(h, main_module.StateLogHandler)]:
            root.removeHandler(h)
        for h in existing_state_handlers:
            root.addHandler(h)

    for sep in ("\u2028", "\u2029", "\u0085", "\x0b", "\x0c"):
        with pytest.raises(ValueError):
            validate_env_value("BINANCE_API_KEY", f"123{sep}LD_PRELOAD=/tmp/x.so")
        with pytest.raises(ValueError):
            write_env_atomic(
                tmp_path / ".env",
                {"BINANCE_API_KEY": f"123{sep}EVIL=1"},
                example_path=Path(".env.example"),
            )
