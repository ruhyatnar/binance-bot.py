"""Deterministic, causal MVP feature engineering and forward-return labels.

Reuses ``strategy.indicators`` (Decimal math) for EMA, Wilder RSI, and ATR,
converting to float64 only at the output feature boundary so definitions match
the live trading engine. NumPy/pandas are imported lazily so the core runtime
continues to start without ML dependencies installed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import math
from typing import Any, Mapping, Sequence

from ml.schemas import FeatureRow
from strategy.indicators import atr as indicator_atr
from strategy.indicators import ema as indicator_ema
from strategy.indicators import wilder_rsi as indicator_wilder_rsi

FEATURE_SCHEMA_VERSION_BASE = "v1"
FEATURE_SCHEMA_VERSION_BTC = "v1_btc"

FEATURE_NAMES_BASE: tuple[str, ...] = (
    # Returns
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "log_ret_1",
    "log_ret_3",
    "log_ret_6",
    "log_ret_12",
    # Trend (EMA20/EMA50 from strategy.indicators)
    "close_to_ema20",
    "close_to_ema50",
    "ema20_slope_3",
    "ema50_slope_3",
    "ema20_minus_ema50",
    # Momentum (Wilder RSI14 + MACD 12/26/9 via strategy.indicators.ema)
    "rsi_14",
    "macd_line_pct",
    "macd_signal_pct",
    "macd_hist_pct",
    # Volatility
    "atr_14_pct",
    "ret_std_12",
    # Volume
    "rel_volume_20",
    "rel_volume_median_20",
    "volume_log_change_1",
    "notional_vol_log_change_1",
    # Candle geometry
    "body_to_range",
    "close_location",
    "upper_wick_ratio",
    "lower_wick_ratio",
    # Regime (causal only)
    "regime_trend",
    "regime_vol_ratio",
)

BTC_CONTEXT_FEATURE_NAMES: tuple[str, ...] = (
    "btc_ret_1",
    "btc_ret_6",
    "btc_regime_trend",
)

FEATURE_NAMES_WITH_BTC: tuple[str, ...] = FEATURE_NAMES_BASE + BTC_CONTEXT_FEATURE_NAMES

METADATA_COLUMNS: tuple[str, ...] = (
    "symbol",
    "timeframe",
    "open_time",
    "close_time",
    "candle_close_time",
    "close",
    "feature_schema_version",
    "gross_forward_return_bps",
    "net_forward_return_bps",
    "label",
    "label_id",
    "label_end_time",
    "round_trip_cost_bps",
)

VALID_LABEL_MODES = ("three_class", "binary")
THREE_CLASS_LABEL_TO_ID = {"DOWN": 0, "NEUTRAL": 1, "UP": 2}
BINARY_LABEL_TO_ID = {"NOT_UP": 0, "UP": 1}


def require_ml_libs() -> tuple[Any, Any]:
    """Import numpy and pandas lazily with an actionable error message."""
    try:
        import numpy as np
        import pandas as pd
    except ImportError as exc:
        raise RuntimeError(
            "ML dependencies are not installed. Install them with: "
            "pip install -r requirements-ml.txt"
        ) from exc
    return np, pd


def feature_schema_for(*, include_btc_context: bool) -> tuple[str, tuple[str, ...]]:
    if include_btc_context:
        return FEATURE_SCHEMA_VERSION_BTC, FEATURE_NAMES_WITH_BTC
    return FEATURE_SCHEMA_VERSION_BASE, FEATURE_NAMES_BASE


@dataclass(frozen=True)
class LabelConfig:
    """Configurable forward-return net-of-cost label specification (ADR-0003)."""

    horizon_bars: int = 4
    fee_bps_per_side: float = 10.0
    slippage_bps_per_side: float = 5.0
    spread_bps: float = 0.0
    neutral_threshold_bps: float = 20.0
    label_mode: str = "three_class"

    def __post_init__(self) -> None:
        if isinstance(self.horizon_bars, bool) or not isinstance(self.horizon_bars, int) or self.horizon_bars < 1:
            raise ValueError(f"horizon_bars must be an integer >= 1, got {self.horizon_bars!r}")
        for name in ("fee_bps_per_side", "slippage_bps_per_side", "spread_bps", "neutral_threshold_bps"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0.0:
                raise ValueError(f"{name} must be a finite number >= 0, got {val!r}")
        if self.label_mode not in VALID_LABEL_MODES:
            raise ValueError(f"label_mode must be one of {VALID_LABEL_MODES}, got {self.label_mode!r}")

    @property
    def round_trip_cost_bps(self) -> float:
        return 2.0 * float(self.fee_bps_per_side) + 2.0 * float(self.slippage_bps_per_side) + float(self.spread_bps)

    @property
    def label_to_id(self) -> dict[str, int]:
        return dict(THREE_CLASS_LABEL_TO_ID if self.label_mode == "three_class" else BINARY_LABEL_TO_ID)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["round_trip_cost_bps"] = self.round_trip_cost_bps
        return out


def _to_decimal_list(values: Sequence[Any]) -> list[Decimal]:
    out: list[Decimal] = []
    for v in values:
        try:
            d = Decimal(str(v))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Non-decimal OHLCV value: {v!r}") from exc
        if not d.is_finite():
            raise ValueError(f"Non-finite OHLCV value: {v!r}")
        out.append(d)
    return out


def _align_indicator(values: Sequence[Decimal], start_idx: int, total_len: int, np: Any) -> Any:
    arr = np.full(total_len, np.nan, dtype=np.float64)
    for offset, val in enumerate(values):
        pos = start_idx + offset
        if pos < total_len:
            arr[pos] = float(val)
    return arr


def _safe_ratio(numer: Any, denom: Any, np: Any, *, zero_when_both_zero: float | None = None) -> Any:
    out = np.full_like(numer, np.nan, dtype=np.float64)
    valid = np.isfinite(numer) & np.isfinite(denom) & (denom != 0.0)
    out[valid] = numer[valid] / denom[valid]
    if zero_when_both_zero is not None:
        both_zero = np.isfinite(numer) & np.isfinite(denom) & (numer == 0.0) & (denom == 0.0)
        out[both_zero] = zero_when_both_zero
    return out


def build_feature_frame(
    candles_df: Any,
    *,
    symbol: str,
    timeframe: str,
    raw_ohlc: Mapping[str, Sequence[str]] | None = None,
) -> Any:
    """Compute base causal features for one cleaned, chronologically sorted symbol DataFrame.

    ``candles_df`` must already be sorted ascending by ``open_time``, deduplicated,
    and filtered to valid positive OHLC prices and non-negative volumes.
    """
    np, pd = require_ml_libs()
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    if not isinstance(timeframe, str) or not timeframe.strip():
        raise ValueError("timeframe must be a non-empty string")

    required_cols = {"open_time", "close_time", "open", "high", "low", "close", "volume"}
    missing = required_cols - set(candles_df.columns)
    if missing:
        raise ValueError(f"candles_df missing required columns: {sorted(missing)}")

    n = len(candles_df)
    if n == 0:
        cols = [
            "symbol",
            "timeframe",
            "open_time",
            "close_time",
            "candle_close_time",
            "close",
            "feature_schema_version",
        ]
        cols += list(FEATURE_NAMES_BASE)
        return pd.DataFrame(columns=cols)

    open_times = candles_df["open_time"].to_numpy(dtype=np.int64)
    close_times = candles_df["close_time"].to_numpy(dtype=np.int64)
    if n > 1 and np.any(np.diff(open_times) <= 0):
        raise ValueError("candles_df must be strictly increasing by open_time")

    opens = candles_df["open"].to_numpy(dtype=np.float64)
    highs = candles_df["high"].to_numpy(dtype=np.float64)
    lows = candles_df["low"].to_numpy(dtype=np.float64)
    closes = candles_df["close"].to_numpy(dtype=np.float64)
    volumes = candles_df["volume"].to_numpy(dtype=np.float64)

    if not (
        np.all(np.isfinite(opens))
        and np.all(np.isfinite(highs))
        and np.all(np.isfinite(lows))
        and np.all(np.isfinite(closes))
        and np.all(np.isfinite(volumes))
    ):
        raise ValueError("candles_df contains non-finite OHLCV values")
    if np.any(opens <= 0.0) or np.any(highs <= 0.0) or np.any(lows <= 0.0) or np.any(closes <= 0.0):
        raise ValueError("candles_df OHLC prices must be strictly positive")
    if np.any(volumes < 0.0):
        raise ValueError("candles_df volume must be non-negative")

    # Convert to Decimal for exact reuse of strategy.indicators (zero definition drift).
    src_highs = raw_ohlc["high"] if raw_ohlc and "high" in raw_ohlc else highs
    src_lows = raw_ohlc["low"] if raw_ohlc and "low" in raw_ohlc else lows
    src_closes = raw_ohlc["close"] if raw_ohlc and "close" in raw_ohlc else closes
    highs_dec = _to_decimal_list(src_highs)
    lows_dec = _to_decimal_list(src_lows)
    closes_dec = _to_decimal_list(src_closes)

    ema12_dec = indicator_ema(closes_dec, 12)
    ema20_dec = indicator_ema(closes_dec, 20)
    ema26_dec = indicator_ema(closes_dec, 26)
    ema50_dec = indicator_ema(closes_dec, 50)
    rsi14_dec = indicator_wilder_rsi(closes_dec, 14)
    atr14_dec = indicator_atr(highs_dec, lows_dec, closes_dec, 14)

    ema20 = _align_indicator(ema20_dec, 19, n, np)
    ema50 = _align_indicator(ema50_dec, 49, n, np)
    rsi14 = _align_indicator(rsi14_dec, 14, n, np)
    atr14 = _align_indicator(atr14_dec, 14, n, np)

    macd_line_arr = np.full(n, np.nan, dtype=np.float64)
    macd_signal_arr = np.full(n, np.nan, dtype=np.float64)
    macd_hist_arr = np.full(n, np.nan, dtype=np.float64)
    if ema26_dec:
        macd_line_dec = [ema12_dec[t - 11] - ema26_dec[t - 25] for t in range(25, n)]
        macd_line_arr = _align_indicator(macd_line_dec, 25, n, np)
        macd_signal_dec = indicator_ema(macd_line_dec, 9)
        if macd_signal_dec:
            macd_signal_arr = _align_indicator(macd_signal_dec, 33, n, np)
            macd_hist_arr = macd_line_arr - macd_signal_arr

    close_s = pd.Series(closes, dtype="float64")
    vol_s = pd.Series(volumes, dtype="float64")
    notional_s = pd.Series(closes * volumes, dtype="float64")

    data: dict[str, Any] = {
        "symbol": symbol.strip().upper(),
        "timeframe": timeframe.strip(),
        "open_time": open_times,
        "close_time": close_times,
        "candle_close_time": [
            datetime.fromtimestamp(int(ct) / 1000.0, tz=timezone.utc).isoformat() for ct in close_times
        ],
        "close": closes,
        "feature_schema_version": FEATURE_SCHEMA_VERSION_BASE,
    }

    for k in (1, 3, 6, 12):
        ratio = close_s / close_s.shift(k)
        data[f"ret_{k}"] = (ratio - 1.0).to_numpy(dtype=np.float64)
        data[f"log_ret_{k}"] = np.log(ratio.to_numpy(dtype=np.float64))

    ema20_s = pd.Series(ema20, dtype="float64")
    ema50_s = pd.Series(ema50, dtype="float64")
    ema20_slope_3 = (ema20_s / ema20_s.shift(3) - 1.0).to_numpy(dtype=np.float64)
    ema50_slope_3 = (ema50_s / ema50_s.shift(3) - 1.0).to_numpy(dtype=np.float64)

    data["close_to_ema20"] = _safe_ratio(closes - ema20, ema20, np)
    data["close_to_ema50"] = _safe_ratio(closes - ema50, ema50, np)
    data["ema20_slope_3"] = ema20_slope_3
    data["ema50_slope_3"] = ema50_slope_3
    data["ema20_minus_ema50"] = _safe_ratio(ema20 - ema50, closes, np)

    data["rsi_14"] = rsi14
    data["macd_line_pct"] = _safe_ratio(macd_line_arr, closes, np)
    data["macd_signal_pct"] = _safe_ratio(macd_signal_arr, closes, np)
    data["macd_hist_pct"] = _safe_ratio(macd_hist_arr, closes, np)

    atr_14_pct = _safe_ratio(atr14, closes, np)
    data["atr_14_pct"] = atr_14_pct
    ret_1_s = pd.Series(data["ret_1"], dtype="float64")
    data["ret_std_12"] = ret_1_s.rolling(12, min_periods=12).std(ddof=1).to_numpy(dtype=np.float64)

    vol_mean_20 = vol_s.rolling(20, min_periods=20).mean().to_numpy(dtype=np.float64)
    vol_med_20 = vol_s.rolling(20, min_periods=20).median().to_numpy(dtype=np.float64)
    data["rel_volume_20"] = _safe_ratio(volumes, vol_mean_20, np, zero_when_both_zero=1.0)
    data["rel_volume_median_20"] = _safe_ratio(volumes, vol_med_20, np, zero_when_both_zero=1.0)
    log_vol = np.log1p(vol_s)
    log_notional = np.log1p(notional_s)
    data["volume_log_change_1"] = (log_vol - log_vol.shift(1)).to_numpy(dtype=np.float64)
    data["notional_vol_log_change_1"] = (log_notional - log_notional.shift(1)).to_numpy(dtype=np.float64)

    rng = highs - lows
    flat = rng == 0.0
    body_to_range = np.where(flat, 0.0, (closes - opens) / np.where(flat, 1.0, rng))
    close_location = np.where(flat, 0.5, (closes - lows) / np.where(flat, 1.0, rng))
    upper_wick = np.where(flat, 0.0, (highs - np.maximum(opens, closes)) / np.where(flat, 1.0, rng))
    lower_wick = np.where(flat, 0.0, (np.minimum(opens, closes) - lows) / np.where(flat, 1.0, rng))
    data["body_to_range"] = body_to_range
    data["close_location"] = close_location
    data["upper_wick_ratio"] = upper_wick
    data["lower_wick_ratio"] = lower_wick

    regime_trend = np.full(n, np.nan, dtype=np.float64)
    regime_valid = np.isfinite(ema20) & np.isfinite(ema50) & np.isfinite(ema20_slope_3)
    regime_trend[regime_valid] = 0.0
    regime_trend[regime_valid & (ema20 > ema50) & (ema20_slope_3 > 0.0)] = 1.0
    regime_trend[regime_valid & (ema20 < ema50) & (ema20_slope_3 < 0.0)] = -1.0
    data["regime_trend"] = regime_trend

    atr_pct_s = pd.Series(atr_14_pct, dtype="float64")
    atr_pct_mean_50 = atr_pct_s.rolling(50, min_periods=50).mean().to_numpy(dtype=np.float64)
    data["regime_vol_ratio"] = _safe_ratio(atr_14_pct, atr_pct_mean_50, np, zero_when_both_zero=1.0)

    return pd.DataFrame(data)


def attach_btc_context(
    feature_df: Any,
    btc_feature_df: Any,
    *,
    interval_ms: int,
    max_staleness_bars: int = 2,
) -> Any:
    """Attach strictly causal BTC context features aligned backward on ``close_time``."""
    np, pd = require_ml_libs()
    if interval_ms <= 0:
        raise ValueError("interval_ms must be positive")
    if max_staleness_bars < 0:
        raise ValueError("max_staleness_bars must be >= 0")

    out = feature_df.copy()
    out["feature_schema_version"] = FEATURE_SCHEMA_VERSION_BTC
    if len(out) == 0:
        for col in BTC_CONTEXT_FEATURE_NAMES:
            out[col] = pd.Series(dtype="float64")
        return out

    btc_cols = btc_feature_df[["close_time", "ret_1", "ret_6", "regime_trend"]].copy()
    btc_cols = btc_cols.sort_values("close_time", kind="mergesort").rename(
        columns={
            "ret_1": "btc_ret_1",
            "ret_6": "btc_ret_6",
            "regime_trend": "btc_regime_trend",
        }
    )
    out = out.sort_values("close_time", kind="mergesort").reset_index(drop=True)
    merged = pd.merge_asof(
        out,
        btc_cols,
        on="close_time",
        direction="backward",
        tolerance=int(max_staleness_bars) * int(interval_ms),
    )
    for col in BTC_CONTEXT_FEATURE_NAMES:
        merged[col] = merged[col].astype(np.float64)
    return merged


def compute_labels(
    candles_df: Any,
    label_config: LabelConfig,
    *,
    interval_ms: int,
) -> tuple[Any, int]:
    """Compute forward return labels and net-of-cost forward returns for one symbol DataFrame.

    - ``three_class`` is symmetric around zero gross return with half-band
      ``band_bps = round_trip_cost_bps + neutral_threshold_bps``:
      ``UP`` (2) when ``g > band_bps`` (equivalently ``g - cost_bps > thr_bps``),
      ``DOWN`` (0) when ``g < -band_bps`` (equivalently ``g + cost_bps < -thr_bps``),
      and ``NEUTRAL`` (1) when ``-band_bps <= g <= band_bps``.
    - ``binary`` labels ``UP`` (1) when ``g - cost_bps > thr_bps`` else ``NOT_UP`` (0).
    - ``net_forward_return_bps`` is always ``g - round_trip_cost_bps`` for trading P&L.

    Returns ``(labels_df, gap_invalidated_count)``. Labels are set to null for the
    trailing ``horizon_bars`` rows and for any row where ``close_time[t+H] - close_time[t]``
    does not equal ``horizon_bars * interval_ms`` (missing bar inside label horizon).
    """
    np, pd = require_ml_libs()
    if interval_ms <= 0:
        raise ValueError("interval_ms must be positive")

    n = len(candles_df)
    h = label_config.horizon_bars
    cost_bps = label_config.round_trip_cost_bps
    thr_bps = float(label_config.neutral_threshold_bps)
    gross_band_bps = cost_bps + thr_bps

    gross_bps = np.full(n, np.nan, dtype=np.float64)
    net_bps = np.full(n, np.nan, dtype=np.float64)
    labels: list[str | None] = [None] * n
    label_ids = np.full(n, np.nan, dtype=np.float64)
    label_end_times: list[str | None] = [None] * n
    gap_invalidated = 0

    if n > h:
        closes = candles_df["close"].to_numpy(dtype=np.float64)
        close_times = candles_df["close_time"].to_numpy(dtype=np.int64)
        expected_span_ms = h * int(interval_ms)
        for i in range(n - h):
            if close_times[i + h] - close_times[i] != expected_span_ms:
                gap_invalidated += 1
                continue
            g = ((closes[i + h] - closes[i]) / closes[i]) * 10_000.0
            net = g - cost_bps
            if not (math.isfinite(g) and math.isfinite(net)):
                continue
            gross_bps[i] = g
            net_bps[i] = net
            label_end_times[i] = datetime.fromtimestamp(int(close_times[i + h]) / 1000.0, tz=timezone.utc).isoformat()
            if label_config.label_mode == "three_class":
                if g > gross_band_bps:
                    lbl = "UP"
                elif g < -gross_band_bps:
                    lbl = "DOWN"
                else:
                    lbl = "NEUTRAL"
                labels[i] = lbl
                label_ids[i] = float(THREE_CLASS_LABEL_TO_ID[lbl])
            else:
                # Binary mode: 1 (UP) iff net forward return strictly beats neutral_threshold_bps, else 0 (NOT_UP).
                lbl = "UP" if net > thr_bps else "NOT_UP"
                labels[i] = lbl
                label_ids[i] = float(BINARY_LABEL_TO_ID[lbl])

    out = pd.DataFrame(
        {
            "gross_forward_return_bps": gross_bps,
            "net_forward_return_bps": net_bps,
            "label": pd.Series(labels, dtype="object"),
            "label_id": pd.Series(label_ids, dtype="float64"),
            "label_end_time": pd.Series(label_end_times, dtype="object"),
            "round_trip_cost_bps": np.full(n, cost_bps, dtype=np.float64),
        }
    )
    return out, gap_invalidated


def row_to_feature_row(row: Mapping[str, Any], feature_names: Sequence[str]) -> FeatureRow:
    """Convert one dataset row mapping into a validated WP1 ``FeatureRow`` contract."""
    raw_ts = row["candle_close_time"]
    if isinstance(raw_ts, datetime):
        ts = raw_ts
    else:
        text = str(raw_ts).strip()
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        ts = datetime.fromisoformat(text)
    names = tuple(feature_names)
    values = tuple(float(row[name]) for name in names)
    return FeatureRow(
        symbol=str(row["symbol"]),
        timeframe=str(row["timeframe"]),
        candle_close_time=ts,
        feature_schema_version=str(row["feature_schema_version"]),
        feature_names=names,
        values=values,
    )
