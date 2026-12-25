"""Comprehensive unit and integration tests for Binance Spot Trading Bot core & API."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from types import SimpleNamespace
from unittest.mock import call, AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from core.database import DatabaseManager
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache
from core.risk_manager import RiskManager
from core.state import SystemState
from core.ws_client import SpeedExecutionEngine
from server.app import create_app
from strategy.scanner import VolatilityDetector
from strategy.trade_policy import evaluate_exit


# ---------------------------------------------------------------------------
# Shared Helpers & Fixtures
# ---------------------------------------------------------------------------


def make_app_config(
    db_path: str = ":memory:",
    bot_admin_token: str = "test-secret-token",
    symbols: list[str] | None = None,
    ws_push_interval_seconds: float = 0.05,
    **risk_overrides: Any,
) -> AppConfig:
    risk_kwargs: dict[str, Any] = {
        "order_quote_usdt": 100.0,
        "max_open_positions": 2,
        "take_profit_pct": 5.0,
        "stop_loss_pct": 1.5,
        "trailing_stop_pct": 1.0,
        "order_timeout_seconds": 60,
        "symbol_cooldown_seconds": 300,
        "daily_max_loss_usdt": 50.0,
    }
    risk_kwargs.update(risk_overrides)
    return AppConfig(
        exchange=ExchangeConfig(
            testnet=True,
            symbols=symbols or ["BTCUSDT", "ETHUSDT"],
            recv_window_ms=5000,
        ),
        strategy=StrategyConfig(
            gain_threshold_pct=2.5,
            window_seconds=300,
            min_volume_multiplier=1.5,
            max_spread_pct=0.25,
            kline_interval="1m",
            kline_limit=100,
        ),
        risk=RiskConfig(**risk_kwargs),
        server=ServerConfig(
            host="127.0.0.1",
            port=8000,
            ws_push_interval_seconds=ws_push_interval_seconds,
        ),
        database=DatabaseConfig(path=db_path),
        binance_api_key="test-key",
        binance_api_secret="test-secret",
        bot_admin_token=bot_admin_token,
    )


def make_filter_cache() -> SymbolFilterCache:
    cache = SymbolFilterCache()
    cache.load_from_exchange_info(
        {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "baseAsset": "BTC",
                    "quoteAsset": "USDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.00001000", "minQty": "0.00001000"},
                        {"filterType": "NOTIONAL", "minNotional": "10.00"},
                    ],
                },
                {
                    "symbol": "ETHUSDT",
                    "baseAsset": "ETH",
                    "quoteAsset": "USDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                        {"filterType": "MIN_NOTIONAL", "minNotional": "10.0"},
                    ],
                },
                {
                    "symbol": "DOGEUSDT",
                    "base_asset": "DOGE",
                    "quote_asset": "USDT",
                    "filters": [
                        {"filter_type": "PRICE_FILTER", "tick_size": "0.00001000"},
                        {"filter_type": "LOT_SIZE", "step_size": "1.0", "min_qty": "10.0"},
                        {"filter_type": "NOTIONAL", "min_notional": "5.0"},
                    ],
                },
            ]
        }
    )
    return cache


@pytest.fixture
def tmp_db(tmp_path: Path) -> DatabaseManager:
    db = DatabaseManager(str(tmp_path / "test_bot.db"))
    yield db
    db.close()


# ---------------------------------------------------------------------------
# 1. SymbolFilterCache Tests
# ---------------------------------------------------------------------------


class TestSymbolFilterCache:
    @pytest.mark.parametrize(
        ("symbol", "raw_price", "expected_price"),
        [
            ("BTCUSDT", Decimal("65432.9999"), Decimal("65432.99")),
            ("BTCUSDT", Decimal("100.019"), Decimal("100.01")),
            ("ETHUSDT", Decimal("3123.49"), Decimal("3123.4")),
            ("ETHUSDT", Decimal("3123.99"), Decimal("3123.9")),
            ("DOGEUSDT", Decimal("0.12345999"), Decimal("0.12345000")),
        ],
    )
    def test_round_price_always_rounds_down_without_drift(
        self, symbol: str, raw_price: Decimal, expected_price: Decimal
    ) -> None:
        cache = make_filter_cache()
        assert cache.round_price(symbol, raw_price) == expected_price

    @pytest.mark.parametrize(
        ("symbol", "raw_qty", "expected_qty"),
        [
            ("BTCUSDT", Decimal("0.12345999"), Decimal("0.12345000")),
            ("ETHUSDT", Decimal("1.9999"), Decimal("1.999")),
            ("DOGEUSDT", Decimal("123.999"), Decimal("123.0")),
            ("DOGEUSDT", Decimal("10.5"), Decimal("10.0")),
        ],
    )
    def test_round_qty_always_rounds_down_without_drift(
        self, symbol: str, raw_qty: Decimal, expected_qty: Decimal
    ) -> None:
        cache = make_filter_cache()
        assert cache.round_qty(symbol, raw_qty) == expected_qty

    def test_format_decimal_fixed_point_no_scientific_or_trailing_zeros(self) -> None:
        assert SymbolFilterCache.format_decimal(Decimal("0.00001000")) == "0.00001"
        assert SymbolFilterCache.format_decimal(Decimal("100.00")) == "100"
        assert SymbolFilterCache.format_decimal(Decimal("1E-7")) == "0.0000001"
        assert SymbolFilterCache.format_decimal(Decimal("0.00000")) == "0"
        assert SymbolFilterCache.format_decimal(Decimal("42.500")) == "42.5"

    def test_is_valid_order_validation(self) -> None:
        cache = make_filter_cache()

        ok, msg = cache.is_valid_order("UNKNOWNUSDT", Decimal("100"), Decimal("1"))
        assert not ok
        assert "Unknown symbol" in msg

        ok, msg = cache.is_valid_order("BTCUSDT", Decimal("60000"), Decimal("0.000005"))
        assert not ok
        assert "min_qty" in msg

        ok, msg = cache.is_valid_order("BTCUSDT", Decimal("100"), Decimal("0.05"))
        assert not ok
        assert "min_notional" in msg

        ok, msg = cache.is_valid_order("BTCUSDT", Decimal("50000"), Decimal("0.001"))
        assert ok
        assert msg == "OK"

    def test_supports_camelcase_snakecase_and_both_notional_types(self) -> None:
        cache = make_filter_cache()

        btc = cache.get_filters("BTCUSDT")
        assert btc is not None
        assert btc.base_asset == "BTC"
        assert btc.quote_asset == "USDT"
        assert btc.tick_size == Decimal("0.01")
        assert btc.step_size == Decimal("0.00001000")
        assert btc.min_notional == Decimal("10.00")

        eth = cache.get_filters("ETHUSDT")
        assert eth is not None
        assert eth.min_notional == Decimal("10.0")

        doge = cache.get_filters("DOGEUSDT")
        assert doge is not None
        assert doge.base_asset == "DOGE"
        assert doge.quote_asset == "USDT"
        assert doge.tick_size == Decimal("0.00001000")
        assert doge.step_size == Decimal("1.0")
        assert doge.min_qty == Decimal("10.0")
        assert doge.min_notional == Decimal("5.0")

    def test_round_qty_and_validation_respect_market_lot_size_step(self) -> None:
        cache = SymbolFilterCache()
        cache.load_from_exchange_info(
            {
                "symbols": [
                    {
                        "symbol": "SOLUSDT",
                        "baseAsset": "SOL",
                        "quoteAsset": "USDT",
                        "filters": [
                            {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "1000"},
                            {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.05", "minQty": "0.05", "maxQty": "500"},
                            {"filterType": "NOTIONAL", "minNotional": "5.0"},
                        ],
                    }
                ]
            }
        )
        # LIMIT uses LOT_SIZE.stepSize (0.001); MARKET uses MARKET_LOT_SIZE.stepSize (0.05)
        assert cache.round_qty("SOLUSDT", Decimal("1.234")) == Decimal("1.234")
        assert cache.round_qty("SOLUSDT", Decimal("1.234"), order_type="MARKET") == Decimal("1.20")
        # Unaligned MARKET qty rejected; aligned MARKET qty accepted
        ok_unaligned, msg = cache.is_valid_order("SOLUSDT", Decimal("100"), Decimal("1.234"), order_type="MARKET")
        assert not ok_unaligned
        assert "market_step_size" in msg
        ok_aligned, _ = cache.is_valid_order("SOLUSDT", Decimal("100"), Decimal("1.20"), order_type="MARKET")
        assert ok_aligned
        # Fallback to LOT_SIZE.stepSize when MARKET_LOT_SIZE.stepSize is 0/absent
        fallback_cache = make_filter_cache()
        assert fallback_cache.round_qty("ETHUSDT", Decimal("1.9999"), order_type="MARKET") == Decimal("1.999")


# ---------------------------------------------------------------------------
# 2. VolatilityDetector Tests
# ---------------------------------------------------------------------------


class TestVolatilityDetector:
    def _detector(self, **overrides: Any) -> VolatilityDetector:
        cfg = StrategyConfig(
            gain_threshold_pct=2.5,
            window_seconds=60,
            min_volume_multiplier=1.5,
            max_spread_pct=0.25,
        )
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return VolatilityDetector(cfg)

    def test_rejects_when_spread_too_wide(self) -> None:
        det = self._detector()
        det.evaluate("BTCUSDT", 100.0, 100.05, latest_volume=200.0, avg_volume=100.0, timestamp=1000.0)
        triggered, metrics = det.evaluate(
            "BTCUSDT",
            best_bid=103.0,
            best_ask=104.0,  # spread ~0.97% > 0.25%
            latest_volume=250.0,
            avg_volume=100.0,
            timestamp=1010.0,
        )
        assert not triggered
        assert metrics["reason"] == "spread_too_wide"

    def test_rejects_when_volume_too_low_or_avg_volume_zero(self) -> None:
        det = self._detector()
        det.evaluate("BTCUSDT", 100.0, 100.05, latest_volume=100.0, avg_volume=100.0, timestamp=1000.0)

        triggered, metrics = det.evaluate(
            "BTCUSDT",
            best_bid=103.0,
            best_ask=103.05,
            latest_volume=120.0,  # 1.2x < 1.5x
            avg_volume=100.0,
            timestamp=1010.0,
        )
        assert not triggered
        assert metrics["reason"] == "volume_too_low"

        triggered_zero, metrics_zero = det.evaluate(
            "BTCUSDT",
            best_bid=103.0,
            best_ask=103.05,
            latest_volume=500.0,
            avg_volume=0.0,
            timestamp=1015.0,
        )
        assert not triggered_zero
        assert metrics_zero["reason"] == "volume_too_low"

    def test_rejects_when_gain_below_threshold(self) -> None:
        det = self._detector()
        det.evaluate("BTCUSDT", 100.0, 100.05, latest_volume=200.0, avg_volume=100.0, timestamp=1000.0)
        triggered, metrics = det.evaluate(
            "BTCUSDT",
            best_bid=101.0,
            best_ask=101.05,  # ~1% < 2.5%
            latest_volume=200.0,
            avg_volume=100.0,
            timestamp=1010.0,
        )
        assert not triggered
        assert metrics["reason"] == "gain_below_threshold"

    def test_triggers_when_gain_spread_and_volume_pass(self) -> None:
        det = self._detector()
        det.evaluate("BTCUSDT", 100.0, 100.05, latest_volume=100.0, avg_volume=100.0, timestamp=1000.0)
        triggered, metrics = det.evaluate(
            "BTCUSDT",
            best_bid=103.0,
            best_ask=103.05,  # ~3% gain, ~0.048% spread
            latest_volume=200.0,  # 2.0x >= 1.5x
            avg_volume=100.0,
            timestamp=1030.0,
        )
        assert triggered
        assert metrics["reason"] == "signal_triggered"
        assert metrics["gain_pct"] >= 2.5
        assert metrics["volume_ratio"] == pytest.approx(2.0)

    def test_prunes_samples_older_than_window_seconds(self) -> None:
        det = self._detector(window_seconds=60)
        # Old sample at t=1000 with low price 100
        det.evaluate("BTCUSDT", 100.0, 100.02, latest_volume=200.0, avg_volume=100.0, timestamp=1000.0)
        # Newer sample at t=1050 with price 103
        det.evaluate("BTCUSDT", 103.0, 103.02, latest_volume=200.0, avg_volume=100.0, timestamp=1050.0)
        # At t=1070, t=1000 is older than 1070 - 60 = 1010 and must be pruned.
        # Oldest remaining is 103.01, so price 103.5 is only ~0.48% gain -> should NOT trigger.
        triggered, metrics = det.evaluate(
            "BTCUSDT",
            best_bid=103.5,
            best_ask=103.52,
            latest_volume=250.0,
            avg_volume=100.0,
            timestamp=1070.0,
        )
        assert not triggered
        assert metrics["reason"] == "gain_below_threshold"
        assert metrics["sample_count"] == 2
        assert metrics["oldest_price"] == pytest.approx(103.01)


# ---------------------------------------------------------------------------
# 3. RiskManager Tests
# ---------------------------------------------------------------------------


class TestRiskManager:
    def _make_risk(self, **overrides: Any) -> tuple[RiskManager, SystemState]:
        state = SystemState()
        cfg = RiskConfig(
            order_quote_usdt=50.0,
            max_open_positions=2,
            take_profit_pct=3.0,
            stop_loss_pct=1.5,
            trailing_stop_pct=1.0,
            order_timeout_seconds=60,
            symbol_cooldown_seconds=300,
            daily_max_loss_usdt=50.0,
        )
        for k, v in overrides.items():
            setattr(cfg, k, v)
        return RiskManager(cfg, state), state

    def test_blocks_when_bot_paused(self) -> None:
        rm, state = self._make_risk()
        state.is_running = False
        allowed, reason = rm.can_open_position("BTCUSDT", now=1000.0)
        assert not allowed
        assert reason == "bot_paused"

    def test_blocks_when_max_open_positions_reached(self) -> None:
        rm, state = self._make_risk(max_open_positions=2)
        state.set_position("BTCUSDT", {"symbol": "BTCUSDT"})
        state.set_position("ETHUSDT", {"symbol": "ETHUSDT"})
        allowed, reason = rm.can_open_position("SOLUSDT", now=1000.0)
        assert not allowed
        assert reason == "max_open_positions_reached"

    def test_blocks_when_daily_loss_circuit_breaker_triggered(self) -> None:
        rm, state = self._make_risk(daily_max_loss_usdt=50.0)
        state.set_daily_pnl(-50.0)
        allowed, reason = rm.can_open_position("BTCUSDT", now=1000.0)
        assert not allowed
        assert reason == "daily_loss_circuit_breaker"

    def test_blocks_during_cooldown_and_allows_after_expiry(self) -> None:
        rm, _state = self._make_risk(symbol_cooldown_seconds=300)
        rm.record_entry("BTCUSDT", now=1000.0)

        allowed_early, reason_early = rm.can_open_position("BTCUSDT", now=1200.0)
        assert not allowed_early
        assert reason_early == "symbol_in_cooldown"

        allowed_after, reason_after = rm.can_open_position("BTCUSDT", now=1300.0)
        assert allowed_after
        assert reason_after == "ok"

    def test_calculate_net_sell_qty_deducts_base_commission_only(self) -> None:
        rm, _state = self._make_risk()
        cache = make_filter_cache()
        fills = [
            {"price": "50000", "qty": "0.00500", "commission": "0.000005", "commissionAsset": "BTC"},
            {"price": "50000", "qty": "0.00500", "commission": "0.001", "commissionAsset": "BNB"},
            {"price": "50000", "qty": "0.00500", "commission": "0.50", "commissionAsset": "USDT"},
        ]
        # executed_qty=0.01500, base BTC commission=0.000005 -> raw net=0.014995 -> stepSize 0.00001 -> 0.01499000
        net = rm.calculate_net_sell_qty(
            symbol="BTCUSDT",
            executed_qty=Decimal("0.01500"),
            fills=fills,
            base_asset="BTC",
            filters=cache,
        )
        assert net == Decimal("0.01499000")

    def test_should_trailing_stop_requires_profit_and_drawdown_from_hwm(self) -> None:
        entry = Decimal("100")
        trailing_pct = Decimal("1.0")
        zero = Decimal("0")

        # Not in profit yet (HWM == entry) -> False even if price drops >1%
        d1 = evaluate_exit(
            entry_price=entry,
            current_price=Decimal("98"),
            high_water_mark=Decimal("100"),
            sl_price=zero,
            tp_price=zero,
            trailing_stop_pct=trailing_pct,
        )
        assert not d1.should_exit
        # In profit (HWM = 105), drop < 1% (104.5 > 103.95) -> False
        d2 = evaluate_exit(
            entry_price=entry,
            current_price=Decimal("104.5"),
            high_water_mark=Decimal("105"),
            sl_price=zero,
            tp_price=zero,
            trailing_stop_pct=trailing_pct,
        )
        assert not d2.should_exit
        # In profit (HWM = 105), drop >= 1% (103.95 == 105 * 0.99) -> True
        d3 = evaluate_exit(
            entry_price=entry,
            current_price=Decimal("103.95"),
            high_water_mark=Decimal("105"),
            sl_price=zero,
            tp_price=zero,
            trailing_stop_pct=trailing_pct,
        )
        assert d3.should_exit and d3.reason == "trailing_stop"
        d4 = evaluate_exit(
            entry_price=entry,
            current_price=Decimal("103.00"),
            high_water_mark=Decimal("105"),
            sl_price=zero,
            tp_price=zero,
            trailing_stop_pct=trailing_pct,
        )
        assert d4.should_exit and d4.reason == "trailing_stop"


# ---------------------------------------------------------------------------
# 4. DatabaseManager Tests
# ---------------------------------------------------------------------------


class TestDatabaseManager:
    def test_wal_journal_mode_enabled(self, tmp_path: Path) -> None:
        db_file = tmp_path / "wal_check.db"
        db = DatabaseManager(str(db_file))
        try:
            conn = sqlite3.connect(str(db_file))
            try:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
                assert str(mode).lower() == "wal"
            finally:
                conn.close()
        finally:
            db.close()

    def test_upsert_trade_audit_and_get_recent(self, tmp_db: DatabaseManager) -> None:
        tmp_db.upsert_trade_audit(
            order_id="1001",
            symbol="btcusdt",
            side="buy",
            order_type="market",
            price=50000.0,
            quantity=0.002,
            executed_qty=0.001,
            status="PARTIALLY_FILLED",
            client_order_id="cid-1",
        )
        # Upsert same order_id updates status and executed_qty
        tmp_db.upsert_trade_audit(
            order_id="1001",
            symbol="BTCUSDT",
            side="BUY",
            order_type="MARKET",
            price=50000.0,
            quantity=0.002,
            executed_qty=0.002,
            status="FILLED",
            client_order_id="cid-1",
        )
        trades = tmp_db.get_recent_trades(limit=10)
        assert len(trades) == 1
        assert trades[0]["order_id"] == "1001"
        assert trades[0]["status"] == "FILLED"
        assert trades[0]["executed_qty"] == pytest.approx(0.002)

    def test_position_crud_and_invalid_column_rejection(self, tmp_db: DatabaseManager) -> None:
        pos_id = tmp_db.create_position(
            symbol="BTCUSDT",
            entry_price=50000.0,
            quantity=0.002,
            high_water_mark=50000.0,
            stop_loss_price=49250.0,
            take_profit_price=51500.0,
        )
        open_positions = tmp_db.get_open_positions()
        assert len(open_positions) == 1
        assert open_positions[0]["id"] == pos_id

        tmp_db.update_position(pos_id, high_water_mark=51000.0)
        assert tmp_db.get_open_positions()[0]["high_water_mark"] == pytest.approx(51000.0)

        with pytest.raises(ValueError, match="Invalid position column"):
            tmp_db.update_position(pos_id, malicious_col="DROP TABLE positions;")

        tmp_db.close_position(pos_id, realized_pnl=12.5, status="CLOSED")
        assert tmp_db.get_open_positions() == []
        assert tmp_db.get_daily_realized_pnl() == pytest.approx(12.5)


# ---------------------------------------------------------------------------
# 5. OrderLifecycleManager Tests
# ---------------------------------------------------------------------------


class TestOrderLifecycleManager:
    def _build_executor(
        self, tmp_db: DatabaseManager, **risk_overrides: Any
    ) -> tuple[OrderLifecycleManager, MagicMock, MagicMock, SystemState]:
        cfg = make_app_config(**risk_overrides)
        state = SystemState()
        filters = make_filter_cache()
        risk_mgr = RiskManager(cfg.risk, state)
        ws_client = MagicMock()
        rest_client = MagicMock()
        executor = OrderLifecycleManager(
            config=cfg,
            ws_client=ws_client,
            rest_client=rest_client,
            filters=filters,
            db=tmp_db,
            risk_manager=risk_mgr,
            state=state,
        )
        return executor, ws_client, rest_client, state

    def test_open_position_and_take_profit_exit(self, tmp_db: DatabaseManager) -> None:
        executor, ws_client, _rest, state = self._build_executor(
            tmp_db, take_profit_pct=3.0, grid_tp_enabled=False
        )
        ws_client.market_buy.return_value = {
            "orderId": 101,
            "clientOrderId": "buy-101",
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00200000",
            "origQty": "0.00200000",
            "fills": [
                {"price": "50000.00", "qty": "0.00200000", "commission": "0.00000200", "commissionAsset": "BTC"}
            ],
        }
        ws_client.market_sell.return_value = {
            "orderId": 102,
            "clientOrderId": "sell-102",
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00199000",
            "fills": [{"price": "51500.00", "qty": "0.00199000", "commission": "0", "commissionAsset": "USDT"}],
        }

        pos = executor.open_position("BTCUSDT", mid_price=50000.0)
        assert pos is not None
        # 0.002 - 0.000002 = 0.001998 -> rounded down to 0.00199
        assert pos["quantity"] == pytest.approx(0.00199)
        assert pos["take_profit_price"] == pytest.approx(51500.0)
        assert pos["stop_loss_price"] == pytest.approx(49250.0)
        assert state.get_position("BTCUSDT") is not None

        # Price below TP and above SL -> no exit
        assert executor.on_price_tick("BTCUSDT", 50500.0) is None
        # Price hits TP -> exits
        exit_info = executor.on_price_tick("BTCUSDT", 51500.0)
        assert exit_info is not None
        assert exit_info["reason"] == "take_profit"
        assert exit_info["realized_pnl"] > 0
        assert state.get_position("BTCUSDT") is None
        assert tmp_db.get_open_positions() == []
        ws_client.market_sell.assert_called_once_with("BTCUSDT", "0.00199")

    def test_stop_loss_exit(self, tmp_db: DatabaseManager) -> None:
        executor, ws_client, _rest, state = self._build_executor(tmp_db)
        ws_client.market_buy.return_value = {
            "orderId": 201,
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00200000",
            "fills": [{"price": "50000.00", "qty": "0.00200000", "commission": "0", "commissionAsset": "BNB"}],
        }
        ws_client.market_sell.return_value = {
            "orderId": 202,
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00200000",
            "fills": [{"price": "49200.00", "qty": "0.00200000"}],
        }

        pos = executor.open_position("BTCUSDT", mid_price=50000.0)
        assert pos is not None
        exit_info = executor.on_price_tick("BTCUSDT", 49200.0)
        assert exit_info is not None
        assert exit_info["reason"] == "stop_loss"
        assert exit_info["realized_pnl"] < 0
        assert state.get_position("BTCUSDT") is None

    def test_trailing_stop_exit(self, tmp_db: DatabaseManager) -> None:
        executor, ws_client, _rest, state = self._build_executor(tmp_db)
        ws_client.market_buy.return_value = {
            "orderId": 301,
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00200000",
            "fills": [{"price": "50000.00", "qty": "0.00200000", "commission": "0", "commissionAsset": "BNB"}],
        }
        ws_client.market_sell.return_value = {
            "orderId": 302,
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00200000",
            "fills": [{"price": "50400.00", "qty": "0.00200000"}],
        }

        pos = executor.open_position("BTCUSDT", mid_price=50000.0)
        assert pos is not None
        # Push HWM to 51000 (in profit, below TP 51500)
        assert executor.on_price_tick("BTCUSDT", 51000.0) is None
        assert state.get_position("BTCUSDT")["high_water_mark"] == pytest.approx(51000.0)

        # Drop >= 1% from 51000 (trigger <= 50490) -> trailing stop triggers
        exit_info = executor.on_price_tick("BTCUSDT", 50400.0)
        assert exit_info is not None
        assert exit_info["reason"] == "trailing_stop"
        assert state.get_position("BTCUSDT") is None

    def test_reconcile_open_orders_retains_on_network_error_and_removes_on_success_or_2011(
        self, tmp_db: DatabaseManager
    ) -> None:
        executor, ws_client, rest_client, state = self._build_executor(tmp_db, order_timeout_seconds=30)
        stale_ts_ms = int((time.time() - 120) * 1000)
        rest_client.get_open_orders.return_value = [
            {"orderId": 1, "symbol": "BTCUSDT", "side": "SELL", "status": "NEW", "time": stale_ts_ms},
            {"orderId": 2, "symbol": "BTCUSDT", "side": "SELL", "status": "NEW", "time": stale_ts_ms},
            {"orderId": 3, "symbol": "ETHUSDT", "side": "SELL", "status": "NEW", "time": stale_ts_ms},
        ]

        def fake_cancel(symbol: str, order_id: int) -> dict[str, Any]:
            if order_id == 1:
                raise ConnectionError("network timeout")
            if order_id == 2:
                raise RuntimeError("APIError(code=-2011): Unknown order sent.")
            return {"orderId": order_id, "status": "CANCELED"}

        ws_client.cancel_order.side_effect = fake_cancel

        result = executor.reconcile_open_orders()
        assert result["failed"] == [1]
        assert sorted(result["canceled"]) == [2, 3]
        assert result["open_orders"] == 1
        # Order 1 stays tracked for retry; 2 and 3 are removed
        assert 1 in executor._tracked_orders
        assert 2 not in executor._tracked_orders
        assert 3 not in executor._tracked_orders
        assert [o["orderId"] for o in state.get_open_orders()] == [1]

    def test_panic_exit_all_halts_cancels_sells_and_closes_db(self, tmp_db: DatabaseManager) -> None:
        executor, ws_client, rest_client, state = self._build_executor(tmp_db)
        pos_id = tmp_db.create_position(
            symbol="BTCUSDT",
            entry_price=50000.0,
            quantity=0.002,
            high_water_mark=50500.0,
            stop_loss_price=49250.0,
            take_profit_price=51500.0,
        )
        state.set_position(
            "BTCUSDT",
            {
                "id": pos_id,
                "symbol": "BTCUSDT",
                "entry_price": 50000.0,
                "quantity": 0.002,
                "high_water_mark": 50500.0,
                "stop_loss_price": 49250.0,
                "take_profit_price": 51500.0,
                "status": "OPEN",
            },
        )
        rest_client.get_open_orders.return_value = [
            {"orderId": 77, "symbol": "BTCUSDT", "side": "SELL", "status": "NEW"}
        ]
        rest_client.get_account.return_value = {
            "balances": [{"asset": "BTC", "free": "0.00200000"}, {"asset": "USDT", "free": "100.0"}]
        }
        ws_client.cancel_order.return_value = {"orderId": 77, "status": "CANCELED"}
        ws_client.market_sell.return_value = {
            "orderId": 88,
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00200000",
            "fills": [{"price": "49900.00", "qty": "0.00200000"}],
        }

        summary = executor.panic_exit_all()
        assert state.is_running is False
        assert summary["canceled_orders"] == 1
        assert summary["closed_positions"] == 1
        assert summary["errors"] == []
        ws_client.cancel_order.assert_called_once_with("BTCUSDT", 77)
        ws_client.market_sell.assert_called_once_with("BTCUSDT", "0.002")
        assert state.get_position("BTCUSDT") is None
        assert tmp_db.get_open_positions() == []

    def test_lock_is_not_held_during_ws_network_calls(self, tmp_db: DatabaseManager) -> None:
        executor, ws_client, _rest, state = self._build_executor(tmp_db)
        lock_acquired_by_other_thread = threading.Event()
        buy_entered = threading.Event()
        allow_buy_finish = threading.Event()

        def slow_market_buy(symbol: str, quote_str: str) -> dict[str, Any]:
            buy_entered.set()
            allow_buy_finish.wait(timeout=2.0)
            return {
                "orderId": 401,
                "status": "FILLED",
                "type": "MARKET",
                "executedQty": "0.00200000",
                "fills": [{"price": "50000.00", "qty": "0.00200000", "commission": "0", "commissionAsset": "BNB"}],
            }

        ws_client.market_buy.side_effect = slow_market_buy

        result_holder: list[Any] = []

        def run_open() -> None:
            result_holder.append(executor.open_position("BTCUSDT", mid_price=50000.0))

        t = threading.Thread(target=run_open)
        t.start()
        assert buy_entered.wait(timeout=2.0)

        # Another thread must be able to acquire executor._lock while market_buy is in flight
        acquired = executor._lock.acquire(blocking=False)
        try:
            if acquired:
                lock_acquired_by_other_thread.set()
        finally:
            if acquired:
                executor._lock.release()

        # Duplicate concurrent open_position on same symbol must be skipped while in-flight
        assert executor.open_position("BTCUSDT", mid_price=50000.0) is None

        allow_buy_finish.set()
        t.join(timeout=2.0)

        assert lock_acquired_by_other_thread.is_set()
        assert len(result_holder) == 1 and result_holder[0] is not None
        assert state.get_position("BTCUSDT") is not None

    def test_market_sell_with_zero_executed_qty_keeps_position_open_and_skips_pnl(
        self, tmp_db: DatabaseManager
    ) -> None:
        executor, ws_client, _rest, state = self._build_executor(tmp_db)
        ws_client.market_buy.return_value = {
            "orderId": 501,
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00200000",
            "fills": [{"price": "50000.00", "qty": "0.00200000", "commission": "0", "commissionAsset": "BNB"}],
        }
        ws_client.market_sell.return_value = {
            "orderId": 502,
            "status": "EXPIRED",
            "type": "MARKET",
            "executedQty": "0.00000000",
            "fills": [],
        }

        pos = executor.open_position("BTCUSDT", mid_price=50000.0)
        assert pos is not None

        # Price hits TP, but market_sell returns executedQty=0 (EXPIRED)
        exit_info = executor.on_price_tick("BTCUSDT", 51500.0)
        assert exit_info is None
        assert state.get_position("BTCUSDT") is not None
        assert state.daily_pnl == pytest.approx(0.0)
        assert len(tmp_db.get_open_positions()) == 1

    def test_market_sell_partial_fill_calculates_pnl_using_executed_qty(
        self, tmp_db: DatabaseManager
    ) -> None:
        executor, ws_client, _rest, state = self._build_executor(tmp_db)
        ws_client.market_buy.return_value = {
            "orderId": 601,
            "status": "FILLED",
            "type": "MARKET",
            "executedQty": "0.00200000",
            "fills": [{"price": "50000.00", "qty": "0.00200000", "commission": "0", "commissionAsset": "BNB"}],
        }
        ws_client.market_sell.return_value = {
            "orderId": 602,
            "status": "PARTIALLY_FILLED",
            "type": "MARKET",
            "executedQty": "0.00100000",
            "fills": [{"price": "51500.00", "qty": "0.00100000"}],
        }

        pos = executor.open_position("BTCUSDT", mid_price=50000.0)
        assert pos is not None

        exit_info = executor.on_price_tick("BTCUSDT", 51500.0)
        assert exit_info is not None
        # PnL = (51500 - 50000) * 0.001 = 1.50 USDT (not 3.00 USDT for 0.002)
        assert exit_info["quantity"] == pytest.approx(0.001)
        assert exit_info["realized_pnl"] == pytest.approx(1.5)
        assert state.daily_pnl == pytest.approx(1.5)


# ---------------------------------------------------------------------------
# 6. SpeedExecutionEngine Tests
# ---------------------------------------------------------------------------


def _resp(data):
    """WebsocketApiResponse stand-in: .data() returns the given payload."""
    return SimpleNamespace(data=lambda: data)


def _fake_ws(engine) -> None:
    """Attach a mocked SDK client and a loop that runs coroutines inline."""
    engine.client = MagicMock()
    engine.client.websocket_api.order_place = AsyncMock()
    engine.client.websocket_api.order_cancel = AsyncMock()
    engine._loop = SimpleNamespace(run=lambda coro, timeout: asyncio.run(coro), stop=MagicMock())


class TestSpeedExecutionEngine:
    def test_failover_to_rest_when_ws_returns_invalid_order_id(self) -> None:
        rest_client = MagicMock()
        rest_client.new_market_buy.return_value = {"orderId": 999, "status": "FILLED"}
        rest_client.new_market_sell.return_value = {"orderId": 998, "status": "FILLED"}
        rest_client.cancel_order.return_value = {"orderId": 997, "status": "CANCELED"}
        state = SystemState()

        engine = SpeedExecutionEngine(
            api_key="k",
            api_secret="s",
            rest_client=rest_client,
            state=state,
            testnet=True,
        )
        engine._started = True
        _fake_ws(engine)

        # Missing orderId -> failover to REST (never fabricate fake orderId) with shared clientOrderId
        rest_client.get_order.side_effect = RuntimeError("code=-2013 not found")
        engine.client.websocket_api.order_place.return_value = _resp({"status": "ACK"})
        resp_buy = engine.market_buy("BTCUSDT", "100")
        assert resp_buy == {"orderId": 999, "status": "FILLED"}
        ws_buy_cid = engine.client.websocket_api.order_place.call_args.kwargs["new_client_order_id"]
        assert ws_buy_cid and len(ws_buy_cid) <= 36 and re.fullmatch(r"[a-zA-Z0-9_-]+", ws_buy_cid)
        rest_client.new_market_buy.assert_called_once_with(
            "BTCUSDT", "100", new_client_order_id=ws_buy_cid
        )

        # Non-int / bool orderId -> failover to REST with shared clientOrderId
        engine.client.websocket_api.order_place.return_value = _resp({"orderId": True})
        resp_sell = engine.market_sell("BTCUSDT", "0.002")
        assert resp_sell == {"orderId": 998, "status": "FILLED"}
        ws_sell_cid = engine.client.websocket_api.order_place.call_args.kwargs["new_client_order_id"]
        assert ws_sell_cid and len(ws_sell_cid) <= 36 and re.fullmatch(r"[a-zA-Z0-9_-]+", ws_sell_cid)
        assert ws_sell_cid != ws_buy_cid
        rest_client.new_market_sell.assert_called_once_with(
            "BTCUSDT", "0.002", new_client_order_id=ws_sell_cid
        )

        # Valid integer orderId nested under "result" -> uses WS response directly
        engine.client.websocket_api.order_cancel.return_value = _resp({"result": {"orderId": 555, "status": "CANCELED"}})
        resp_cancel = engine.cancel_order("BTCUSDT", 555)
        assert resp_cancel == {"orderId": 555, "status": "CANCELED"}
        rest_client.cancel_order.assert_not_called()

    def test_on_user_data_updates_state_for_balances_and_execution_reports(self) -> None:
        rest_client = MagicMock()
        state = SystemState()
        callback = MagicMock()
        engine = SpeedExecutionEngine(
            api_key="k",
            api_secret="s",
            rest_client=rest_client,
            state=state,
            on_execution_report=callback,
        )

        # outboundAccountPosition updates balances
        engine._on_user_data(
            {
                "e": "outboundAccountPosition",
                "B": [
                    {"a": "USDT", "f": "250.50", "l": "0.00"},
                    {"a": "BTC", "f": "0.01500000", "l": "0.00"},
                ],
            }
        )
        assert state.balance_usdt == pytest.approx(250.50)
        assert state.get_asset_balance("BTC") == pytest.approx(0.015)

        # executionReport NEW adds order; FILLED removes it
        new_event = {"e": "executionReport", "s": "BTCUSDT", "i": 42, "X": "NEW"}
        engine._on_user_data(new_event)
        assert len(state.get_open_orders()) == 1
        callback.assert_called_with(new_event)

        filled_event = {"e": "executionReport", "s": "BTCUSDT", "i": 42, "X": "FILLED"}
        engine._on_user_data(filled_event)
        assert state.get_open_orders() == []
        assert callback.call_count == 2

    def test_ws_order_place_passes_exact_strings_and_unwraps_result(self) -> None:
        rest_client = MagicMock()
        engine = SpeedExecutionEngine(
            api_key="k", api_secret="s", rest_client=rest_client, state=SystemState(), testnet=True
        )
        engine._started = True
        _fake_ws(engine)
        api = engine.client.websocket_api
        api.order_place.return_value = _resp({"result": {"orderId": 777, "status": "FILLED"}})

        assert engine.market_buy("BTCUSDT", "100.00", new_client_order_id="cid-1") == {"orderId": 777, "status": "FILLED"}
        kw = api.order_place.call_args.kwargs
        assert kw["quote_order_qty"] == "100.00" and "quantity" not in kw
        engine.market_sell("BTCUSDT", "0.00200", new_client_order_id="ms-1")
        assert api.order_place.call_args.kwargs["quantity"] == "0.00200"
        engine.stop_loss_limit_sell("BTCUSDT", "0.002", "49000.0", "48900.0", new_client_order_id="sll-1")
        kw = api.order_place.call_args.kwargs
        assert (kw["quantity"], kw["stop_price"], kw["price"]) == ("0.002", "49000.0", "48900.0")
        rest_client.get_order.assert_not_called()
        rest_client.new_market_buy.assert_not_called()

    def test_ws_order_place_json_payload_has_exact_string_values(self) -> None:
        import asyncio
        from binance_common.configuration import ConfigurationWebSocketAPI
        from binance_sdk_spot.spot import Spot

        cfg = ConfigurationWebSocketAPI(api_key="k", api_secret="s")
        engine = SpeedExecutionEngine(
            api_key="k", api_secret="s", rest_client=MagicMock(), state=SystemState()
        )
        sent = []

        async def fake_send(self, payload, connection=None, **kw):
            sent.append(payload)
            fut = asyncio.get_running_loop().create_future()
            fut.set_result({"id": payload["id"], "status": 200, "result": {"orderId": 5}, "rateLimits": []})
            return fut

        client = Spot(config_ws_api=cfg)
        engine.client = client
        engine._loop = SimpleNamespace(run=lambda c, t: asyncio.run(c), stop=MagicMock())
        engine._started = True
        client.websocket_api.connections = [MagicMock()]
        with patch("binance_common.websocket.WebSocketCommon.send_message", fake_send), patch.object(
            client.websocket_api, "_pick_request_connection", return_value=MagicMock(is_session_log_on=False)
        ):
            assert engine.market_buy("BTCUSDT", "100.00", new_client_order_id="cid-1")["orderId"] == 5
        assert sent, "no payload reached the SDK transport"
        params = sent[0]["params"]
        assert params["quoteOrderQty"] == "100.00"
        assert params["side"] == "BUY" and params["type"] == "MARKET"
        assert "quantity" not in params

    def test_ws_deterministic_reject_raises_without_rest(self) -> None:
        rest_client = MagicMock()
        engine = SpeedExecutionEngine(
            api_key="k", api_secret="s", rest_client=rest_client, state=SystemState()
        )
        engine._started = True
        _fake_ws(engine)
        api = engine.client.websocket_api
        api.order_place.return_value = _resp({"error": {"code": -2010, "msg": "Account has insufficient balance"}})
        with pytest.raises(Exception, match="-2010"):
            engine.market_buy("BTCUSDT", "100")
        api.order_cancel.return_value = _resp({"error": {"code": -2011, "msg": "Unknown order sent."}})
        with pytest.raises(Exception, match="-2011"):
            engine.cancel_order("BTCUSDT", 5)
        rest_client.get_order.assert_not_called()
        rest_client.new_market_buy.assert_not_called()
        rest_client.cancel_order.assert_not_called()

    @pytest.mark.parametrize("data", ["Websocket Reconnect", {"error": "timeout"}, {"error": "connection_closed"}])
    def test_ws_transport_failures_are_ambiguous_probe_then_rest(self, data) -> None:
        rest_client = MagicMock()
        rest_client.get_order.side_effect = RuntimeError("code=-2013 not found")
        rest_client.new_market_buy.return_value = {"orderId": 1, "status": "FILLED"}
        rest_client.cancel_order.return_value = {"orderId": 9, "status": "CANCELED"}
        engine = SpeedExecutionEngine(
            api_key="k", api_secret="s", rest_client=rest_client, state=SystemState(), recv_window_ms=40
        )
        engine._started = True
        _fake_ws(engine)
        api = engine.client.websocket_api
        api.order_place.return_value = _resp(data)
        api.order_cancel.return_value = _resp(data)
        assert engine.market_buy("BTCUSDT", "100.5", new_client_order_id="mb-1")["orderId"] == 1
        # Probed again after recvWindow closes, before the buy is resent.
        assert rest_client.get_order.call_args_list == [call("BTCUSDT", orig_client_order_id="mb-1")] * 2
        rest_client.new_market_buy.assert_called_once_with("BTCUSDT", "100.5", new_client_order_id="mb-1")
        assert engine.cancel_order("BTCUSDT", 9)["orderId"] == 9

    def test_on_user_data_accepts_real_sdk_model(self) -> None:
        from binance_common.utils import parse_user_event
        from binance_sdk_spot.websocket_api.models import UserDataStreamEventsResponse

        state = SystemState()
        callback = MagicMock()
        engine = SpeedExecutionEngine(
            api_key="k", api_secret="s", rest_client=MagicMock(), state=state, on_execution_report=callback
        )
        evt = {
            "e": "executionReport", "E": 1, "s": "BTCUSDT", "c": "x", "S": "BUY", "o": "LIMIT", "f": "GTC",
            "q": "1.00", "p": "10.00", "P": "0", "F": "0", "g": -1, "C": "", "x": "NEW", "X": "NEW",
            "r": "NONE", "i": 42, "l": "0", "z": "0", "L": "0", "n": "0", "N": None, "T": 1, "t": -1,
            "I": 1, "w": True, "m": False, "M": False, "O": 1, "Z": "0", "Y": "0", "Q": "0", "W": 1, "V": "NONE",
        }
        engine._on_user_data(parse_user_event(evt, UserDataStreamEventsResponse))
        order = state.get_open_orders()[0]
        assert order["orderId"] == 42 and order["order_id"] == 42 and order["status"] == "NEW"
        sent = callback.call_args.args[0]
        assert sent["e"] == "executionReport" and sent["i"] == 42 and sent["X"] == "NEW" and sent["s"] == "BTCUSDT"

        oap = {"e": "outboundAccountPosition", "E": 2, "u": 2, "B": [{"a": "USDT", "f": "250.5", "l": "0.0"}]}
        engine._on_user_data(parse_user_event(oap, UserDataStreamEventsResponse))
        assert state.asset_balances["USDT"] == pytest.approx(250.5)

    def test_ed25519_private_key_signs_ws_api_without_secret(self, tmp_path: Path) -> None:
        import base64
        from binance_common.models import WebsocketApiOptions
        from binance_common.utils import ws_api_payload
        from binance_sdk_spot.spot import Spot
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519

        priv = ed25519.Ed25519PrivateKey.generate()
        pem = priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        pem_path = tmp_path / "ed25519.pem"
        pem_path.write_bytes(pem)

        engine = SpeedExecutionEngine(
            api_key="ed-key",
            api_secret="",
            rest_client=MagicMock(),
            state=SystemState(),
            testnet=True,
            private_key_path=str(pem_path),
        )
        api = Spot(config_ws_api=engine._cfg).websocket_api
        assert type(api.signer).__name__ == "EdDSASigScheme"
        signed = ws_api_payload(
            engine._cfg,
            {"method": "userDataStream.subscribe.signature", "params": {"recvWindow": 5000}},
            WebsocketApiOptions(signer=api.signer, api_key=True, is_signed=True, skip_auth=False),
        )
        sig = signed["params"]["signature"]
        assert len(sig) == 88
        query = "&".join(f"{k}={v}" for k, v in sorted(signed["params"].items()) if k != "signature")
        priv.public_key().verify(base64.b64decode(sig), query.encode("utf-8"))

    def test_on_user_data_unwraps_ws_api_v3_event_envelope(self) -> None:
        state = SystemState()
        callback = MagicMock()
        engine = SpeedExecutionEngine(
            api_key="k",
            api_secret="s",
            rest_client=MagicMock(),
            state=state,
            on_execution_report=callback,
        )
        engine._on_user_data(
            {
                "subscriptionId": 0,
                "event": {
                    "e": "outboundAccountPosition",
                    "B": [{"a": "USDT", "f": "123.45", "l": "0.00"}],
                },
            }
        )
        assert state.balance_usdt == pytest.approx(123.45)

        inner_new = {
            "e": "executionReport",
            "s": "ETHUSDT",
            "i": 77,
            "S": "SELL",
            "o": "STOP_LOSS_LIMIT",
            "p": "1500.00",
            "q": "0.01",
            "z": "0",
            "X": "NEW",
        }
        engine._on_user_data({"subscriptionId": 0, "event": inner_new})
        orders = state.get_open_orders()
        assert len(orders) == 1
        assert orders[0]["orderId"] == 77
        assert orders[0]["symbol"] == "ETHUSDT"
        assert orders[0]["side"] == "SELL"
        assert orders[0]["type"] == "STOP_LOSS_LIMIT"
        assert orders[0]["price"] == "1500.00"
        assert orders[0]["origQty"] == "0.01"
        assert orders[0]["status"] == "NEW"
        callback.assert_called_once_with(inner_new)

        engine._on_user_data({"subscriptionId": 0, "event": {**inner_new, "X": "FILLED"}})
        assert state.get_open_orders() == []

    def test_log_throttling_for_circuit_breaker_and_signal_triggered(self, caplog) -> None:
        state = SystemState()
        state.is_running = True
        state.add_realized_pnl(-100.0)
        rm = RiskManager(make_app_config().risk, state)
        with caplog.at_level("WARNING"):
            assert rm.can_open_position("BTCUSDT") == (False, "daily_loss_circuit_breaker")
            assert rm.can_open_position("BTCUSDT") == (False, "daily_loss_circuit_breaker")
        breaker_logs = [r for r in caplog.records if "Daily loss circuit breaker active" in r.message]
        assert len(breaker_logs) == 1

        cfg = make_app_config().strategy
        cfg.gain_threshold_pct = 0.0
        cfg.min_volume_multiplier = 0.0
        cfg.max_spread_pct = 5.0
        cfg.use_mtf_regime = False
        cfg.max_rsi = 0.0
        det = VolatilityDetector(cfg)
        with caplog.at_level("INFO"):
            ok1, _ = det.evaluate("BTCUSDT", best_bid=99.9, best_ask=100.0, latest_volume=10.0, avg_volume=10.0, timestamp=1.0)
            ok2, _ = det.evaluate("BTCUSDT", best_bid=100.9, best_ask=101.0, latest_volume=10.0, avg_volume=10.0, timestamp=2.0)
        assert ok1 is True and ok2 is True
        sig_logs = [r for r in caplog.records if "Signal triggered for BTCUSDT" in r.message]
        assert len(sig_logs) == 1


# ---------------------------------------------------------------------------
# 7. FastAPI Server & Auth Tests
# ---------------------------------------------------------------------------


class TestFastApiServerAndAuth:
    def _make_client(self) -> tuple[TestClient, SystemState, MagicMock, MagicMock, str]:
        token = "super-secret-admin-token"
        cfg = make_app_config(bot_admin_token=token)
        state = SystemState()
        executor = MagicMock()
        executor.panic_exit_all.return_value = {
            "canceled_orders": 1,
            "closed_positions": 1,
            "errors": [],
        }
        rest_client = MagicMock()
        rest_client.get_klines.return_value = [
            [1700000000000, "50000", "50100", "49900", "50050", "12.5"],
        ]
        app = create_app(config=cfg, state=state, executor=executor, rest_client=rest_client)
        return TestClient(app), state, executor, rest_client, token

    def test_health_no_auth_required(self) -> None:
        client, _state, _exec, _rest, _token = self._make_client()
        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "running" in data
        assert "setup_required" in data

    def test_panic_exit_requires_valid_bearer_token(self) -> None:
        client, _state, executor, _rest, token = self._make_client()

        assert client.post("/api/v1/control/panic-exit").status_code == 401
        assert (
            client.post(
                "/api/v1/control/panic-exit",
                headers={"Authorization": "Bearer wrong-token"},
            ).status_code
            == 401
        )
        executor.panic_exit_all.assert_not_called()

        resp = client.post(
            "/api/v1/control/panic-exit",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "executed"
        assert body["canceled_orders"] == 1
        assert body["closed_positions"] == 1
        executor.panic_exit_all.assert_called_once()

    def test_protected_rest_endpoints_enforce_auth_and_work_with_token(self) -> None:
        client, state, _exec, rest_client, token = self._make_client()
        headers = {"Authorization": f"Bearer {token}"}

        # Unauthenticated rejected
        assert client.get("/api/v1/status").status_code == 401
        assert client.get("/api/v1/candles/BTCUSDT").status_code == 401
        assert client.post("/api/v1/control/toggle").status_code == 401

        # Authenticated status
        status_resp = client.get("/api/v1/status", headers=headers)
        assert status_resp.status_code == 200
        assert status_resp.json()["symbols"] == ["BTCUSDT", "ETHUSDT"]

        # Authenticated candles (falls back to rest_client when empty)
        candles_resp = client.get("/api/v1/candles/BTCUSDT", headers=headers)
        assert candles_resp.status_code == 200
        data = candles_resp.json()
        assert data["symbol"] == "BTCUSDT"
        assert len(data["candles"]) == 1
        assert data["candles"][0]["close"] == pytest.approx(50050.0)
        rest_client.get_klines.assert_called_once()

        # Authenticated toggle
        initial = state.is_running
        toggle_resp = client.post("/api/v1/control/toggle", headers=headers)
        assert toggle_resp.status_code == 200
        assert toggle_resp.json() == {"is_running": not initial}
        assert state.is_running is (not initial)

    def test_ws_stream_rejects_invalid_token_and_streams_with_valid_token(self) -> None:
        client, _state, _exec, _rest, token = self._make_client()

        with pytest.raises(WebSocketDisconnect) as exc_wrong:
            with client.websocket_connect("/ws/stream") as ws:
                ws.send_json({"type": "auth", "token": "invalid"})
                ws.receive_json()
        assert exc_wrong.value.code == 1008

        with client.websocket_connect("/ws/stream") as ws:
            ws.send_json({"type": "auth", "token": token})
            payload = ws.receive_json()
            assert "is_running" in payload
            assert "balance_usdt" in payload
            assert payload["symbols"] == ["BTCUSDT", "ETHUSDT"]

    def test_ui_serves_index_html(self) -> None:
        client, _state, _exec, _rest, _token = self._make_client()
        resp = client.get("/ui")
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        assert "<html" in resp.text.lower()

    def test_candles_rejects_unconfigured_symbol_before_calling_rest(self) -> None:
        client, _state, _exec, rest_client, token = self._make_client()
        headers = {"Authorization": f"Bearer {token}"}

        resp = client.get("/api/v1/candles/SOLUSDT", headers=headers)
        assert resp.status_code == 400
        assert "SOLUSDT" in resp.json()["detail"]
        rest_client.get_klines.assert_not_called()
