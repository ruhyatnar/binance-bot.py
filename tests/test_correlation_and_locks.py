"""Unit tests for Correlation Guard, MTM Equity, Profit Lock, Pair Locks, Smart Pending Cancel & Gap Backfill."""

from __future__ import annotations

from decimal import Decimal
import math
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ScreenerConfig,
    ServerConfig,
    StrategyConfig,
)
from core.database import DatabaseManager
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.risk_manager import RiskManager
from core.state import SystemState
import main as main_module
from strategy.correlation import (
    compute_log_returns,
    compute_pearson_correlation,
    evaluate_portfolio_correlation,
)


def test_pearson_correlation_blocks_correlated_and_allows_uncorrelated():
    xs = [100.0 * (1.01 ** i) if i % 2 == 0 else 100.0 * (1.01 ** i) * 0.995 for i in range(40)]
    ys_same = [x * 2.0 for x in xs]
    ys_inverse = [1000.0 / x for x in xs]

    rets_x = compute_log_returns(xs)
    rets_same = compute_log_returns(ys_same)
    rets_inv = compute_log_returns(ys_inverse)

    assert len(rets_x) == 39
    assert compute_pearson_correlation(rets_x, rets_same) > 0.99
    assert compute_pearson_correlation(rets_x, rets_inv) < -0.99

    res_blocked = evaluate_portfolio_correlation(
        candidate_symbol="SOLUSDT",
        candidate_closes=ys_same,
        open_positions_closes={"BTCUSDT": xs},
        max_correlation=0.85,
        lookback_bars=36,
    )
    assert res_blocked.blocked is True
    assert res_blocked.correlated_with == "BTCUSDT"
    assert res_blocked.max_correlation > 0.95

    res_allowed = evaluate_portfolio_correlation(
        candidate_symbol="SOLUSDT",
        candidate_closes=ys_inverse,
        open_positions_closes={"BTCUSDT": xs},
        max_correlation=0.85,
        lookback_bars=36,
    )
    assert res_allowed.blocked is False


def test_mtm_equity_daily_profit_lock_and_persistent_pair_locks(tmp_path: Path):
    db_path = str(tmp_path / "risk_locks.db")
    db = DatabaseManager(db_path)
    try:
        state = SystemState()
        state.is_running = True
        state.update_balance("USDT", 50.0)
        state.set_position("BTCUSDT", {"symbol": "BTCUSDT", "entry_price": 40000.0, "quantity": 0.001})
        state.update_depth("BTCUSDT", [["45000", "1.0"]], [["45000", "1.0"]])

        rk = RiskConfig(
            paper_trading=True,
            max_open_positions=3,
            daily_max_loss_usdt=10.0,
            daily_profit_lock_usdt=5.0,
        )
        rm = RiskManager(rk, state, db)
        assert rm.compute_mtm_equity() == pytest.approx(95.0, abs=1e-4)

        # Daily profit lock blocks entry cleanly and adds warning breaker
        state.add_realized_pnl(5.5)
        allowed, reason = rm.can_open_position("SOLUSDT", now=1000.0)
        assert allowed is False
        assert reason == "daily_profit_lock"
        status = rm.get_runtime_status(now=1000.0)
        assert status["daily_profit_lock_active"] is True
        assert any(b["code"] == "daily_profit_lock" for b in status["active_breakers"])

        # Clear profit lock condition -> test pair lock persistence + wildcard "*"
        rk.daily_profit_lock_usdt = 0.0
        rm.lock_pair("SOLUSDT", minutes=10, reason="news_event", now=1000.0)
        allowed_sol, reason_sol = rm.can_open_position("SOLUSDT", now=1100.0)
        assert (allowed_sol, reason_sol) == (False, "pair_locked")
        assert rm.can_open_position("XRPUSDT", now=1100.0)[0] is True

        # Recreate RiskManager from same SQLite DB -> pair lock persists across restart
        rm2 = RiskManager(rk, state, db)
        assert len(rm2.get_active_pair_locks(now=1100.0)) == 1
        assert rm2.can_open_position("SOLUSDT", now=1100.0) == (False, "pair_locked")

        rm2.lock_pair("*", minutes=5, reason="manual_pause", now=1100.0)
        assert rm2.can_open_position("XRPUSDT", now=1150.0) == (False, "global_pair_lock")
        assert rm2.unlock_pair("*") is True
        assert rm2.can_open_position("XRPUSDT", now=1150.0)[0] is True
    finally:
        db.close()


def test_smart_pending_limit_cancel_triggers(tmp_path: Path):
    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(rsi_period=14),
        risk=RiskConfig(
            paper_trading=False,
            armed_for_live_orders=True,
            entry_order_type="LIMIT",
            limit_order_timeout_seconds=1,
            limit_order_max_reprices=5,
            limit_order_max_chase_pct=5.0,
            pending_smart_cancel_enabled=True,
            pending_max_runaway_atr=1.5,
            pending_max_bars_ttl=3,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
    )
    db = DatabaseManager(str(tmp_path / "smart_cancel.db"))
    try:
        state = SystemState()
        filters = SymbolFilterCache()
        filters._filters["BTCUSDT"] = SymbolFilters(
            symbol="BTCUSDT",
            base_asset="BTC",
            quote_asset="USDT",
            tick_size=Decimal("0.01"),
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5.0"),
        )
        rest = MagicMock()
        ws = MagicMock()
        rm = RiskManager(cfg.risk, state, db)
        ex = OrderLifecycleManager(
            config=cfg,
            ws_client=ws,
            rest_client=rest,
            filters=filters,
            db=db,
            risk_manager=rm,
            state=state,
        )

        # Case 1: Expired bars trigger (4 candles after placed_at > max_bars_ttl=3)
        state.set_candles(
            "BTCUSDT",
            [
                {"time": 1000 + i * 60, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}
                for i in range(6)
            ],
        )
        ex._pending_entries["BTCUSDT"] = {
            "order_id": 501,
            "symbol": "BTCUSDT",
            "order_type": "LIMIT",
            "signal_price": Decimal("100"),
            "limit_price": Decimal("100"),
            "target_qty": Decimal("0.5"),
            "prior_executed_qty": Decimal("0"),
            "prior_quote_qty": Decimal("0"),
            "prior_fee_usdt": Decimal("0"),
            "current_executed_qty": Decimal("0"),
            "current_quote_qty": Decimal("0"),
            "reprice_count": 0,
            "placed_at": 1050.0,
        }
        state.update_depth("BTCUSDT", [["100.0", "1.0"]], [["100.1", "1.0"]])
        ws.cancel_order.return_value = {"orderId": 501, "status": "CANCELED", "executedQty": "0"}
        res_bars = ex.check_pending_orders(now=1200.0)
        assert res_bars["canceled"] == 1
        assert "BTCUSDT" not in ex._pending_entries

        # Case 2: Price runaway (> limit + 1.5 * ATR)
        ex.config.risk.pending_max_bars_ttl = 50
        state.set_candles(
            "BTCUSDT",
            [
                {"time": 1000 + i * 60, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}
                for i in range(20)
            ],
        )
        ex._pending_entries["BTCUSDT"] = {
            "order_id": 502,
            "symbol": "BTCUSDT",
            "order_type": "LIMIT",
            "signal_price": Decimal("100"),
            "limit_price": Decimal("100"),
            "target_qty": Decimal("0.5"),
            "prior_executed_qty": Decimal("0"),
            "prior_quote_qty": Decimal("0"),
            "prior_fee_usdt": Decimal("0"),
            "current_executed_qty": Decimal("0"),
            "current_quote_qty": Decimal("0"),
            "reprice_count": 0,
            "placed_at": 5000.0,
        }
        # ATR = 2.0, runaway limit = 100 + 1.5*2 = 103.0; mid = 104.5 triggers runaway cancel
        state.update_depth("BTCUSDT", [["104.4", "1.0"]], [["104.6", "1.0"]])
        ws.cancel_order.return_value = {"orderId": 502, "status": "CANCELED", "executedQty": "0"}
        res_runaway = ex.check_pending_orders(now=5010.0)
        assert res_runaway["canceled"] == 1
    finally:
        db.close()


def test_candle_sequence_gap_detection_and_backfill():
    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(kline_interval="1m", kline_limit=100),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
    )
    state = SystemState()
    rest = MagicMock()
    # Initial payload misses bar 60_000 (0 -> 120_000ms = 2x expected interval > 1.5x threshold)
    rest.get_klines.side_effect = [
        [
            [0, "100", "101", "99", "100", "10"],
            [120_000, "101", "102", "100", "101", "12"],
        ],
        [
            [0, "100", "101", "99", "100", "10"],
            [60_000, "100.5", "101.2", "100", "100.8", "11"],
            [120_000, "101", "102", "100", "101", "12"],
        ],
    ]
    main_module._refresh_klines_for_symbols(rest, cfg, state, symbols=["BTCUSDT"])
    assert rest.get_klines.call_count == 2
    candles = state.get_candles("BTCUSDT")
    assert len(candles) == 3
    assert [c["open_time"] for c in candles] == [0, 60_000, 120_000]
    assert candles[-1].get("has_bar_gap") is False


def test_mode_scoped_instance_lock_custom_shadow_scope(tmp_path: Path):
    from core.instance_lock import ModeScopedInstanceLock

    lock_shadow = ModeScopedInstanceLock(
        tmp_path,
        testnet=False,
        db_path=str(tmp_path / "shadow.db"),
        scope="shadow",
    )
    lock_live = ModeScopedInstanceLock(
        tmp_path,
        testnet=False,
        db_path=str(tmp_path / "live.db"),
    )
    assert lock_shadow.lock_path.name == ".bot_shadow.lock"
    assert lock_live.lock_path.name == ".bot_live.lock"
    with lock_shadow:
        with lock_live:
            assert lock_shadow.lock_path.exists()
            assert lock_live.lock_path.exists()
        lock_dup = ModeScopedInstanceLock(
            tmp_path,
            testnet=False,
            db_path=str(tmp_path / "shadow2.db"),
            scope="shadow",
        )
        with pytest.raises(RuntimeError, match="already holding lock"):
            lock_dup.acquire()


def test_correlation_guard_checks_pending_entry_symbols(tmp_path: Path, monkeypatch):
    import asyncio

    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.01)

    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT", "ETHUSDT"]),
        strategy=StrategyConfig(
            correlation_guard_enabled=True,
            max_portfolio_correlation=0.85,
            correlation_lookback_bars=36,
        ),
        risk=RiskConfig(paper_trading=True, max_open_positions=3),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "corr_pending.db")),
    )
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        state.is_running = True
        state.set_symbol_sets(["ETHUSDT"], [], ["ETHUSDT"])

        # Perfectly correlated 45-bar candle series on BTCUSDT (pending) and ETHUSDT (candidate)
        xs = [100.0 * (1.01 ** i) if i % 2 == 0 else 100.0 * (1.01 ** i) * 0.995 for i in range(45)]
        btc_candles = [
            {"open_time": 1_700_000_000_000 + i * 60_000, "open": x, "high": x * 1.01, "low": x * 0.99, "close": x}
            for i, x in enumerate(xs)
        ]
        eth_candles = [
            {"open_time": 1_700_000_000_000 + i * 60_000, "open": x * 2, "high": x * 2.02, "low": x * 1.98, "close": x * 2}
            for i, x in enumerate(xs)
        ]
        state.set_candles("BTCUSDT", btc_candles)
        state.set_candles("ETHUSDT", eth_candles)

        filters = SymbolFilterCache()
        rm = RiskManager(cfg.risk, state, db=db)
        ex = OrderLifecycleManager(cfg, MagicMock(), MagicMock(), filters, db, rm, state)
        # No open positions yet, ONLY a pending LIMIT entry on BTCUSDT!
        ex._pending_entries["BTCUSDT"] = {
            "order_id": 1001,
            "symbol": "BTCUSDT",
            "limit_price": Decimal("100.0"),
            "placed_at": 9_999_999_999.0,
        }
        assert ex.get_pending_entry_symbols() == {"BTCUSDT"}
        ex.open_position = MagicMock()

        depth_engine = MagicMock()
        depth_engine.get_orderbook.return_value = ([["200.0", "5.0"]], [["200.1", "5.0"]])
        depth_engine.is_stale.return_value = False

        scanner = MagicMock()
        scanner.evaluate.return_value = (True, {"reason": "signal_triggered", "checks": [], "regime": "unfiltered"})

        async def _run():
            shutdown = asyncio.Event()

            async def _stop():
                await asyncio.sleep(0.05)
                shutdown.set()

            await asyncio.gather(
                main_module.trading_engine_loop(
                    config=cfg,
                    depth_engine=depth_engine,
                    rest_client=MagicMock(),
                    scanner=scanner,
                    executor=ex,
                    state=state,
                    shutdown_event=shutdown,
                    has_creds=True,
                    volume_stats_cache={"ETHUSDT": (10.0, 5.0)},
                ),
                _stop(),
            )

        asyncio.run(_run())
        # Correlated ETHUSDT entry MUST be blocked by pending BTCUSDT exposure!
        ex.open_position.assert_not_called()
        diag = state.signal_diagnostics.get("ETHUSDT")
        assert diag is not None
        assert "portfolio_correlation(BTCUSDT" in str(diag.get("reason", ""))
    finally:
        db.close()
