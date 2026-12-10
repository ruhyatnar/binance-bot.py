"""Portfolio correlation guard using pure stdlib math on candle log-returns."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class CorrelationResult:
    """Result of pairwise portfolio return correlation check."""

    blocked: bool
    max_correlation: float
    correlated_with: str
    sample_size: int


def _extract_timestamp_map(series: Sequence[Any]) -> dict[float, float] | None:
    """Return {timestamp: close} map when input elements are (ts, close) pairs."""
    if not series:
        return None
    first = series[0]
    if not isinstance(first, (tuple, list)) or len(first) < 2:
        return None
    mapped: dict[float, float] = {}
    for item in series:
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            continue
        try:
            t_val = float(item[0])
            p_val = float(item[1])
        except (TypeError, ValueError):
            continue
        if p_val > 0.0 and math.isfinite(p_val) and math.isfinite(t_val):
            mapped[t_val] = p_val
    return mapped


def _compute_aligned_log_returns(
    cand_seq: Sequence[Any],
    open_seq: Sequence[Any],
    lookback_bars: int,
) -> tuple[list[float], list[float]]:
    """Compute return series, inner-joining on timestamps when both series provide them."""
    cand_map = _extract_timestamp_map(cand_seq)
    open_map = _extract_timestamp_map(open_seq)
    if cand_map is not None and open_map is not None:
        common_ts = sorted(set(cand_map.keys()) & set(open_map.keys()))
        if lookback_bars > 0:
            common_ts = common_ts[-(lookback_bars + 1) :]
        cand_aligned = [cand_map[t] for t in common_ts]
        open_aligned = [open_map[t] for t in common_ts]
        return compute_log_returns(cand_aligned), compute_log_returns(open_aligned)

    cand_tail = cand_seq[-(lookback_bars + 1) :] if lookback_bars > 0 else cand_seq
    open_tail = open_seq[-(lookback_bars + 1) :] if lookback_bars > 0 else open_seq
    cand_vals = [float(x[1]) if isinstance(x, (tuple, list)) else x for x in cand_tail]
    open_vals = [float(x[1]) if isinstance(x, (tuple, list)) else x for x in open_tail]
    return compute_log_returns(cand_vals), compute_log_returns(open_vals)


def compute_log_returns(closes: Sequence[float]) -> list[float]:
    """Compute consecutive log returns ln(P_t / P_{t-1}) for positive closes."""
    returns: list[float] = []
    if len(closes) < 2:
        return returns
    for prev_val, cur_val in zip(closes, closes[1:]):
        try:
            a = float(prev_val)
            b = float(cur_val)
        except (TypeError, ValueError):
            continue
        if a > 0.0 and b > 0.0 and math.isfinite(a) and math.isfinite(b):
            returns.append(math.log(b / a))
    return returns


def compute_pearson_correlation(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Compute sample Pearson correlation on trailing overlapping elements."""
    n = min(len(xs), len(ys))
    if n < 2:
        return 0.0
    x_slice = xs[-n:]
    y_slice = ys[-n:]

    mean_x = sum(x_slice) / n
    mean_y = sum(y_slice) / n

    cov = 0.0
    var_x = 0.0
    var_y = 0.0
    for x, y in zip(x_slice, y_slice):
        dx = x - mean_x
        dy = y - mean_y
        cov += dx * dy
        var_x += dx * dx
        var_y += dy * dy

    denom = math.sqrt(var_x * var_y)
    if denom <= 0.0 or not math.isfinite(denom):
        return 0.0
    r = cov / denom
    if r > 1.0:
        return 1.0
    if r < -1.0:
        return -1.0
    return r


def evaluate_portfolio_correlation(
    candidate_symbol: str,
    candidate_closes: Sequence[Any],
    open_positions_closes: dict[str, Sequence[Any]],
    max_correlation: float = 0.85,
    lookback_bars: int = 36,
) -> CorrelationResult:
    """Evaluate if candidate entry is too strongly correlated with an open position."""
    cand_sym = str(candidate_symbol or "").strip().upper()
    if not open_positions_closes or max_correlation <= 0.0:
        return CorrelationResult(
            blocked=False,
            max_correlation=0.0,
            correlated_with="",
            sample_size=0,
        )

    max_corr = 0.0
    max_sym = ""
    best_sample = 0
    for open_sym, open_closes in open_positions_closes.items():
        norm_open = str(open_sym or "").strip().upper()
        if not norm_open or norm_open == cand_sym:
            continue
        cand_rets, open_rets = _compute_aligned_log_returns(
            candidate_closes, open_closes, lookback_bars
        )
        overlap = min(len(cand_rets), len(open_rets))
        if overlap < 10:
            continue
        corr = compute_pearson_correlation(cand_rets, open_rets)
        if corr > max_corr:
            max_corr = corr
            max_sym = norm_open
            best_sample = overlap

    blocked = max_corr >= float(max_correlation)
    return CorrelationResult(
        blocked=blocked,
        max_correlation=round(max_corr, 4),
        correlated_with=max_sym,
        sample_size=best_sample,
    )
