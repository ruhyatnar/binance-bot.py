"""Pure-Python quantitative strategy validation: WFO, Monte Carlo, DSR, and stability."""

from __future__ import annotations

import copy
from dataclasses import replace
from decimal import Decimal
import itertools
import math
import random
from typing import Any, Callable

from core.config import AppConfig
from scripts.backtest import _slice_detail_candles, run_backtest

_EULER_GAMMA = 0.5772156649015329
_SQRT2 = math.sqrt(2.0)
_TWO_OVER_SQRT_PI = 2.0 / math.sqrt(math.pi)


def erfinv(x: float) -> float:
    """High-precision pure-Python inverse error function for |x| < 1."""
    if not math.isfinite(x) or abs(x) >= 1.0:
        raise ValueError(f"erfinv domain error: expected finite |x| < 1, got {x!r}")
    if x == 0.0:
        return 0.0
    sign = 1.0 if x >= 0.0 else -1.0
    ax = abs(x)
    # Winitzki global approximation + 3 Newton-Raphson refinement steps
    a = 0.147
    ln_term = math.log(max(1e-300, 1.0 - ax * ax))
    part = (2.0 / (math.pi * a)) + (ln_term / 2.0)
    guess = sign * math.sqrt(max(0.0, math.sqrt(part * part - ln_term / a) - part))
    for _ in range(3):
        err = math.erf(guess) - x
        deriv = _TWO_OVER_SQRT_PI * math.exp(-(guess * guess))
        if deriv <= 1e-300:
            break
        guess -= err / deriv
    return guess


def norm_cdf(z: float) -> float:
    """Standard normal cumulative distribution function."""
    if not math.isfinite(z):
        return 1.0 if z > 0 else 0.0
    return 0.5 * (1.0 + math.erf(z / _SQRT2))


def norm_ppf(p: float) -> float:
    """Standard normal inverse CDF (probit) for probability p in (0, 1)."""
    clamped = min(1.0 - 1e-12, max(1e-12, float(p)))
    return _SQRT2 * erfinv(2.0 * clamped - 1.0)


def _sample_moments(values: list[float]) -> tuple[float, float, float, float]:
    """Return (mean, sample_std, skewness, raw_kurtosis)."""
    n = len(values)
    if n == 0:
        return 0.0, 0.0, 0.0, 3.0
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0, 0.0, 3.0
    m2_sum = sum((v - mean) ** 2 for v in values)
    var = m2_sum / (n - 1)
    std = math.sqrt(var) if var > 0.0 else 0.0
    if std <= 1e-15 or n < 3:
        return mean, std, 0.0, 3.0
    inv_s = 1.0 / std
    m3 = sum(((v - mean) * inv_s) ** 3 for v in values) / n
    m4 = sum(((v - mean) * inv_s) ** 4 for v in values) / n
    return mean, std, m3, m4


def deflated_sharpe_ratio(
    returns: list[float],
    num_trials: int = 1,
    sr_variance: float | None = None,
) -> dict[str, Any]:
    """Compute Bailey & Lopez de Prado Deflated Sharpe Ratio (DSR)."""
    clean = [float(r) for r in returns if math.isfinite(float(r))]
    n = len(clean)
    trials = max(1, int(num_trials))
    if n < 3:
        return {
            "observed_sharpe": 0.0,
            "expected_max_sharpe": 0.0,
            "dsr_zscore": 0.0,
            "dsr_probability": 0.0,
            "skewness": 0.0,
            "kurtosis": 3.0,
            "num_trials": trials,
            "num_returns": n,
        }

    mean, std, skew, kurt = _sample_moments(clean)
    if std <= 1e-15:
        obs_sr = 0.0
    else:
        obs_sr = mean / std

    if trials <= 1:
        exp_max_sr = 0.0
    else:
        eff_sr_var = (
            max(1e-9, float(sr_variance))
            if sr_variance is not None and math.isfinite(float(sr_variance)) and float(sr_variance) > 0.0
            else (1.0 / max(1, n - 1))
        )
        max_z = (
            (1.0 - _EULER_GAMMA) * norm_ppf(1.0 - (1.0 / trials))
            + _EULER_GAMMA * norm_ppf(1.0 - (1.0 / (trials * math.e)))
        )
        exp_max_sr = math.sqrt(eff_sr_var) * max_z

    denom_inner = 1.0 - skew * obs_sr + ((kurt - 1.0) / 4.0) * (obs_sr ** 2)
    sr_std = math.sqrt(max(1e-12, denom_inner) / max(1, n - 1))
    dsr_z = (obs_sr - exp_max_sr) / sr_std
    return {
        "observed_sharpe": round(obs_sr, 4),
        "expected_max_sharpe": round(exp_max_sr, 4),
        "dsr_zscore": round(dsr_z, 4),
        "dsr_probability": round(norm_cdf(dsr_z), 4),
        "skewness": round(skew, 4),
        "kurtosis": round(kurt, 4),
        "num_trials": trials,
        "num_returns": n,
    }


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (max(0.0, min(100.0, pct)) / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def monte_carlo_bootstrap(
    trade_pnls: list[float],
    initial_capital: float = 100.0,
    *,
    n_simulations: int = 1000,
    block_size: int = 3,
    ruin_drawdown_pct: float = 25.0,
    seed: int = 42,
) -> dict[str, Any]:
    """Circular block bootstrap simulation of equity, drawdown, and risk of ruin."""
    clean = [float(p) for p in trade_pnls if math.isfinite(float(p))]
    cap = max(1e-6, float(initial_capital))
    sims = max(1, int(n_simulations))
    n = len(clean)
    if n == 0:
        empty_q = {"p5": 0.0, "p50": 0.0, "p95": 0.0}
        return {
            "simulations": 0,
            "trades_per_path": 0,
            "block_size": int(block_size),
            "return_pct": empty_q,
            "max_drawdown_pct": empty_q,
            "final_equity": {"p5": cap, "p50": cap, "p95": cap},
            "risk_of_ruin_pct": 0.0,
        }

    blk = max(1, min(int(block_size), n))
    rng = random.Random(seed)
    ret_pcts: list[float] = []
    dd_pcts: list[float] = []
    final_eqs: list[float] = []
    ruin_hits = 0

    for _ in range(sims):
        eq = cap
        peak = cap
        max_dd_pct = 0.0
        taken = 0
        while taken < n:
            start = rng.randrange(n)
            for offset in range(blk):
                if taken >= n:
                    break
                eq += clean[(start + offset) % n]
                taken += 1
                if eq > peak:
                    peak = eq
                if peak > 0.0:
                    dd = max(0.0, min(100.0, ((peak - eq) / peak) * 100.0))
                    if dd > max_dd_pct:
                        max_dd_pct = dd
        ret_pcts.append(((eq - cap) / cap) * 100.0)
        dd_pcts.append(max_dd_pct)
        final_eqs.append(eq)
        if max_dd_pct >= float(ruin_drawdown_pct) or eq <= 0.0:
            ruin_hits += 1

    ret_pcts.sort()
    dd_pcts.sort()
    final_eqs.sort()
    return {
        "simulations": sims,
        "trades_per_path": n,
        "block_size": blk,
        "return_pct": {
            "p5": round(_percentile(ret_pcts, 5.0), 4),
            "p50": round(_percentile(ret_pcts, 50.0), 4),
            "p95": round(_percentile(ret_pcts, 95.0), 4),
        },
        "max_drawdown_pct": {
            "p5": round(_percentile(dd_pcts, 5.0), 4),
            "p50": round(_percentile(dd_pcts, 50.0), 4),
            "p95": round(_percentile(dd_pcts, 95.0), 4),
        },
        "final_equity": {
            "p5": round(_percentile(final_eqs, 5.0), 4),
            "p50": round(_percentile(final_eqs, 50.0), 4),
            "p95": round(_percentile(final_eqs, 95.0), 4),
        },
        "risk_of_ruin_pct": round((ruin_hits / sims) * 100.0, 2),
    }


def _clone_config_with_params(base_config: AppConfig, params: dict[str, Any], symbol: str | None) -> AppConfig:
    strat_copy = copy.deepcopy(base_config.strategy)
    risk_copy = copy.deepcopy(base_config.risk)
    strat_fields = set(strat_copy.__dataclass_fields__.keys())
    risk_fields = set(risk_copy.__dataclass_fields__.keys())

    sym_upper = symbol.strip().upper() if symbol else None
    sym_override = dict(strat_copy.symbol_overrides.get(sym_upper, {})) if sym_upper else None

    for key, val in params.items():
        if key in strat_fields:
            setattr(strat_copy, key, val)
            if sym_override is not None and key in sym_override:
                sym_override[key] = val
        elif key in risk_fields:
            setattr(risk_copy, key, val)
        else:
            raise ValueError(f"Unsupported WFO parameter: {key!r}")

    if sym_upper and sym_override is not None and sym_upper in strat_copy.symbol_overrides:
        strat_copy.symbol_overrides[sym_upper] = sym_override

    return replace(base_config, strategy=strat_copy, risk=risk_copy)


def _score_trades(
    trades: list[dict[str, Any]],
    quote_usdt: float,
    objective: str,
    *,
    empty_score: float = -1e6,
) -> float:
    if not trades:
        return empty_score
    pnls = [float(t.get("pnl", 0.0)) for t in trades]
    net = sum(pnls)
    base = max(1e-6, quote_usdt)
    eq = base
    peak = base
    max_dd = 0.0
    for p in pnls:
        eq += p
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
    if objective == "net_pnl":
        return net
    if objective == "profit_factor":
        wins = sum(p for p in pnls if p > 0)
        losses = abs(sum(p for p in pnls if p < 0))
        return (wins / losses) if losses > 0 else (10.0 if wins > 0 else -1e6)
    if objective == "sharpe":
        mean, std, _, _ = _sample_moments([p / base for p in pnls])
        return (mean / std) * math.sqrt(len(pnls)) if std > 1e-12 else (net / base)
    # Default: "calmar" (net return penalized by max drawdown + soft penalty for single-trade fluke)
    dd_denom = max(max_dd, base * 0.005)
    sample_factor = min(1.0, len(pnls) / 3.0)
    return (net / dd_denom) * sample_factor


def _annualized_calmar(
    trades: list[dict[str, Any]],
    base_capital: float,
    span_ms: int,
) -> float:
    """Compute annualized Calmar ratio over exact chronological fold span in years."""
    if not trades:
        return 0.0
    pnls = [float(t.get("pnl", 0.0)) for t in trades]
    net = sum(pnls)
    base = max(1e-6, float(base_capital))
    span_years = max(float(max(0, span_ms)) / (365.0 * 86_400_000.0), 1.0 / 365.0)
    ann_return_rate = (net / base) / span_years
    eq = base
    peak = base
    max_dd = 0.0
    for p in pnls:
        eq += p
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
    dd_rate = max(max_dd / base, 0.005)
    return ann_return_rate / dd_rate


def _default_param_grid(config: AppConfig) -> list[dict[str, Any]]:
    base_gain = float(config.strategy.gain_threshold_pct)
    base_tp = float(config.risk.take_profit_pct)
    gains = sorted({round(max(0.15, base_gain * m), 3) for m in (0.75, 1.0, 1.35)})
    tps = sorted({round(max(float(config.risk.stop_loss_pct) + 0.3, base_tp * m), 3) for m in (0.8, 1.0, 1.25)})
    return [{"gain_threshold_pct": g, "take_profit_pct": tp} for g, tp in itertools.product(gains, tps)]


def run_walk_forward_optimization(
    candles: list[dict[str, Any]],
    base_config: AppConfig,
    param_grid: dict[str, list[Any]] | list[dict[str, Any]] | None = None,
    *,
    n_windows: int = 4,
    is_ratio: float = 0.7,
    objective: str = "calmar",
    warmup_bars: int = 60,
    symbol: str | None = None,
    htf_candles: list[dict[str, Any]] | None = None,
    detail_candles: list[dict[str, Any]] | None = None,
    fee_rate: Decimal | None = None,
    slippage_bps: Decimal = Decimal("0"),
    simulate_grid_tp: bool = False,
    simulate_limit_entry: bool = False,
    monte_carlo_runs: int = 500,
    entry_filter: Callable[[int], bool] | None = None,
    dsr_num_trials: int | None = None,
    embargo_ms: int = 0,
) -> dict[str, Any]:
    """Run rolling In-Sample optimization -> frozen Out-of-Sample evaluation + WFE/DSR/MC."""
    n = len(candles)
    folds = max(2, int(n_windows))
    if isinstance(param_grid, dict):
        keys = list(param_grid.keys())
        combos = [dict(zip(keys, vals)) for vals in itertools.product(*(param_grid[k] for k in keys))]
    elif isinstance(param_grid, list) and param_grid:
        combos = [dict(c) for c in param_grid]
    else:
        combos = _default_param_grid(base_config)

    if not combos:
        raise ValueError("param_grid must contain at least one parameter combination")
    if dsr_num_trials is not None and (
        isinstance(dsr_num_trials, bool)
        or not isinstance(dsr_num_trials, int)
        or dsr_num_trials < 1
    ):
        raise ValueError("dsr_num_trials must be an integer of at least 1")
    if isinstance(embargo_ms, bool) or not isinstance(embargo_ms, int) or embargo_ms < 0:
        raise ValueError("embargo_ms must be a non-negative integer")
    dsr_trials = dsr_num_trials if dsr_num_trials is not None else len(combos) * folds

    is_ratio_clamped = min(0.85, max(0.5, float(is_ratio)))
    is_weight = max(1, round((is_ratio_clamped / max(1e-6, 1.0 - is_ratio_clamped))))
    step = n // (folds + is_weight)
    is_len = is_weight * step
    if step < 15 or is_len < 30:
        return {
            "status": "insufficient_data",
            "candles": n,
            "embargo_ms": int(embargo_ms),
            "windows": [],
            "wfe": 0.0,
            "stitched_summary": {"total_trades": 0, "net_pnl": 0.0, "max_drawdown_pct": 0.0},
            "stitched_equity_curve": [],
            "dsr": deflated_sharpe_ratio([], num_trials=dsr_trials),
            "monte_carlo": monte_carlo_bootstrap([], float(base_config.risk.order_quote_usdt), n_simulations=monte_carlo_runs),
            "plateau_score_pct": 0.0,
        }

    main_step_ms = min(
        (
            int(candles[i]["open_time"]) - int(candles[i - 1]["open_time"])
            for i in range(1, n)
            if int(candles[i]["open_time"]) > int(candles[i - 1]["open_time"])
        ),
        default=60_000,
    )
    max_decision_offset_ms = max(
        (
            int(candle["close_time"]) - int(candle["open_time"])
            if candle.get("close_time") is not None
            else max(0, main_step_ms - 1)
            for candle in candles
        ),
        default=0,
    )
    quote_usdt = float(base_config.risk.order_quote_usdt)
    windows_report: list[dict[str, Any]] = []
    stitched_trades: list[dict[str, Any]] = []
    stitched_equity = 0.0
    stitched_curve: list[dict[str, Any]] = [
        {"time": int(candles[is_len]["open_time"]) // 1000, "equity": 0.0}
    ]
    trial_sharpes: list[float] = []
    is_calmars: list[float] = []
    oos_calmars: list[float] = []
    fold_plateau_scores: list[float] = []

    for k in range(folds):
        is_start = k * step
        is_end = is_start + is_len
        oos_start = is_end
        oos_end = (oos_start + step) if k < folds - 1 else n

        is_slice = candles[is_start:is_end]
        oos_start_ms = int(candles[is_end]["open_time"])
        is_entry_filter = entry_filter
        if embargo_ms:
            is_entry_filter = lambda timestamp, cutoff=oos_start_ms: (
                timestamp < cutoff - embargo_ms
                and (entry_filter is None or entry_filter(timestamp))
            )
        is_detail = (
            _slice_detail_candles(detail_candles, int(is_slice[0]["open_time"]), int(is_slice[-1]["open_time"]) + main_step_ms)
            if detail_candles is not None and is_slice
            else None
        )

        best_combo = combos[0]
        best_is_score = -1e18
        best_is_pnl = 0.0
        best_is_trades = 0
        best_is_trade_list: list[dict[str, Any]] = []
        best_is_quote = quote_usdt
        positive_in_fold = 0

        for combo in combos:
            cand_cfg = _clone_config_with_params(base_config, combo, symbol)
            res_is = run_backtest(
                is_slice,
                cand_cfg,
                fee_rate=fee_rate,
                slippage_bps=slippage_bps,
                detail_candles=is_detail,
                symbol=symbol,
                htf_candles=htf_candles,
                simulate_grid_tp=simulate_grid_tp,
                simulate_limit_entry=simulate_limit_entry,
                entry_filter=is_entry_filter,
            )
            is_t_rets = [float(x) for x in (res_is.get("trade_returns") or [])]
            if len(is_t_rets) >= 2:
                m_is, s_is, _, _ = _sample_moments(is_t_rets)
                trial_sharpes.append((m_is / s_is) if s_is > 1e-12 else 0.0)
            else:
                trial_sharpes.append(0.0)
            sc = _score_trades(res_is["trades"], float(cand_cfg.risk.order_quote_usdt), objective)
            if float(res_is["net_pnl"]) > 0.0:
                positive_in_fold += 1
            if sc > best_is_score:
                best_is_score = sc
                best_combo = combo
                best_is_pnl = float(res_is["net_pnl"])
                best_is_trades = int(res_is["total_trades"])
                best_is_trade_list = list(res_is["trades"])
                best_is_quote = float(cand_cfg.risk.order_quote_usdt)

        fold_plateau_scores.append((positive_in_fold / len(combos)) * 100.0)

        warm_start = max(0, oos_start - max(0, int(warmup_bars)))
        oos_slice = candles[warm_start:oos_end]
        oos_cutoff_ms = oos_start_ms + max(0, embargo_ms)
        oos_entry_filter = entry_filter
        if embargo_ms:
            oos_entry_filter = lambda timestamp, cutoff=oos_start_ms: (
                timestamp >= cutoff + embargo_ms + max_decision_offset_ms
                and (entry_filter is None or entry_filter(timestamp))
            )
        oos_detail = (
            _slice_detail_candles(detail_candles, int(oos_slice[0]["open_time"]), int(oos_slice[-1]["open_time"]) + main_step_ms)
            if detail_candles is not None and oos_slice
            else None
        )
        frozen_cfg = _clone_config_with_params(base_config, best_combo, symbol)
        res_oos_full = run_backtest(
            oos_slice,
            frozen_cfg,
            fee_rate=fee_rate,
            slippage_bps=slippage_bps,
            detail_candles=oos_detail,
            symbol=symbol,
            htf_candles=htf_candles,
            simulate_grid_tp=simulate_grid_tp,
            simulate_limit_entry=simulate_limit_entry,
            entry_filter=oos_entry_filter,
            entry_start_ts_ms=oos_cutoff_ms,
        )
        oos_trades = [
            t
            for t in res_oos_full["trades"]
            if int(t["entry_time"]) >= oos_cutoff_ms
        ]
        oos_pnls = [float(t["pnl"]) for t in oos_trades]
        oos_net = sum(oos_pnls)
        oos_wins = sum(1 for p in oos_pnls if p > 0)
        oos_score = _score_trades(
            oos_trades,
            float(frozen_cfg.risk.order_quote_usdt),
            objective,
            empty_score=0.0,
        )

        is_span_ms = max(
            main_step_ms,
            (int(candles[is_end - 1]["open_time"]) + main_step_ms - max(0, embargo_ms))
            - int(candles[is_start]["open_time"]),
        )
        oos_span_ms = max(
            main_step_ms,
            (int(candles[oos_end - 1]["open_time"]) + main_step_ms) - oos_cutoff_ms,
        )
        is_calmar = _annualized_calmar(best_is_trade_list, best_is_quote, is_span_ms) if best_is_trades > 0 else 0.0
        oos_calmar = _annualized_calmar(oos_trades, float(frozen_cfg.risk.order_quote_usdt), oos_span_ms)

        for t in oos_trades:
            stitched_trades.append(t)
            stitched_equity += float(t["pnl"])
            t_sec = int(t["exit_time"]) // 1000
            eq_val = round(stitched_equity, 4)
            if t_sec <= stitched_curve[-1]["time"]:
                stitched_curve[-1]["equity"] = eq_val
            else:
                stitched_curve.append({"time": t_sec, "equity": eq_val})

        is_calmars.append(is_calmar)
        oos_calmars.append(oos_calmar)
        windows_report.append({
            "window": k + 1,
            "is_start_ms": int(candles[is_start]["open_time"]),
            "oos_start_ms": oos_start_ms,
            "oos_end_ms": int(candles[oos_end - 1]["open_time"]),
            "best_params": best_combo,
            "is_trades": best_is_trades,
            "is_score": round(best_is_score, 4),
            "is_calmar": round(is_calmar, 4),
            "is_net_pnl": round(best_is_pnl, 4),
            "oos_trades": len(oos_trades),
            "oos_wins": oos_wins,
            "oos_win_rate_pct": round((oos_wins / len(oos_trades) * 100.0) if oos_trades else 0.0, 2),
            "oos_score": round(oos_score, 4),
            "oos_calmar": round(oos_calmar, 4),
            "oos_net_pnl": round(oos_net, 4),
        })

    oos_end_time_sec = int(candles[-1]["open_time"]) // 1000
    if oos_end_time_sec > stitched_curve[-1]["time"]:
        stitched_curve.append({"time": oos_end_time_sec, "equity": round(stitched_equity, 4)})

    oos_pnls_all = [float(t["pnl"]) for t in stitched_trades]
    eq = quote_usdt
    peak = quote_usdt
    max_dd = 0.0
    max_dd_pct = 0.0
    for p in oos_pnls_all:
        eq += p
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
        if peak > 0.0:
            max_dd_pct = max(max_dd_pct, (dd / peak) * 100.0)

    wins_all = sum(1 for p in oos_pnls_all if p > 0)
    losses_all = len(oos_pnls_all) - wins_all
    gross_wins = sum(p for p in oos_pnls_all if p > 0)
    gross_losses = abs(sum(p for p in oos_pnls_all if p < 0))
    pf = round(gross_wins / gross_losses, 3) if gross_losses > 0 else (None if gross_wins > 0 else 0.0)

    mean_is = sum(is_calmars) / len(is_calmars) if is_calmars else 0.0
    mean_oos = sum(oos_calmars) / len(oos_calmars) if oos_calmars else 0.0
    wfe = round((mean_oos / mean_is), 4) if mean_is > 1e-9 else 0.0

    _, _, _, _ = _sample_moments(trial_sharpes)
    sr_mean = sum(trial_sharpes) / len(trial_sharpes) if trial_sharpes else 0.0
    sr_var = (
        sum((s - sr_mean) ** 2 for s in trial_sharpes) / (len(trial_sharpes) - 1)
        if len(trial_sharpes) >= 2
        else None
    )
    oos_rets = [p / max(1e-6, quote_usdt) for p in oos_pnls_all]
    dsr = deflated_sharpe_ratio(oos_rets, num_trials=dsr_trials, sr_variance=sr_var)
    mc = monte_carlo_bootstrap(oos_pnls_all, initial_capital=max(1.0, quote_usdt), n_simulations=monte_carlo_runs)

    return {
        "status": "ok",
        "candles": n,
        "embargo_ms": int(embargo_ms),
        "windows": windows_report,
        "wfe": wfe,
        "stitched_summary": {
            "total_trades": len(stitched_trades),
            "wins": wins_all,
            "losses": losses_all,
            "win_rate_pct": round((wins_all / len(stitched_trades) * 100.0) if stitched_trades else 0.0, 2),
            "net_pnl": round(stitched_equity, 4),
            "return_pct": round((stitched_equity / max(1e-6, quote_usdt)) * 100.0, 4),
            "max_drawdown": round(max_dd, 4),
            "max_drawdown_pct": round(max_dd_pct, 4),
            "profit_factor": pf,
        },
        "stitched_equity_curve": stitched_curve,
        "dsr": dsr,
        "monte_carlo": mc,
        "plateau_score_pct": round(sum(fold_plateau_scores) / len(fold_plateau_scores), 2) if fold_plateau_scores else 0.0,
    }


def _parse_strict_int(raw: Any) -> tuple[int, bool]:
    """Parse a finite integral value strictly; reject bool, None, NaN/inf, and non-integers."""
    if isinstance(raw, bool) or raw is None:
        return 0, False
    if isinstance(raw, int):
        return raw, True
    if isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer():
            return int(raw), True
        return 0, False
    if isinstance(raw, Decimal):
        if raw.is_finite() and raw == raw.to_integral_value():
            return int(raw), True
        return 0, False
    if isinstance(raw, str):
        try:
            return int(raw.strip()), True
        except (TypeError, ValueError, OverflowError):
            return 0, False
    return 0, False


def _parse_strict_float(raw: Any) -> float:
    """Parse a finite float strictly; return NaN on bool, None, overflow, or non-finite input."""
    if isinstance(raw, bool) or raw is None:
        return float("nan")
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return float("nan")
    return val if math.isfinite(val) else float("nan")


def evaluate_validation_gate(
    wfo_result: dict[str, Any],
    *,
    min_pf: float = 1.20,
    min_dsr: float = 0.90,
    min_folds: int = 4,
    min_trades: int = 30,
    require_embargo: bool = True,
    min_net_pnl: float = 0.0,
) -> dict[str, Any]:
    """Evaluate quantitative promotion criteria against a WFO validation result."""
    res = wfo_result if isinstance(wfo_result, dict) else {}
    summary = res.get("stitched_summary") if isinstance(res.get("stitched_summary"), dict) else {}
    windows = res.get("windows") if isinstance(res.get("windows"), list) else []
    dsr_dict = res.get("dsr") if isinstance(res.get("dsr"), dict) else {}

    status = res.get("status")
    status_ok = status == "ok"

    fold_count = len(windows)
    folds_ok = fold_count >= int(min_folds)

    raw_trades = summary.get("total_trades", 0)
    total_trades, trades_valid = _parse_strict_int(raw_trades)
    trades_ok = trades_valid and total_trades >= int(min_trades)

    raw_net_pnl = summary.get("net_pnl", 0.0)
    net_pnl = _parse_strict_float(raw_net_pnl)
    net_pnl_ok = math.isfinite(net_pnl) and net_pnl > float(min_net_pnl)

    raw_pf = summary.get("profit_factor")
    if raw_pf is None:
        pf_ok = math.isfinite(net_pnl) and net_pnl > 0.0 and trades_valid and total_trades > 0
        pf_display = "inf" if pf_ok else "None"
    else:
        pf_val = _parse_strict_float(raw_pf)
        pf_ok = math.isfinite(pf_val) and pf_val >= float(min_pf)
        pf_display = f"{pf_val:.3f}" if math.isfinite(pf_val) else str(raw_pf)

    raw_dsr = dsr_dict.get("dsr_probability", 0.0)
    dsr_prob = _parse_strict_float(raw_dsr)
    dsr_ok = math.isfinite(dsr_prob) and dsr_prob >= float(min_dsr)

    raw_embargo = res.get("embargo_ms", 0)
    embargo_ms, embargo_valid = _parse_strict_int(raw_embargo)
    embargo_ok = embargo_valid and (embargo_ms > 0 if require_embargo else embargo_ms >= 0)

    checks = {
        "status_ok": status_ok,
        "folds": folds_ok,
        "trades": trades_ok,
        "net_pnl": net_pnl_ok,
        "profit_factor": pf_ok,
        "dsr": dsr_ok,
        "embargo": embargo_ok,
    }
    reasons: list[str] = []
    if not status_ok:
        reasons.append(f"WFO status is {status!r} (expected 'ok')")
    if not folds_ok:
        reasons.append(f"WFO folds {fold_count} < {int(min_folds)}")
    if not trades_ok:
        if not trades_valid:
            reasons.append(f"OOS trades is invalid ({raw_trades!r})")
        else:
            reasons.append(f"OOS trades {total_trades} < {int(min_trades)}")
    if not net_pnl_ok:
        reasons.append(f"OOS net_pnl {net_pnl:.4f} <= {float(min_net_pnl):.4f}")
    if not pf_ok:
        reasons.append(f"OOS profit_factor {pf_display} < {float(min_pf):.2f}")
    if not dsr_ok:
        reasons.append(f"DSR probability {dsr_prob:.4f} < {float(min_dsr):.2f}")
    if not embargo_ok:
        if not embargo_valid:
            reasons.append(f"embargo_ms is invalid ({raw_embargo!r})")
        elif embargo_ms < 0:
            reasons.append(f"embargo_ms must be >= 0 (got {embargo_ms})")
        else:
            reasons.append("embargo_ms must be > 0 when require_embargo is enabled")

    return {
        "passed": all(checks.values()),
        "checks": checks,
        "reasons": reasons,
        "thresholds": {
            "min_pf": float(min_pf),
            "min_dsr": float(min_dsr),
            "min_folds": int(min_folds),
            "min_trades": int(min_trades),
            "require_embargo": bool(require_embargo),
            "min_net_pnl": float(min_net_pnl),
        },
    }
