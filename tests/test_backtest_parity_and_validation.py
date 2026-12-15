"""Tests for backtest parity fixes, anti-lookahead guarantees, and quant validation suite."""

from __future__ import annotations

from decimal import Decimal
import json
import math
from pathlib import Path

import pytest

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from scripts.backtest import main as backtest_cli_main, run_backtest
from strategy.filters import check_chase_guard
from strategy.scanner import VolatilityDetector
from strategy.validation import (
    deflated_sharpe_ratio,
    erfinv,
    monte_carlo_bootstrap,
    run_walk_forward_optimization,
)


def _bar(ts: int, open_p: str, high_p: str, low_p: str, close_p: str, vol: str = "100", close_ts: int | None = None) -> dict:
    return {
        "open_time": ts,
        **({"close_time": close_ts} if close_ts is not None else {}),
        "open": open_p,
        "high": high_p,
        "low": low_p,
        "close": close_p,
        "volume": vol,
    }


def _base_config(**strat_kw) -> AppConfig:
    return AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
        strategy=StrategyConfig(
            gain_threshold_pct=strat_kw.pop("gain_threshold_pct", 2.0),
            window_seconds=strat_kw.pop("window_seconds", 300),
            min_volume_multiplier=strat_kw.pop("min_volume_multiplier", 1.0),
            enable_mtf_regime=strat_kw.pop("enable_mtf_regime", False),
            chase_guard_pct=0.0,
            knife_guard_pct=0.0,
            **strat_kw,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=4.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )


def test_htf_non_lookahead_ignores_unclosed_htf_candle() -> None:
    """Mutating an in-progress HTF candle's close must not change earlier base-TF entries."""
    m5 = 300_000
    m15 = 900_000
    t0 = 1_700_000_000_000

    # 4 blocks of 15m HTF candles: H0, H1, H2 completed; H3 [2700s..3600s) in progress.
    # mtf_ema_period=2, mtf_slope_bars=1 requires >= 3 completed HTF bars (H0, H1, H2),
    # all completed once bar idx=8 (2400s->2700s) / idx=9 (inside in-progress H3!) is reached.
    base = [
        _bar(t0 + i * m5, p, p, p, p, close_ts=t0 + (i + 1) * m5 - 1)
        for i, p in enumerate([
            "100", "100", "100",  # H0
            "101", "101", "101",  # H1
            "102", "102", "102",  # H2
            "105",                # idx=9 (2700s->3000s, +2.9% inside H3)
            "110",                # idx=10 (TP)
            "110",                # idx=11
        ])
    ]
    cfg = _base_config(enable_mtf_regime=True, mtf_kline_interval="15m", mtf_ema_period=2, mtf_slope_bars=1)

    htf_bull_only = [
        _bar(t0 + 0 * m15, "100", "101", "100", "101", close_ts=t0 + 1 * m15 - 1),
        _bar(t0 + 1 * m15, "101", "103", "101", "103", close_ts=t0 + 2 * m15 - 1),
        _bar(t0 + 2 * m15, "103", "106", "103", "106", close_ts=t0 + 3 * m15 - 1),
        _bar(t0 + 3 * m15, "106", "112", "106", "112", close_ts=t0 + 4 * m15 - 1),
    ]
    htf_crash_later = [
        _bar(t0 + 0 * m15, "100", "101", "100", "101", close_ts=t0 + 1 * m15 - 1),
        _bar(t0 + 1 * m15, "101", "103", "101", "103", close_ts=t0 + 2 * m15 - 1),
        _bar(t0 + 2 * m15, "103", "106", "103", "106", close_ts=t0 + 3 * m15 - 1),
        # Mutate in-progress H3 close to crash to 50; at idx=9 (2700s->3000s), H3 hasn't closed yet!
        _bar(t0 + 3 * m15, "106", "112", "50", "50", close_ts=t0 + 4 * m15 - 1),
    ]
    res_bull = run_backtest(base, cfg, fee_rate=Decimal("0"), htf_candles=htf_bull_only)
    res_crash = run_backtest(base, cfg, fee_rate=Decimal("0"), htf_candles=htf_crash_later)

    # First trade opens at idx=9 close using only completed H0..H2 -> identical entry in both!
    assert len(res_bull["trades"]) >= 1
    assert len(res_crash["trades"]) >= 1
    assert res_bull["trades"][0]["entry_time"] == res_crash["trades"][0]["entry_time"] == t0 + 10 * m5 - 1

    # Conversely, if H2 itself hasn't closed by idx=9, idx=9 cannot peek into H2 either:
    htf_delayed = [
        _bar(t0 + 0 * m15, "100", "101", "100", "101", close_ts=t0 + 1 * m15 - 1),
        _bar(t0 + 1 * m15, "101", "103", "101", "103", close_ts=t0 + 2 * m15 - 1),
        _bar(t0 + 2 * m15, "103", "106", "103", "106", close_ts=t0 + 4 * m15 - 1),
    ]
    res_insufficient = run_backtest(base[:10], cfg, fee_rate=Decimal("0"), htf_candles=htf_delayed)
    assert res_insufficient["total_trades"] == 0


def test_exact_trigger_fills_and_whipsaw_grid_tp_precedence() -> None:
    """Grid TP checks after SL on whipsaw bars and fills at target_price rather than high wick."""
    t0 = 1_700_000_000_000
    m5 = 300_000
    cfg = _base_config(window_seconds=600)
    cfg.risk.take_profit_pct = 5.0
    cfg.risk.stop_loss_pct = 2.0
    cfg.risk.grid_tp_enabled = True
    cfg.risk.grid_tp_steps = [
        {"target_pct": 2.0, "sell_share_pct": 50.0},
        {"target_pct": 5.0, "sell_share_pct": 50.0},
    ]

    # Case 1: whipsaw bar hits BOTH low <= SL (98) and high >= Grid TP1 (102) -> SL must win with 0 partial win.
    whipsaw_candles = [
        _bar(t0 + 0 * m5, "97", "97", "97", "97"),
        _bar(t0 + 1 * m5, "100", "100", "100", "100"),  # Entry @ 100 -> SL=98
        _bar(t0 + 2 * m5, "99.5", "103.5", "95.0", "101.0"),  # Low hits SL=98 AND high exceeds grid_tp_1=102
    ]
    res_whip = run_backtest(whipsaw_candles, cfg, fee_rate=Decimal("0"), simulate_grid_tp=True)
    assert res_whip["total_trades"] == 1
    assert res_whip["trades"][0]["reason"] == "stop_loss"
    assert res_whip["trades"][0]["exit_price"] == 98.0  # Exact SL trigger, not 95 low wick or partial profit!
    assert float(res_whip["net_pnl"]) == pytest.approx(-2.0)

    # Case 2: clean Grid TP1 partial + Grid TP2 final fill at exact target prices, not candle high wicks.
    clean_grid_candles = [
        _bar(t0 + 0 * m5, "97", "97", "97", "97"),
        _bar(t0 + 1 * m5, "100", "100", "100", "100"),  # Entry @ 100
        _bar(t0 + 2 * m5, "100.5", "103.5", "99.5", "101.0"),  # Triggers rung 1 (+2% -> 102.0, NOT 103.5)
        _bar(t0 + 3 * m5, "101.5", "108.0", "101.0", "106.0"),  # Triggers rung 2 (+5% -> 105.0, NOT 108.0)
    ]
    res_clean = run_backtest(clean_grid_candles, cfg, fee_rate=Decimal("0"), simulate_grid_tp=True)
    assert res_clean["total_trades"] == 1
    assert res_clean["trades"][0]["exit_price"] == 105.0
    # 50% sold at 102 (+1.0) + 50% sold at 105 (+2.5) = +3.5 USDT (rather than 103.5 & 108 = +5.75!)
    assert float(res_clean["net_pnl"]) == pytest.approx(3.5)


def test_backtest_simulate_limit_entry_pessimistic_fill_rule() -> None:
    """LIMIT simulation requires low < limit_price (strictly through) and blocks intrabar lookahead."""
    t0 = 1_700_000_000_000
    m1 = 60_000
    cfg = _base_config(gain_threshold_pct=2.0, window_seconds=120)
    cfg.risk.entry_order_type = "LIMIT"
    cfg.risk.limit_entry_offset_bps = 100.0  # -1.0% limit offset below signal close
    cfg.risk.limit_order_max_reprices = 0
    cfg.risk.limit_order_timeout_action = "cancel"

    # Signal at bar 1 close=102.5 -> limit_price = 102.5 * 0.99 = 101.475
    # Bar 2 low equals exact limit_price 101.475 -> pessimistic fill rejects touch without trade-through -> expires!
    touch_only = [
        _bar(t0 + 0 * m1, "100", "100", "100", "100"),
        _bar(t0 + 1 * m1, "102.5", "102.5", "102.5", "102.5"),
        _bar(t0 + 2 * m1, "102.5", "108.0", "101.475", "107.0"),
        _bar(t0 + 3 * m1, "107.0", "107.0", "107.0", "107.0"),
    ]
    res_missed = run_backtest(touch_only, cfg, fee_rate=Decimal("0"), simulate_limit_entry=True)
    assert res_missed["total_trades"] == 0

    # Bar 2 low dips strictly below limit_price (101.40 < 101.475), bar 3 hits TP -> fills at 101.475!
    filled_through = [
        _bar(t0 + 0 * m1, "100", "100", "100", "100"),
        _bar(t0 + 1 * m1, "102.5", "102.5", "102.5", "102.5"),
        _bar(t0 + 2 * m1, "102.5", "109.0", "101.40", "103.0"),  # Intrabar high=109 must NOT TP on entry bar!
        _bar(t0 + 3 * m1, "103.0", "106.0", "103.0", "106.0"),  # TP triggers on bar 3
    ]
    res_filled = run_backtest(filled_through, cfg, fee_rate=Decimal("0"), simulate_limit_entry=True)
    assert res_filled["total_trades"] == 1
    assert res_filled["trades"][0]["entry_time"] == t0 + 2 * m1
    assert res_filled["trades"][0]["entry_price"] == pytest.approx(101.475)
    assert res_filled["trades"][0]["exit_time"] == t0 + 3 * m1


def test_quant_validation_erfinv_dsr_monte_carlo_and_wfo(tmp_path, capsys) -> None:
    """Verify erfinv accuracy, DSR penalty with num_trials, deterministic MC bootstrap, and rolling WFO."""
    for x in (-0.95, -0.5, 0.0, 0.5, 0.95):
        assert math.erf(erfinv(x)) == pytest.approx(x, abs=1e-11)

    sample_rets = [0.02, -0.01, 0.03, 0.015, -0.005, 0.025, 0.01, -0.008, 0.03, 0.02]
    dsr_1 = deflated_sharpe_ratio(sample_rets, num_trials=1)
    dsr_50 = deflated_sharpe_ratio(sample_rets, num_trials=50)
    assert dsr_1["observed_sharpe"] > 0.5
    assert dsr_50["expected_max_sharpe"] > dsr_1["expected_max_sharpe"]
    assert dsr_50["dsr_zscore"] < dsr_1["dsr_zscore"]
    assert dsr_50["dsr_probability"] < dsr_1["dsr_probability"]

    mc1 = monte_carlo_bootstrap([2.0, -1.0, 3.0, -1.5, 2.5, 1.0], initial_capital=100.0, n_simulations=200, seed=7)
    mc2 = monte_carlo_bootstrap([2.0, -1.0, 3.0, -1.5, 2.5, 1.0], initial_capital=100.0, n_simulations=200, seed=7)
    assert mc1 == mc2
    assert mc1["max_drawdown_pct"]["p5"] <= mc1["max_drawdown_pct"]["p50"] <= mc1["max_drawdown_pct"]["p95"]
    assert mc1["return_pct"]["p5"] <= mc1["return_pct"]["p50"] <= mc1["return_pct"]["p95"]

    # Build 260 synthetic 5m bars with repeating momentum pulses -> enough for rolling WFO
    t0 = 1_700_000_000_000
    m5 = 300_000
    candles = []
    px = 100.0
    for i in range(260):
        mod = i % 16
        if mod == 4:
            nxt = px * 1.028
        elif mod in (5, 6):
            nxt = px * 1.022
        elif mod == 10:
            nxt = px * 0.97
        else:
            nxt = px * 1.001
        hi = max(px, nxt) * 1.002
        lo = min(px, nxt) * 0.998
        candles.append(_bar(t0 + i * m5, f"{px:.4f}", f"{hi:.4f}", f"{lo:.4f}", f"{nxt:.4f}", vol="100"))
        px = nxt

    cfg = _base_config(gain_threshold_pct=2.0, window_seconds=300)
    wfo = run_walk_forward_optimization(
        candles,
        cfg,
        param_grid={"gain_threshold_pct": [1.5, 2.2], "take_profit_pct": [3.5, 5.0]},
        n_windows=3,
        warmup_bars=20,
        monte_carlo_runs=100,
    )
    assert wfo["status"] == "ok"
    assert len(wfo["windows"]) == 3
    assert "wfe" in wfo
    assert len(wfo["stitched_equity_curve"]) >= 2
    assert wfo["dsr"]["num_trials"] == 4 * 3
    assert wfo["monte_carlo"]["simulations"] > 0 or wfo["stitched_summary"]["total_trades"] == 0

    # Verify CLI --wfo + --monte-carlo JSON output cleanly
    cfile = tmp_path / "wfo_candles.json"
    cfile.write_text(json.dumps(candles), encoding="utf-8")
    rc = backtest_cli_main([
        "--symbol", "BTCUSDT",
        "--config", "config/config.example.yaml",
        "--input", str(cfile),
        "--wfo", "3",
        "--monte-carlo", "100",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["status"] == "ok"
    assert len(cli_out["windows"]) == 3


def test_wfo_zero_trade_oos_fold_does_not_explode_wfe() -> None:
    """Zero-trade OOS folds must score 0.0 in WFE instead of the -1e6 IS ranking sentinel."""
    t0 = 1_700_000_000_000
    m5 = 300_000
    candles = []
    px = 100.0
    for i in range(180):
        # Early half oscillates upward enough for profitable IS trades; tail stays flat (0 OOS trades).
        if i < 120 and i % 10 == 4:
            nxt = px * 1.03
        elif i < 120 and i % 10 == 5:
            nxt = px * 1.02
        else:
            nxt = px * 1.0001
        candles.append(_bar(t0 + i * m5, f"{px:.4f}", f"{nxt * 1.001:.4f}", f"{px * 0.999:.4f}", f"{nxt:.4f}"))
        px = nxt

    cfg = _base_config(gain_threshold_pct=1.8, window_seconds=300)
    wfo = run_walk_forward_optimization(
        candles,
        cfg,
        param_grid={"gain_threshold_pct": [1.8, 2.5]},
        n_windows=3,
        warmup_bars=10,
        monte_carlo_runs=50,
    )
    zero_oos = [w for w in wfo["windows"] if w["oos_trades"] == 0]
    assert zero_oos, "Expected at least one zero-trade OOS fold in flat tail"
    assert all(w["oos_score"] == 0.0 for w in zero_oos)
    assert abs(float(wfo["wfe"])) < 100.0


def test_strategy_cold_start_guard_and_chase_breakout_option() -> None:
    cfg = StrategyConfig(
        gain_threshold_pct=1.0,
        window_seconds=300,
        min_volume_multiplier=1.0,
        max_spread_pct=1.0,
        min_window_coverage_ratio=0.5,  # Require >= 150s of samples
    )
    det = VolatilityDetector(cfg)
    # t=1000 and t=1001 (+2% jump over 1s!) -> blocked as cold-start warmup_window_incomplete
    det.evaluate("BTCUSDT", 100.0, 100.1, 20.0, 10.0, timestamp=1000.0)
    ok_early, m_early = det.evaluate("BTCUSDT", 102.0, 102.1, 20.0, 10.0, timestamp=1001.0)
    assert ok_early is False
    assert m_early["reason"] == "warmup_window_incomplete"

    # Once >= 150s span reached, signal passes cleanly
    ok_warm, m_warm = det.evaluate("BTCUSDT", 102.0, 102.1, 20.0, 10.0, timestamp=1160.0)
    assert ok_warm is True
    assert m_warm["reason"] == "signal_triggered"

    # Chase guard breakout option allows new >=24h highs when opted in
    ok_legacy, _ = check_chase_guard(Decimal("101"), Decimal("100"), Decimal("1.0"))
    ok_breakout, _ = check_chase_guard(Decimal("101"), Decimal("100"), Decimal("1.0"), allow_breakout=True)
    assert ok_legacy is False
    assert ok_breakout is True


def test_w3_4_wfo_embargo_zero_blocks_warmup_trade_contamination() -> None:
    """Even with embargo_ms=0, spikes in prepended warmup bars must never open trades or poison OOS state."""
    t0 = 1_700_000_000_000
    m5 = 300_000
    # 120 bars with is_ratio=0.5, n_windows=2 -> step=40, is_len=40 (Fold 1: IS [0:40], OOS [40:80])
    candles = [_bar(t0 + i * m5, "100.0", "100.1", "99.9", "100.0") for i in range(120)]
    # IS spike so IS finds trades cleanly
    candles[10] = _bar(t0 + 10 * m5, "100.0", "103.5", "100.0", "103.0")
    candles[11] = _bar(t0 + 11 * m5, "103.0", "108.5", "103.0", "108.0")
    candles[12] = _bar(t0 + 12 * m5, "108.0", "108.0", "100.0", "100.0")
    # Warmup spike RIGHT BEFORE Fold 1 OOS start (bar 38->39): would open a position & stay open across bar 40
    # if warmup entries were not gated by entry_start_ts_ms!
    candles[38] = _bar(t0 + 38 * m5, "100.0", "100.1", "99.9", "100.0")
    candles[39] = _bar(t0 + 39 * m5, "100.0", "104.0", "100.0", "103.5")
    # OOS Fold 1 immediate breakout right at bar 40->41 -> TP at bar 42!
    candles[40] = _bar(t0 + 40 * m5, "103.5", "103.6", "103.4", "103.5")
    candles[41] = _bar(t0 + 41 * m5, "103.5", "107.0", "103.5", "106.5")  # +2.9% inside OOS!
    candles[42] = _bar(t0 + 42 * m5, "106.5", "113.0", "106.5", "112.0")  # hits +4% TP!
    candles[43] = _bar(t0 + 43 * m5, "112.0", "112.0", "100.0", "100.0")

    cfg = _base_config(gain_threshold_pct=2.0, window_seconds=300)
    cfg.risk.symbol_cooldown_seconds = 3600  # Long cooldown would block bar 41 if warmup bar 39 entered!

    wfo = run_walk_forward_optimization(
        candles,
        cfg,
        param_grid=[{"gain_threshold_pct": 2.0}],
        n_windows=2,
        is_ratio=0.5,
        warmup_bars=10,
        embargo_ms=0,
        monte_carlo_runs=20,
    )
    assert wfo["status"] == "ok"
    fold1 = wfo["windows"][0]
    assert fold1["oos_start_ms"] == t0 + 40 * m5
    # Bar 39's warmup spike did NOT hold a position across bar 40, so bar 41's genuine OOS entry executed & won!
    assert fold1["oos_trades"] == 1
    assert fold1["oos_wins"] == 1
    assert fold1["oos_net_pnl"] > 0.0


def test_w3_4_wfo_annualized_wfe_calmar_invariant_to_fold_duration_ratio(monkeypatch) -> None:
    """Annualized WFE Calmar is invariant to IS/OOS fold duration ratio for equal daily return & drawdown."""
    import strategy.validation as val_mod

    t0 = 1_700_000_000_000
    day_ms = 86_400_000
    # 200 daily candles
    candles = [_bar(t0 + i * day_ms, "100", "101", "99", "100") for i in range(200)]
    cfg = _base_config(gain_threshold_pct=2.0, window_seconds=300)

    def _constant_daily_return_bt(slice_candles, _cfg, **kwargs):
        # Emit identical daily return rate (+0.2 USDT/day on 100 USDT base) & fixed 2.0 USDT drawdown
        # over the active slice span (after entry_start_ts_ms if provided).
        start_ms = kwargs.get("entry_start_ts_ms")
        active = [c for c in slice_candles if start_ms is None or int(c["open_time"]) >= start_ms]
        n_days = max(1, len(active))
        total_net = 0.2 * n_days
        # Trade sequence: +total_net/2 + 2, -2 (exact 2.0 DD), +total_net/2 -> net == total_net, max_dd == 2.0
        entry_ts = int(active[0]["open_time"])
        exit_ts = int(active[-1]["open_time"])
        trades = [
            {"entry_time": entry_ts, "exit_time": exit_ts, "pnl": total_net * 0.5 + 2.0},
            {"entry_time": entry_ts, "exit_time": exit_ts, "pnl": -2.0},
            {"entry_time": entry_ts, "exit_time": exit_ts, "pnl": total_net * 0.5},
        ]
        return {
            "total_trades": len(trades),
            "net_pnl": total_net,
            "trades": trades,
            "trade_returns": [t["pnl"] / 100.0 for t in trades],
        }

    monkeypatch.setattr(val_mod, "run_backtest", _constant_daily_return_bt)

    # 1:1 IS:OOS ratio (is_ratio=0.5) vs 3:1 IS:OOS ratio (is_ratio=0.75)
    wfo_50 = val_mod.run_walk_forward_optimization(
        candles, cfg, param_grid=[{}], n_windows=2, is_ratio=0.5, warmup_bars=10, monte_carlo_runs=10
    )
    wfo_75 = val_mod.run_walk_forward_optimization(
        candles, cfg, param_grid=[{}], n_windows=2, is_ratio=0.75, warmup_bars=10, monte_carlo_runs=10
    )
    assert wfo_50["wfe"] == pytest.approx(1.0, abs=1e-3)
    assert wfo_75["wfe"] == pytest.approx(1.0, abs=1e-3)

    # Zero-drawdown constant daily return -> still invariant (wfe == 1.0)
    def _zero_dd_bt(slice_candles, _cfg, **kwargs):
        start_ms = kwargs.get("entry_start_ts_ms")
        active = [c for c in slice_candles if start_ms is None or int(c["open_time"]) >= start_ms]
        n_days = max(1, len(active))
        entry_ts = int(active[0]["open_time"])
        exit_ts = int(active[-1]["open_time"])
        pnl = 0.2 * n_days
        return {
            "total_trades": 1,
            "net_pnl": pnl,
            "trades": [{"entry_time": entry_ts, "exit_time": exit_ts, "pnl": pnl}],
            "trade_returns": [pnl / 100.0],
        }

    monkeypatch.setattr(val_mod, "run_backtest", _zero_dd_bt)
    wfo_zero_dd = val_mod.run_walk_forward_optimization(
        candles, cfg, param_grid=[{}], n_windows=2, is_ratio=0.75, warmup_bars=10, monte_carlo_runs=10
    )
    assert wfo_zero_dd["wfe"] == pytest.approx(1.0, abs=1e-3)

    # Non-positive IS Calmar -> wfe cleanly returns 0.0 (no division-by-negative sign inversion)
    def _neg_is_bt(slice_candles, _cfg, **kwargs):
        start_ms = kwargs.get("entry_start_ts_ms")
        active = [c for c in slice_candles if start_ms is None or int(c["open_time"]) >= start_ms]
        entry_ts = int(active[0]["open_time"])
        exit_ts = int(active[-1]["open_time"])
        return {
            "total_trades": 1,
            "net_pnl": -5.0,
            "trades": [{"entry_time": entry_ts, "exit_time": exit_ts, "pnl": -5.0}],
            "trade_returns": [-0.05],
        }

    monkeypatch.setattr(val_mod, "run_backtest", _neg_is_bt)
    wfo_neg = val_mod.run_walk_forward_optimization(
        candles, cfg, param_grid=[{}], n_windows=2, is_ratio=0.75, warmup_bars=10, monte_carlo_runs=10
    )
    assert wfo_neg["wfe"] == 0.0


def test_w4_3_validation_gate_embargo_and_cli_flags(tmp_path: Path, capsys) -> None:
    import json
    from scripts import backtest as bt_mod
    from strategy.validation import evaluate_validation_gate

    good_wfo = {
        "status": "ok",
        "embargo_ms": 300_000,
        "windows": [{"window": i + 1} for i in range(4)],
        "stitched_summary": {"total_trades": 35, "net_pnl": 14.2, "profit_factor": 1.45},
        "dsr": {"dsr_probability": 0.94},
    }
    gate_ok = evaluate_validation_gate(good_wfo)
    assert gate_ok["passed"] is True
    assert gate_ok["reasons"] == []
    assert all(gate_ok["checks"].values())

    # Profit factor None (zero losses, positive net PnL and trades) passes
    all_win = {**good_wfo, "stitched_summary": {"total_trades": 30, "net_pnl": 8.0, "profit_factor": None}}
    assert evaluate_validation_gate(all_win)["passed"] is True

    # Missing embargo fails by default, passes when require_embargo=False
    no_embargo = {**good_wfo, "embargo_ms": 0}
    gate_no_emb = evaluate_validation_gate(no_embargo)
    assert gate_no_emb["passed"] is False
    assert gate_no_emb["checks"]["embargo"] is False
    assert evaluate_validation_gate(no_embargo, require_embargo=False)["passed"] is True

    # Low PF / low DSR / non-positive net_pnl / insufficient folds & trades fail with reasons
    bad_wfo = {
        "status": "insufficient_data",
        "embargo_ms": 0,
        "windows": [{"window": 1}],
        "stitched_summary": {"total_trades": 10, "net_pnl": 0.0, "profit_factor": 1.05},
        "dsr": {"dsr_probability": 0.4},
    }
    gate_bad = evaluate_validation_gate(bad_wfo)
    assert gate_bad["passed"] is False
    assert not any(gate_bad["checks"].values())
    assert len(gate_bad["reasons"]) == 7

    # run_walk_forward_optimization reports embargo_ms on insufficient_data and ok
    t0 = 1_700_000_000_000
    m5 = 300_000
    short_candles = [_bar(t0 + i * m5, "100", "101", "99", "100") for i in range(20)]
    cfg = _base_config(gain_threshold_pct=2.0, window_seconds=300)
    insuff = run_walk_forward_optimization(short_candles, cfg, param_grid=[{}], n_windows=2, embargo_ms=600_000, monte_carlo_runs=10)
    assert insuff["status"] == "insufficient_data"
    assert insuff["embargo_ms"] == 600_000

    # CLI flags: --embargo-bars, --objective, --dsr-trials, --output
    candles = [_bar(t0 + i * m5, "100", "101", "99", "100.2") for i in range(120)]
    in_file = tmp_path / "candles.json"
    out_file = tmp_path / "reports" / "wfo_out.json"
    in_file.write_text(json.dumps(candles), encoding="utf-8")

    rc = bt_mod.main(
        [
            "--input",
            str(in_file),
            "--interval",
            "5m",
            "--wfo",
            "2",
            "--embargo-bars",
            "3",
            "--objective",
            "sharpe",
            "--dsr-trials",
            "12",
            "--monte-carlo",
            "50",
            "--output",
            str(out_file),
        ]
    )
    assert rc == 0
    stdout_payload = json.loads(capsys.readouterr().out)
    file_payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert file_payload == stdout_payload
    assert file_payload["status"] == "ok"
    assert file_payload["embargo_ms"] == 3 * m5
    assert file_payload["dsr"]["num_trials"] == 12
    assert "validation_gate" in file_payload
    assert "passed" in file_payload["validation_gate"]

    # Invalid CLI arguments are rejected
    with pytest.raises(SystemExit):
        bt_mod.main(["--input", str(in_file), "--embargo-bars", "-1"])
    with pytest.raises(SystemExit):
        bt_mod.main(["--input", str(in_file), "--dsr-trials", "0"])


def test_w4_5_validation_gate_fails_closed_on_corrupt_types_overflow_and_non_finite() -> None:
    from strategy.validation import evaluate_validation_gate

    def _base() -> dict:
        return {
            "status": "ok",
            "embargo_ms": 300_000,
            "windows": [{"window": i + 1} for i in range(4)],
            "stitched_summary": {"total_trades": 35, "net_pnl": 14.2, "profit_factor": 1.45},
            "dsr": {"dsr_probability": 0.94},
        }

    # Valid integral/float representations still pass cleanly
    valid_alt = {
        "status": "ok",
        "embargo_ms": Decimal("300000"),
        "windows": [{"window": i + 1} for i in range(4)],
        "stitched_summary": {"total_trades": "35", "net_pnl": Decimal("14.2"), "profit_factor": Decimal("1.45")},
        "dsr": {"dsr_probability": Decimal("0.94")},
    }
    assert evaluate_validation_gate(valid_alt)["passed"] is True

    # 1. total_trades corrupt values fail closed even when min_trades == 0
    for bad_trades in (True, False, None, float("nan"), float("inf"), float("-inf"), Decimal("Infinity"), Decimal("NaN"), 35.5, Decimal("35.5"), "abc", "35.5"):
        wfo = _base()
        wfo["stitched_summary"]["total_trades"] = bad_trades
        gate = evaluate_validation_gate(wfo, min_trades=0)
        assert gate["passed"] is False, f"Expected fail for total_trades={bad_trades!r}"
        assert gate["checks"]["trades"] is False
        assert any("invalid" in r for r in gate["reasons"])

    # 2. embargo_ms corrupt or negative values fail closed even when require_embargo=False
    for bad_emb in (True, False, None, float("nan"), float("inf"), float("-inf"), Decimal("Infinity"), Decimal("NaN"), 10.5, Decimal("10.5"), "bad", -1):
        wfo = _base()
        wfo["embargo_ms"] = bad_emb
        gate = evaluate_validation_gate(wfo, require_embargo=False)
        assert gate["passed"] is False, f"Expected fail for embargo_ms={bad_emb!r}"
        assert gate["checks"]["embargo"] is False

    # embargo_ms == 0 or omitted still passes when require_embargo=False
    wfo_zero_emb = _base()
    wfo_zero_emb["embargo_ms"] = 0
    assert evaluate_validation_gate(wfo_zero_emb, require_embargo=False)["passed"] is True
    wfo_omitted_emb = _base()
    del wfo_omitted_emb["embargo_ms"]
    assert evaluate_validation_gate(wfo_omitted_emb, require_embargo=False)["passed"] is True

    # 3. net_pnl corrupt / overflow values fail closed even when min_net_pnl < 0
    for bad_float in (True, False, None, float("nan"), float("inf"), float("-inf"), "bad", 10**400):
        wfo = _base()
        wfo["stitched_summary"]["net_pnl"] = bad_float
        gate = evaluate_validation_gate(wfo, min_net_pnl=-100.0)
        assert gate["passed"] is False, f"Expected fail for net_pnl={bad_float!r}"
        assert gate["checks"]["net_pnl"] is False

        # 4. dsr_probability corrupt / overflow values fail closed even when min_dsr == 0.0
        wfo_dsr = _base()
        wfo_dsr["dsr"]["dsr_probability"] = bad_float
        gate_dsr = evaluate_validation_gate(wfo_dsr, min_dsr=0.0)
        assert gate_dsr["passed"] is False, f"Expected fail for dsr_probability={bad_float!r}"
        assert gate_dsr["checks"]["dsr"] is False

        # 5. profit_factor corrupt / overflow values (excluding None all-win special case) fail closed
        if bad_float is not None:
            wfo_pf = _base()
            wfo_pf["stitched_summary"]["profit_factor"] = bad_float
            gate_pf = evaluate_validation_gate(wfo_pf, min_pf=0.0)
            assert gate_pf["passed"] is False, f"Expected fail for profit_factor={bad_float!r}"
            assert gate_pf["checks"]["profit_factor"] is False

    # 6. profit_factor=None all-win rule: valid with real trades, fails closed with total_trades=True
    wfo_allwin_ok = _base()
    wfo_allwin_ok["stitched_summary"] = {"total_trades": 30, "net_pnl": 5.0, "profit_factor": None}
    assert evaluate_validation_gate(wfo_allwin_ok)["passed"] is True

    wfo_allwin_bad = _base()
    wfo_allwin_bad["stitched_summary"] = {"total_trades": True, "net_pnl": 5.0, "profit_factor": None}
    gate_allwin_bad = evaluate_validation_gate(wfo_allwin_bad, min_trades=0)
    assert gate_allwin_bad["passed"] is False
    assert gate_allwin_bad["checks"]["trades"] is False
    assert gate_allwin_bad["checks"]["profit_factor"] is False


