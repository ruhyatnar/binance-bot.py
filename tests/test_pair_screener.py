"""Unit tests for ADX indicator, ScreenerConfig, SymbolFilterCache.ensure_loaded, and TrendPairScreener."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ScreenerConfig,
    ServerConfig,
    StrategyConfig,
    load_config,
    save_config_atomic,
    validate_and_apply_runtime_patch,
)
from core.filters import SymbolFilterCache
from strategy.indicators import adx
from strategy.pair_screener import TrendPairScreener


def _make_klines(
    closes: list[float],
    spread: float = 0.01,
) -> list[list[Any]]:
    """Build synthetic Binance kline arrays [open_time, open, high, low, close, volume, ...]."""
    klines: list[list[Any]] = []
    for idx, close in enumerate(closes):
        open_p = closes[idx - 1] if idx > 0 else close
        high_p = max(open_p, close) * (1.0 + spread)
        low_p = min(open_p, close) * (1.0 - spread)
        klines.append(
            [
                idx * 60_000,
                f"{open_p:.6f}",
                f"{high_p:.6f}",
                f"{low_p:.6f}",
                f"{close:.6f}",
                "1000.0",
            ]
        )
    return klines


def _uptrend_klines(n: int = 81, start: float = 100.0) -> list[list[Any]]:
    # Steady uptrend with mild pullbacks so RSI stays inside [45, 75] and ADX >= 18
    closes: list[float] = []
    price = start
    for i in range(n):
        if i % 4 == 3:
            price *= 0.996
        else:
            price *= 1.0045
        closes.append(price)
    return _make_klines(closes, spread=0.004)


def _downtrend_klines(n: int = 80, start: float = 200.0) -> list[list[Any]]:
    closes: list[float] = []
    price = start
    for i in range(n):
        if i % 4 == 3:
            price *= 1.004
        else:
            price *= 0.994
        closes.append(price)
    return _make_klines(closes, spread=0.004)


def _symbol_info(
    symbol: str,
    *,
    quote_asset: str = "USDT",
    status: str = "TRADING",
    spot_allowed: bool = True,
    quote_market_allowed: bool = True,
) -> dict[str, Any]:
    base = symbol.replace(quote_asset, "") or "BASE"
    return {
        "symbol": symbol,
        "baseAsset": base,
        "quoteAsset": quote_asset,
        "status": status,
        "isSpotTradingAllowed": spot_allowed,
        "quoteOrderQtyMarketAllowed": quote_market_allowed,
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
            {"filterType": "NOTIONAL", "minNotional": "5.0"},
        ],
    }


def _ticker(
    symbol: str,
    *,
    quote_volume: float = 10_000_000.0,
    bid: float = 100.0,
    ask: float = 100.1,
    change_pct: float = 2.5,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "quoteVolume": str(quote_volume),
        "bidPrice": str(bid),
        "askPrice": str(ask),
        "priceChangePercent": str(change_pct),
    }


class FakeRestClient:
    def __init__(
        self,
        exchange_info: dict[str, Any],
        tickers: list[dict[str, Any]],
        klines_by_symbol: dict[str, list[list[Any]]],
    ) -> None:
        self.exchange_info = exchange_info
        self.tickers = tickers
        self.klines_by_symbol = klines_by_symbol
        self.exchange_info_calls = 0
        self.partial_exchange_info_calls: list[list[str]] = []
        self.kline_calls: list[str] = []

    def get_spot_trading_exchange_info(self) -> dict[str, Any]:
        self.exchange_info_calls += 1
        return self.exchange_info

    def get_exchange_info(self, symbols: list[str]) -> dict[str, Any]:
        self.partial_exchange_info_calls.append(list(symbols))
        wanted = {s.upper() for s in symbols}
        return {
            "symbols": [
                s for s in self.exchange_info.get("symbols", []) if s["symbol"] in wanted
            ]
        }

    def get_all_24hr_tickers(self) -> list[dict[str, Any]]:
        return self.tickers

    def get_klines(self, symbol: str, interval: str = "15m", limit: int = 100) -> list[list[Any]]:
        self.kline_calls.append(symbol)
        return self.klines_by_symbol.get(symbol, [])


# ---------------------------------------------------------------------------
# 1. ADX Indicator tests
# ---------------------------------------------------------------------------


def test_adx_returns_none_when_insufficient_data() -> None:
    vals = [Decimal("100") + Decimal(i) for i in range(28)]  # 2*14 + 1 = 29 required
    assert adx(vals, vals, vals, period=14) is None


def test_adx_uptrend_vs_downtrend_pure_decimal() -> None:
    up_highs = [Decimal("100") + Decimal(i) * Decimal("1.5") for i in range(45)]
    up_lows = [h - Decimal("1.0") for h in up_highs]
    up_closes = [h - Decimal("0.3") for h in up_highs]

    up_res = adx(up_highs, up_lows, up_closes, period=14)
    assert up_res is not None
    up_adx, up_plus_di, up_minus_di = up_res
    assert all(isinstance(v, Decimal) for v in up_res)
    assert up_adx > Decimal("25")
    assert up_plus_di > up_minus_di

    dn_highs = [Decimal("200") - Decimal(i) * Decimal("1.5") for i in range(45)]
    dn_lows = [h - Decimal("1.0") for h in dn_highs]
    dn_closes = [h - Decimal("0.7") for h in dn_highs]

    dn_res = adx(dn_highs, dn_lows, dn_closes, period=14)
    assert dn_res is not None
    dn_adx, dn_plus_di, dn_minus_di = dn_res
    assert dn_adx > Decimal("25")
    assert dn_minus_di > dn_plus_di


# ---------------------------------------------------------------------------
# 2. ScreenerConfig & SymbolFilterCache.ensure_loaded tests
# ---------------------------------------------------------------------------


def test_screener_config_load_patch_and_atomic_save(tmp_path: Path) -> None:
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        yaml.safe_dump(
            {
                "exchange": {"symbols": ["BTCUSDT"]},
                "screener": {
                    "enabled": True,
                    "top_n_symbols": 4,
                    "denylist_symbols": ["usdcusdt", "FDUSDUSDT"],
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = load_config(str(yaml_path), env_path=None)
    assert cfg.screener.enabled is True
    assert cfg.screener.top_n_symbols == 4
    assert cfg.screener.denylist_symbols == ["USDCUSDT", "FDUSDUSDT"]

    patched = validate_and_apply_runtime_patch(
        cfg,
        {
            "screener": {
                "top_n_symbols": 6,
                "min_adx": 20.0,
                "denylist_symbols": ["tusdusdt", "PAXGUSDT", "tusdusdt"],
            }
        },
    )
    assert patched["screener"]["top_n_symbols"] == 6
    assert cfg.screener.min_adx == 20.0
    assert cfg.screener.denylist_symbols == ["TUSDUSDT", "PAXGUSDT"]

    save_config_atomic(cfg, str(yaml_path))
    persisted = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert persisted["screener"]["top_n_symbols"] == 6
    assert persisted["screener"]["denylist_symbols"] == ["TUSDUSDT", "PAXGUSDT"]


def test_symbol_filter_cache_ensure_loaded_only_fetches_missing() -> None:
    rest = FakeRestClient(
        exchange_info={
            "symbols": [
                _symbol_info("BTCUSDT"),
                _symbol_info("ETHUSDT"),
                _symbol_info("SOLUSDT"),
            ]
        },
        tickers=[],
        klines_by_symbol={},
    )
    cache = SymbolFilterCache(rest_client=rest)
    cache.ensure_loaded(["BTCUSDT", "ETHUSDT"])
    assert rest.partial_exchange_info_calls == [["BTCUSDT", "ETHUSDT"]]

    # Second call should only fetch SOLUSDT
    cache.ensure_loaded(["BTCUSDT", "SOLUSDT"])
    assert rest.partial_exchange_info_calls == [["BTCUSDT", "ETHUSDT"], ["SOLUSDT"]]
    assert cache.get_filters("SOLUSDT") is not None


# ---------------------------------------------------------------------------
# 3. TrendPairScreener Stage 1 / Stage 2 / Hysteresis / Quarantine / Fallback
# ---------------------------------------------------------------------------


def test_screener_stage1_and_stage2_filters_and_uptrend_vs_downtrend() -> None:
    exchange_info = {
        "symbols": [
            _symbol_info("SOLUSDT"),
            _symbol_info("ADAUSDT"),
            _symbol_info("BTCUPUSDT"),  # leveraged token -> excluded
            _symbol_info("USDCUSDT"),  # denylisted -> excluded
            _symbol_info("ETHBTC", quote_asset="BTC"),  # non-USDT -> excluded
            _symbol_info("HALTUSDT", status="BREAK"),  # non-TRADING -> excluded
            _symbol_info("NOSPOTUSDT", spot_allowed=False),  # spot disallowed -> excluded
            _symbol_info("NOQUSDT", quote_market_allowed=False),  # quoteOrderQty disallowed -> excluded
            _symbol_info("QUARUSDT"),  # quarantined -> excluded
        ]
    }
    tickers = [
        _ticker("SOLUSDT", quote_volume=50_000_000.0, bid=100.0, ask=100.05),
        _ticker("ADAUSDT", quote_volume=40_000_000.0, bid=1.0, ask=1.0005),
        _ticker("BTCUPUSDT", quote_volume=90_000_000.0),
        _ticker("USDCUSDT", quote_volume=90_000_000.0),
        _ticker("ETHBTC", quote_volume=90_000_000.0),
        _ticker("HALTUSDT", quote_volume=90_000_000.0),
        _ticker("NOSPOTUSDT", quote_volume=90_000_000.0),
        _ticker("NOQUSDT", quote_volume=90_000_000.0),
        _ticker("QUARUSDT", quote_volume=90_000_000.0),
    ]
    klines = {
        "SOLUSDT": _uptrend_klines(),
        "ADAUSDT": _downtrend_klines(),
    }
    rest = FakeRestClient(exchange_info, tickers, klines)
    filters = SymbolFilterCache(rest_client=rest)
    cfg = ScreenerConfig(enabled=True, top_n_symbols=1, candidate_pool_size=10)
    screener = TrendPairScreener(
        rest,
        cfg,
        testnet=False,
        seed_symbols=["BTCUSDT"],
        filters=filters,
        sleep_fn=lambda _: None,
    )

    result = screener.scan(quarantined_symbols=["QUARUSDT"])
    assert result.error is None
    assert result.mode == "DYNAMIC"
    assert result.fallback_used is False
    assert result.active_symbols == ["SOLUSDT"]
    assert result.total_evaluated == 2  # only SOLUSDT and ADAUSDT passed Stage 1
    assert filters.get_filters("SOLUSDT") is not None

    by_sym = {c.symbol: c for c in result.candidates}
    assert by_sym["SOLUSDT"].trend_direction == "UP"
    assert by_sym["SOLUSDT"].role == "ACTIVE"
    assert by_sym["ADAUSDT"].trend_direction == "DOWN"
    assert by_sym["ADAUSDT"].role == "REJECTED"
    assert by_sym["SOLUSDT"].score > by_sym["ADAUSDT"].score

    # Second scan within TTL should reuse cached exchange_info
    screener.scan(quarantined_symbols=["QUARUSDT"])
    assert rest.exchange_info_calls == 1


def test_screener_hysteresis_retain_score_bonus() -> None:
    exchange_info = {
        "symbols": [
            _symbol_info("AAAUSDT"),
            _symbol_info("BBBUSDT"),
        ]
    }
    # Identical klines & spread; BBBUSDT has slightly higher volume, but AAAUSDT is currently active
    tickers = [
        _ticker("AAAUSDT", quote_volume=10_000_000.0, bid=100.0, ask=100.05),
        _ticker("BBBUSDT", quote_volume=12_000_000.0, bid=100.0, ask=100.05),
    ]
    up = _uptrend_klines()
    rest = FakeRestClient(exchange_info, tickers, {"AAAUSDT": up, "BBBUSDT": up})
    cfg = ScreenerConfig(enabled=True, top_n_symbols=1, retain_score_bonus=5.0)
    screener = TrendPairScreener(rest, cfg, testnet=False, sleep_fn=lambda _: None)

    res = screener.scan(current_active_symbols=["AAAUSDT"])
    assert res.active_symbols == ["AAAUSDT"]
    by_sym = {c.symbol: c for c in res.candidates}
    assert by_sym["AAAUSDT"].score > by_sym["BBBUSDT"].score
    assert by_sym["AAAUSDT"].reason == "uptrend_retained"


def test_screener_testnet_fallback_fills_remaining_slots_and_skips_quarantined() -> None:
    exchange_info = {
        "symbols": [
            _symbol_info("SOLUSDT"),
            _symbol_info("ADAUSDT"),
        ]
    }
    # Low testnet volume (2000 USDT) passes testnet_min_quote_volume_usdt=1000
    # Wide testnet spread (1.0%) passes testnet_max_spread_pct=1.50
    tickers = [
        _ticker("SOLUSDT", quote_volume=2_000.0, bid=100.0, ask=101.0),
        _ticker("ADAUSDT", quote_volume=2_000.0, bid=1.0, ask=1.01),
    ]
    klines = {
        "SOLUSDT": _uptrend_klines(),
        "ADAUSDT": _downtrend_klines(),
    }
    rest = FakeRestClient(exchange_info, tickers, klines)
    cfg = ScreenerConfig(enabled=True, top_n_symbols=3)
    screener = TrendPairScreener(
        rest,
        cfg,
        testnet=True,
        seed_symbols=["BTCUSDT", "ETHUSDT", "XRPUSDT"],
        sleep_fn=lambda _: None,
    )

    res = screener.scan(quarantined_symbols=["ETHUSDT"])
    assert res.mode == "FALLBACK"
    assert res.fallback_used is True
    assert res.active_symbols == ["SOLUSDT", "BTCUSDT", "XRPUSDT"]
    assert "ETHUSDT" not in res.active_symbols


def test_screener_uses_configurable_indicator_periods_and_atr_band() -> None:
    exchange_info = {"symbols": [_symbol_info("SOLUSDT")]}
    tickers = [_ticker("SOLUSDT", quote_volume=10_000_000.0, bid=100.0, ask=100.05)]
    # Only 20 closed klines: rejected under default slow EMA(50), accepted under custom slow EMA(10)/ADX(6)
    klines = {"SOLUSDT": _uptrend_klines(n=21)}
    rest = FakeRestClient(exchange_info, tickers, klines)
    cfg = ScreenerConfig(
        enabled=True,
        top_n_symbols=1,
        ema_fast_period=5,
        ema_slow_period=10,
        adx_period=6,
        rsi_period=6,
        atr_period=6,
        atr_score_min_pct=0.05,
        atr_score_max_pct=3.0,
    )
    screener = TrendPairScreener(rest, cfg, testnet=False, sleep_fn=lambda _: None)
    res = screener.scan()
    assert res.active_symbols == ["SOLUSDT"]
    assert res.candidates[0].role == "ACTIVE"


def test_w4_1_screener_all_downtrend_enters_cash_mode_without_seed_backfill() -> None:
    exchange_info = {
        "symbols": [
            _symbol_info("BTCUSDT"),
            _symbol_info("SOLUSDT"),
            _symbol_info("XRPUSDT"),
        ]
    }
    tickers = [
        _ticker("BTCUSDT", quote_volume=50_000_000.0, bid=100.0, ask=100.05),
        _ticker("SOLUSDT", quote_volume=20_000_000.0, bid=100.0, ask=100.05),
        _ticker("XRPUSDT", quote_volume=15_000_000.0, bid=1.0, ask=1.0005),
    ]
    down = _downtrend_klines()
    rest = FakeRestClient(exchange_info, tickers, {"BTCUSDT": down, "SOLUSDT": down, "XRPUSDT": down})
    cfg = ScreenerConfig(enabled=True, top_n_symbols=3)
    screener = TrendPairScreener(
        rest,
        cfg,
        testnet=False,
        seed_symbols=["BTCUSDT", "SOLUSDT", "XRPUSDT"],
        sleep_fn=lambda _: None,
    )

    res = screener.scan()
    assert res.mode == "CASH"
    assert res.active_symbols == []
    assert res.fallback_used is False
    assert len(res.candidates) == 3
    assert all(c.role == "REJECTED" and c.trend_direction == "DOWN" for c in res.candidates)

    # Un-evaluated seed (not in pool) may still backfill while evaluated DOWN seeds remain skipped
    screener_partial = TrendPairScreener(
        rest,
        cfg,
        testnet=False,
        seed_symbols=["BTCUSDT", "ETHUSDT"],
        sleep_fn=lambda _: None,
    )
    res_partial = screener_partial.scan()
    assert res_partial.mode == "FALLBACK"
    assert res_partial.fallback_used is True
    assert res_partial.active_symbols == ["ETHUSDT"]
    by_sym = {c.symbol: c for c in res_partial.candidates}
    assert by_sym["BTCUSDT"].role == "REJECTED"
    assert by_sym["ETHUSDT"].role == "FALLBACK"
