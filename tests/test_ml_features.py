"""WP2: causal feature engineering, indicator parity, leakage checks, and labels."""

from __future__ import annotations

from decimal import Decimal
import math

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")

from ml.features import (
    BTC_CONTEXT_FEATURE_NAMES,
    FEATURE_NAMES_BASE,
    FEATURE_NAMES_WITH_BTC,
    FEATURE_SCHEMA_VERSION_BASE,
    FEATURE_SCHEMA_VERSION_BTC,
    LabelConfig,
    attach_btc_context,
    build_feature_frame,
    compute_labels,
    row_to_feature_row,
)
from strategy.indicators import atr, ema, wilder_rsi

IV_MS = 900_000  # 15m
BASE_OT = 1_735_689_600_000  # 2025-01-01T00:00:00Z


def _synthetic_df(n: int = 120, *, base_price: float = 100.0, drift: float = 0.001, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    price = base_price
    for i in range(n):
        ot = BASE_OT + i * IV_MS
        ct = ot + IV_MS - 1
        step = drift + float(rng.normal(0.0, 0.008))
        op = price
        cl = max(0.5, op * (1.0 + step))
        hi = max(op, cl) * (1.0 + abs(float(rng.normal(0.0, 0.003))))
        lo = min(op, cl) * (1.0 - abs(float(rng.normal(0.0, 0.003))))
        vol = max(0.0, float(rng.uniform(10.0, 200.0)))
        rows.append(
            {
                "open_time": ot,
                "close_time": ct,
                "open": round(op, 6),
                "high": round(hi, 6),
                "low": round(lo, 6),
                "close": round(cl, 6),
                "volume": round(vol, 4),
            }
        )
        price = cl
    return pd.DataFrame(rows)


def test_indicator_parity_with_strategy_indicators():
    df = _synthetic_df(100)
    feats = build_feature_frame(df, symbol="BTCUSDT", timeframe="15m")

    highs = [Decimal(str(x)) for x in df["high"]]
    lows = [Decimal(str(x)) for x in df["low"]]
    closes = [Decimal(str(x)) for x in df["close"]]
    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)
    rsi14 = wilder_rsi(closes, 14)
    atr14 = atr(highs, lows, closes, 14)

    for idx in (63, 75, 99):
        c = float(closes[idx])
        e20 = float(ema20[idx - 19])
        e50 = float(ema50[idx - 49])
        assert feats.loc[idx, "close_to_ema20"] == pytest.approx((c - e20) / e20, rel=1e-12, abs=1e-12)
        assert feats.loc[idx, "close_to_ema50"] == pytest.approx((c - e50) / e50, rel=1e-12, abs=1e-12)
        assert feats.loc[idx, "ema20_minus_ema50"] == pytest.approx((e20 - e50) / c, rel=1e-12, abs=1e-12)
        assert feats.loc[idx, "rsi_14"] == pytest.approx(float(rsi14[idx - 14]), rel=1e-12, abs=1e-12)
        assert feats.loc[idx, "atr_14_pct"] == pytest.approx(float(atr14[idx - 14]) / c, rel=1e-12, abs=1e-12)


def test_no_lookahead_when_future_bars_change():
    df = _synthetic_df(120)
    cutoff = 85
    df_mut = df.copy()
    df_mut.loc[cutoff + 1 :, ["open", "high", "low", "close"]] *= 3.5
    df_mut.loc[cutoff + 1 :, "volume"] *= 10.0

    f1 = build_feature_frame(df, symbol="SOLUSDT", timeframe="15m")
    f2 = build_feature_frame(df_mut, symbol="SOLUSDT", timeframe="15m")
    for col in FEATURE_NAMES_BASE:
        np.testing.assert_array_equal(
            f1.loc[:cutoff, col].to_numpy(dtype=np.float64),
            f2.loc[:cutoff, col].to_numpy(dtype=np.float64),
        )


def test_btc_context_alignment_has_no_future_leak():
    alt = _synthetic_df(100, base_price=50.0, seed=11)
    btc = _synthetic_df(100, base_price=50000.0, seed=22)
    cutoff = 80
    btc_mut = btc.copy()
    btc_mut.loc[cutoff + 1 :, ["open", "high", "low", "close"]] *= 2.0

    alt_f = build_feature_frame(alt, symbol="SOLUSDT", timeframe="15m")
    btc_f1 = build_feature_frame(btc, symbol="BTCUSDT", timeframe="15m")
    btc_f2 = build_feature_frame(btc_mut, symbol="BTCUSDT", timeframe="15m")

    m1 = attach_btc_context(alt_f, btc_f1, interval_ms=IV_MS)
    m2 = attach_btc_context(alt_f, btc_f2, interval_ms=IV_MS)
    assert set(m1["feature_schema_version"]) == {FEATURE_SCHEMA_VERSION_BTC}
    for col in BTC_CONTEXT_FEATURE_NAMES:
        np.testing.assert_array_equal(
            m1.loc[:cutoff, col].to_numpy(dtype=np.float64),
            m2.loc[:cutoff, col].to_numpy(dtype=np.float64),
        )
    assert m1.loc[cutoff + 1, "btc_ret_1"] != m2.loc[cutoff + 1, "btc_ret_1"]


def test_labels_exact_math_binary_and_gap_invalidation():
    closes = [100.0, 100.0, 101.0, 99.0, 100.4, 100.0]
    rows = [
        {
            "open_time": BASE_OT + i * IV_MS,
            "close_time": BASE_OT + (i + 1) * IV_MS - 1,
            "open": c,
            "high": c,
            "low": c,
            "close": c,
            "volume": 10.0,
        }
        for i, c in enumerate(closes)
    ]
    df = pd.DataFrame(rows)
    # horizon=2, RT cost = 2*10 + 2*5 + 0 = 30 bps, threshold = 20 bps
    cfg3 = LabelConfig(horizon_bars=2, fee_bps_per_side=10.0, slippage_bps_per_side=5.0, neutral_threshold_bps=20.0)
    lbl3, gap_cnt = compute_labels(df, cfg3, interval_ms=IV_MS)
    assert gap_cnt == 0
    # i=0: 100 -> 101 (+100 bps gross, +70 bps net -> UP)
    assert lbl3.loc[0, "gross_forward_return_bps"] == pytest.approx(100.0)
    assert lbl3.loc[0, "net_forward_return_bps"] == pytest.approx(70.0)
    assert lbl3.loc[0, "label"] == "UP" and lbl3.loc[0, "label_id"] == 2
    # i=1: 100 -> 99 (-100 bps gross, -130 bps net -> DOWN)
    assert lbl3.loc[1, "label"] == "DOWN" and lbl3.loc[1, "label_id"] == 0
    # i=2: 101 -> 100.4 (-59.4059 bps gross, -89.4059 net -> DOWN)
    assert lbl3.loc[2, "label"] == "DOWN"
    # i=3: 99 -> 100 (+101.0101 gross, +71.0101 net -> UP)
    assert lbl3.loc[3, "label"] == "UP"
    # Last H=2 rows must be null
    assert pd.isna(lbl3.loc[4, "label"]) and pd.isna(lbl3.loc[5, "label"])

    # NEUTRAL boundary check: gross = +40 bps, net = +10 bps (inside [-20, 20])
    df_neu = df.copy()
    df_neu.loc[2, "close"] = 100.4
    lbl_n, _ = compute_labels(df_neu, cfg3, interval_ms=IV_MS)
    assert lbl_n.loc[0, "net_forward_return_bps"] == pytest.approx(10.0)
    assert lbl_n.loc[0, "label"] == "NEUTRAL" and lbl_n.loc[0, "label_id"] == 1

    # Binary mode
    cfg_bin = LabelConfig(horizon_bars=2, fee_bps_per_side=10.0, slippage_bps_per_side=5.0, neutral_threshold_bps=20.0, label_mode="binary")
    lbl_b, _ = compute_labels(df_neu, cfg_bin, interval_ms=IV_MS)
    assert lbl_b.loc[0, "label"] == "NOT_UP" and lbl_b.loc[0, "label_id"] == 0
    assert lbl_b.loc[3, "label"] == "UP" and lbl_b.loc[3, "label_id"] == 1

    # Gap inside [t, t+H] invalidates label
    df_gap = df.copy()
    df_gap.loc[3:, "open_time"] += IV_MS
    df_gap.loc[3:, "close_time"] += IV_MS
    lbl_g, gap_cnt_g = compute_labels(df_gap, cfg3, interval_ms=IV_MS)
    assert gap_cnt_g == 2  # i=1 (1->3) and i=2 (2->4) cross the missing bar
    assert lbl_g.loc[0, "label"] == "UP"
    assert pd.isna(lbl_g.loc[1, "label"]) and pd.isna(lbl_g.loc[2, "label"])
    assert lbl_g.loc[3, "label"] == "UP"


@pytest.mark.parametrize(
    "gross_bps,expected_three_class,expected_id,expected_binary",
    [
        (0.0, "NEUTRAL", 1, "NOT_UP"),
        (5.0, "NEUTRAL", 1, "NOT_UP"),
        (-35.0, "NEUTRAL", 1, "NOT_UP"),
        (-50.0, "NEUTRAL", 1, "NOT_UP"),
        (50.0, "NEUTRAL", 1, "NOT_UP"),
        (-55.0, "DOWN", 0, "NOT_UP"),
        (55.0, "UP", 2, "UP"),
    ],
)
def test_three_class_label_symmetry_around_zero_gross_return(
    gross_bps: float,
    expected_three_class: str,
    expected_id: int,
    expected_binary: str,
):
    # horizon=1, cost_bps=30, thr_bps=20 -> symmetric three_class band is [-50, +50] bps gross
    p0 = 100.0
    p1 = p0 * (1.0 + gross_bps / 10_000.0)
    df = pd.DataFrame(
        [
            {
                "open_time": BASE_OT,
                "close_time": BASE_OT + IV_MS - 1,
                "open": p0,
                "high": max(p0, p1),
                "low": min(p0, p1),
                "close": p0,
                "volume": 10.0,
            },
            {
                "open_time": BASE_OT + IV_MS,
                "close_time": BASE_OT + 2 * IV_MS - 1,
                "open": p1,
                "high": max(p0, p1),
                "low": min(p0, p1),
                "close": p1,
                "volume": 10.0,
            },
        ]
    )
    cfg3 = LabelConfig(
        horizon_bars=1,
        fee_bps_per_side=10.0,
        slippage_bps_per_side=5.0,
        neutral_threshold_bps=20.0,
        label_mode="three_class",
    )
    lbl3, gap_cnt = compute_labels(df, cfg3, interval_ms=IV_MS)
    assert gap_cnt == 0
    assert lbl3.loc[0, "gross_forward_return_bps"] == pytest.approx(gross_bps, abs=1e-9)
    assert lbl3.loc[0, "net_forward_return_bps"] == pytest.approx(gross_bps - 30.0, abs=1e-9)
    assert lbl3.loc[0, "label"] == expected_three_class
    assert lbl3.loc[0, "label_id"] == expected_id

    cfg_bin = LabelConfig(
        horizon_bars=1,
        fee_bps_per_side=10.0,
        slippage_bps_per_side=5.0,
        neutral_threshold_bps=20.0,
        label_mode="binary",
    )
    lbl_b, _ = compute_labels(df, cfg_bin, interval_ms=IV_MS)
    assert lbl_b.loc[0, "net_forward_return_bps"] == pytest.approx(gross_bps - 30.0, abs=1e-9)
    assert lbl_b.loc[0, "label"] == expected_binary
    assert lbl_b.loc[0, "label_id"] == (1 if expected_binary == "UP" else 0)


def test_flat_zero_volume_candles_and_invalid_inputs():
    rows = [
        {
            "open_time": BASE_OT + i * IV_MS,
            "close_time": BASE_OT + (i + 1) * IV_MS - 1,
            "open": 10.0,
            "high": 10.0,
            "low": 10.0,
            "close": 10.0,
            "volume": 0.0,
        }
        for i in range(70)
    ]
    feats = build_feature_frame(pd.DataFrame(rows), symbol="XRPUSDT", timeframe="15m")
    assert feats.loc[69, "feature_schema_version"] == FEATURE_SCHEMA_VERSION_BASE
    assert feats.loc[69, "body_to_range"] == 0.0
    assert feats.loc[69, "close_location"] == 0.5
    assert feats.loc[69, "rel_volume_20"] == 1.0
    assert feats.loc[69, "regime_vol_ratio"] == 1.0
    for col in FEATURE_NAMES_BASE:
        assert math.isfinite(float(feats.loc[69, col])), col

    # Convert row into WP1 FeatureRow schema
    fr = row_to_feature_row(feats.loc[69].to_dict(), FEATURE_NAMES_BASE)
    assert fr.symbol == "XRPUSDT" and len(fr.values) == len(FEATURE_NAMES_BASE)

    bad = pd.DataFrame(rows[:5])
    bad.loc[2, "close"] = float("nan")
    with pytest.raises(ValueError, match="non-finite"):
        build_feature_frame(bad, symbol="XRPUSDT", timeframe="15m")

    with pytest.raises(ValueError):
        LabelConfig(horizon_bars=0)
    with pytest.raises(ValueError):
        LabelConfig(fee_bps_per_side=-1.0)
    with pytest.raises(ValueError):
        LabelConfig(label_mode="four_class")
