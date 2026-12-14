"""Tests for the historical backtest engine."""

from __future__ import annotations

from decimal import Decimal

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from scripts.backtest import run_backtest


def _make_candle(ts: int, close: str, volume: str = "100", high: str | None = None, low: str | None = None) -> dict:
    c = Decimal(close)
    return {
        "open_time": ts,
        "open": str(c),
        "high": high if high is not None else str(c),
        "low": low if low is not None else str(c),
        "close": str(c),
        "volume": volume,
    }


def test_backtest_deterministic_replay_and_fee_deduction() -> None:
    """Synthetic rising-then-falling candles produce deterministic trades with net_pnl < gross_pnl."""
    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=120,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
            chase_guard_pct=0.0,
            knife_guard_pct=0.0,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=3.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=1.0,
            symbol_cooldown_seconds=0,
        ),
    )

    # Rising-then-falling synthetic 1m candles (60_000 ms apart)
    prices = [
        "100.0",
        "100.5",
        "102.5",  # +2.5% over 100.0 within 120s -> triggers entry
        "104.0",  # rising
        "106.0",  # hits take_profit (+3% from 102.5 = 105.575)
        "105.0",
        "103.0",
        "101.0",
        "99.0",
    ]
    candles = [_make_candle(ts=1_700_000_000_000 + i * 60_000, close=p) for i, p in enumerate(prices)]

    result1 = run_backtest(candles, config, fee_rate=Decimal("0.001"))
    result2 = run_backtest(candles, config, fee_rate=Decimal("0.001"))

    assert result1 == result2
    for key in (
        "total_trades",
        "wins",
        "losses",
        "win_rate_pct",
        "gross_pnl",
        "net_pnl",
        "max_drawdown",
        "profit_factor",
    ):
        assert key in result1

    assert result1["total_trades"] >= 1
    assert result1["net_pnl"] < result1["gross_pnl"]


def test_backtest_15m_interval_produces_trades_and_equity_curve() -> None:
    """15m candles (900s > default 300s window) still trigger trades and populate equity_curve."""
    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=300,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
            chase_guard_pct=0.0,
            knife_guard_pct=0.0,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=3.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=1.0,
            symbol_cooldown_seconds=0,
        ),
    )

    prices = ["100.0", "100.5", "103.0", "107.0", "106.0"]
    interval_ms = 15 * 60 * 1000
    candles = [_make_candle(ts=1_700_000_000_000 + i * interval_ms, close=p) for i, p in enumerate(prices)]

    result = run_backtest(candles, config, fee_rate=Decimal("0.001"))

    assert result["total_trades"] >= 1
    assert "equity_curve" in result
    curve = result["equity_curve"]
    assert len(curve) >= 2
    assert curve[0]["equity"] == 0.0
    assert curve[-1]["equity"] == round(float(result["net_pnl"]), 4)
    assert all(isinstance(pt["time"], int) and isinstance(pt["equity"], float) for pt in curve)
    # Only winning trades -> profit_factor is None (JSON-safe)
    assert result["profit_factor"] is None


def test_backtest_intrabar_low_triggers_stop_loss() -> None:
    """Intrabar low below SL triggers stop_loss even when candle closes above SL."""
    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=120,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
            chase_guard_pct=0.0,
            knife_guard_pct=0.0,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=5.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    candles = [
        _make_candle(1_700_000_000_000, "100.0"),
        _make_candle(1_700_000_060_000, "102.5"),  # entry at 102.5, SL = 100.45
        _make_candle(1_700_000_120_000, "103.0", high="104.0", low="100.0"),  # low hits SL!
    ]
    result = run_backtest(candles, config, fee_rate=Decimal("0.001"))
    assert result["total_trades"] == 1
    assert result["trades"][0]["reason"] == "stop_loss"
    # Entry 102.5, SL=2% -> 100.45 (bar opened at 103.0 > 100.45 >= low 100.0 -> fills at exact SL trigger)
    assert result["trades"][0]["exit_price"] == 100.45



def test_backtest_closes_open_position_at_end_of_data():
    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=120,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
            chase_guard_pct=0.0,
            knife_guard_pct=0.0,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=10.0,
            stop_loss_pct=10.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    candles = [
        _make_candle(1_700_000_000_000, "100.0"),
        _make_candle(1_700_000_060_000, "102.5"),
        _make_candle(1_700_000_120_000, "101.0"),
    ]
    result = run_backtest(candles, config, fee_rate=Decimal("0.001"))
    assert result["total_trades"] == 1
    assert result["losses"] == 1
    assert result["trades"][0]["reason"] == "end_of_data"
    assert result["trades"][0]["exit_price"] == 101.0
    assert result["net_pnl"] < 0
    assert result["max_drawdown"] > 0


def test_backtest_precomputes_indicators_once_not_per_candle():
    from unittest.mock import patch

    import scripts.backtest as backtest_mod

    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=1.0,
            window_seconds=120,
            min_volume_multiplier=1.0,
            enable_mtf_regime=True,
            anti_chase_max_atr_dist=2.0,
            atr_expansion_min_ratio=1.1,
            chase_guard_pct=0.0,
            knife_guard_pct=0.0,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=5.0,
            stop_loss_pct=5.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    candles = [
        _make_candle(1_700_000_000_000 + i * 60_000, f"{100 + i * 0.2:.2f}")
        for i in range(80)
    ]

    with (
        patch("scripts.backtest.wilder_rsi", wraps=backtest_mod.wilder_rsi) as mock_rsi,
        patch("scripts.backtest.atr", wraps=backtest_mod.atr) as mock_atr,
        patch("scripts.backtest.ema", wraps=backtest_mod.ema) as mock_ema,
        patch("scripts.backtest.sma", wraps=backtest_mod.sma) as mock_sma,
    ):
        run_backtest(candles, config, fee_rate=Decimal("0.001"))

    assert mock_rsi.call_count == 1
    assert mock_atr.call_count == 1
    assert mock_ema.call_count == 2
    assert mock_sma.call_count == 1


def test_backtest_detail_resolves_tp_before_sl_and_sl_before_tp() -> None:
    """15m bar hitting both high>=TP and low<=SL resolves chronologically via 1m detail candles."""
    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=300,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=4.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    t0 = 1_700_000_000_000
    m15 = 15 * 60_000
    m1 = 60_000
    # Entry on bar 2 @ 103.0 -> TP = 107.12, SL = 100.94.
    # Bar 3 has both high=108.0 (>= TP) and low=100.0 (<= SL).
    main_candles = [
        _make_candle(t0 + 0 * m15, "100.0"),
        _make_candle(t0 + 1 * m15, "100.5"),
        _make_candle(t0 + 2 * m15, "103.0"),
        _make_candle(t0 + 3 * m15, "102.0", high="108.0", low="100.0"),
    ]

    # Without detail: pessimistic heuristic always triggers SL first.
    coarse = run_backtest(main_candles, config, fee_rate=Decimal("0"))
    assert coarse["trades"][0]["reason"] == "stop_loss"
    assert coarse["trades"][0]["exit_time"] == t0 + 3 * m15

    # Detail A: price pumps to 108.0 at minute 2 BEFORE dropping to 100.0 at minute 8 -> take_profit!
    detail_tp_first = [
        _make_candle(t0 + 3 * m15 + 1 * m1, "104.0", high="104.5", low="103.0"),
        _make_candle(t0 + 3 * m15 + 2 * m1, "107.5", high="108.0", low="104.0"),
        _make_candle(t0 + 3 * m15 + 8 * m1, "101.0", high="103.0", low="100.0"),
    ]
    res_tp = run_backtest(main_candles, config, fee_rate=Decimal("0"), detail_candles=detail_tp_first)
    assert res_tp["trades"][0]["reason"] == "take_profit"
    assert res_tp["trades"][0]["exit_price"] == 107.5  # open=107.5 gapped above TP=107.12, not wick 108.0
    assert res_tp["trades"][0]["exit_time"] == t0 + 3 * m15 + 2 * m1
    assert res_tp["detail_coverage_pct"] == 100.0

    # Detail B: price drops to 100.0 at minute 1 BEFORE pumping to 108.0 at minute 5 -> stop_loss!
    detail_sl_first = [
        _make_candle(t0 + 3 * m15 + 1 * m1, "100.5", high="102.0", low="100.0"),
        _make_candle(t0 + 3 * m15 + 5 * m1, "107.5", high="108.0", low="103.0"),
    ]
    res_sl = run_backtest(main_candles, config, fee_rate=Decimal("0"), detail_candles=detail_sl_first)
    assert res_sl["trades"][0]["reason"] == "stop_loss"
    assert res_sl["trades"][0]["exit_price"] == 100.5  # open=100.5 gapped below SL=100.94, not wick 100.0
    assert res_sl["trades"][0]["exit_time"] == t0 + 3 * m15 + 1 * m1


def test_backtest_detail_breakeven_progression_and_no_entry_bar_lookahead() -> None:
    """Sub-candles progressively ratchet breakeven SL, and entry bar's detail bars never cause look-ahead exit."""
    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=300,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=10.0,
            stop_loss_pct=5.0,
            trailing_stop_pct=0.0,
            breakeven_trigger_pct=2.0,
            breakeven_fee_buffer_pct=0.5,
            symbol_cooldown_seconds=0,
        ),
    )
    t0 = 1_700_000_000_000
    m15 = 15 * 60_000
    m1 = 60_000
    main_candles = [
        _make_candle(t0 + 0 * m15, "100.0"),
        _make_candle(t0 + 1 * m15, "100.0"),
        _make_candle(t0 + 2 * m15, "103.0"),  # Entry @ 103.0 (at close of bar 2), BE trigger=105.06, BE SL=103.515
        _make_candle(t0 + 3 * m15, "104.0", high="106.0", low="103.0"),
    ]
    detail = [
        # Crash inside entry bar 2 MUST NOT trigger exit because entry happens at bar 2's close
        _make_candle(t0 + 2 * m15 + 1 * m1, "90.0", high="103.0", low="90.0"),
        # Bar 3 minute 1: rises to 106.0 -> triggers breakeven ratchet (SL moves from 97.85 to 103.515)
        _make_candle(t0 + 3 * m15 + 1 * m1, "105.5", high="106.0", low="103.6"),
        # Bar 3 minute 4: dips to 103.2 (<= 103.515) -> exits via ratcheted stop_loss!
        _make_candle(t0 + 3 * m15 + 4 * m1, "104.0", high="105.0", low="103.2"),
    ]
    res = run_backtest(main_candles, config, fee_rate=Decimal("0"), detail_candles=detail)
    assert res["total_trades"] == 1
    assert res["trades"][0]["reason"] == "stop_loss"
    assert res["trades"][0]["exit_price"] == 103.515  # exact BE SL 103.0 * 1.005 = 103.515
    assert res["trades"][0]["exit_time"] == t0 + 3 * m15 + 4 * m1
    assert res["net_pnl"] > 0


def test_backtest_detail_gap_falls_back_and_cli_walk_forward(tmp_path, capsys) -> None:
    """Missing detail bars fall back to main candle, and CLI supports --detail-input + --walk-forward."""
    import json as _json
    from scripts.backtest import main as backtest_cli_main

    t0 = 1_700_000_000_000
    m15 = 15 * 60_000
    m1 = 60_000
    main_candles = [
        _make_candle(t0 + i * m15, p, high=h, low=l)
        for i, (p, h, l) in enumerate([
            ("100.0", "100.0", "100.0"),
            ("100.5", "100.5", "100.5"),
            ("103.0", "103.0", "103.0"),
            ("102.0", "103.0", "99.0"),  # Gap (no detail bars) -> fallback to main low=99.0 SL
            ("100.0", "100.0", "100.0"),
            ("103.0", "103.0", "103.0"),
            ("106.0", "107.0", "105.0"),
            ("106.0", "106.0", "106.0"),
        ])
    ]
    detail_candles = [
        _make_candle(t0 + 6 * m15 + 1 * m1, "107.0", high="107.0", low="105.0"),
    ]

    main_file = tmp_path / "main.json"
    detail_file = tmp_path / "detail.json"
    main_file.write_text(_json.dumps(main_candles), encoding="utf-8")
    detail_file.write_text(_json.dumps(detail_candles), encoding="utf-8")

    rc = backtest_cli_main([
        "--symbol", "BTCUSDT",
        "--config", "config/config.example.yaml",
        "--input", str(main_file),
        "--detail-input", str(detail_file),
        "--walk-forward", "2",
    ])
    assert rc == 0
    out = _json.loads(capsys.readouterr().out)
    assert len(out["walk_forward_windows"]) == 2


def test_backtest_trailing_activation_respected_on_close_probe() -> None:
    """Trailing stop must not fire on close probe before trailing_activation_pct is reached."""
    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=120,
            min_volume_multiplier=1.0,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=10.0,
            stop_loss_pct=5.0,
            trailing_stop_pct=1.0,
            trailing_activation_pct=4.0,  # trailing only activates at +4% (106.6)
            symbol_cooldown_seconds=0,
        ),
    )
    t0 = 1_700_000_000_000
    candles = [
        _make_candle(t0, "100.0"),
        _make_candle(t0 + 60_000, "102.5"),  # entry @ 102.5, activation=106.6
        # High reaches 105.0 (+2.4%, below +4% activation), closes at 103.5 (-1.4% off high).
        # With trailing_activation_pct properly forwarded on high & close probes, MUST NOT trailing-exit!
        _make_candle(t0 + 120_000, "103.5", high="105.0", low="103.0"),
    ]
    res = run_backtest(candles, config, fee_rate=Decimal("0"))
    assert res["total_trades"] == 1
    assert res["trades"][0]["reason"] == "end_of_data"


def test_backtest_respects_custom_mtf_ema_period_and_estimated_fee_rate() -> None:
    """run_backtest uses config.strategy.mtf_ema_period (not hardcoded 50) & estimated_fee_rate_pct."""
    config = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=120,
            min_volume_multiplier=1.0,
            enable_mtf_regime=True,
            mtf_ema_period=5,
            mtf_slope_bars=1,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=5.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            estimated_fee_rate_pct=0.05,
            symbol_cooldown_seconds=0,
        ),
    )
    t0 = 1_700_000_000_000
    # Only 12 bars: impossible if EMA50 were still hardcoded, succeeds with mtf_ema_period=5
    prices = [
        "100.0", "100.2", "100.4", "100.6", "100.8", "101.0",
        "101.2", "104.0",  # +2.77% over 120s window -> triggers MTF uptrend entry
        "109.5",           # hits +5% TP
        "109.0",
    ]
    candles = [_make_candle(t0 + i * 60_000, p) for i, p in enumerate(prices)]
    res = run_backtest(candles, config)  # fee_rate=None reads estimated_fee_rate_pct=0.05%
    assert res["total_trades"] == 1
    assert res["gross_pnl"] - res["net_pnl"] > Decimal("0")
    assert res["gross_pnl"] - res["net_pnl"] < Decimal("0.2")


def test_w3_3_window_clamp_metadata_and_no_silent_doubling() -> None:
    """5m bars with window_seconds=300 stay at 300s (not 600s); 15m bars clamp to 900s with metadata."""
    t0 = 1_700_000_000_000
    m5 = 300_000
    m15 = 900_000
    cfg = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=300,
            min_volume_multiplier=0.0,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=5.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    # Two consecutive +1.2% 5m steps (+2.41% over 10m, only +1.2% over 5m): MUST NOT fire under 300s window!
    candles_5m = [
        _make_candle(t0 + 0 * m5, "100.0"),
        _make_candle(t0 + 1 * m5, "101.2"),
        _make_candle(t0 + 2 * m5, "102.4144"),
        _make_candle(t0 + 3 * m5, "102.5"),
    ]
    res_5m = run_backtest(candles_5m, cfg, fee_rate=Decimal("0"))
    assert res_5m["window_clamped"] is False
    assert res_5m["effective_window_seconds"] == 300.0
    assert res_5m["total_trades"] == 0

    # 15m bars with window_seconds=300 clamps to 900s and reports window_clamped=True
    candles_15m = [
        _make_candle(t0 + 0 * m15, "100.0"),
        _make_candle(t0 + 1 * m15, "103.0"),
        _make_candle(t0 + 2 * m15, "109.0"),
    ]
    res_15m = run_backtest(candles_15m, cfg, fee_rate=Decimal("0"))
    assert res_15m["window_clamped"] is True
    assert res_15m["effective_window_seconds"] == 900.0
    assert res_15m["total_trades"] == 1


def test_w3_3_entry_bar_close_timestamp_and_exact_time_stop() -> None:
    """Entering at bar close stamps entry_time at close_time with exact 1-bar time_stop duration."""
    t0 = 1_700_000_000_000
    m5 = 300_000
    cfg = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=300,
            min_volume_multiplier=0.0,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=10.0,
            stop_loss_pct=5.0,
            trailing_stop_pct=0.0,
            time_stop_seconds=300,
            symbol_cooldown_seconds=0,
        ),
    )
    candles = [
        _make_candle(t0 + 0 * m5, "100.0"),
        _make_candle(t0 + 1 * m5, "103.0"),  # enters at bar 1 close = t0 + 2*m5 - 1
        _make_candle(t0 + 2 * m5, "103.5"),  # 300s elapsed at bar 2 close = t0 + 3*m5 - 1 -> time_stop!
        _make_candle(t0 + 3 * m5, "103.5"),
    ]
    res = run_backtest(candles, cfg, fee_rate=Decimal("0"))
    assert res["total_trades"] == 1
    tr = res["trades"][0]
    assert tr["reason"] == "time_stop"
    assert tr["entry_time"] == t0 + 2 * m5 - 1
    assert tr["exit_time"] == t0 + 3 * m5 - 1
    assert res["avg_hold_seconds"] == 300.0


def test_w3_3_chase_guard_24h_high_and_knife_guard_lookback_parity() -> None:
    """chase_guard uses trailing 24h bar highs (>=12h span); knife_guard uses knife_guard_lookback_bars."""
    t0 = 1_700_000_000_000
    h1 = 3_600_000

    # 1) Chase guard: 16 hourly bars -> at idx=14 prior closed bars [0..13] span 13h >= 12h.
    # Bar 1 had a 24h peak high of 120.0 (way outside 1-bar window_prices!).
    # Bars 2..13 sit flat at 115.0; bar 14 pumps 115 -> 119.5 (+3.9%, within 2% of 24h high 120.0)
    # -> blocked when allow_breakout=False!
    candles_chase = [_make_candle(t0 + i * h1, "115.0", high="115.5", low="114.5") for i in range(16)]
    candles_chase[1] = _make_candle(t0 + 1 * h1, "115.0", high="120.0", low="114.0")
    candles_chase[14] = _make_candle(t0 + 14 * h1, "119.5", high="119.8", low="115.0")
    candles_chase[15] = _make_candle(t0 + 15 * h1, "126.0", high="126.0", low="119.0")

    cfg_chase = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=3600,
            min_volume_multiplier=0.0,
            enable_mtf_regime=False,
            chase_guard_pct=2.0,
            chase_guard_allow_breakout=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=5.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    assert run_backtest(candles_chase, cfg_chase, fee_rate=Decimal("0"))["total_trades"] == 0

    # Breaking out ABOVE prior 24h high (121.0 >= 120.0) passes when allow_breakout=True
    candles_bo = list(candles_chase)
    candles_bo[14] = _make_candle(t0 + 14 * h1, "121.0", high="122.0", low="115.0")
    cfg_chase.strategy.chase_guard_allow_breakout = True
    assert run_backtest(candles_bo, cfg_chase, fee_rate=Decimal("0"))["total_trades"] == 1

    # Short span (<12h) fails closed matching live _compute_candle_high_24h
    assert run_backtest(candles_bo[:8], cfg_chase, fee_rate=Decimal("0"))["total_trades"] == 0

    # 2) Knife guard: peak high of 120 occurred 8 bars earlier (outside 5m window, inside lookback=20).
    # Dead-cat bounce 95 -> 100 (+5.26%) is -16.7% below 120 -> blocked by knife_guard_pct=10.0!
    m5 = 300_000
    candles_knife = [_make_candle(t0 + i * m5, "95.0", high="96.0", low="94.0") for i in range(15)]
    candles_knife[3] = _make_candle(t0 + 3 * m5, "95.0", high="120.0", low="94.0")
    candles_knife[12] = _make_candle(t0 + 12 * m5, "95.0", high="95.5", low="94.5")
    candles_knife[13] = _make_candle(t0 + 13 * m5, "100.0", high="100.5", low="95.0")
    candles_knife[14] = _make_candle(t0 + 14 * m5, "106.0", high="106.0", low="100.0")

    cfg_knife = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=300,
            min_volume_multiplier=0.0,
            enable_mtf_regime=False,
            knife_guard_pct=10.0,
            knife_guard_lookback_bars=20,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=5.0,
            stop_loss_pct=2.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    assert run_backtest(candles_knife, cfg_knife, fee_rate=Decimal("0"))["total_trades"] == 0
    # Shortening lookback to 5 excludes bar 3's high=120 -> bounce is now allowed!
    cfg_knife.strategy.knife_guard_lookback_bars = 5
    assert run_backtest(candles_knife, cfg_knife, fee_rate=Decimal("0"))["total_trades"] == 1


def test_w3_3_initial_capital_and_negative_equity_clamp() -> None:
    """initial_capital scales portfolio return/DD metrics and clamps depleted equity safely."""
    import math
    import pytest

    t0 = 1_700_000_000_000
    m5 = 300_000
    cfg = AppConfig(
        exchange=ExchangeConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
        strategy=StrategyConfig(
            gain_threshold_pct=2.0,
            window_seconds=300,
            min_volume_multiplier=0.0,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            take_profit_pct=10.0,
            stop_loss_pct=40.0,
            trailing_stop_pct=0.0,
            symbol_cooldown_seconds=0,
        ),
    )
    # 3 consecutive -40% stop losses (-40 USDT each = -120 USDT total > 100 USDT initial_capital)
    # Bar opens above SL so exact trigger fill hits exact -40% SL (no gap-down below SL).
    candles: list[dict] = []
    idx = 0
    for _ in range(3):
        candles.append(_make_candle(t0 + idx * m5, "100.0"))
        idx += 1
        candles.append(_make_candle(t0 + idx * m5, "103.0"))  # entry @ 103, SL = 61.8 (-40%)
        idx += 1
        candles.append(
            {
                "open_time": t0 + idx * m5,
                "open": "102.0",
                "high": "103.0",
                "low": "55.0",
                "close": "100.0",
                "volume": "100",
            }
        )  # low hits exact SL 61.8 (-40 USDT), closes back at 100.0 for next cycle
        idx += 1
    candles.append(_make_candle(t0 + idx * m5, "100.0"))

    res_small_cap = run_backtest(candles, cfg, fee_rate=Decimal("0"), initial_capital=100.0)
    res_large_cap = run_backtest(candles, cfg, fee_rate=Decimal("0"), initial_capital=1000.0)

    assert res_small_cap["total_trades"] == 3
    assert res_small_cap["equity_depleted"] is True
    assert float(res_small_cap["max_drawdown_pct"]) == pytest.approx(100.0)
    assert math.isfinite(res_small_cap["sharpe_ratio"])
    assert math.isfinite(res_small_cap["sortino_ratio"])
    assert res_small_cap["sharpe_ratio"] < 0.0  # No sign inversion!

    assert res_large_cap["equity_depleted"] is False
    assert float(res_large_cap["return_pct"]) == pytest.approx(-12.0, abs=0.1)
    assert float(res_large_cap["max_drawdown_pct"]) == pytest.approx(12.0, abs=0.1)

