"""Offline temporal ML training, calibration, evaluation, and artifact persistence (WP3).

Never activates models automatically, never modifies config/risk/order paths,
and never uses random splits on time-series data. Reuses
``strategy.validation`` for DSR, Monte Carlo bootstrap, and the frozen
promotion gate, plus ``ml.schemas.ModelMetadata`` for artifact metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import platform
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence

from core.history_store import interval_to_ms
from ml.features import BINARY_LABEL_TO_ID, THREE_CLASS_LABEL_TO_ID, require_ml_libs
from ml.schemas import ModelMetadata
from strategy.validation import (
    deflated_sharpe_ratio,
    evaluate_validation_gate,
    monte_carlo_bootstrap,
)

MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SUPPORTED_MODELS = ("logreg", "hist_gb", "lightgbm")
VALID_CLASS_WEIGHTS = (None, "balanced")


def _normalize_class_weight(class_weight: str | None) -> str | None:
    if class_weight is None:
        return None
    if isinstance(class_weight, str):
        norm = class_weight.strip().lower()
        if norm == "none":
            return None
        if norm == "balanced":
            return "balanced"
    raise ValueError(f"Unsupported class_weight {class_weight!r}; expected None or 'balanced'")


def _require_train_libs() -> dict[str, Any]:
    np, pd = require_ml_libs()
    try:
        import joblib
        from sklearn.ensemble import HistGradientBoostingClassifier
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import accuracy_score, average_precision_score, f1_score, log_loss, roc_auc_score
        from sklearn.pipeline import Pipeline
        from sklearn.preprocessing import StandardScaler
    except ImportError as exc:
        raise RuntimeError(
            "ML training dependencies are missing. Install them with: "
            "pip install -r requirements-ml.txt"
        ) from exc
    return {
        "np": np,
        "pd": pd,
        "joblib": joblib,
        "HistGradientBoostingClassifier": HistGradientBoostingClassifier,
        "LogisticRegression": LogisticRegression,
        "accuracy_score": accuracy_score,
        "f1_score": f1_score,
        "roc_auc_score": roc_auc_score,
        "average_precision_score": average_precision_score,
        "log_loss": log_loss,
        "Pipeline": Pipeline,
        "StandardScaler": StandardScaler,
    }


class LogitCalibratedModel:
    """Chronological post-hoc calibrator fitted strictly on log-probabilities of a frozen base model."""

    def __init__(self, base_estimator: Any, calibrator: Any, classes: Any) -> None:
        self.base_estimator = base_estimator
        self.calibrator = calibrator
        self.classes_ = classes

    def predict_proba(self, X: Any) -> Any:
        import numpy as np

        raw = np.asarray(self.base_estimator.predict_proba(X), dtype=np.float64)
        feats = np.log(np.clip(raw, 1e-6, 1.0 - 1e-6))
        return self.calibrator.predict_proba(feats)


def _dependency_versions() -> dict[str, str]:
    versions = {"python": platform.python_version()}
    for mod_name in ("numpy", "pandas", "scipy", "sklearn", "lightgbm", "joblib"):
        try:
            mod = __import__(mod_name)
            versions[mod_name] = str(getattr(mod, "__version__", "unknown"))
        except ImportError:
            continue
    return versions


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


def _validate_safe_id(name: str, value: str) -> str:
    if not isinstance(value, str) or ".." in value or not MODEL_ID_RE.fullmatch(value):
        raise ValueError(f"{name} must match {MODEL_ID_RE.pattern!r} without '..'")
    return value


def _iso_to_ms(value: Any) -> int:
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must be timezone-aware UTC: {value!r}")
    return int(round(dt.timestamp() * 1000.0))


def _ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).isoformat()


def _label_end_ms_series(df: Any, np: Any) -> Any:
    return np.asarray([_iso_to_ms(v) for v in df["label_end_time"]], dtype=np.int64)


@dataclass(frozen=True)
class WalkForwardFold:
    fold: int
    train_idx: Any
    val_idx: Any
    train_start_ms: int
    train_end_ms: int
    val_start_ms: int
    val_end_ms: int
    embargo_ms: int
    purged_rows: int


@dataclass(frozen=True)
class TemporalSplit:
    dev_idx: Any
    holdout_idx: Any
    holdout_start_ms: int
    holdout_end_ms: int
    embargo_ms: int
    folds: tuple[WalkForwardFold, ...]
    holdout_purged_rows: int


def make_purged_temporal_split(
    df: Any,
    *,
    interval_ms: int,
    horizon_bars: int,
    n_folds: int = 4,
    holdout_ratio: float = 0.20,
    embargo_bars: int | None = None,
    min_train_rows: int = 40,
    min_val_rows: int = 10,
) -> TemporalSplit:
    """Create chronological dev/holdout + expanding walk-forward folds with purge & embargo.

    Every training row satisfies BOTH:
    - ``close_time <= val_start_ms - embargo_ms``
    - ``label_end_time < val_start_ms``
    so neither features nor forward-label horizons overlap validation or holdout.
    """
    np, _ = require_ml_libs()
    if interval_ms <= 0:
        raise ValueError("interval_ms must be positive")
    if horizon_bars < 1:
        raise ValueError("horizon_bars must be >= 1")
    if n_folds < 1:
        raise ValueError("n_folds must be >= 1")
    if not (0.0 < holdout_ratio < 0.5):
        raise ValueError("holdout_ratio must be in (0, 0.5)")
    if len(df) == 0:
        raise ValueError("Cannot split an empty dataset")

    eff_embargo_bars = max(int(horizon_bars), int(embargo_bars) if embargo_bars is not None else int(horizon_bars))
    embargo_ms = eff_embargo_bars * int(interval_ms)

    close_times = df["close_time"].to_numpy(dtype=np.int64)
    label_end_ms = _label_end_ms_series(df, np)
    unique_ts = np.sort(np.unique(close_times))
    n_ts = len(unique_ts)
    holdout_ts_count = max(1, int(math.floor(n_ts * float(holdout_ratio))))
    dev_ts_end = n_ts - holdout_ts_count
    if dev_ts_end <= n_folds:
        raise ValueError(f"Not enough unique timestamps ({n_ts}) for holdout + {n_folds} folds")

    holdout_start_ms = int(unique_ts[dev_ts_end])
    holdout_end_ms = int(unique_ts[-1])
    holdout_idx = np.flatnonzero(close_times >= holdout_start_ms)

    raw_dev_mask = close_times < holdout_start_ms
    dev_mask = (close_times <= holdout_start_ms - embargo_ms) & (label_end_ms < holdout_start_ms)
    dev_idx = np.flatnonzero(dev_mask)
    holdout_purged_rows = int((raw_dev_mask & ~dev_mask).sum())

    if len(dev_idx) < min_train_rows + min_val_rows:
        raise ValueError(
            f"Not enough development rows ({len(dev_idx)}) after purge/embargo "
            f"(need >= {min_train_rows + min_val_rows})"
        )

    dev_unique_ts = np.sort(np.unique(close_times[dev_idx]))
    # Reserve first 1/(n_folds+1) or enough timestamps for initial training slice
    val_block_ts = max(1, len(dev_unique_ts) // (n_folds + 1))
    initial_train_ts = len(dev_unique_ts) - val_block_ts * n_folds
    if initial_train_ts < 1:
        raise ValueError("Not enough development timestamps for expanding walk-forward folds")

    folds: list[WalkForwardFold] = []
    for k in range(n_folds):
        vs_i = initial_train_ts + k * val_block_ts
        ve_i = len(dev_unique_ts) - 1 if k == n_folds - 1 else vs_i + val_block_ts - 1
        val_start_ms = int(dev_unique_ts[vs_i])
        val_end_ms = int(dev_unique_ts[ve_i])

        val_idx = dev_idx[(close_times[dev_idx] >= val_start_ms) & (close_times[dev_idx] <= val_end_ms)]
        raw_tr_mask = close_times[dev_idx] < val_start_ms
        tr_mask = (
            (close_times[dev_idx] <= val_start_ms - embargo_ms)
            & (label_end_ms[dev_idx] < val_start_ms)
        )
        train_idx = dev_idx[tr_mask]
        purged = int((raw_tr_mask & ~tr_mask).sum())

        if len(train_idx) < min_train_rows or len(val_idx) < min_val_rows:
            raise ValueError(
                f"Fold {k} too small after purge/embargo (train={len(train_idx)}, val={len(val_idx)})"
            )
        folds.append(
            WalkForwardFold(
                fold=k,
                train_idx=train_idx,
                val_idx=val_idx,
                train_start_ms=int(close_times[train_idx].min()),
                train_end_ms=int(close_times[train_idx].max()),
                val_start_ms=val_start_ms,
                val_end_ms=val_end_ms,
                embargo_ms=embargo_ms,
                purged_rows=purged,
            )
        )

    return TemporalSplit(
        dev_idx=dev_idx,
        holdout_idx=holdout_idx,
        holdout_start_ms=holdout_start_ms,
        holdout_end_ms=holdout_end_ms,
        embargo_ms=embargo_ms,
        folds=tuple(folds),
        holdout_purged_rows=holdout_purged_rows,
    )


def build_estimator(
    model_name: str,
    *,
    seed: int = 42,
    class_weight: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Construct a reproducible baseline or LightGBM classifier with consistent class weighting."""
    libs = _require_train_libs()
    cw = _normalize_class_weight(class_weight)
    overrides = dict(params or {})
    if model_name == "logreg":
        eff = {"C": 1.0, "max_iter": 1000, "class_weight": cw, "random_state": seed, **overrides}
        est = libs["Pipeline"](
            [
                ("scaler", libs["StandardScaler"]()),
                ("clf", libs["LogisticRegression"](**eff)),
            ]
        )
        return est, eff
    if model_name == "hist_gb":
        eff = {
            "max_depth": 4,
            "learning_rate": 0.05,
            "max_iter": 200,
            "min_samples_leaf": 20,
            "class_weight": cw,
            "random_state": seed,
            **overrides,
        }
        return libs["HistGradientBoostingClassifier"](**eff), eff
    if model_name == "lightgbm":
        try:
            import lightgbm as lgb
        except ImportError as exc:
            raise RuntimeError("lightgbm is not installed; install requirements-ml.txt") from exc
        eff = {
            "n_estimators": 200,
            "learning_rate": 0.05,
            "num_leaves": 15,
            "min_child_samples": 20,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "class_weight": cw,
            "n_jobs": 1,
            "random_state": seed,
            "verbosity": -1,
            **overrides,
        }
        return lgb.LGBMClassifier(**eff), eff
    raise ValueError(f"Unsupported model {model_name!r}; expected one of {SUPPORTED_MODELS}")


def _fit_with_chronological_calibration(
    model_name: str,
    X_train: Any,
    y_train: Any,
    close_times: Any,
    label_end_ms: Any,
    *,
    embargo_ms: int,
    seed: int,
    calibrate: bool,
    n_classes: int,
    class_weight: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> tuple[Any, dict[str, Any], bool, str | None]:
    libs = _require_train_libs()
    np = libs["np"]

    base_est, eff_params = build_estimator(model_name, seed=seed, class_weight=class_weight, params=params)
    if not calibrate:
        base_est.fit(X_train, y_train)
        return base_est, eff_params, False, "disabled"

    unique_ts = np.sort(np.unique(close_times))
    if len(unique_ts) < 10:
        base_est.fit(X_train, y_train)
        return base_est, eff_params, False, "insufficient_timestamps_for_calibration"

    cal_start_idx = max(1, int(math.floor(len(unique_ts) * 0.8)))
    cal_start_ms = int(unique_ts[cal_start_idx])
    cal_mask = close_times >= cal_start_ms
    fit_mask = (close_times <= cal_start_ms - embargo_ms) & (label_end_ms < cal_start_ms)

    y_fit = y_train[fit_mask]
    y_cal = y_train[cal_mask]
    if len(y_fit) < 20 or len(y_cal) < 10:
        base_est.fit(X_train, y_train)
        return base_est, eff_params, False, "insufficient_rows_after_calibration_purge"
    if len(np.unique(y_fit)) < n_classes or len(np.unique(y_cal)) < n_classes:
        base_est.fit(X_train, y_train)
        return base_est, eff_params, False, "missing_class_in_calibration_split"

    base_est.fit(X_train[fit_mask], y_fit)
    raw_cal = np.asarray(base_est.predict_proba(X_train[cal_mask]), dtype=np.float64)
    cal_feats = np.log(np.clip(raw_cal, 1e-6, 1.0 - 1e-6))
    cal_lr = libs["LogisticRegression"](C=1.0, max_iter=1000, random_state=seed)
    cal_lr.fit(cal_feats, y_cal)
    cal_est = LogitCalibratedModel(base_est, cal_lr, cal_lr.classes_)
    return cal_est, eff_params, True, None


def _predict_aligned_proba(model: Any, X: Any, *, n_classes: int, np: Any) -> Any:
    raw = np.asarray(model.predict_proba(X), dtype=np.float64)
    classes = np.asarray(getattr(model, "classes_", list(range(raw.shape[1]))), dtype=np.int64)
    aligned = np.zeros((len(X), n_classes), dtype=np.float64)
    for col_idx, cls_id in enumerate(classes):
        if 0 <= int(cls_id) < n_classes:
            aligned[:, int(cls_id)] = raw[:, col_idx]
    row_sums = aligned.sum(axis=1, keepdims=True)
    bad = ~np.isfinite(row_sums[:, 0]) | (row_sums[:, 0] <= 0.0)
    if np.any(bad):
        raise ValueError("Model emitted non-finite or zero-sum probabilities")
    return aligned / row_sums


def _expected_calibration_error(y_true_bin: Any, probs: Any, np: Any, *, n_bins: int = 10) -> float:
    if len(y_true_bin) == 0:
        return 0.0
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    n = float(len(y_true_bin))
    for i in range(n_bins):
        lo, hi = bins[i], bins[i + 1]
        mask = (probs >= lo) & (probs <= hi if i == n_bins - 1 else probs < hi)
        cnt = int(mask.sum())
        if cnt == 0:
            continue
        acc = float(y_true_bin[mask].mean())
        conf = float(probs[mask].mean())
        ece += (cnt / n) * abs(acc - conf)
    return float(ece)


def compute_classification_metrics(
    y_true: Any,
    proba: Any,
    *,
    label_mode: str,
) -> dict[str, float | None]:
    """Log-loss, Brier, ECE, ROC-AUC and PR-AUC (UP vs rest), accuracy, macro-F1."""
    libs = _require_train_libs()
    np = libs["np"]
    y = np.asarray(y_true, dtype=np.int64)
    p = np.asarray(proba, dtype=np.float64)
    n_classes = 3 if label_mode == "three_class" else 2
    up_id = THREE_CLASS_LABEL_TO_ID["UP"] if label_mode == "three_class" else BINARY_LABEL_TO_ID["UP"]
    if len(y) == 0:
        return {
            "log_loss": 0.0, "brier_up": 0.0, "brier_macro": 0.0, "ece_up": 0.0,
            "accuracy": 0.0, "macro_f1": 0.0, "roc_auc_up": None, "pr_auc_up": None,
        }

    p_clip = np.clip(p, 1e-12, 1.0 - 1e-12)
    p_clip = p_clip / p_clip.sum(axis=1, keepdims=True)
    y_pred = p_clip.argmax(axis=1)
    ll = float(libs["log_loss"](y, p_clip, labels=list(range(n_classes))))
    one_hot = np.eye(n_classes, dtype=np.float64)[y]
    brier_macro = float(np.mean(np.sum((p_clip - one_hot) ** 2, axis=1)))
    y_up = (y == up_id).astype(np.float64)
    p_up = p_clip[:, up_id]
    brier_up = float(np.mean((p_up - y_up) ** 2))
    ece_up = _expected_calibration_error(y_up, p_up, np)
    both_classes = 0.0 < y_up.mean() < 1.0  # AUC is undefined on a single class
    return {
        "log_loss": round(ll, 6),
        "brier_up": round(brier_up, 6),
        "brier_macro": round(brier_macro, 6),
        "ece_up": round(ece_up, 6),
        "roc_auc_up": round(float(libs["roc_auc_score"](y_up, p_up)), 6) if both_classes else None,
        "pr_auc_up": round(float(libs["average_precision_score"](y_up, p_up)), 6) if both_classes else None,
        "accuracy": round(float(libs["accuracy_score"](y, y_pred)), 6),
        "macro_f1": round(float(libs["f1_score"](y, y_pred, average="macro", zero_division=0)), 6),
    }


def _summarize_trades(trade_returns_bps: Sequence[float], *, initial_capital: float = 100.0) -> dict[str, Any]:
    clean = [float(r) for r in trade_returns_bps if math.isfinite(float(r))]
    n = len(clean)
    if n == 0:
        return {
            "total_trades": 0,
            "win_rate": 0.0,
            "net_pnl": 0.0,
            "mean_return_bps": 0.0,
            "profit_factor": 0.0,
            "max_drawdown_pct": 0.0,
            "trade_returns": [],
            "trade_pnls": [],
        }

    trade_rets = [r / 10_000.0 for r in clean]
    trade_pnls = [initial_capital * r for r in trade_rets]
    wins = [p for p in trade_pnls if p > 0.0]
    losses = [abs(p) for p in trade_pnls if p < 0.0]
    win_rate = len(wins) / n
    net_pnl = sum(trade_pnls)
    pf: float | None
    if losses:
        pf = round(sum(wins) / sum(losses), 4)
    elif wins:
        pf = None  # Infinite profit factor; evaluate_validation_gate handles None with net_pnl > 0
    else:
        pf = 0.0

    equity = initial_capital
    peak = initial_capital
    max_dd = 0.0
    for pnl in trade_pnls:
        equity += pnl
        peak = max(peak, equity)
        if peak > 0.0:
            max_dd = max(max_dd, (peak - equity) / peak * 100.0)

    return {
        "total_trades": n,
        "win_rate": round(win_rate, 4),
        "net_pnl": round(net_pnl, 4),
        "mean_return_bps": round(sum(clean) / n, 4),
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd, 4),
        "trade_returns": trade_rets,
        "trade_pnls": trade_pnls,
    }


def _simulate_trade_records(
    df: Any,
    proba: Any,
    *,
    label_mode: str,
    min_prob_up: float = 0.60,
    min_prob_margin: float = 0.10,
    extra_cost_bps: float = 0.0,
) -> list[tuple[int, float]]:
    """Return ``[(entry_row_pos, ret_bps), ...]`` for non-overlapping Spot long-only trades."""
    np, _ = require_ml_libs()
    if len(df) == 0:
        return []
    p = np.asarray(proba, dtype=np.float64)
    if label_mode == "three_class":
        p_up = p[:, THREE_CLASS_LABEL_TO_ID["UP"]]
        p_down = p[:, THREE_CLASS_LABEL_TO_ID["DOWN"]]
    else:
        p_up = p[:, BINARY_LABEL_TO_ID["UP"]]
        p_down = 1.0 - p_up

    order = np.argsort(df["open_time"].to_numpy(dtype=np.int64), kind="mergesort")
    symbols = df["symbol"].to_numpy()
    open_times = df["open_time"].to_numpy(dtype=np.int64)
    net_bps = df["net_forward_return_bps"].to_numpy(dtype=np.float64)
    end_ms = _label_end_ms_series(df, np)

    last_exit_by_sym: dict[str, int] = {}
    records: list[tuple[int, float]] = []
    for idx in order:
        i = int(idx)
        if not (p_up[i] >= min_prob_up and (p_up[i] - p_down[i]) >= min_prob_margin):
            continue
        sym = str(symbols[i])
        if open_times[i] < last_exit_by_sym.get(sym, -1):
            continue
        ret_bps = float(net_bps[i]) - float(extra_cost_bps)
        if not math.isfinite(ret_bps):
            continue
        records.append((i, ret_bps))
        last_exit_by_sym[sym] = int(end_ms[i])
    return records


def simulate_strategy_returns(
    df: Any,
    proba: Any,
    *,
    label_mode: str,
    min_prob_up: float = 0.60,
    min_prob_margin: float = 0.10,
    extra_cost_bps: float = 0.0,
    initial_capital: float = 100.0,
) -> dict[str, Any]:
    """Simulate non-overlapping Spot long-only candidate trades per symbol (net of costs)."""
    records = _simulate_trade_records(
        df,
        proba,
        label_mode=label_mode,
        min_prob_up=min_prob_up,
        min_prob_margin=min_prob_margin,
        extra_cost_bps=extra_cost_bps,
    )
    return _summarize_trades([ret_bps for _, ret_bps in records], initial_capital=initial_capital)


def simulate_buy_and_hold_benchmark(
    df: Any,
    *,
    extra_cost_bps: float = 0.0,
    initial_capital: float = 100.0,
) -> dict[str, Any]:
    """Single entry-to-exit equal-weight Spot Buy-and-Hold benchmark deducting round-trip cost once per symbol."""
    np, pd = require_ml_libs()
    empty_result: dict[str, Any] = {
        "total_trades": 0,
        "win_rate": 0.0,
        "net_pnl": 0.0,
        "portfolio_return_pct": 0.0,
        "mean_return_bps": 0.0,
        "profit_factor": 0.0,
        "max_drawdown_pct": 0.0,
        "per_symbol": {},
    }
    if df is None or len(df) == 0 or "symbol" not in df.columns:
        return empty_result

    sort_cols = [c for c in ("open_time", "close_time") if c in df.columns]
    ts_col = "close_time" if "close_time" in df.columns else ("open_time" if "open_time" in df.columns else None)

    sym_series_list: list[tuple[str, Any, Any, float]] = []
    for sym in sorted(set(str(s) for s in df["symbol"])):
        sub = df.loc[df["symbol"].astype(str) == sym]
        if sort_cols:
            sub = sub.sort_values(sort_cols, kind="mergesort")
        if ts_col is not None:
            raw_ts = sub[ts_col].to_numpy(dtype=np.int64)
            dedup_mask = ~pd.Series(raw_ts).duplicated(keep="last").to_numpy()
            sub = sub.loc[dedup_mask]
            raw_ts = raw_ts[dedup_mask]
        else:
            raw_ts = np.arange(len(sub), dtype=np.int64)

        if "close" in sub.columns:
            raw_closes = sub["close"].to_numpy(dtype=np.float64)
            valid = np.isfinite(raw_closes) & (raw_closes > 0.0)
            closes = raw_closes[valid]
            ts = raw_ts[valid]
        elif "ret_1" in sub.columns:
            raw_ret = sub["ret_1"].to_numpy(dtype=np.float64)
            valid = np.isfinite(raw_ret) & ((1.0 + raw_ret) > 0.0)
            rets = raw_ret[valid]
            ts = raw_ts[valid]
            if len(rets) >= 2:
                closes = np.empty(len(rets), dtype=np.float64)
                closes[0] = 1.0
                closes[1:] = np.cumprod(1.0 + rets[1:])
            else:
                closes = np.asarray([], dtype=np.float64)
        else:
            closes = np.asarray([], dtype=np.float64)
            ts = np.asarray([], dtype=np.int64)

        if len(closes) < 2:
            continue

        sym_cost_bps = 30.0
        if "round_trip_cost_bps" in sub.columns:
            rc = sub["round_trip_cost_bps"].to_numpy(dtype=np.float64)
            finite_rc = rc[np.isfinite(rc)]
            if len(finite_rc) > 0:
                sym_cost_bps = float(finite_rc[0])
        eff_cost_bps = sym_cost_bps + float(extra_cost_bps)
        sym_series_list.append((sym, ts, closes, eff_cost_bps))

    k = len(sym_series_list)
    if k == 0:
        return empty_result

    cap = float(initial_capital)
    alloc = cap / k
    all_ts = np.unique(np.concatenate([ts for _, ts, _, _ in sym_series_list]))
    ew_equity = np.zeros(len(all_ts), dtype=np.float64)

    per_symbol: dict[str, dict[str, Any]] = {}
    net_bps_list: list[float] = []
    sym_pnls: list[float] = []

    for sym, ts, closes, eff_cost_bps in sym_series_list:
        first_close = float(closes[0])
        last_close = float(closes[-1])
        gross_bps = ((last_close - first_close) / first_close) * 10_000.0
        net_bps = gross_bps - eff_cost_bps
        cost_frac = eff_cost_bps / 10_000.0
        sym_pnl = alloc * (net_bps / 10_000.0)

        # Per-symbol mark-to-market equity drawdown (entry half-cost at bar 0, exit half-cost at last bar)
        sym_eq = alloc * (closes / first_close - 0.5 * cost_frac)
        sym_eq[-1] = alloc * (last_close / first_close - cost_frac)
        sym_full_eq = np.concatenate([np.asarray([alloc], dtype=np.float64), sym_eq])
        sym_peaks = np.maximum.accumulate(sym_full_eq)
        sym_valid_peaks = sym_peaks > 0.0
        sym_dds = np.zeros_like(sym_full_eq)
        sym_dds[sym_valid_peaks] = (sym_peaks[sym_valid_peaks] - sym_full_eq[sym_valid_peaks]) / sym_peaks[sym_valid_peaks] * 100.0
        sym_max_dd = float(np.max(sym_dds)) if len(sym_dds) > 0 else 0.0

        # Align leg onto portfolio timestamp grid
        pos = np.searchsorted(ts, all_ts, side="right") - 1
        leg_eq = np.full(len(all_ts), alloc, dtype=np.float64)
        in_pos = (pos >= 0) & (all_ts < ts[-1])
        if np.any(in_pos):
            leg_eq[in_pos] = alloc * (closes[pos[in_pos]] / first_close - 0.5 * cost_frac)
        exited = all_ts >= ts[-1]
        if np.any(exited):
            leg_eq[exited] = alloc * (last_close / first_close - cost_frac)
        ew_equity += leg_eq

        net_bps_list.append(net_bps)
        sym_pnls.append(sym_pnl)
        per_symbol[sym] = {
            "bars": int(len(closes)),
            "first_close": round(first_close, 8),
            "last_close": round(last_close, 8),
            "round_trip_cost_bps": round(eff_cost_bps, 4),
            "gross_return_bps": round(gross_bps, 4),
            "net_return_bps": round(net_bps, 4),
            "allocated_capital": round(alloc, 4),
            "net_pnl": round(sym_pnl, 4),
            "max_drawdown_pct": round(sym_max_dd, 4),
        }

    full_eq = np.concatenate([np.asarray([cap], dtype=np.float64), ew_equity])
    peaks = np.maximum.accumulate(full_eq)
    valid_peaks = peaks > 0.0
    dds = np.zeros_like(full_eq)
    dds[valid_peaks] = (peaks[valid_peaks] - full_eq[valid_peaks]) / peaks[valid_peaks] * 100.0
    max_dd = float(np.max(dds)) if len(dds) > 0 else 0.0

    wins = [p for p in sym_pnls if p > 0.0]
    losses = [abs(p) for p in sym_pnls if p < 0.0]
    pf: float | None
    if losses:
        pf = round(sum(wins) / sum(losses), 4)
    elif wins:
        pf = None
    else:
        pf = 0.0

    net_pnl = sum(sym_pnls)
    mean_return_bps = sum(net_bps_list) / k
    return {
        "total_trades": k,
        "win_rate": round(len(wins) / k, 4),
        "net_pnl": round(net_pnl, 4),
        "portfolio_return_pct": round((net_pnl / cap) * 100.0, 4) if cap > 0.0 else 0.0,
        "mean_return_bps": round(mean_return_bps, 4),
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd, 4),
        "per_symbol": per_symbol,
    }


def _breakdown_by_column(
    df: Any,
    proba: Any,
    col: str,
    *,
    label_mode: str,
    min_prob_up: float,
    min_prob_margin: float,
    extra_cost_bps: float = 0.0,
    initial_capital: float = 100.0,
) -> dict[str, dict[str, Any]]:
    if col not in df.columns:
        return {}
    col_vals = [str(v) for v in df[col]]
    row_counts: dict[str, int] = {}
    for v in col_vals:
        row_counts[v] = row_counts.get(v, 0) + 1

    records = _simulate_trade_records(
        df,
        proba,
        label_mode=label_mode,
        min_prob_up=min_prob_up,
        min_prob_margin=min_prob_margin,
        extra_cost_bps=extra_cost_bps,
    )
    trades_by_key: dict[str, list[float]] = {k: [] for k in row_counts}
    for entry_pos, ret_bps in records:
        trades_by_key[col_vals[entry_pos]].append(ret_bps)

    out: dict[str, dict[str, Any]] = {}
    for key in sorted(row_counts):
        sim = _summarize_trades(trades_by_key[key], initial_capital=initial_capital)
        out[key] = {
            "rows": row_counts[key],
            "total_trades": sim["total_trades"],
            "win_rate": sim["win_rate"],
            "net_pnl": sim["net_pnl"],
            "profit_factor": sim["profit_factor"],
        }
    return out


def _sensitivity_grid(
    df: Any,
    proba: Any,
    *,
    label_mode: str,
    min_prob_margin: float,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for extra_cost in (0.0, 10.0, 20.0):
        for thr in (0.45, 0.55, 0.60, 0.65):
            sim = simulate_strategy_returns(
                df,
                proba,
                label_mode=label_mode,
                min_prob_up=thr,
                min_prob_margin=min_prob_margin,
                extra_cost_bps=extra_cost,
            )
            rows.append(
                {
                    "extra_cost_bps": extra_cost,
                    "min_prob_up": thr,
                    "total_trades": sim["total_trades"],
                    "net_pnl": sim["net_pnl"],
                    "profit_factor": sim["profit_factor"],
                    "max_drawdown_pct": sim["max_drawdown_pct"],
                }
            )
    return rows


def _evaluate_model_candidate(
    model_name: str,
    df: Any,
    feature_names: Sequence[str],
    split: TemporalSplit,
    *,
    label_mode: str,
    seed: int,
    calibrate: bool,
    min_prob_up: float,
    min_prob_margin: float,
    num_trials: int,
    baseline_val_net_pnl: float | None,
    baseline_holdout_net_pnl: float | None = None,
    strategy_net_pnl: tuple[float, float] | None = None,
    class_weight: str | None = None,
    model_params: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    libs = _require_train_libs()
    np = libs["np"]
    pd = libs["pd"]
    n_classes = 3 if label_mode == "three_class" else 2

    X_all = df[list(feature_names)].to_numpy(dtype=np.float64)
    y_all = df["label_id"].to_numpy(dtype=np.int64)
    close_times = df["close_time"].to_numpy(dtype=np.int64)
    label_end_ms = _label_end_ms_series(df, np)

    fold_reports: list[dict[str, Any]] = []
    val_parts: list[Any] = []
    val_probas: list[Any] = []

    for f in split.folds:
        est, eff_params, calibrated, cal_reason = _fit_with_chronological_calibration(
            model_name,
            X_all[f.train_idx],
            y_all[f.train_idx],
            close_times[f.train_idx],
            label_end_ms[f.train_idx],
            embargo_ms=f.embargo_ms,
            seed=seed + f.fold,
            calibrate=calibrate,
            n_classes=n_classes,
            class_weight=class_weight,
            params=model_params,
        )
        proba = _predict_aligned_proba(est, X_all[f.val_idx], n_classes=n_classes, np=np)
        val_df = df.iloc[f.val_idx].reset_index(drop=True)
        cls_metrics = compute_classification_metrics(y_all[f.val_idx], proba, label_mode=label_mode)
        sim = simulate_strategy_returns(
            val_df, proba, label_mode=label_mode, min_prob_up=min_prob_up, min_prob_margin=min_prob_margin
        )
        val_parts.append(val_df)
        val_probas.append(proba)
        fold_reports.append(
            {
                "fold": f.fold,
                "train_rows": int(len(f.train_idx)),
                "val_rows": int(len(f.val_idx)),
                "purged_rows": int(f.purged_rows),
                "train_range": [_ms_to_iso(f.train_start_ms), _ms_to_iso(f.train_end_ms)],
                "val_range": [_ms_to_iso(f.val_start_ms), _ms_to_iso(f.val_end_ms)],
                "calibrated": calibrated,
                "calibration_note": cal_reason,
                "classification": cls_metrics,
                "trading": {k: v for k, v in sim.items() if k not in ("trade_returns", "trade_pnls")},
            }
        )

    stitched_val_df = pd.concat(val_parts, ignore_index=True)
    stitched_val_proba = np.vstack(val_probas)
    stitched_cls = compute_classification_metrics(
        stitched_val_df["label_id"].to_numpy(dtype=np.int64),
        stitched_val_proba,
        label_mode=label_mode,
    )
    stitched_sim = simulate_strategy_returns(
        stitched_val_df,
        stitched_val_proba,
        label_mode=label_mode,
        min_prob_up=min_prob_up,
        min_prob_margin=min_prob_margin,
    )
    dsr = deflated_sharpe_ratio(stitched_sim["trade_returns"], num_trials=num_trials)
    mc = monte_carlo_bootstrap(stitched_sim["trade_pnls"], initial_capital=100.0, seed=seed)
    wfo_payload = {
        "status": "ok",
        "windows": fold_reports,
        "embargo_ms": split.embargo_ms,
        "stitched_summary": {
            "total_trades": stitched_sim["total_trades"],
            "net_pnl": stitched_sim["net_pnl"],
            "profit_factor": stitched_sim["profit_factor"],
        },
        "dsr": dsr,
        "monte_carlo": mc,
    }
    val_gate = evaluate_validation_gate(wfo_payload)
    bh_val = simulate_buy_and_hold_benchmark(stitched_val_df)

    # Fit final dev model (never touches holdout!) and evaluate holdout once.
    final_model, eff_params, final_calibrated, final_cal_note = _fit_with_chronological_calibration(
        model_name,
        X_all[split.dev_idx],
        y_all[split.dev_idx],
        close_times[split.dev_idx],
        label_end_ms[split.dev_idx],
        embargo_ms=split.embargo_ms,
        seed=seed,
        calibrate=calibrate,
        n_classes=n_classes,
        class_weight=class_weight,
        params=model_params,
    )
    holdout_df = df.iloc[split.holdout_idx].reset_index(drop=True)
    holdout_proba = _predict_aligned_proba(final_model, X_all[split.holdout_idx], n_classes=n_classes, np=np)
    holdout_cls = compute_classification_metrics(
        holdout_df["label_id"].to_numpy(dtype=np.int64),
        holdout_proba,
        label_mode=label_mode,
    )
    holdout_sim = simulate_strategy_returns(
        holdout_df, holdout_proba, label_mode=label_mode, min_prob_up=min_prob_up, min_prob_margin=min_prob_margin
    )
    bh_holdout = simulate_buy_and_hold_benchmark(holdout_df)

    beats_no_trade = stitched_sim["net_pnl"] > 0.0 and holdout_sim["net_pnl"] > 0.0
    beats_bh = (
        stitched_sim["net_pnl"] > bh_val["net_pnl"]
        and holdout_sim["net_pnl"] > bh_holdout["net_pnl"]
    )
    beats_baseline: bool | None = (
        None if baseline_val_net_pnl is None else (stitched_sim["net_pnl"] > baseline_val_net_pnl)
    )
    beats_baseline_holdout: bool | None = (
        None if baseline_holdout_net_pnl is None else (holdout_sim["net_pnl"] > baseline_holdout_net_pnl)
    )

    beats_strategy: bool | None = (
        None
        if strategy_net_pnl is None
        else stitched_sim["net_pnl"] > strategy_net_pnl[0] and holdout_sim["net_pnl"] > strategy_net_pnl[1]
    )

    if (
        val_gate["passed"]
        and (beats_strategy is True)
        and beats_no_trade
        and beats_bh
        and (beats_baseline is True)
        and (beats_baseline_holdout is True)
    ):
        status = "APPROVED_FOR_SHADOW"
    elif stitched_sim["net_pnl"] > 0.0 or val_gate["checks"]["profit_factor"]:
        status = "RESEARCH_ONLY"
    else:
        status = "REJECTED"

    return {
        "model_name": model_name,
        "params": eff_params,
        "status": status,
        "final_model": final_model,
        "final_calibrated": final_calibrated,
        "final_calibration_note": final_cal_note,
        "folds": fold_reports,
        "validation_classification": stitched_cls,
        "validation_trading": {k: v for k, v in stitched_sim.items() if k not in ("trade_returns", "trade_pnls")},
        "validation_gate": val_gate,
        "dsr": dsr,
        "monte_carlo": mc,
        "holdout_classification": holdout_cls,
        "holdout_trading": {k: v for k, v in holdout_sim.items() if k not in ("trade_returns", "trade_pnls")},
        "benchmarks": {
            "no_trade": {"net_pnl": 0.0, "total_trades": 0, "profit_factor": 0.0},
            "buy_and_hold_validation": {k: v for k, v in bh_val.items() if k not in ("trade_returns", "trade_pnls")},
            "buy_and_hold_holdout": {k: v for k, v in bh_holdout.items() if k not in ("trade_returns", "trade_pnls")},
            "existing_strategy_net_pnl": (
                None if strategy_net_pnl is None
                else {"validation": strategy_net_pnl[0], "holdout": strategy_net_pnl[1]}
            ),
        },
        "beats_checks": {
            "no_trade": beats_no_trade,
            "buy_and_hold": beats_bh,
            "baseline_logreg": beats_baseline,
            "baseline_logreg_holdout": beats_baseline_holdout,
            "existing_strategy": beats_strategy,
        },
        "by_symbol_validation": _breakdown_by_column(
            stitched_val_df, stitched_val_proba, "symbol",
            label_mode=label_mode, min_prob_up=min_prob_up, min_prob_margin=min_prob_margin,
        ),
        "by_regime_validation": _breakdown_by_column(
            stitched_val_df, stitched_val_proba, "regime_trend",
            label_mode=label_mode, min_prob_up=min_prob_up, min_prob_margin=min_prob_margin,
        ),
        "sensitivity_validation": _sensitivity_grid(
            stitched_val_df, stitched_val_proba, label_mode=label_mode, min_prob_margin=min_prob_margin
        ),
    }


def train_and_evaluate(
    df: Any,
    dataset_report: Mapping[str, Any],
    *,
    model_names: Sequence[str] = ("logreg", "hist_gb", "lightgbm"),
    n_folds: int = 4,
    holdout_ratio: float = 0.20,
    embargo_bars: int | None = None,
    min_prob_up: float = 0.60,
    min_prob_margin: float = 0.10,
    seed: int = 42,
    calibrate: bool = True,
    class_weight: str | None = None,
    prior_trials: int = 0,
    min_train_rows: int = 40,
    min_val_rows: int = 10,
    strategy_baseline: Callable[[Any], float] | None = None,
) -> dict[str, Any]:
    """Run purged walk-forward + frozen-holdout training and evaluation across candidates."""
    _require_train_libs()
    if isinstance(prior_trials, bool) or not isinstance(prior_trials, int) or prior_trials < 0:
        raise ValueError(f"prior_trials must be an integer >= 0, got {prior_trials!r}")
    cw = _normalize_class_weight(class_weight)

    names = list(dict.fromkeys(m.strip() for m in model_names if m.strip()))
    if not names:
        raise ValueError("model_names must be non-empty")
    for name in names:
        if name not in SUPPORTED_MODELS:
            raise ValueError(f"Unsupported model {name!r}; expected one of {SUPPORTED_MODELS}")

    feature_names = list(dataset_report["feature_names"])
    label_cfg = dict(dataset_report["label_config"])
    label_mode = str(label_cfg["label_mode"])
    horizon_bars = int(label_cfg["horizon_bars"])
    timeframe = str(dataset_report["timeframe"])
    iv_ms = interval_to_ms(timeframe)

    sorted_df = df.sort_values(["close_time", "symbol"], kind="mergesort").reset_index(drop=True)
    split = make_purged_temporal_split(
        sorted_df,
        interval_ms=iv_ms,
        horizon_bars=horizon_bars,
        n_folds=n_folds,
        holdout_ratio=holdout_ratio,
        embargo_bars=embargo_bars,
        min_train_rows=min_train_rows,
        min_val_rows=min_val_rows,
    )

    # Net PnL of the current non-ML strategy on the same rows; without it nothing is approved.
    strategy_net_pnl: tuple[float, float] | None = None
    if strategy_baseline is not None:
        val_idx = [i for fold in split.folds for i in fold.val_idx]
        strategy_net_pnl = (
            strategy_baseline(sorted_df.iloc[val_idx]),
            strategy_baseline(sorted_df.iloc[split.holdout_idx]),
        )

    eff_prior_trials = int(prior_trials)
    num_trials = eff_prior_trials + len(names)
    results: dict[str, dict[str, Any]] = {}
    baseline_val_net_pnl: float | None = None
    baseline_holdout_net_pnl: float | None = None
    # Ensure logreg runs first when present so candidates are compared against it.
    ordered_names = (["logreg"] if "logreg" in names else []) + [m for m in names if m != "logreg"]
    for name in ordered_names:
        res = _evaluate_model_candidate(
            name,
            sorted_df,
            feature_names,
            split,
            label_mode=label_mode,
            seed=seed,
            calibrate=calibrate,
            min_prob_up=min_prob_up,
            min_prob_margin=min_prob_margin,
            num_trials=num_trials,
            baseline_val_net_pnl=None if name == "logreg" else baseline_val_net_pnl,
            baseline_holdout_net_pnl=None if name == "logreg" else baseline_holdout_net_pnl,
            strategy_net_pnl=strategy_net_pnl,
            class_weight=cw,
        )
        if name == "logreg":
            baseline_val_net_pnl = float(res["validation_trading"]["net_pnl"])
            baseline_holdout_net_pnl = float(res["holdout_trading"]["net_pnl"])
        results[name] = res

    def _rank_key(item: tuple[str, dict[str, Any]]) -> tuple[int, float]:
        r = item[1]
        status_rank = {"APPROVED_FOR_SHADOW": 2, "RESEARCH_ONLY": 1, "REJECTED": 0}[r["status"]]
        return (status_rank, float(r["validation_trading"]["net_pnl"]))

    selected_name = max(results.items(), key=_rank_key)[0]
    data_ranges = {
        "dev": [
            _ms_to_iso(int(sorted_df.iloc[split.dev_idx]["close_time"].min())),
            _ms_to_iso(int(sorted_df.iloc[split.dev_idx]["close_time"].max())),
        ],
        "holdout": [_ms_to_iso(split.holdout_start_ms), _ms_to_iso(split.holdout_end_ms)],
    }
    return {
        "selected_model": selected_name,
        "selected_status": results[selected_name]["status"],
        "prior_trials": eff_prior_trials,
        "num_trials": num_trials,
        "class_weight": cw,
        "seed": seed,
        "embargo_ms": split.embargo_ms,
        "holdout_purged_rows": split.holdout_purged_rows,
        "data_ranges": data_ranges,
        "thresholds": {"min_prob_up": min_prob_up, "min_prob_margin": min_prob_margin},
        "dataset_sha256": dataset_report.get("dataset_sha256"),
        "feature_schema_version": dataset_report["feature_schema_version"],
        "feature_names": feature_names,
        "timeframe": timeframe,
        "symbols": list(dataset_report["symbols"]),
        "label_config": label_cfg,
        "git_sha": _git_sha(),
        "dependency_versions": _dependency_versions(),
        "candidates": results,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def save_model_artifact(
    eval_result: Mapping[str, Any],
    *,
    models_root: str | Path,
    model_id: str,
    model_version: str,
    candidate_name: str | None = None,
) -> dict[str, Any]:
    """Save immutable artifact ``model.joblib``, validated ``metadata.json``, and ``report.json``."""
    libs = _require_train_libs()
    _validate_safe_id("model_id", model_id)
    _validate_safe_id("model_version", model_version)

    chosen = candidate_name or str(eval_result["selected_model"])
    cand = eval_result["candidates"][chosen]
    target_dir = Path(models_root) / model_id / model_version
    if target_dir.exists():
        raise FileExistsError(f"Immutable model directory already exists: {target_dir}")
    target_dir.mkdir(parents=True, exist_ok=False)

    artifact_path = target_dir / "model.joblib"
    libs["joblib"].dump(cand["final_model"], artifact_path)
    artifact_sha = _sha256_file(artifact_path)

    metadata = ModelMetadata(
        model_id=model_id,
        model_version=model_version,
        status=str(cand["status"]),
        trained_at=datetime.now(tz=timezone.utc),
        git_sha=str(eval_result["git_sha"]),
        symbols=tuple(eval_result["symbols"]),
        timeframe=str(eval_result["timeframe"]),
        feature_schema_version=str(eval_result["feature_schema_version"]),
        feature_names=tuple(eval_result["feature_names"]),
        artifact_sha256=artifact_sha,
        params={"model_name": chosen, "calibrated": cand["final_calibrated"], **dict(cand["params"])},
        label_spec=dict(eval_result["label_config"]),
        data_ranges=dict(eval_result["data_ranges"]),
        dependency_versions=dict(eval_result["dependency_versions"]),
        metrics={
            "validation_classification": cand["validation_classification"],
            "validation_trading": cand["validation_trading"],
            "validation_gate": cand["validation_gate"],
            "holdout_classification": cand["holdout_classification"],
            "holdout_trading": cand["holdout_trading"],
            "dsr": cand["dsr"],
            "prior_trials": int(eval_result.get("prior_trials", 0)),
            "num_trials": eval_result["num_trials"],
            "thresholds": eval_result["thresholds"],
        },
    )
    meta_path = target_dir / "metadata.json"
    meta_path.write_text(json.dumps(metadata.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")

    serializable_candidates = {
        name: {k: v for k, v in data.items() if k != "final_model"}
        for name, data in eval_result["candidates"].items()
    }
    report_payload = {
        **{k: v for k, v in eval_result.items() if k != "candidates"},
        "saved_model_id": model_id,
        "saved_model_version": model_version,
        "saved_candidate": chosen,
        "artifact_sha256": artifact_sha,
        "candidates": serializable_candidates,
    }
    report_path = target_dir / "report.json"
    report_path.write_text(json.dumps(report_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "model_dir": str(target_dir),
        "artifact_path": str(artifact_path),
        "metadata_path": str(meta_path),
        "report_path": str(report_path),
        "artifact_sha256": artifact_sha,
        "status": metadata.status,
    }


def evaluate_saved_model(
    model_dir: str | Path,
    df: Any,
    dataset_report: Mapping[str, Any],
    *,
    min_prob_up: float = 0.60,
    min_prob_margin: float = 0.10,
) -> dict[str, Any]:
    """Load and checksum-verify a saved local model artifact and evaluate it on ``df``."""
    libs = _require_train_libs()
    np = libs["np"]

    root = Path(model_dir)
    meta = ModelMetadata.from_dict(json.loads((root / "metadata.json").read_text(encoding="utf-8")))
    artifact_path = root / "model.joblib"
    actual_sha = _sha256_file(artifact_path)
    if actual_sha != meta.artifact_sha256:
        raise ValueError(f"Artifact checksum mismatch: expected {meta.artifact_sha256}, got {actual_sha}")
    if str(dataset_report["feature_schema_version"]) != meta.feature_schema_version:
        raise ValueError("Dataset feature_schema_version does not match model metadata")
    if tuple(dataset_report["feature_names"]) != meta.feature_names:
        raise ValueError("Dataset feature_names do not match model metadata")

    label_mode = str(meta.label_spec["label_mode"])
    n_classes = 3 if label_mode == "three_class" else 2
    model = libs["joblib"].load(artifact_path)
    X = df[list(meta.feature_names)].to_numpy(dtype=np.float64)
    y = df["label_id"].to_numpy(dtype=np.int64)
    proba = _predict_aligned_proba(model, X, n_classes=n_classes, np=np)
    cls_metrics = compute_classification_metrics(y, proba, label_mode=label_mode)
    sim = simulate_strategy_returns(
        df, proba, label_mode=label_mode, min_prob_up=min_prob_up, min_prob_margin=min_prob_margin
    )
    bh = simulate_buy_and_hold_benchmark(df)
    return {
        "model_id": meta.model_id,
        "model_version": meta.model_version,
        "status": meta.status,
        "rows": len(df),
        "classification": cls_metrics,
        "trading": {k: v for k, v in sim.items() if k not in ("trade_returns", "trade_pnls")},
        "buy_and_hold": {k: v for k, v in bh.items() if k not in ("trade_returns", "trade_pnls")},
    }
