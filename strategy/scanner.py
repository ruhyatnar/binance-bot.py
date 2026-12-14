"""Volatility and momentum scanner for spot trading signals."""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Optional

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
from strategy.indicators import atr, ema, wilder_rsi

if TYPE_CHECKING:
    from core.config import StrategyConfig

logger = logging.getLogger(__name__)

_INTERVAL_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0, "M": 30 * 86400.0}


def _interval_to_seconds(interval: str) -> float:
    """Convert Binance kline interval string (e.g. '1m', '5m', '1h', '1M') to seconds."""
    if not interval or len(interval) < 2:
        return 60.0
    try:
        qty = float(interval[:-1])
    except ValueError:
        return 60.0
    return qty * _INTERVAL_UNITS.get(interval[-1], 60.0)


def _candle_timestamp(candle: dict[str, Any]) -> Optional[float]:
    """Extract bar timestamp in seconds from a candle dict."""
    if candle.get("time") is not None:
        return float(candle["time"])
    if candle.get("open_time") is not None:
        ts = float(candle["open_time"])
        return ts / 1000.0 if ts > 1_000_000_000_000 else ts
    return None


def _extract_ohlc(
    candles: list[dict[str, Any]],
) -> tuple[list[Decimal], list[Decimal], list[Decimal]]:
    """Extract aligned high, low, close Decimal lists from candle dicts."""
    highs: list[Decimal] = []
    lows: list[Decimal] = []
    closes: list[Decimal] = []
    for c in candles:
        if not isinstance(c, dict):
            continue
        h, l, cl = c.get("high"), c.get("low"), c.get("close")
        if h is not None and l is not None and cl is not None:
            highs.append(Decimal(str(h)))
            lows.append(Decimal(str(l)))
            closes.append(Decimal(str(cl)))
    return highs, lows, closes


def _cfg_int(cfg: Any, name: str, default: int, *, minimum: int = 1) -> int:
    val = getattr(cfg, name, default)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return max(minimum, int(val))
    return default


class _EffectiveStrategyProxy:
    """Zero-copy per-symbol strategy overlay delegating unmodified attributes."""

    __slots__ = ("_base", "_overrides")

    def __init__(self, base: Any, overrides: dict[str, Any]) -> None:
        self._base = base
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._base, name)


def get_effective_strategy(strategy_cfg: Any, symbol: str) -> Any:
    """Return a strategy config view applying ``symbol_overrides[symbol]`` when present."""
    overrides = getattr(strategy_cfg, "symbol_overrides", None)
    if not isinstance(overrides, dict) or not overrides:
        return strategy_cfg
    sym_upper = symbol.strip().upper()
    sym_ov = overrides.get(sym_upper)
    if sym_ov is None:
        for k, v in overrides.items():
            if isinstance(k, str) and k.strip().upper() == sym_upper:
                sym_ov = v
                break
    if not isinstance(sym_ov, dict) or not sym_ov:
        return strategy_cfg
    return _EffectiveStrategyProxy(strategy_cfg, sym_ov)


class VolatilityDetector:
    """Detects short-term price breakout signals with spread and volume confirmation."""

    def __init__(self, config: StrategyConfig) -> None:
        self.config = config
        self._samples: dict[str, deque[tuple[float, float]]] = {}
        self._last_signal_log_ts: dict[str, float] = {}
        self._mtf_cache: dict[
            str,
            tuple[tuple[int, Optional[Decimal], Optional[Decimal], int, int], tuple[bool, str]],
        ] = {}

    def prune_symbols(self, keep_symbols: set[str]) -> None:
        """Remove cached samples and MTF cache entries for symbols not in keep_symbols."""
        keep = {s.strip().upper() for s in keep_symbols if s and s.strip()}
        for sym in list(self._samples.keys()):
            if sym not in keep:
                self._samples.pop(sym, None)
        for sym in list(self._mtf_cache.keys()):
            if sym not in keep:
                self._mtf_cache.pop(sym, None)
        for sym in list(self._last_signal_log_ts.keys()):
            if sym not in keep:
                self._last_signal_log_ts.pop(sym, None)

    def evaluate(
        self,
        symbol: str,
        best_bid: float,
        best_ask: float,
        latest_volume: float,
        avg_volume: float,
        timestamp: Optional[float] = None,
        completed_closes: Optional[list[Decimal]] = None,
        high_24h: Optional[Decimal] = None,
        recent_high: Optional[Decimal] = None,
        candles: Optional[list[dict[str, Any]]] = None,
        target_profit_pct: Optional[Decimal] = None,
        round_trip_fee_pct: Optional[Decimal] = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Evaluate current order book and volume state for a symbol.

        Returns a ``(triggered, metrics)`` tuple where ``metrics`` contains
        computed indicators and the evaluation ``reason``.
        """
        now = time.time() if timestamp is None else float(timestamp)
        sym = symbol.upper()
        cfg = get_effective_strategy(self.config, sym)

        if (
            not math.isfinite(best_bid)
            or not math.isfinite(best_ask)
            or best_bid <= 0
            or best_ask <= 0
            or best_ask < best_bid
        ):
            return False, {
                "symbol": sym,
                "timestamp": now,
                "best_bid": best_bid,
                "best_ask": best_ask,
                "mid_price": 0.0,
                "oldest_price": 0.0,
                "spread_pct": 0.0,
                "latest_volume": latest_volume,
                "avg_volume": avg_volume,
                "volume_ratio": 0.0,
                "gain_pct": 0.0,
                "sample_count": len(self._samples.get(sym, ())),
                "reason": "invalid_book",
                "checks": [{"label": "order_book", "ok": False, "detail": "invalid_book"}],
            }

        mid_price = (best_bid + best_ask) / 2.0

        samples = self._samples.setdefault(sym, deque())
        if samples and now < samples[-1][0]:
            logger.debug(
                "Skipping out-of-order sample for %s: timestamp %.6f < latest %.6f",
                sym,
                now,
                samples[-1][0],
            )
            oldest_price = samples[0][1]
            spread_pct = ((best_ask - best_bid) / best_bid) * 100.0
            volume_ratio = (latest_volume / avg_volume) if avg_volume > 0 else 0.0
            gain_pct = (
                ((mid_price - oldest_price) / oldest_price) * 100.0
                if oldest_price > 0
                else 0.0
            )
            return False, {
                "symbol": sym,
                "timestamp": now,
                "best_bid": best_bid,
                "best_ask": best_ask,
                "mid_price": mid_price,
                "oldest_price": oldest_price,
                "spread_pct": spread_pct,
                "latest_volume": latest_volume,
                "avg_volume": avg_volume,
                "volume_ratio": volume_ratio,
                "gain_pct": gain_pct,
                "sample_count": len(samples),
                "reason": "out_of_order_tick",
                "checks": [{"label": "timestamp", "ok": False, "detail": "out_of_order_tick"}],
            }

        cutoff = now - cfg.window_seconds
        while samples and samples[0][0] < cutoff:
            samples.popleft()
        samples.append((now, mid_price))

        oldest_price = samples[0][1]
        spread_pct = ((best_ask - best_bid) / best_bid) * 100.0
        volume_ratio = (latest_volume / avg_volume) if avg_volume > 0 else 0.0
        gain_pct = (
            ((mid_price - oldest_price) / oldest_price) * 100.0
            if oldest_price > 0
            else 0.0
        )

        checks: list[dict[str, Any]] = []
        metrics: dict[str, Any] = {
            "symbol": sym,
            "timestamp": now,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid_price": mid_price,
            "oldest_price": oldest_price,
            "spread_pct": spread_pct,
            "latest_volume": latest_volume,
            "avg_volume": avg_volume,
            "volume_ratio": volume_ratio,
            "gain_pct": gain_pct,
            "sample_count": len(samples),
            "reason": "",
            "checks": checks,
        }

        spread_ok = spread_pct <= cfg.max_spread_pct
        checks.append({
            "label": "spread",
            "ok": spread_ok,
            "detail": f"{spread_pct:.4f}% <= {cfg.max_spread_pct}%" if spread_ok else f"spread_too_wide ({spread_pct:.4f}% > {cfg.max_spread_pct}%)",
        })
        if not spread_ok:
            metrics["reason"] = "spread_too_wide"
            return False, metrics

        volume_ok = avg_volume > 0 and volume_ratio >= cfg.min_volume_multiplier
        checks.append({
            "label": "volume",
            "ok": volume_ok,
            "detail": f"{volume_ratio:.2f}x >= {cfg.min_volume_multiplier}x" if volume_ok else f"volume_too_low ({volume_ratio:.2f}x < {cfg.min_volume_multiplier}x)",
        })
        if not volume_ok:
            metrics["reason"] = "volume_too_low"
            return False, metrics

        min_cov = float(getattr(cfg, "min_window_coverage_ratio", 0.0) or 0.0)
        if min_cov > 0.0:
            span_sec = (samples[-1][0] - samples[0][0]) if len(samples) >= 2 else 0.0
            req_span = float(cfg.window_seconds) * min_cov
            window_ready = span_sec >= req_span
            checks.append({
                "label": "window_coverage",
                "ok": window_ready,
                "detail": f"{span_sec:.1f}s >= {req_span:.1f}s" if window_ready else f"warmup_window_incomplete ({span_sec:.1f}s < {req_span:.1f}s)",
            })
            if not window_ready:
                metrics["reason"] = "warmup_window_incomplete"
                return False, metrics

        gain_ok = gain_pct >= cfg.gain_threshold_pct
        checks.append({
            "label": "gain",
            "ok": gain_ok,
            "detail": f"{gain_pct:.3f}% >= {cfg.gain_threshold_pct}%" if gain_ok else f"gain_below_threshold ({gain_pct:.3f}% < {cfg.gain_threshold_pct}%)",
        })
        if not gain_ok:
            metrics["reason"] = "gain_below_threshold"
            return False, metrics

        mid_dec = Decimal(str(mid_price))

        if getattr(cfg, "enable_mtf_regime", False):
            if not completed_closes:
                reason = "mtf_unavailable"
                metrics["mtf_regime"] = "mtf_unavailable"
                metrics["regime"] = "mtf_unavailable"
                checks.append({"label": "mtf_regime", "ok": False, "detail": reason})
                metrics["reason"] = reason
                return False, metrics
            ema_period = _cfg_int(cfg, "mtf_ema_period", 50, minimum=2)
            slope_bars = _cfg_int(cfg, "mtf_slope_bars", 2, minimum=1)
            mid_idx = len(completed_closes) // 2
            cache_key = (
                len(completed_closes),
                completed_closes[0],
                completed_closes[mid_idx],
                completed_closes[-2] if len(completed_closes) >= 2 else None,
                completed_closes[-1],
                ema_period,
                slope_bars,
            )
            cached = self._mtf_cache.get(sym)
            if cached is not None and cached[0] == cache_key:
                ok, reason = cached[1]
            else:
                ok, reason = check_mtf_regime(
                    completed_closes, ema_period=ema_period, slope_bars=slope_bars
                )
                self._mtf_cache[sym] = (cache_key, (ok, reason))
            regime_label = (
                "mtf_uptrend"
                if ok
                else ("mtf_insufficient" if "insufficient" in reason else "mtf_downtrend")
            )
            metrics["mtf_regime"] = regime_label
            metrics["regime"] = regime_label
            checks.append({"label": "mtf_regime", "ok": ok, "detail": reason})
            if not ok:
                metrics["reason"] = reason
                return False, metrics
        else:
            metrics["mtf_regime"] = "unfiltered"
            metrics["regime"] = "unfiltered"

        chase_pct = Decimal(str(getattr(cfg, "chase_guard_pct", 0.0)))
        if chase_pct > Decimal("0"):
            if high_24h is None:
                reason = "chase_guard_unavailable"
                checks.append({"label": "chase_guard", "ok": False, "detail": reason})
                metrics["reason"] = reason
                return False, metrics
            ok, reason = check_chase_guard(
                mid_dec,
                high_24h,
                chase_pct,
                allow_breakout=bool(getattr(cfg, "chase_guard_allow_breakout", False)),
            )
            checks.append({"label": "chase_guard", "ok": ok, "detail": reason})
            if not ok:
                metrics["reason"] = reason
                return False, metrics

        knife_pct = Decimal(str(getattr(cfg, "knife_guard_pct", 0.0)))
        if knife_pct > Decimal("0"):
            if recent_high is None:
                reason = "knife_guard_unavailable"
                checks.append({"label": "knife_guard", "ok": False, "detail": reason})
                metrics["reason"] = reason
                return False, metrics
            ok, reason = check_knife_guard(mid_dec, recent_high, knife_pct)
            checks.append({"label": "knife_guard", "ok": ok, "detail": reason})
            if not ok:
                metrics["reason"] = reason
                return False, metrics

        max_fee_pct = Decimal(str(getattr(cfg, "max_fee_to_target_pct", 0.0)))
        if max_fee_pct > Decimal("0") and target_profit_pct is not None and round_trip_fee_pct is not None:
            ok, reason = check_fee_to_target(
                target_profit_pct,
                round_trip_fee_pct,
                max_fee_to_target_pct=max_fee_pct,
            )
            checks.append({"label": "fee_to_target", "ok": ok, "detail": reason})
            if not ok:
                metrics["reason"] = reason
                return False, metrics

        if candles:
            max_bar_gap = float(getattr(cfg, "max_bar_gap_multiplier", 0.0))
            if max_bar_gap > 0.0 and len(candles) >= 2:
                last_candle = candles[-1]
                if isinstance(last_candle, dict) and last_candle.get("has_bar_gap") is True:
                    reason = "bar_gap_detected"
                    checks.append({"label": "bar_gap", "ok": False, "detail": reason})
                    metrics["reason"] = reason
                    return False, metrics
                prev_ts = _candle_timestamp(candles[-2])
                curr_ts = _candle_timestamp(last_candle)
                if prev_ts is not None and curr_ts is not None:
                    tf_sec = _interval_to_seconds(getattr(cfg, "kline_interval", "1m"))
                    ok, reason = check_bar_gap(
                        prev_ts,
                        curr_ts,
                        tf_sec,
                        max_gap_multiplier=max_bar_gap,
                    )
                    checks.append({"label": "bar_gap", "ok": ok, "detail": reason})
                    if not ok:
                        metrics["reason"] = reason
                        return False, metrics

            min_cs = Decimal(str(getattr(cfg, "candle_min_close_strength", 0.0)))
            min_br = Decimal(str(getattr(cfg, "candle_min_body_ratio", 0.0)))
            if min_cs > Decimal("0") or min_br > Decimal("0"):
                closed_candles = candles[:-1] if len(candles) > 1 else candles
                last_c = closed_candles[-1]
                if (
                    isinstance(last_c, dict)
                    and last_c.get("open") is not None
                    and last_c.get("high") is not None
                    and last_c.get("low") is not None
                    and last_c.get("close") is not None
                ):
                    ok, reason = check_candle_quality(
                        Decimal(str(last_c["open"])),
                        Decimal(str(last_c["high"])),
                        Decimal(str(last_c["low"])),
                        Decimal(str(last_c["close"])),
                        min_close_strength=min_cs,
                        min_body_ratio=min_br,
                    )
                    checks.append({"label": "candle_quality", "ok": ok, "detail": reason})
                    if not ok:
                        metrics["reason"] = reason
                        return False, metrics

        anti_chase_dist = Decimal(str(getattr(cfg, "anti_chase_max_atr_dist", 0.0)))
        atr_exp_ratio = Decimal(str(getattr(cfg, "atr_expansion_min_ratio", 0.0)))
        max_rsi_val = Decimal(str(getattr(cfg, "max_rsi", 0.0)))
        if anti_chase_dist > Decimal("0") or atr_exp_ratio > Decimal("0") or max_rsi_val > Decimal("0"):
            atr_period = _cfg_int(cfg, "atr_period", 14, minimum=2)
            anti_ema_period = _cfg_int(cfg, "anti_chase_ema_period", 20, minimum=2)
            atr_sma_period = _cfg_int(cfg, "atr_expansion_sma_period", 50, minimum=2)
            rsi_period = _cfg_int(cfg, "rsi_period", 14, minimum=2)

            indicator_candles = (candles[:-1] if len(candles) > 1 else candles) if candles else []
            highs, lows, closes = _extract_ohlc(indicator_candles) if indicator_candles else ([], [], [])
            atrs = (
                atr(highs, lows, closes, period=atr_period)
                if (anti_chase_dist > Decimal("0") or atr_exp_ratio > Decimal("0")) and closes
                else []
            )

            if anti_chase_dist > Decimal("0"):
                emas = ema(closes, anti_ema_period) if closes else []
                if not closes or not atrs or not emas:
                    reason = "anti_chase_ema_atr: insufficient indicator history"
                    checks.append({"label": "anti_chase_ema_atr", "ok": False, "detail": reason})
                    metrics["reason"] = reason
                    return False, metrics
                ok, reason = check_anti_chase_ema_atr(
                    mid_dec,
                    emas[-1],
                    atrs[-1],
                    max_atr_distance=anti_chase_dist,
                )
                checks.append({"label": "anti_chase_ema_atr", "ok": ok, "detail": reason})
                if not ok:
                    metrics["reason"] = reason
                    return False, metrics

            if atr_exp_ratio > Decimal("0"):
                if not atrs:
                    reason = "atr_expansion: insufficient ATR history"
                    checks.append({"label": "atr_expansion", "ok": False, "detail": reason})
                    metrics["reason"] = reason
                    return False, metrics
                ok, reason = check_atr_expansion(
                    atrs, sma_period=atr_sma_period, min_ratio=atr_exp_ratio
                )
                checks.append({"label": "atr_expansion", "ok": ok, "detail": reason})
                if not ok:
                    metrics["reason"] = reason
                    return False, metrics

            if max_rsi_val > Decimal("0"):
                rsis = wilder_rsi(closes, period=rsi_period) if closes else []
                if not rsis:
                    reason = "rsi: insufficient history"
                    checks.append({"label": "rsi", "ok": False, "detail": reason})
                    metrics["reason"] = reason
                    return False, metrics
                latest_rsi = rsis[-1]
                ok = latest_rsi <= max_rsi_val
                reason = "ok" if ok else f"rsi_overbought: {latest_rsi:.2f} > {max_rsi_val}"
                checks.append({"label": "rsi", "ok": ok, "detail": reason})
                if not ok:
                    metrics["reason"] = reason
                    return False, metrics

        metrics["reason"] = "signal_triggered"
        mono = time.monotonic()
        last_log = self._last_signal_log_ts.get(sym)
        if last_log is None or (mono - last_log) >= 60.0:
            self._last_signal_log_ts[sym] = mono
            logger.info(
                "Signal triggered for %s: gain=%.3f%%, volume_ratio=%.2fx, spread=%.4f%%",
                sym,
                gain_pct,
                volume_ratio,
                spread_pct,
            )
        return True, metrics
