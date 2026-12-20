"""Reproducible ML dataset builder backed by ``core.history_store.HistoricalKlineStore``.

Validates OHLCV quality, removes unclosed candles, tracks duplicates/gaps/invalid
rows, computes causal features + forward net-of-cost labels, and writes Parquet
(when pyarrow is available) or CSV alongside a JSON quality report.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import subprocess
import time
from typing import Any, Sequence

from core.history_store import HistoricalKlineStore, interval_to_ms
from ml.features import (
    LabelConfig,
    attach_btc_context,
    build_feature_frame,
    compute_labels,
    feature_schema_for,
    require_ml_libs,
)


@dataclass(frozen=True)
class CleanKlinesResult:
    df: Any
    raw_ohlc: dict[str, list[str]]
    stats: dict[str, Any]


def _git_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        sha = proc.stdout.strip()
        return sha if proc.returncode == 0 and sha else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _ms_to_iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).isoformat()


def _parse_positive_float(val: Any) -> float | None:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0.0:
        return None
    return num


def _parse_non_negative_float(val: Any) -> float | None:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0.0:
        return None
    return num


def _parse_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        if isinstance(val, float) and (not math.isfinite(val) or not val.is_integer()):
            return None
        return int(val)
    except (TypeError, ValueError):
        return None


def clean_klines(
    raw_candles: Sequence[dict[str, Any]],
    *,
    interval: str,
    as_of_ms: int,
) -> CleanKlinesResult:
    """Validate, deduplicate, filter unclosed candles, and sort chronologically."""
    _, pd = require_ml_libs()
    iv_ms = interval_to_ms(interval)

    raw_count = len(raw_candles)
    unclosed_dropped = 0
    invalid_dropped = 0
    by_open_time: dict[int, tuple[int, int, float, float, float, float, float, str, str, str, str]] = {}
    duplicate_count = 0

    for item in raw_candles:
        ot = _parse_int(item.get("open_time"))
        ct = _parse_int(item.get("close_time"))
        op_s = str(item.get("open", ""))
        hi_s = str(item.get("high", ""))
        lo_s = str(item.get("low", ""))
        cl_s = str(item.get("close", ""))
        vol_s = str(item.get("volume", ""))

        op = _parse_positive_float(op_s)
        hi = _parse_positive_float(hi_s)
        lo = _parse_positive_float(lo_s)
        cl = _parse_positive_float(cl_s)
        vol = _parse_non_negative_float(vol_s)

        if ot is None or ct is None or op is None or hi is None or lo is None or cl is None or vol is None:
            invalid_dropped += 1
            continue
        if ct < ot or hi < lo or hi < max(op, cl) or lo > min(op, cl):
            invalid_dropped += 1
            continue
        if ct > int(as_of_ms):
            unclosed_dropped += 1
            continue
        if ot in by_open_time:
            duplicate_count += 1
        by_open_time[ot] = (ot, ct, op, hi, lo, cl, vol, op_s, hi_s, lo_s, cl_s)

    sorted_rows = [by_open_time[ot] for ot in sorted(by_open_time)]
    gap_count = 0
    missing_bars_estimate = 0
    for prev, curr in zip(sorted_rows, sorted_rows[1:]):
        diff = curr[0] - prev[0]
        if diff > iv_ms:
            gap_count += 1
            missing_bars_estimate += max(0, (diff // iv_ms) - 1)

    df = pd.DataFrame(
        [r[:7] for r in sorted_rows],
        columns=["open_time", "close_time", "open", "high", "low", "close", "volume"],
    )
    raw_ohlc = {
        "open": [r[7] for r in sorted_rows],
        "high": [r[8] for r in sorted_rows],
        "low": [r[9] for r in sorted_rows],
        "close": [r[10] for r in sorted_rows],
    }
    stats = {
        "raw_rows": raw_count,
        "unclosed_dropped": unclosed_dropped,
        "invalid_rows_dropped": invalid_dropped,
        "duplicates_removed": duplicate_count,
        "clean_rows": len(sorted_rows),
        "gap_count": gap_count,
        "missing_bars_estimate": missing_bars_estimate,
        "min_open_time": _ms_to_iso(sorted_rows[0][0]) if sorted_rows else None,
        "max_close_time": _ms_to_iso(sorted_rows[-1][1]) if sorted_rows else None,
    }
    return CleanKlinesResult(df=df, raw_ohlc=raw_ohlc, stats=stats)


def build_symbol_dataset(
    raw_candles: Sequence[dict[str, Any]],
    *,
    symbol: str,
    timeframe: str,
    label_config: LabelConfig,
    as_of_ms: int,
    btc_feature_df: Any | None = None,
    include_btc_context: bool = False,
    drop_unlabeled: bool = True,
) -> tuple[Any, dict[str, Any], Any]:
    """Build features + labels for one symbol; returns ``(dataset_df, quality_stats, base_feature_df)``."""
    np, pd = require_ml_libs()
    iv_ms = interval_to_ms(timeframe)
    cleaned = clean_klines(raw_candles, interval=timeframe, as_of_ms=as_of_ms)
    base_feats = build_feature_frame(
        cleaned.df,
        symbol=symbol,
        timeframe=timeframe,
        raw_ohlc=cleaned.raw_ohlc,
    )
    schema_version, feature_names = feature_schema_for(include_btc_context=include_btc_context)
    if include_btc_context:
        ctx_source = btc_feature_df if btc_feature_df is not None else base_feats
        feats = attach_btc_context(base_feats, ctx_source, interval_ms=iv_ms)
    else:
        feats = base_feats

    labels_df, gap_invalidated = compute_labels(cleaned.df, label_config, interval_ms=iv_ms)
    combined = pd.concat([feats.reset_index(drop=True), labels_df.reset_index(drop=True)], axis=1)

    feat_finite_mask = np.ones(len(combined), dtype=bool)
    for col in feature_names:
        vals = combined[col].to_numpy(dtype=np.float64)
        feat_finite_mask &= np.isfinite(vals)
    warmup_or_nonfinite_dropped = int((~feat_finite_mask).sum())
    filtered = combined.loc[feat_finite_mask].reset_index(drop=True)

    unlabeled_dropped = 0
    if drop_unlabeled:
        labeled_mask = filtered["label"].notna()
        unlabeled_dropped = int((~labeled_mask).sum())
        filtered = filtered.loc[labeled_mask].reset_index(drop=True)

    class_counts: dict[str, int] = {}
    if len(filtered) > 0 and filtered["label"].notna().any():
        vc = filtered["label"].dropna().value_counts().sort_index()
        class_counts = {str(k): int(v) for k, v in vc.items()}

    stats = {
        **cleaned.stats,
        "feature_schema_version": schema_version,
        "gap_invalidated_labels": gap_invalidated,
        "warmup_or_nonfinite_dropped": warmup_or_nonfinite_dropped,
        "unlabeled_dropped": unlabeled_dropped,
        "final_rows": len(filtered),
        "class_counts": class_counts,
    }
    return filtered, stats, base_feats


def _canonical_dataset_sha256(df: Any) -> str:
    csv_bytes = df.to_csv(index=False, lineterminator="\n", float_format="%.12g").encode("utf-8")
    return hashlib.sha256(csv_bytes).hexdigest()


def build_dataset_from_store(
    store: HistoricalKlineStore,
    *,
    symbols: Sequence[str],
    timeframe: str,
    label_config: LabelConfig | None = None,
    include_btc_context: bool = False,
    start_ms: int | None = None,
    end_ms: int | None = None,
    as_of_ms: int | None = None,
    drop_unlabeled: bool = True,
) -> tuple[Any, dict[str, Any]]:
    """Load klines from ``HistoricalKlineStore`` and build a combined reproducible dataset."""
    _, pd = require_ml_libs()
    interval_to_ms(timeframe)
    cfg = label_config or LabelConfig()
    eff_as_of_ms = int(as_of_ms) if as_of_ms is not None else int(time.time() * 1000)
    norm_symbols = list(dict.fromkeys(s.strip().upper() for s in symbols if isinstance(s, str) and s.strip()))
    if not norm_symbols:
        raise ValueError("symbols must contain at least one non-empty symbol")

    schema_version, feature_names = feature_schema_for(include_btc_context=include_btc_context)
    btc_feature_df = None
    if include_btc_context:
        btc_raw = store.load_klines("BTCUSDT", timeframe, start_ms=start_ms, end_ms=end_ms)
        if not btc_raw:
            raise ValueError(f"BTCUSDT {timeframe} klines required when include_btc_context=True")
        btc_clean = clean_klines(btc_raw, interval=timeframe, as_of_ms=eff_as_of_ms)
        btc_feature_df = build_feature_frame(
            btc_clean.df,
            symbol="BTCUSDT",
            timeframe=timeframe,
            raw_ohlc=btc_clean.raw_ohlc,
        )

    frames: list[Any] = []
    per_symbol_stats: dict[str, dict[str, Any]] = {}
    total_class_counts: dict[str, int] = {}

    for sym in norm_symbols:
        raw = store.load_klines(sym, timeframe, start_ms=start_ms, end_ms=end_ms)
        df_sym, stats_sym, _ = build_symbol_dataset(
            raw,
            symbol=sym,
            timeframe=timeframe,
            label_config=cfg,
            as_of_ms=eff_as_of_ms,
            btc_feature_df=btc_feature_df,
            include_btc_context=include_btc_context,
            drop_unlabeled=drop_unlabeled,
        )
        per_symbol_stats[sym] = stats_sym
        for label_name, count in stats_sym["class_counts"].items():
            total_class_counts[label_name] = total_class_counts.get(label_name, 0) + count
        if len(df_sym) > 0:
            frames.append(df_sym)

    if frames:
        combined = pd.concat(frames, ignore_index=True)
        combined = combined.sort_values(["close_time", "symbol"], kind="mergesort").reset_index(drop=True)
    else:
        empty_df, _, _ = build_symbol_dataset(
            [],
            symbol=norm_symbols[0],
            timeframe=timeframe,
            label_config=cfg,
            as_of_ms=eff_as_of_ms,
            btc_feature_df=btc_feature_df,
            include_btc_context=include_btc_context,
            drop_unlabeled=drop_unlabeled,
        )
        combined = empty_df

    total_labeled = sum(total_class_counts.values())
    class_balance = {
        k: round(v / total_labeled, 6) for k, v in sorted(total_class_counts.items())
    } if total_labeled > 0 else {}

    report: dict[str, Any] = {
        "feature_schema_version": schema_version,
        "feature_names": list(feature_names),
        "timeframe": timeframe,
        "symbols": norm_symbols,
        "include_btc_context": bool(include_btc_context),
        "drop_unlabeled": bool(drop_unlabeled),
        "as_of_ms": eff_as_of_ms,
        "as_of_utc": _ms_to_iso(eff_as_of_ms),
        "start_ms": start_ms,
        "end_ms": end_ms,
        "label_config": cfg.to_dict(),
        "git_sha": _git_sha(),
        "total_rows": len(combined),
        "class_counts": dict(sorted(total_class_counts.items())),
        "class_balance": class_balance,
        "dataset_sha256": _canonical_dataset_sha256(combined),
        "per_symbol": per_symbol_stats,
    }
    return combined, report


def has_pyarrow() -> bool:
    return importlib.util.find_spec("pyarrow") is not None


def save_dataset(
    df: Any,
    report: dict[str, Any],
    output_path: str | Path,
    *,
    file_format: str = "auto",
) -> dict[str, Any]:
    """Write dataset (Parquet if available or CSV fallback) and sidecar ``.report.json``."""
    fmt = file_format.strip().lower()
    if fmt not in ("auto", "parquet", "csv"):
        raise ValueError(f"Unsupported format {file_format!r}; expected 'auto', 'parquet', or 'csv'")

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fallback_used = False

    if fmt == "parquet":
        if not has_pyarrow():
            raise RuntimeError("Parquet output requires pyarrow (not installed); use --format csv or auto")
        actual_fmt = "parquet"
    elif fmt == "auto":
        if has_pyarrow():
            actual_fmt = "parquet"
        else:
            actual_fmt = "csv"
            fallback_used = True
    else:
        actual_fmt = "csv"

    if actual_fmt == "parquet":
        data_path = target if target.suffix == ".parquet" else target.with_suffix(".parquet")
        df.to_parquet(data_path, index=False)
    else:
        data_path = target if target.suffix == ".csv" else target.with_suffix(".csv")
        df.to_csv(data_path, index=False, lineterminator="\n", float_format="%.12g")

    report_path = data_path.with_suffix(data_path.suffix + ".report.json")
    saved_report = {
        **report,
        "output_format": actual_fmt,
        "parquet_fallback_to_csv": fallback_used,
    }
    report_path.write_text(json.dumps(saved_report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "data_path": str(data_path),
        "report_path": str(report_path),
        "format": actual_fmt,
        "parquet_fallback_to_csv": fallback_used,
    }
