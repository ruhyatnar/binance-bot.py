"""Tests for multiplexed WS klines, per-symbol depth recovery, exchange trailing SL ratchet, and ATR brackets."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from core.database import DatabaseManager
from core.depth_manager import DepthCacheEngine
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.risk_manager import RiskManager
from core.state import SystemState
import main as main_module
from scripts.backtest import run_backtest
from strategy.trade_policy import compute_atr_bracket, evaluate_exit


def test_depth_engine_multiplexed_ws_klines_and_state_upsert() -> None:
    state = SystemState()
    received: list[tuple[str, str, dict, bool]] = []

    def _on_kline(sym: str, iv: str, candle: dict, is_closed: bool) -> None:
        received.append((sym, iv, candle, is_closed))
        if iv == "5m":
            state.upsert_candle(sym, candle)

    engine = DepthCacheEngine(
        ["BTCUSDT"],
        testnet=True,
        kline_intervals=["5m", "15m", "5m"],  # deduplicated -> ["5m", "15m"]
        on_kline=_on_kline,
    )
    assert engine._kline_intervals == ["5m", "15m"]

    engine._conn = MagicMock()
    engine._loop = MagicMock()
    engine._started_at = 1.0
    depth_h, k5_h, k15_h = MagicMock(), MagicMock(), MagicMock()
    engine._loop.run.side_effect = [depth_h, k5_h, k15_h]

    engine._subscribe("BTCUSDT")
    assert engine._conn.partial_book_depth.call_count == 1
    assert engine._conn.kline.call_count == 2
    assert ("BTCUSDT", "5m") in engine._kline_handles
    assert ("BTCUSDT", "15m") in engine._kline_handles

    # Simulate SDK KlineResponse-like object for 5m forming candle
    from binance_sdk_spot.websocket_streams.models import KlineResponse

    model_msg = KlineResponse.from_dict(
        {
            "e": "kline",
            "E": 1_700_000_100_000,
            "s": "BTCUSDT",
            "k": {
                "t": 1_700_000_100_000,
                "T": 1_700_000_399_999,
                "s": "BTCUSDT",
                "i": "5m",
                "o": "50000.0",
                "c": "50100.0",
                "h": "50120.0",
                "l": "49990.0",
                "v": "12.5",
                "x": False,
            },
        }
    )
    engine._on_kline("BTCUSDT", "5m", model_msg)
    assert len(received) == 1
    assert received[0][3] is False
    assert state.get_candles("BTCUSDT")[-1]["close"] == 50100.0
    assert engine.is_kline_stream_healthy("BTCUSDT", "5m", max_age_seconds=90.0) is True
    assert engine.is_kline_stream_healthy("BTCUSDT", "15m", max_age_seconds=90.0) is False

    # Same open_time updates in-place instead of appending duplicate bar
    engine._on_kline(
        "BTCUSDT",
        "5m",
        {
            "k": {
                "t": 1_700_000_100_000,
                "T": 1_700_000_399_999,
                "o": "50000.0",
                "c": "50250.0",
                "h": "50260.0",
                "l": "49990.0",
                "v": "18.0",
                "x": True,
            }
        },
    )
    assert len(state.get_candles("BTCUSDT")) == 1
    assert state.get_candles("BTCUSDT")[0]["close"] == 50250.0

    # Out-of-order older timestamp is ignored; newer timestamp appends cleanly
    assert state.upsert_candle("BTCUSDT", {"open_time": 1_699_999_800_000, "close": 49000.0}) is False
    assert len(state.get_candles("BTCUSDT")) == 1
    assert state.upsert_candle("BTCUSDT", {"open_time": 1_700_000_400_000, "close": 50300.0}) is True
    assert len(state.get_candles("BTCUSDT")) == 2


def test_kline_refresh_loop_skips_rest_when_ws_healthy_and_falls_back_when_stale(monkeypatch) -> None:
    monkeypatch.setattr(main_module, "_KLINE_REFRESH_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main_module, "_HTF_REFRESH_INTERVAL_SECONDS", 0.01)

    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT", "ETHUSDT"], enable_ws_klines=True),
        strategy=StrategyConfig(kline_interval="5m", enable_mtf_regime=False),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
    )
    state = SystemState()
    state.set_symbol_sets(["BTCUSDT", "ETHUSDT"], [], ["BTCUSDT", "ETHUSDT"])
    warm_btc = [
        {"open_time": 1_700_000_000_000 + i * 300_000, "close": 50000.0 + i, "volume": 10.0}
        for i in range(25)
    ]
    warm_eth = [
        {"open_time": 1_700_000_000_000 + i * 300_000, "close": 3000.0 + i, "volume": 20.0}
        for i in range(25)
    ]
    state.set_candles("BTCUSDT", warm_btc)
    state.set_candles("ETHUSDT", warm_eth)

    rest = MagicMock()
    rest.get_klines.return_value = [[1_700_000_300_000, "3000", "3010", "2990", "3005", "15", 1_700_000_599_999]]

    depth_engine = DepthCacheEngine(["BTCUSDT", "ETHUSDT"], testnet=True, kline_intervals=["5m"])
    depth_engine._conn = MagicMock()
    depth_engine._loop = MagicMock()
    depth_engine._started_at = 1.0
    depth_engine._kline_handles[("BTCUSDT", "5m")] = MagicMock()
    depth_engine._kline_handles[("ETHUSDT", "5m")] = MagicMock()
    # BTCUSDT is healthy via WS klines; ETHUSDT has stale/missing WS kline frame
    depth_engine._last_kline_ts[("BTCUSDT", "5m")] = __import__("time").monotonic()

    async def _run() -> None:
        shutdown = asyncio.Event()

        async def _stop() -> None:
            await asyncio.sleep(0.05)
            shutdown.set()

        await asyncio.gather(
            main_module.kline_refresh_loop(
                config=cfg,
                rest_client=rest,
                state=state,
                shutdown_event=shutdown,
                volume_stats_cache={},
                htf_closes_cache={},
                depth_engine=depth_engine,
            ),
            _stop(),
        )

    asyncio.run(_run())
    called_syms = [c.kwargs.get("symbol") for c in rest.get_klines.call_args_list]
    assert "ETHUSDT" in called_syms
    assert "BTCUSDT" not in called_syms


def test_per_symbol_stale_recovery_avoids_global_restart() -> None:
    engine = DepthCacheEngine(["BTCUSDT", "SOLUSDT"], testnet=True, kline_intervals=["5m"])
    engine._conn = MagicMock()
    engine._loop = MagicMock()
    engine._started_at = 1.0
    btc_h = MagicMock()
    sol_old = MagicMock()
    sol_new = MagicMock()
    sol_k_old = MagicMock()
    sol_k_new = MagicMock()
    engine._handles = {"BTCUSDT": btc_h, "SOLUSDT": sol_old}
    engine._kline_handles = {("SOLUSDT", "5m"): sol_k_old}
    engine._last_update_id = {"BTCUSDT": 100, "SOLUSDT": 200}
    engine._symbol_started_at = {"BTCUSDT": 1.0, "SOLUSDT": 1.0}
    engine._loop.run.side_effect = [None, None, sol_new, sol_k_new]

    ok = engine.resubscribe_symbol("SOLUSDT")
    assert ok is True
    assert engine._handles["BTCUSDT"] is btc_h
    assert engine._handles["SOLUSDT"] is sol_new
    assert engine._last_update_id["BTCUSDT"] == 100
    assert "SOLUSDT" not in engine._last_update_id
    assert engine._symbol_recovery_attempts["SOLUSDT"] == 1
    engine._conn.websocket_streams.close_connection.assert_not_called() if hasattr(engine._conn, "websocket_streams") else None


def test_trailing_sl_ratchet_hysteresis_and_exchange_amend(tmp_path: Path) -> None:
    # 1) Pure policy hysteresis test:
    # entry=100, sl=97, tp=120, trailing=2.0%, trailing_amend_step_pct=0.3%
    # At price=101.0 -> trigger = 101 * 0.98 = 98.98; gain over 97 is +2.04% >= 0.3% -> ratchets SL to 98.98!
    d1 = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.0"),
        high_water_mark=Decimal("100"),
        sl_price=Decimal("97"),
        tp_price=Decimal("120"),
        trailing_stop_pct=Decimal("2.0"),
        initial_sl_price=Decimal("97"),
        stop_loss_pct=Decimal("3.0"),
        trailing_amend_step_pct=Decimal("0.3"),
    )
    assert d1.should_exit is False
    assert d1.updated_sl == Decimal("98.98")

    # Small uptick to 101.1 -> trigger=99.078 (+0.099% < 0.3%) -> NO ratchet (hysteresis holds 98.98)
    d2 = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.1"),
        high_water_mark=d1.updated_hwm,
        sl_price=d1.updated_sl,
        tp_price=Decimal("120"),
        trailing_stop_pct=Decimal("2.0"),
        initial_sl_price=Decimal("97"),
        stop_loss_pct=Decimal("3.0"),
        trailing_amend_step_pct=Decimal("0.3"),
    )
    assert d2.should_exit is False
    assert d2.updated_sl == Decimal("98.98")

    # Larger rally to 105.0 -> trigger=102.9 (+3.96% >= 0.3%) -> ratchets SL to 102.9
    d3 = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("105.0"),
        high_water_mark=d2.updated_hwm,
        sl_price=d2.updated_sl,
        tp_price=Decimal("120"),
        trailing_stop_pct=Decimal("2.0"),
        initial_sl_price=Decimal("97"),
        stop_loss_pct=Decimal("3.0"),
        trailing_amend_step_pct=Decimal("0.3"),
    )
    assert d3.should_exit is False
    assert d3.updated_sl == Decimal("102.90")

    # Subsequent pullback to 102.8 hits ratcheted SL -> attributed as "trailing_stop", not "stop_loss"
    d4 = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("102.8"),
        high_water_mark=d3.updated_hwm,
        sl_price=d3.updated_sl,
        tp_price=Decimal("120"),
        trailing_stop_pct=Decimal("2.0"),
        initial_sl_price=Decimal("97"),
        stop_loss_pct=Decimal("3.0"),
        trailing_amend_step_pct=Decimal("0.3"),
    )
    assert d4.should_exit is True
    assert d4.reason == "trailing_stop"

    # 2) Live OrderLifecycleManager integration: amends exchange STOP_LOSS_LIMIT via cancel_replace_order
    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            paper_trading=False,
            armed_for_live_orders=True,
            enable_exchange_stop_loss=True,
            grid_tp_enabled=False,
            stop_loss_pct=3.0,
            take_profit_pct=20.0,
            trailing_stop_pct=2.0,
            trailing_amend_step_pct=0.3,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "trail.db")),
    )
    db = DatabaseManager(cfg.database.path)
    state = SystemState()
    filters = SymbolFilterCache()
    filters._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal("5"),
        base_asset="BTC",
        quote_asset="USDT",
    )
    ws = MagicMock()
    ws.cancel_replace_order.return_value = {
        "cancelResult": "SUCCESS",
        "newOrderResult": "SUCCESS",
        "cancelResponse": {"orderId": 100, "status": "CANCELED"},
        "newOrderResponse": {"orderId": 101, "status": "NEW", "side": "SELL", "type": "STOP_LOSS_LIMIT"},
    }
    risk = RiskManager(cfg.risk, state, db)
    executor = OrderLifecycleManager(cfg, ws, MagicMock(), filters, db, risk, state)

    pos_id = db.create_position("BTCUSDT", 100.0, 1.0, 100.0, 97.0, 120.0)
    db.update_position(pos_id, protective_order_id=100)
    state.set_position(
        "BTCUSDT",
        {
            "id": pos_id,
            "symbol": "BTCUSDT",
            "entry_price": 100.0,
            "quantity": 1.0,
            "high_water_mark": 100.0,
            "stop_loss_price": 97.0,
            "take_profit_price": 120.0,
            "protective_order_id": 100,
            "status": "OPEN",
        },
    )
    state.update_depth("BTCUSDT", [["105.00", "5.0"]], [["105.02", "5.0"]])
    executor.on_price_tick("BTCUSDT", 105.01, exit_price_ref=105.00)
    ws.cancel_replace_order.assert_called_once()
    call_kw = ws.cancel_replace_order.call_args.kwargs
    assert call_kw["stop_price"] == "102.9"
    assert state.get_position("BTCUSDT")["protective_order_id"] == 101

    # Market-ref guard prevents sending amend if market dropped below requested stop_price
    state.update_depth("BTCUSDT", [["95.00", "5.0"]], [["95.02", "5.0"]])
    assert executor._amend_protective_stop("BTCUSDT", 96.0) == "unchanged"
    assert ws.cancel_replace_order.call_count == 1
    db.close()


def test_compute_atr_bracket_and_backtest_parity() -> None:
    lvl = compute_atr_bracket(
        entry_price=Decimal("100"),
        atr_value=Decimal("2.0"),
        sl_mult=Decimal("1.5"),
        tp_mult=Decimal("3.0"),
    )
    assert lvl.sl_price == Decimal("97.0")
    assert lvl.tp_price == Decimal("106.0")

    # Extremal ATR values are clamped safely
    tiny = compute_atr_bracket(Decimal("100"), Decimal("0.01"), Decimal("1.5"), Decimal("3.0"))
    assert tiny.sl_price == Decimal("99.7")  # min_sl_pct=0.3%
    assert tiny.tp_price == Decimal("100.5")  # min_tp_pct=0.5%

    huge = compute_atr_bracket(Decimal("100"), Decimal("50.0"), Decimal("1.5"), Decimal("3.0"))
    assert huge.sl_price == Decimal("85.0")  # max_sl_pct=15.0%
    assert huge.tp_price == Decimal("150.0")  # max_tp_pct=50.0%

    # Backtest parity with sl_mode="atr" + trailing_amend_step_pct
    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        strategy=StrategyConfig(
            gain_threshold_pct=1.0,
            window_seconds=60,
            min_volume_multiplier=0.0,
            atr_period=5,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            sl_mode="atr",
            atr_sl_multiplier=1.5,
            atr_tp_multiplier=3.0,
            stop_loss_pct=2.0,
            take_profit_pct=4.0,
            trailing_stop_pct=1.0,
            trailing_amend_step_pct=0.3,
            enable_exchange_stop_loss=True,
            symbol_cooldown_seconds=0,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
    )
    base_ts = 1_700_000_000_000
    candles = []
    px = 100.0
    for i in range(15):
        if i == 8:
            px = 102.0  # breakout signal (>1% gain)
        elif i >= 9:
            px += 1.5
        candles.append(
            {
                "open_time": base_ts + i * 60_000,
                "open": f"{px:.2f}",
                "high": f"{px + 1.0:.2f}",
                "low": f"{px - 1.0:.2f}",
                "close": f"{px:.2f}",
                "volume": "100.0",
            }
        )
    res = run_backtest(candles, cfg, fee_rate=Decimal("0"))
    assert res["total_trades"] >= 1


def test_kline_refresh_loop_backfills_1bar_ws_stub_bar_gap_and_htf_stub(monkeypatch) -> None:
    import time as _time

    monkeypatch.setattr(main_module, "_KLINE_REFRESH_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(main_module, "_HTF_REFRESH_INTERVAL_SECONDS", 0.01)

    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT", "ETHUSDT", "SOLUSDT"], enable_ws_klines=True),
        strategy=StrategyConfig(
            kline_interval="5m",
            kline_limit=100,
            enable_mtf_regime=True,
            mtf_kline_interval="15m",
            mtf_ema_period=20,
            mtf_slope_bars=2,
        ),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
    )
    state = SystemState()
    syms = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    state.set_symbol_sets(syms, [], syms)

    # BTCUSDT: 25 clean primary bars + 25 HTF bars (warm) -> MUST skip REST
    state.set_candles(
        "BTCUSDT",
        [{"open_time": 1_700_000_000_000 + i * 300_000, "close": 50000.0, "volume": 10.0} for i in range(25)],
    )
    # ETHUSDT: only 1-bar WS stub on primary + 1-bar stub on HTF -> MUST trigger REST backfill for both!
    state.set_candles("ETHUSDT", [{"open_time": 1_700_000_000_000, "close": 3000.0, "volume": 5.0}])
    # SOLUSDT: 25 primary bars BUT last bar has has_bar_gap=True + 25 HTF bars -> MUST trigger primary REST backfill only!
    sol_candles = [
        {"open_time": 1_700_000_000_000 + i * 300_000, "close": 100.0, "volume": 10.0} for i in range(25)
    ]
    sol_candles[-1]["has_bar_gap"] = True
    state.set_candles("SOLUSDT", sol_candles)

    htf_cache = {
        "BTCUSDT": [Decimal("50000")] * 25,
        "ETHUSDT": [Decimal("3000")],  # 1-bar HTF stub (< 20 + 2 + 1 = 23)
        "SOLUSDT": [Decimal("100")] * 25,
    }

    rest = MagicMock()
    rest.get_klines.return_value = [
        [1_700_000_000_000 + i * 300_000, "100", "101", "99", "100.5", "10", 1_700_000_299_999 + i * 300_000]
        for i in range(30)
    ]

    depth_engine = DepthCacheEngine(syms, testnet=True, kline_intervals=["5m", "15m"])
    depth_engine._conn = MagicMock()
    depth_engine._loop = MagicMock()
    depth_engine._started_at = 1.0
    now_m = _time.monotonic()
    for s in syms:
        for iv in ("5m", "15m"):
            depth_engine._kline_handles[(s, iv)] = MagicMock()
            depth_engine._last_kline_ts[(s, iv)] = now_m

    async def _run() -> None:
        shutdown = asyncio.Event()

        async def _stop() -> None:
            await asyncio.sleep(0.05)
            shutdown.set()

        await asyncio.gather(
            main_module.kline_refresh_loop(
                config=cfg,
                rest_client=rest,
                state=state,
                shutdown_event=shutdown,
                volume_stats_cache={},
                htf_closes_cache=htf_cache,
                depth_engine=depth_engine,
            ),
            _stop(),
        )

    asyncio.run(_run())
    primary_calls = [c.kwargs.get("symbol") for c in rest.get_klines.call_args_list if c.kwargs.get("interval") == "5m"]
    htf_calls = [c.kwargs.get("symbol") for c in rest.get_klines.call_args_list if c.kwargs.get("interval") == "15m"]

    assert "BTCUSDT" not in primary_calls
    assert "ETHUSDT" in primary_calls
    assert "SOLUSDT" in primary_calls
    assert "BTCUSDT" not in htf_calls
    assert "SOLUSDT" not in htf_calls
    assert "ETHUSDT" in htf_calls


def test_upsert_candle_preserves_has_bar_gap_across_intra_bar_updates() -> None:
    state = SystemState()
    state.set_candles(
        "BTCUSDT",
        [
            {"open_time": 60_000, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5},
            {
                "open_time": 180_000,
                "open": 101.0,
                "high": 102.0,
                "low": 100.5,
                "close": 101.2,
                "has_bar_gap": True,
                "bar_gap_ratio": 2.0,
            },
        ],
    )
    # Intra-bar tick omitting has_bar_gap
    appended = state.upsert_candle(
        "BTCUSDT",
        {"open_time": 180_000, "open": 101.0, "high": 102.5, "low": 100.5, "close": 102.0},
    )
    assert appended is False
    latest = state.get_candles("BTCUSDT")[-1]
    assert latest["close"] == 102.0
    assert latest["has_bar_gap"] is True
    assert latest["bar_gap_ratio"] == 2.0

    # Intra-bar tick explicitly passing has_bar_gap=False still preserves True
    state.upsert_candle(
        "BTCUSDT",
        {"open_time": 180_000, "open": 101.0, "high": 103.0, "low": 100.5, "close": 102.8, "has_bar_gap": False},
    )
    latest2 = state.get_candles("BTCUSDT")[-1]
    assert latest2["has_bar_gap"] is True
    assert latest2["bar_gap_ratio"] == 2.0

    # New rolled bar starts clean
    appended_new = state.upsert_candle(
        "BTCUSDT",
        {"open_time": 240_000, "open": 102.8, "high": 103.2, "low": 102.5, "close": 103.0, "has_bar_gap": False},
    )
    assert appended_new is True
    assert state.get_candles("BTCUSDT")[-1]["has_bar_gap"] is False
