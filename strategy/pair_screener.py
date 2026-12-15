"""Dynamic Trend-Following Pair Screener for Binance Spot USDT markets."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable, Iterable, Optional

from core.config import ScreenerConfig
from strategy.indicators import adx, atr, ema, wilder_rsi

logger = logging.getLogger(__name__)

_LEVERAGED_SUFFIXES = ("UPUSDT", "DOWNUSDT", "BULLUSDT", "BEARUSDT")


@dataclass
class ScreenedCandidate:
    symbol: str
    score: float
    trend_direction: str
    adx: float
    plus_di: float
    minus_di: float
    rsi: float
    ema_fast: float
    ema_slow: float
    atr_pct: float
    price_change_pct: float
    quote_volume_usdt: float
    spread_pct: float
    role: str
    reason: str
    high_24h: float = 0.0


@dataclass
class ScreenerResult:
    scanned_at: float
    mode: str
    active_symbols: list[str]
    candidates: list[ScreenedCandidate]
    total_evaluated: int
    fallback_used: bool
    error: Optional[str] = None


def _is_leveraged_token(symbol: str) -> bool:
    upper = symbol.upper()
    return any(upper.endswith(suffix) for suffix in _LEVERAGED_SUFFIXES)


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _to_decimal(val: Any) -> Decimal:
    return Decimal(str(val))


class TrendPairScreener:
    """Two-stage Spot USDT pair screener scoring trend-following candidates."""

    def __init__(
        self,
        rest_client: Any,
        config: ScreenerConfig,
        *,
        testnet: bool = True,
        seed_symbols: Optional[list[str]] = None,
        filters: Optional[Any] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        kline_sleep_seconds: float = 0.05,
        exchange_info_ttl_seconds: float = 3600.0,
    ) -> None:
        self.rest_client = rest_client
        self.config = config
        self.testnet = testnet
        self.seed_symbols = [s.strip().upper() for s in (seed_symbols or []) if s.strip()]
        self.filters = filters
        self.sleep_fn = sleep_fn or time.sleep
        self.kline_sleep_seconds = max(0.0, float(kline_sleep_seconds))
        self.exchange_info_ttl_seconds = max(1.0, float(exchange_info_ttl_seconds))

        self._cached_exchange_info: Optional[dict[str, Any]] = None
        self._exchange_info_fetched_at: float = 0.0

    def _get_exchange_info(self, now: float) -> dict[str, Any]:
        if (
            self._cached_exchange_info is not None
            and (now - self._exchange_info_fetched_at) < self.exchange_info_ttl_seconds
        ):
            return self._cached_exchange_info

        info = self.rest_client.get_spot_trading_exchange_info()
        if isinstance(info, dict) and (info.get("symbols") or []):
            self._cached_exchange_info = info
            self._exchange_info_fetched_at = now
            if self.filters is not None and hasattr(self.filters, "load_from_exchange_info"):
                self.filters.load_from_exchange_info(info)
            return info
        return info if isinstance(info, dict) else {}

    def _stage1_filter(
        self,
        exchange_info: dict[str, Any],
        tickers: list[dict[str, Any]],
        quarantined_set: set[str],
    ) -> list[dict[str, Any]]:
        denylist = {s.strip().upper() for s in self.config.denylist_symbols}
        eligible_symbols: set[str] = set()

        for sym_info in exchange_info.get("symbols") or []:
            if not isinstance(sym_info, dict):
                continue
            symbol = str(sym_info.get("symbol", "")).upper()
            if not symbol:
                continue
            if str(sym_info.get("quoteAsset", "")).upper() != "USDT":
                continue
            if str(sym_info.get("status", "")).upper() != "TRADING":
                continue
            if not bool(sym_info.get("isSpotTradingAllowed", False)):
                continue
            if not bool(sym_info.get("quoteOrderQtyMarketAllowed", False)):
                continue
            if _is_leveraged_token(symbol):
                continue
            if symbol in denylist or symbol in quarantined_set:
                continue
            eligible_symbols.add(symbol)

        min_vol = (
            self.config.testnet_min_quote_volume_usdt
            if self.testnet
            else self.config.min_quote_volume_usdt
        )
        max_spread = (
            self.config.testnet_max_spread_pct
            if self.testnet
            else self.config.max_spread_pct
        )

        pool: list[dict[str, Any]] = []
        for ticker in tickers:
            if not isinstance(ticker, dict):
                continue
            symbol = str(ticker.get("symbol", "")).upper()
            if symbol not in eligible_symbols:
                continue
            quote_vol = _to_float(ticker.get("quoteVolume"), 0.0)
            if quote_vol < min_vol:
                continue
            bid = _to_float(ticker.get("bidPrice"), 0.0)
            ask = _to_float(ticker.get("askPrice"), 0.0)
            if bid <= 0.0 or ask <= 0.0 or ask < bid:
                continue
            spread_pct = ((ask - bid) / bid) * 100.0
            if spread_pct > max_spread:
                continue

            pool.append(
                {
                    "symbol": symbol,
                    "quote_volume_usdt": quote_vol,
                    "spread_pct": spread_pct,
                    "price_change_pct": _to_float(ticker.get("priceChangePercent"), 0.0),
                    "high_24h": _to_float(ticker.get("highPrice"), 0.0),
                }
            )

        pool.sort(key=lambda item: item["quote_volume_usdt"], reverse=True)
        return pool[: max(1, int(self.config.candidate_pool_size))]

    def _evaluate_candidate(
        self,
        item: dict[str, Any],
        klines: list[Any],
        current_active_set: set[str],
        max_spread: float,
    ) -> ScreenedCandidate:
        symbol = item["symbol"]
        quote_vol = item["quote_volume_usdt"]
        spread_pct = item["spread_pct"]
        price_change_pct = item["price_change_pct"]
        high_24h = _to_float(item.get("high_24h"), 0.0)

        highs: list[Decimal] = []
        lows: list[Decimal] = []
        closes: list[Decimal] = []
        closed_klines = klines[:-1] if len(klines) > 1 else klines
        for k in closed_klines:
            if not isinstance(k, (list, tuple)) or len(k) < 5:
                continue
            highs.append(_to_decimal(k[2]))
            lows.append(_to_decimal(k[3]))
            closes.append(_to_decimal(k[4]))

        ema_fast_p = max(2, int(getattr(self.config, "ema_fast_period", 20)))
        ema_slow_p = max(ema_fast_p + 1, int(getattr(self.config, "ema_slow_period", 50)))
        adx_p = max(2, int(getattr(self.config, "adx_period", 14)))
        rsi_p = max(2, int(getattr(self.config, "rsi_period", 14)))
        atr_p = max(2, int(getattr(self.config, "atr_period", 14)))
        atr_min = float(getattr(self.config, "atr_score_min_pct", 0.2))
        atr_max = float(getattr(self.config, "atr_score_max_pct", 5.0))
        min_required = max(ema_slow_p + 2, 2 * adx_p + 1, rsi_p + 1, atr_p + 1)

        if len(closes) < min_required:
            return ScreenedCandidate(
                symbol=symbol,
                score=0.0,
                trend_direction="FLAT",
                adx=0.0,
                plus_di=0.0,
                minus_di=0.0,
                rsi=0.0,
                ema_fast=0.0,
                ema_slow=0.0,
                atr_pct=0.0,
                price_change_pct=price_change_pct,
                quote_volume_usdt=quote_vol,
                spread_pct=spread_pct,
                role="REJECTED",
                reason="insufficient_klines",
            )

        ema_fast_series = ema(closes, ema_fast_p)
        ema_slow_series = ema(closes, ema_slow_p)
        adx_tuple = adx(highs, lows, closes, adx_p)
        rsi_series = wilder_rsi(closes, rsi_p)
        atr_series = atr(highs, lows, closes, atr_p)

        if not ema_fast_series or len(ema_slow_series) < 2 or adx_tuple is None or not rsi_series or not atr_series:
            return ScreenedCandidate(
                symbol=symbol,
                score=0.0,
                trend_direction="FLAT",
                adx=0.0,
                plus_di=0.0,
                minus_di=0.0,
                rsi=0.0,
                ema_fast=0.0,
                ema_slow=0.0,
                atr_pct=0.0,
                price_change_pct=price_change_pct,
                quote_volume_usdt=quote_vol,
                spread_pct=spread_pct,
                role="REJECTED",
                reason="insufficient_indicators",
            )

        ema_fast_val = float(ema_fast_series[-1])
        ema_slow_val = float(ema_slow_series[-1])
        ema_slow_prev = float(ema_slow_series[-2])
        ema_slow_slope = ema_slow_val - ema_slow_prev

        adx_val = float(adx_tuple[0])
        plus_di_val = float(adx_tuple[1])
        minus_di_val = float(adx_tuple[2])
        rsi_val = float(rsi_series[-1])
        last_close = float(closes[-1])
        atr_pct = (float(atr_series[-1]) / last_close * 100.0) if last_close > 0 else 0.0

        if ema_fast_val > ema_slow_val and ema_slow_slope > 0.0 and plus_di_val > minus_di_val:
            trend_direction = "UP"
        elif ema_fast_val < ema_slow_val and ema_slow_slope < 0.0 and minus_di_val > plus_di_val:
            trend_direction = "DOWN"
        else:
            trend_direction = "FLAT"

        # Composite score (0..100)
        score = 0.0
        if trend_direction == "UP":
            score += 35.0
        elif ema_fast_val > ema_slow_val:
            score += 15.0

        # ADX strength (0..25)
        if plus_di_val > minus_di_val:
            score += min(25.0, max(0.0, (adx_val / 40.0) * 25.0))
        else:
            score += min(5.0, max(0.0, (adx_val / 40.0) * 5.0))

        # RSI sweet spot (0..15)
        if self.config.min_rsi <= rsi_val <= self.config.max_rsi:
            mid_rsi = (self.config.min_rsi + self.config.max_rsi) / 2.0
            half_band = max(1.0, (self.config.max_rsi - self.config.min_rsi) / 2.0)
            closeness = max(0.0, 1.0 - abs(rsi_val - mid_rsi) / half_band)
            score += 5.0 + 10.0 * closeness

        # Volatility / ATR% (0..15)
        if atr_min <= atr_pct <= atr_max:
            score += 15.0
        elif atr_pct > 0.0:
            score += 5.0

        # Spread tightness (0..10)
        if max_spread > 0:
            spread_ratio = max(0.0, min(1.0, 1.0 - (spread_pct / max_spread)))
            score += 10.0 * spread_ratio

        # Eligibility checks
        reasons: list[str] = []
        if trend_direction != "UP":
            reasons.append(f"trend={trend_direction}")
        if adx_val < self.config.min_adx:
            reasons.append(f"adx={adx_val:.1f}<{self.config.min_adx:.1f}")
        if rsi_val < self.config.min_rsi or rsi_val > self.config.max_rsi:
            reasons.append(f"rsi={rsi_val:.1f}")

        eligible = len(reasons) == 0
        if eligible and symbol in current_active_set:
            score = min(100.0, score + float(self.config.retain_score_bonus))
            reason = "uptrend_retained"
        elif eligible:
            reason = "uptrend_qualified"
        else:
            reason = ",".join(reasons)

        score = round(min(100.0, max(0.0, score)), 2)
        return ScreenedCandidate(
            symbol=symbol,
            score=score,
            trend_direction=trend_direction,
            adx=round(adx_val, 2),
            plus_di=round(plus_di_val, 2),
            minus_di=round(minus_di_val, 2),
            rsi=round(rsi_val, 2),
            ema_fast=round(ema_fast_val, 8),
            ema_slow=round(ema_slow_val, 8),
            atr_pct=round(atr_pct, 4),
            price_change_pct=round(price_change_pct, 2),
            quote_volume_usdt=round(quote_vol, 2),
            spread_pct=round(spread_pct, 4),
            role="CANDIDATE" if eligible else "REJECTED",
            reason=reason,
            high_24h=high_24h,
        )

    def scan(
        self,
        *,
        current_active_symbols: Optional[Iterable[str]] = None,
        quarantined_symbols: Optional[Iterable[str]] = None,
    ) -> ScreenerResult:
        """Run a full two-stage trend-following pair scan."""
        now = time.time()
        current_active_set = {s.strip().upper() for s in (current_active_symbols or []) if s.strip()}
        quarantined_set = {s.strip().upper() for s in (quarantined_symbols or []) if s.strip()}

        try:
            exchange_info = self._get_exchange_info(now)
            tickers = self.rest_client.get_all_24hr_tickers()
            pool = self._stage1_filter(exchange_info, tickers, quarantined_set)

            max_spread = (
                self.config.testnet_max_spread_pct
                if self.testnet
                else self.config.max_spread_pct
            )

            candidates: list[ScreenedCandidate] = []
            for idx, item in enumerate(pool):
                if idx > 0 and self.kline_sleep_seconds > 0:
                    self.sleep_fn(self.kline_sleep_seconds)
                try:
                    klines = self.rest_client.get_klines(
                        item["symbol"],
                        interval=self.config.trend_kline_interval,
                        limit=self.config.trend_kline_limit,
                    )
                except Exception as exc:
                    logger.warning("Screener kline fetch failed for %s: %s", item["symbol"], exc)
                    continue
                try:
                    cand = self._evaluate_candidate(item, klines, current_active_set, max_spread)
                except Exception as exc:
                    logger.warning("Screener candidate evaluation failed for %s: %s", item.get("symbol"), exc)
                    continue
                candidates.append(cand)

            eligible = [c for c in candidates if c.role == "CANDIDATE"]
            eligible.sort(key=lambda c: (c.score, c.quote_volume_usdt), reverse=True)

            top_n = max(1, int(self.config.top_n_symbols))
            active_symbols: list[str] = []
            for cand in eligible[:top_n]:
                cand.role = "ACTIVE"
                active_symbols.append(cand.symbol)

            denylist = {s.strip().upper() for s in self.config.denylist_symbols}
            fallback_used = False
            if len(active_symbols) < top_n:
                by_symbol = {c.symbol: c for c in candidates}
                for seed in self.seed_symbols:
                    if len(active_symbols) >= top_n:
                        break
                    if seed in active_symbols or seed in quarantined_set or seed in denylist:
                        continue
                    if seed in by_symbol and by_symbol[seed].trend_direction == "DOWN":
                        continue
                    active_symbols.append(seed)
                    fallback_used = True
                    if seed in by_symbol:
                        by_symbol[seed].role = "FALLBACK"
                        by_symbol[seed].reason = f"seed_fallback({by_symbol[seed].reason})"
                    else:
                        candidates.append(
                            ScreenedCandidate(
                                symbol=seed,
                                score=0.0,
                                trend_direction="FLAT",
                                adx=0.0,
                                plus_di=0.0,
                                minus_di=0.0,
                                rsi=0.0,
                                ema_fast=0.0,
                                ema_slow=0.0,
                                atr_pct=0.0,
                                price_change_pct=0.0,
                                quote_volume_usdt=0.0,
                                spread_pct=0.0,
                                role="FALLBACK",
                                reason="seed_fallback",
                            )
                        )

            candidates.sort(
                key=lambda c: (
                    0 if c.role == "ACTIVE" else 1 if c.role == "FALLBACK" else 2 if c.role == "CANDIDATE" else 3,
                    -c.score,
                    -c.quote_volume_usdt,
                )
            )
            if not active_symbols:
                mode = "CASH"
                fallback_used = False
            elif fallback_used:
                mode = "FALLBACK"
            else:
                mode = "DYNAMIC"
            return ScreenerResult(
                scanned_at=now,
                mode=mode,
                active_symbols=active_symbols,
                candidates=candidates,
                total_evaluated=len(pool),
                fallback_used=fallback_used,
                error=None,
            )
        except Exception as exc:
            logger.error("TrendPairScreener scan failed: %s", exc)
            denylist = {s.strip().upper() for s in self.config.denylist_symbols}
            fallback_syms = [
                s for s in self.seed_symbols if s not in quarantined_set and s not in denylist
            ][: max(1, int(self.config.top_n_symbols))]
            return ScreenerResult(
                scanned_at=now,
                mode="ERROR",
                active_symbols=fallback_syms,
                candidates=[],
                total_evaluated=0,
                fallback_used=bool(fallback_syms),
                error=str(exc),
            )
