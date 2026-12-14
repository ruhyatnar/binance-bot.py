from decimal import Decimal

from strategy.indicators import atr, ema, sma, wilder_rsi
from strategy.filters import (
    check_anti_chase_ema_atr,
    check_atr_expansion,
    check_bar_gap,
    check_candle_quality,
    check_chase_guard,
    check_fee_to_target,
    check_knife_guard,
    check_mtf_regime,
)
from strategy.scanner import VolatilityDetector
from core.config import StrategyConfig


def test_wilder_rsi_monotonic_up_is_100():
    closes = [Decimal(str(100 + i)) for i in range(20)]
    rsis = wilder_rsi(closes, period=14)
    assert len(rsis) > 0
    assert rsis[-1] == Decimal("100")


def test_mtf_regime_rejects_downtrend_without_lookahead():
    # Completed closes trending down: 200 down to 140
    completed_closes = [Decimal(str(200 - i)) for i in range(60)]
    ok, reason = check_mtf_regime(completed_closes, ema_period=50, slope_bars=2)
    assert ok is False
    assert "mtf" in reason.lower() or "regime" in reason.lower() or "downtrend" in reason.lower()


def test_chase_guard_blocks_entry_too_close_to_24h_high():
    # Current price is 99.5, 24h high is 100.0 -> 0.5% below high, max_near_high_pct=1.0% -> blocked
    ok, reason = check_chase_guard(
        current_price=Decimal("99.5"),
        high_24h=Decimal("100.0"),
        max_near_high_pct=Decimal("1.0"),
    )
    assert ok is False
    assert "chase" in reason.lower()


def test_knife_guard_blocks_falling_knife():
    # Recent high is 100.0, current price is 90.0 -> 10% drop, max_drop_pct=5.0% -> blocked
    ok, reason = check_knife_guard(
        current_price=Decimal("90.0"),
        recent_high=Decimal("100.0"),
        max_drop_pct=Decimal("5.0"),
    )
    assert ok is False
    assert "knife" in reason.lower()


def test_sma_pure_decimal():
    values = [Decimal("10"), Decimal("20"), Decimal("30"), Decimal("40")]
    assert sma(values, 2) == [Decimal("15"), Decimal("25"), Decimal("35")]
    assert sma(values, 5) == []


def test_anti_chase_ema_atr():
    ok, _ = check_anti_chase_ema_atr(Decimal("103"), Decimal("100"), Decimal("2"), Decimal("2.0"))
    assert ok is True
    ok, reason = check_anti_chase_ema_atr(Decimal("105"), Decimal("100"), Decimal("2"), Decimal("2.0"))
    assert ok is False
    assert "anti_chase_ema_atr" in reason


def test_candle_quality():
    # Strong bullish candle: open=100, high=110, low=100, close=109 -> close_strength=0.9, body_ratio=0.9
    ok, _ = check_candle_quality(Decimal("100"), Decimal("110"), Decimal("100"), Decimal("109"))
    assert ok is True
    # Weak close near low
    ok, reason = check_candle_quality(Decimal("100"), Decimal("110"), Decimal("100"), Decimal("102"))
    assert ok is False
    assert "close_strength" in reason


def test_atr_expansion():
    atrs = [Decimal("1.0")] * 50 + [Decimal("1.5")]
    ok, _ = check_atr_expansion(atrs, sma_period=50, min_ratio=Decimal("1.2"))
    assert ok is True
    atrs_low = [Decimal("2.0")] * 50 + [Decimal("1.0")]
    ok, reason = check_atr_expansion(atrs_low, sma_period=50, min_ratio=Decimal("1.0"))
    assert ok is False
    assert "atr_expansion" in reason


def test_bar_gap():
    ok, _ = check_bar_gap(1000.0, 1060.0, timeframe_seconds=60.0, max_gap_multiplier=1.5)
    assert ok is True
    ok, reason = check_bar_gap(1000.0, 1100.0, timeframe_seconds=60.0, max_gap_multiplier=1.5)
    assert ok is False
    assert "bar_gap" in reason


def test_fee_to_target():
    # 0.2% fee / 1.0% target = 20% <= 25%
    ok, _ = check_fee_to_target(Decimal("1.0"), Decimal("0.2"), Decimal("25"))
    assert ok is True
    # 0.3% fee / 1.0% target = 30% > 25%
    ok, reason = check_fee_to_target(Decimal("1.0"), Decimal("0.3"), Decimal("25"))
    assert ok is False
    assert "fee_to_target" in reason


def test_scanner_checks_diagnostics():
    cfg = StrategyConfig(
        window_seconds=60,
        gain_threshold_pct=1.0,
        min_volume_multiplier=1.5,
        max_spread_pct=0.5,
    )
    detector = VolatilityDetector(cfg)

    # Invalid book
    triggered, metrics = detector.evaluate("BTCUSDT", 0.0, 100.0, 10.0, 5.0, timestamp=1000.0)
    assert triggered is False
    assert metrics["reason"] == "invalid_book"
    assert metrics["checks"] == [{"label": "order_book", "ok": False, "detail": "invalid_book"}]

    # First sample sets oldest_price=100.0, gain=0% -> fails gain check
    triggered, metrics = detector.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1001.0)
    assert triggered is False
    assert metrics["reason"] == "gain_below_threshold"
    assert [c["label"] for c in metrics["checks"]] == ["spread", "volume", "gain"]
    assert metrics["checks"][0]["ok"] is True
    assert metrics["checks"][1]["ok"] is True
    assert metrics["checks"][2]["ok"] is False

    # Second sample: +2% gain -> triggered
    triggered, metrics = detector.evaluate("BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1002.0)
    assert triggered is True
    assert metrics["reason"] == "signal_triggered"
    assert all(c["ok"] is True for c in metrics["checks"])


def test_scanner_skips_out_of_order_timestamps():
    cfg = StrategyConfig(
        window_seconds=60,
        gain_threshold_pct=1.0,
        min_volume_multiplier=1.5,
        max_spread_pct=0.5,
    )
    detector = VolatilityDetector(cfg)

    detector.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0)
    detector.evaluate("BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1005.0)

    # Out-of-order sample (1002.0 < 1005.0) must be rejected immediately without firing a stale signal
    triggered, metrics = detector.evaluate("BTCUSDT", 109.9, 110.1, 10.0, 5.0, timestamp=1002.0)
    assert triggered is False
    assert metrics["reason"] == "out_of_order_tick"
    samples = list(detector._samples["BTCUSDT"])
    assert [ts for ts, _ in samples] == [1000.0, 1005.0]
    assert metrics["sample_count"] == 2
    assert metrics["oldest_price"] == 100.0

    # Advancing past 1000.0 + 60 prunes 1000.0 cleanly, keeping 1005.0 and 1062.0
    detector.evaluate("BTCUSDT", 102.9, 103.1, 10.0, 5.0, timestamp=1062.0)
    samples = list(detector._samples["BTCUSDT"])
    assert [ts for ts, _ in samples] == [1005.0, 1062.0]


def test_scanner_caches_mtf_regime_per_symbol(monkeypatch):
    from strategy import scanner as scanner_mod

    call_count = 0
    real_check = scanner_mod.check_mtf_regime

    def counting_check(completed_closes, ema_period=50, slope_bars=2):
        nonlocal call_count
        call_count += 1
        return real_check(completed_closes, ema_period=ema_period, slope_bars=slope_bars)

    monkeypatch.setattr(scanner_mod, "check_mtf_regime", counting_check)

    cfg = StrategyConfig(
        window_seconds=60,
        gain_threshold_pct=1.0,
        min_volume_multiplier=1.5,
        max_spread_pct=0.5,
        enable_mtf_regime=True,
    )
    detector = VolatilityDetector(cfg)
    uptrend_closes = [Decimal(str(100 + i)) for i in range(60)]

    # Seed baseline sample so gain check passes on subsequent ticks
    detector.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0, completed_closes=uptrend_closes)
    assert call_count == 0  # failed gain check before MTF check

    # First pass through MTF check -> computes and caches
    triggered, metrics = detector.evaluate(
        "BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1001.0, completed_closes=uptrend_closes
    )
    assert triggered is True
    assert call_count == 1

    # Same completed_closes on next tick -> cache hit, no recomputation
    triggered, _ = detector.evaluate(
        "BTCUSDT", 102.4, 102.6, 10.0, 5.0, timestamp=1001.5, completed_closes=uptrend_closes
    )
    assert triggered is True
    assert call_count == 1

    # Different symbol with same closes -> separate cache entry, recomputes once
    detector.evaluate("ETHUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0, completed_closes=uptrend_closes)
    triggered, _ = detector.evaluate(
        "ETHUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1001.0, completed_closes=uptrend_closes
    )
    assert triggered is True
    assert call_count == 2

    # Updated completed_closes for BTCUSDT -> cache miss, recomputes
    updated_closes = uptrend_closes + [Decimal("160")]
    triggered, _ = detector.evaluate(
        "BTCUSDT", 102.9, 103.1, 10.0, 5.0, timestamp=1060.0, completed_closes=updated_closes
    )
    assert triggered is True
    assert call_count == 3


def test_atr_wilder_exact_values_and_validation():
    import pytest

    # Insufficient data returns empty
    assert atr([Decimal("10"), Decimal("11")], [Decimal("9"), Decimal("10")], [Decimal("9.5"), Decimal("10.5")], period=2) == []

    # Mismatched lengths or non-positive period raise ValueError
    with pytest.raises(ValueError):
        atr([Decimal("10")], [Decimal("9"), Decimal("8")], [Decimal("9")], period=1)
    with pytest.raises(ValueError):
        atr([Decimal("10")], [Decimal("9")], [Decimal("9")], period=0)

    # Known series with period=2:
    # i=0: H=10, L=8, C=9
    # i=1: H=12, L=9, C=11 -> TR1 = max(3, |12-9|=3, |9-9|=0) = 3
    # i=2: H=13, L=10, C=12 -> TR2 = max(3, |13-11|=2, |10-11|=1) = 3
    #   ATR[0] = (3 + 3) / 2 = 3
    # i=3: H=16, L=11, C=15 -> TR3 = max(5, |16-12|=4, |11-12|=1) = 5
    #   ATR[1] = (3 * 1 + 5) / 2 = 4
    highs = [Decimal("10"), Decimal("12"), Decimal("13"), Decimal("16")]
    lows = [Decimal("8"), Decimal("9"), Decimal("10"), Decimal("11")]
    closes = [Decimal("9"), Decimal("11"), Decimal("12"), Decimal("15")]
    assert atr(highs, lows, closes, period=2) == [Decimal("3"), Decimal("4")]


def test_wilder_rsi_mixed_series_exact():
    # Period=2, closes=[10, 12, 11, 13]
    # deltas: +2 (g=2,l=0), -1 (g=0,l=1), +2 (g=2,l=0)
    # seed: avg_g = 1, avg_l = 0.5 -> RS=2 -> RSI = 100 - 100/3
    # next: avg_g = (1*1 + 2)/2 = 1.5, avg_l = (0.5*1 + 0)/2 = 0.25 -> RS=6 -> RSI = 100 - 100/7
    rsis = wilder_rsi([Decimal("10"), Decimal("12"), Decimal("11"), Decimal("13")], period=2)
    assert len(rsis) == 2
    assert rsis[0] == Decimal("100") - (Decimal("100") / Decimal("3"))
    assert rsis[1] == Decimal("100") - (Decimal("100") / Decimal("7"))


def _make_candles(count: int, step: float = 0.1, base_ts: int = 1000, interval_sec: int = 60) -> list[dict]:
    candles = []
    for i in range(count):
        open_p = 100.0 + i * step
        close_p = open_p + 0.9
        candles.append({
            "time": base_ts + i * interval_sec,
            "open": open_p,
            "high": open_p + 1.0,
            "low": open_p,
            "close": close_p,
            "volume": 10.0,
        })
    return candles


def test_scanner_wired_filters_fee_bar_gap_candle_quality_and_rsi():
    cfg = StrategyConfig(
        window_seconds=60,
        gain_threshold_pct=1.0,
        min_volume_multiplier=1.5,
        max_spread_pct=0.5,
        kline_interval="1m",
        max_fee_to_target_pct=25.0,
        max_bar_gap_multiplier=1.5,
        candle_min_close_strength=0.5,
        candle_min_body_ratio=0.4,
        max_rsi=80.0,
    )
    detector = VolatilityDetector(cfg)
    candles = _make_candles(20)

    # Seed baseline sample
    detector.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0)

    # 1. Fee-to-target rejection (0.5 / 1.0 = 50% > 25%)
    triggered, metrics = detector.evaluate(
        "BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1001.0,
        candles=candles, target_profit_pct=Decimal("1.0"), round_trip_fee_pct=Decimal("0.5"),
    )
    assert triggered is False
    assert "fee_to_target" in metrics["reason"]
    assert metrics["checks"][-1]["label"] == "fee_to_target"
    assert metrics["checks"][-1]["ok"] is False

    # 2. Bar gap rejection (last candle gap = 120s > 1.5 * 60s)
    gapped_candles = _make_candles(20)
    gapped_candles[-1]["time"] = gapped_candles[-2]["time"] + 120
    triggered, metrics = detector.evaluate(
        "BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1002.0,
        candles=gapped_candles, target_profit_pct=Decimal("2.0"), round_trip_fee_pct=Decimal("0.2"),
    )
    assert triggered is False
    assert "bar_gap" in metrics["reason"]
    assert metrics["checks"][-1]["label"] == "bar_gap"

    # 3. Candle quality rejection (weak close near low on last closed candle)
    weak_candles = _make_candles(20)
    weak_candles[-2]["close"] = weak_candles[-2]["open"] + 0.1  # close_strength = 0.1 < 0.5
    triggered, metrics = detector.evaluate(
        "BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1003.0,
        candles=weak_candles, target_profit_pct=Decimal("2.0"), round_trip_fee_pct=Decimal("0.2"),
    )
    assert triggered is False
    assert "candle_quality" in metrics["reason"]
    assert metrics["checks"][-1]["label"] == "candle_quality"

    # 4. RSI overbought rejection (strictly rising closes -> RSI = 100 > 80)
    triggered, metrics = detector.evaluate(
        "BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1004.0,
        candles=candles, target_profit_pct=Decimal("2.0"), round_trip_fee_pct=Decimal("0.2"),
    )
    assert triggered is False
    assert "rsi_overbought" in metrics["reason"]
    assert metrics["checks"][-1]["label"] == "rsi"
    assert metrics["checks"][-1]["ok"] is False


def test_scanner_wired_anti_chase_ema_atr_and_atr_expansion():
    # Build 70 candles so ATR(14) + SMA(50) has enough history
    candles = []
    for i in range(70):
        # Alternating small up/down so RSI stays moderate (~50-60)
        base = 100.0 + (0.2 if i % 2 == 0 else -0.1)
        rng = 1.0 if i < 68 else 3.0  # last closed bar (i=68) expands ATR
        candles.append({
            "time": 1000 + i * 60,
            "open": base,
            "high": base + rng,
            "low": base,
            "close": base + rng * 0.8,
            "volume": 10.0,
        })

    cfg = StrategyConfig(
        window_seconds=60,
        gain_threshold_pct=1.0,
        min_volume_multiplier=1.5,
        max_spread_pct=0.5,
        anti_chase_max_atr_dist=2.0,
        atr_expansion_min_ratio=1.05,
    )
    detector = VolatilityDetector(cfg)
    detector.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0)

    # Price 101.5 is close to EMA (~100.8) with ATR > 1 -> passes both anti_chase and atr_expansion
    triggered, metrics = detector.evaluate(
        "BTCUSDT", 101.4, 101.6, 10.0, 5.0, timestamp=1001.0, candles=candles
    )
    assert triggered is True
    labels = [c["label"] for c in metrics["checks"]]
    assert "anti_chase_ema_atr" in labels
    assert "atr_expansion" in labels

    # Price 120.0 is far above EMA -> rejected by anti_chase_ema_atr
    triggered, metrics = detector.evaluate(
        "BTCUSDT", 119.9, 120.1, 10.0, 5.0, timestamp=1002.0, candles=candles
    )
    assert triggered is False
    assert "anti_chase_ema_atr" in metrics["reason"]


def test_candle_quality_rejects_bearish_candle():
    ok, reason = check_candle_quality(Decimal("108"), Decimal("110"), Decimal("100"), Decimal("106"))
    assert ok is False
    assert "bearish" in reason


def test_bar_gap_rejects_non_positive_gap():
    ok, reason = check_bar_gap(1000.0, 1000.0, timeframe_seconds=60.0, max_gap_multiplier=1.5)
    assert ok is False
    assert "non-positive" in reason
    ok, reason = check_bar_gap(1000.0, 990.0, timeframe_seconds=60.0, max_gap_multiplier=1.5)
    assert ok is False
    assert "non-positive" in reason


def test_scanner_entry_guards_fail_closed_when_history_insufficient():
    for kwargs, expected_label in [
        ({"anti_chase_max_atr_dist": 2.0}, "anti_chase_ema_atr"),
        ({"atr_expansion_min_ratio": 1.1}, "atr_expansion"),
        ({"max_rsi": 75.0}, "rsi"),
    ]:
        cfg = StrategyConfig(
            window_seconds=60,
            gain_threshold_pct=1.0,
            min_volume_multiplier=1.5,
            max_spread_pct=0.5,
            **kwargs,
        )
        detector = VolatilityDetector(cfg)
        detector.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0)
        triggered, metrics = detector.evaluate(
            "BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1001.0, candles=[]
        )
        assert triggered is False
        assert metrics["checks"][-1]["label"] == expected_label
        assert metrics["checks"][-1]["ok"] is False


def test_scanner_applies_symbol_overrides_and_custom_indicator_periods():
    cfg = StrategyConfig(
        window_seconds=60,
        gain_threshold_pct=3.0,
        min_volume_multiplier=1.0,
        max_spread_pct=0.5,
        rsi_period=3,
        max_rsi=90.0,
        symbol_overrides={
            "BTCUSDT": {"gain_threshold_pct": 1.0, "rsi_period": 2, "max_rsi": 100.0},
        },
    )
    detector = VolatilityDetector(cfg)
    candles_short = _make_candles(4)  # Too short for RSI(14), sufficient for RSI(2)

    detector.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0)
    detector.evaluate("ETHUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0)

    # +1.5% move triggers BTCUSDT due to override (threshold 1.0, rsi_period 2, max_rsi 100)
    trig_btc, met_btc = detector.evaluate(
        "BTCUSDT", 101.4, 101.6, 10.0, 5.0, timestamp=1001.0, candles=candles_short
    )
    assert trig_btc is True, met_btc

    # ETHUSDT still enforces base gain_threshold_pct=3.0 -> blocked
    trig_eth, met_eth = detector.evaluate(
        "ETHUSDT", 101.4, 101.6, 10.0, 5.0, timestamp=1001.0, candles=candles_short
    )
    assert trig_eth is False
    assert met_eth["reason"] == "gain_below_threshold"


def test_scanner_rsi_does_not_fallback_to_htf_closes_and_populates_regime() -> None:
    # 1) max_rsi MUST fail closed when primary candles are absent even if HTF completed_closes are supplied
    cfg_rsi = StrategyConfig(
        window_seconds=60,
        gain_threshold_pct=1.0,
        min_volume_multiplier=1.0,
        max_spread_pct=0.5,
        max_rsi=80.0,
        rsi_period=14,
        enable_mtf_regime=True,
        mtf_ema_period=5,
        mtf_slope_bars=1,
    )
    det_rsi = VolatilityDetector(cfg_rsi)
    htf_uptrend = [Decimal(str(100 + i)) for i in range(30)]
    det_rsi.evaluate("BTCUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0, completed_closes=htf_uptrend)
    trig, met = det_rsi.evaluate(
        "BTCUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1001.0, completed_closes=htf_uptrend, candles=None
    )
    assert trig is False
    assert met["reason"] == "rsi: insufficient history"
    assert met["regime"] == "mtf_uptrend"
    assert met["mtf_regime"] == "mtf_uptrend"

    # 2) MTF downtrend sets regime="mtf_downtrend"
    htf_downtrend = [Decimal(str(200 - i)) for i in range(30)]
    trig_dn, met_dn = det_rsi.evaluate(
        "BTCUSDT", 102.9, 103.1, 10.0, 5.0, timestamp=1002.0, completed_closes=htf_downtrend, candles=None
    )
    assert trig_dn is False
    assert met_dn["regime"] == "mtf_downtrend"
    assert met_dn["mtf_regime"] == "mtf_downtrend"

    # 3) MTF disabled sets regime="unfiltered"
    cfg_unfilt = StrategyConfig(
        window_seconds=60,
        gain_threshold_pct=1.0,
        min_volume_multiplier=1.0,
        max_spread_pct=0.5,
        enable_mtf_regime=False,
    )
    det_unfilt = VolatilityDetector(cfg_unfilt)
    det_unfilt.evaluate("ETHUSDT", 99.9, 100.1, 10.0, 5.0, timestamp=1000.0)
    trig_u, met_u = det_unfilt.evaluate("ETHUSDT", 101.9, 102.1, 10.0, 5.0, timestamp=1001.0)
    assert trig_u is True
    assert met_u["regime"] == "unfiltered"
    assert met_u["mtf_regime"] == "unfiltered"
