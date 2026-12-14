from __future__ import annotations

import stat
import time
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
    load_config,
    validate_and_apply_runtime_patch,
)
from core.database import DatabaseManager
from core.instance_lock import ModeScopedInstanceLock
from core.json_fast import dumps_str
from core.readiness import evaluate_production_readiness
from core.risk_manager import RiskManager
from core.state import SystemState
from scripts.backtest import run_backtest
from strategy.correlation import evaluate_portfolio_correlation
from strategy.scanner import VolatilityDetector, _interval_to_seconds


def test_p2_config_bool_parsing_paper_trading_and_utc_validation(tmp_path: Path) -> None:
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {"testnet": "false", "symbols": ["BTCUSDT"]},
                "risk": {
                    "paper_trading": "false",
                    "armed_for_live_orders": "false",
                    "utc_session_windows": ["08:00-16:00"],
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(str(cfg_path), env_path=None)
    assert cfg.exchange.testnet is False
    assert cfg.risk.paper_trading is False
    assert cfg.risk.armed_for_live_orders is False

    validate_and_apply_runtime_patch(cfg, {"risk": {"paper_trading": True}})
    assert cfg.risk.paper_trading is True

    with pytest.raises(ValueError, match="stop_loss_pct"):
        validate_and_apply_runtime_patch(cfg, {"risk": {"stop_loss_pct": 96.0, "take_profit_pct": 99.0}})

    bad_cfg = tmp_path / "bad_win.yaml"
    bad_cfg.write_text(
        yaml.safe_dump({"exchange": {"symbols": ["BTCUSDT"]}, "risk": {"utc_session_windows": ["08:00-08:00"]}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="identical"):
        load_config(str(bad_cfg), env_path=None)


def test_p2_risk_manager_pending_count_partial_pnl_streak_reset_and_zero_balance() -> None:
    st = SystemState()
    st.is_running = True
    cfg = RiskConfig(
        sizing_mode="fixed_fractional",
        order_quote_usdt=25.0,
        max_open_positions=2,
        max_loss_streak=2,
        loss_streak_pause_seconds=60,
        symbol_cooldown_seconds=0,
    )
    rm = RiskManager(cfg, st)
    assert rm.calculate_order_quote_usdt(Decimal("100"), Decimal("98"), Decimal("0")) == Decimal("0")

    allowed, reason = rm.can_open_position("BTCUSDT", pending_entry_count=2)
    assert allowed is False and reason == "max_open_positions_reached"

    t0 = 1_700_000_000.0
    rm.record_trade_result("BTCUSDT", Decimal("-5"), now=t0)
    rm.record_trade_result("ETHUSDT", Decimal("-5"), now=t0 + 1)
    assert rm.can_open_position("SOLUSDT", now=t0 + 2) == (False, "loss_streak_pause")

    # Partial profit slice does NOT clear active loss-streak pause
    rm.record_trade_result("ADAUSDT", Decimal("2"), now=t0 + 3, is_partial=True)
    assert rm.can_open_position("SOLUSDT", now=t0 + 4) == (False, "loss_streak_pause")

    # Raising max_loss_streak lifts pause immediately; after expiry, streak resets cleanly
    cfg.max_loss_streak = 5
    assert rm.can_open_position("SOLUSDT", now=t0 + 5) == (True, "ok")
    cfg.max_loss_streak = 2
    assert rm.can_open_position("SOLUSDT", now=t0 + 100) == (True, "ok")
    rm.record_trade_result("BTCUSDT", Decimal("-1"), now=t0 + 101)
    assert rm.can_open_position("SOLUSDT", now=t0 + 102) == (True, "ok")


def test_p2_correlation_alignment_scanner_fail_closed_and_state_seq() -> None:
    # Timestamp inner join aligns shifted candles accurately
    ts_base = [1000 * (i + 1) for i in range(15)]
    series_a = [(ts, 100.0 + i * 1.5) for i, ts in enumerate(ts_base)]
    # Shifted open_time window sharing identical rising moves across common timestamps
    series_b = [(ts, 50.0 + i * 0.75) for i, ts in enumerate(ts_base[1:])]
    corr = evaluate_portfolio_correlation("ETHUSDT", series_a, {"BTCUSDT": series_b}, max_correlation=0.8)
    assert corr.blocked is True and corr.sample_size >= 10

    assert _interval_to_seconds("1M") == 30 * 86400.0
    assert _interval_to_seconds("1m") == 60.0

    det = VolatilityDetector(StrategyConfig(enable_mtf_regime=True, gain_threshold_pct=0.5, min_volume_multiplier=1.0))
    det.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0, completed_closes=[Decimal("100")] * 60)
    ok, metrics = det.evaluate("BTCUSDT", 102.0, 102.2, 10.0, 5.0, timestamp=1001.0, completed_closes=None)
    assert ok is False and metrics["reason"] == "mtf_unavailable"

    st = SystemState()
    st.update_depth("BTCUSDT", [(100.0, 1.0)], [(101.0, 1.0)])
    v1 = st._depth_versions["BTCUSDT"]
    # Crossed book must be rejected cleanly
    st.update_depth("BTCUSDT", [(102.0, 1.0)], [(101.0, 1.0)])
    assert st._depth_versions["BTCUSDT"] == v1
    st.prune_symbols(set())
    st.update_depth("BTCUSDT", [(100.0, 1.0)], [(101.0, 1.0)])
    assert st._depth_versions["BTCUSDT"] > v1


def test_p2_database_backup_0600_metrics_deepcopy_and_open_group_exclusion(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "p2.db"))
    try:
        p1 = db.create_position("BTCUSDT", 100.0, 1.0, 100.0, 95.0, 110.0, trade_group_id="grp-open")
        db.record_grid_partial_leg(
            position_id=p1,
            symbol="BTCUSDT",
            entry_price=100.0,
            sold_qty=0.5,
            remaining_qty=0.5,
            remaining_entry_fee_usdt=0.0,
            realized_pnl=5.0,
            fee_usdt=0.1,
            exit_reason="grid_tp_1",
            trade_group_id="grp-open",
            executed_grid_steps_json="[0]",
            high_water_mark=105.0,
            stop_loss_price=100.2,
            take_profit_price=110.0,
        )
        # Open group partial leg must not inflate completed trade metrics before group closes
        m0 = db.get_performance_metrics()
        assert m0["total_trades"] == 0

        # Close group and test deepcopy + zero-loss PF 999.99
        db.close_position(p1, realized_pnl=5.0, status="CLOSED", exit_reason="TP")
        m1 = db.get_performance_metrics()
        assert m1["total_trades"] == 1
        assert m1["profit_factor"] == 999.99
        m1["equity_curve"].append({"time": 9999999, "equity": -9999.0})
        assert len(db.get_performance_metrics()["equity_curve"]) == 1

        bkp = db.create_backup(backup_dir=tmp_path / "backups", label="p2")
        assert stat.S_IMODE(Path(bkp["path"]).stat().st_mode) == 0o600
    finally:
        db.close()


def test_p2_backtest_grid_tp_and_json_nan_and_instance_db_lock_and_readiness(tmp_path: Path) -> None:
    assert dumps_str({"x": float("nan")}) == '{"x":null}'

    db_file = tmp_path / "shared.db"
    l1 = ModeScopedInstanceLock(tmp_path, testnet=True, db_path=db_file)
    l2 = ModeScopedInstanceLock(tmp_path, testnet=False, db_path=db_file)
    l1.acquire()
    try:
        with pytest.raises(RuntimeError, match="SQLite DB lock"):
            l2.acquire()
    finally:
        l1.release()

    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
        strategy=StrategyConfig(gain_threshold_pct=1.5, window_seconds=120, min_volume_multiplier=1.0),
        risk=RiskConfig(
            order_quote_usdt=9.0,
            grid_tp_enabled=True,
            take_profit_pct=5.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    rdy = evaluate_production_readiness(config=cfg)
    risk_check = next(c for c in rdy["checks"] if c["id"] == "risk_guards")
    assert risk_check["status"] == "WARN" and "Grid TP" in risk_check["detail"]

    t0 = 1_700_000_000_000
    candles = [
        {"open_time": t0 + i * 60_000, "open": p, "high": h, "low": l, "close": p, "volume": "50"}
        for i, (p, h, l) in enumerate([
            ("100", "100", "100"),
            ("102", "102", "102"),
            ("104.8", "105.0", "101.8"),
            ("107.0", "107.2", "104.0"),
        ])
    ]
    res = run_backtest(candles, cfg, fee_rate=Decimal("0"), simulate_grid_tp=True)
    assert "return_pct" in res
    assert res["total_trades"] >= 1


def test_candle_high_24h_fallback_excludes_live_bar_and_short_windows_and_wires_regime_tag(
    monkeypatch,
) -> None:
    import asyncio
    from unittest.mock import MagicMock
    import main as main_module
    from core.state import SystemState
    from strategy.scanner import VolatilityDetector

    # 1) Short 100m of 1m bars (< 12h span) returns None (never masquerades as 24h high)
    t0 = 1_700_000_000_000
    short_1m = [
        {"open_time": t0 + i * 60_000, "high": str(100 + i), "close": str(100 + i)}
        for i in range(100)
    ]
    assert main_module._compute_candle_high_24h(short_1m) is None

    # 2) >= 12h span of closed hourly bars returns max closed high, EXCLUDING live candles[-1]
    long_1h = [
        {"open_time": t0 + i * 3_600_000, "high": "105.0", "close": "104.0"}
        for i in range(14)
    ]
    long_1h[5]["high"] = "112.5"
    long_1h.append({"open_time": t0 + 14 * 3_600_000, "high": "999.0", "close": "105.0"})  # live unclosed bar!
    assert main_module._compute_candle_high_24h(long_1h) == Decimal("112.5")

    # 3) End-to-end regime_tag wiring from VolatilityDetector -> trading_engine_loop -> executor.open_position
    monkeypatch.setattr(main_module, "_ENGINE_POLL_INTERVAL_SECONDS", 0.01)
    cfg = AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(
            gain_threshold_pct=1.0,
            window_seconds=60,
            min_volume_multiplier=1.0,
            max_spread_pct=1.0,
            enable_mtf_regime=True,
            mtf_kline_interval="15m",
            mtf_ema_period=5,
            mtf_slope_bars=1,
            kline_interval="1m",
            correlation_guard_enabled=False,
        ),
        risk=RiskConfig(paper_trading=True),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
    )
    scanner = VolatilityDetector(cfg.strategy)
    # Seed baseline sample so next tick triggers
    scanner.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0)
    state = SystemState()
    state.is_running = True
    state.set_symbol_sets(["BTCUSDT"], [], ["BTCUSDT"])
    depth_engine = MagicMock()
    depth_engine.get_orderbook.return_value = ([["102.0", "5.0"]], [["102.1", "5.0"]])
    depth_engine.is_stale.return_value = False
    executor = MagicMock()
    executor.state = state
    executor.pending_entry_count.return_value = 0
    executor.get_pending_entry_symbols.return_value = set()
    executor.risk_manager.can_open_position.return_value = (True, "ok")
    executor.open_position.return_value = {"id": 1}
    htf_uptrend = [Decimal(str(100 + i)) for i in range(25)]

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
                executor=executor,
                state=state,
                shutdown_event=shutdown,
                has_creds=True,
                volume_stats_cache={"BTCUSDT": (10.0, 5.0)},
                htf_closes_cache={"BTCUSDT": htf_uptrend},
            ),
            _stop(),
        )

    asyncio.run(_run())
    assert executor.open_position.called
    assert executor.open_position.call_args.kwargs["regime_tag"] == "mtf_uptrend"
