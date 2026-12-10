"""Unit tests for Multi-Step Grid Take-Profit, Dust-Merge, and Anti-Inflation DB Rollup."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ScreenerConfig,
    ServerConfig,
    StrategyConfig,
    _normalize_grid_tp_steps,
)
from core.database import DatabaseManager
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.risk_manager import RiskManager
from core.state import SystemState
from strategy.trade_policy import GridTpStep, evaluate_grid_take_profit


def _make_cfg(*, enable_sl: bool = True) -> AppConfig:
    return AppConfig(
        exchange=ExchangeConfig(testnet=True, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            paper_trading=False,
            armed_for_live_orders=True,
            order_quote_usdt=40.0,
            stop_loss_pct=1.5,
            take_profit_pct=4.5,
            trailing_stop_pct=1.0,
            breakeven_trigger_pct=1.5,
            breakeven_fee_buffer_pct=0.2,
            estimated_fee_rate_pct=0.1,
            enable_exchange_stop_loss=enable_sl,
            grid_tp_enabled=True,
            grid_tp_steps=[
                {"target_pct": 2.0, "sell_share_pct": 50.0},
                {"target_pct": 4.5, "sell_share_pct": 50.0},
            ],
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=":memory:"),
        screener=ScreenerConfig(),
    )


def _make_filters() -> SymbolFilterCache:
    cache = SymbolFilterCache()
    cache._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal("5.0"),
    )
    return cache


def test_grid_tp_pure_decimal_upsize_and_dust_merge():
    steps = [
        GridTpStep(target_pct=Decimal("2.2"), sell_share_pct=Decimal("50.0")),
        GridTpStep(target_pct=Decimal("4.5"), sell_share_pct=Decimal("50.0")),
    ]
    # Position ~$9.00 on 20 USDT capital (entry 100 -> price 103 => net gain +2.8% > +2.2%)
    # 50% of 0.09 BTC = 0.045 ($4.635 < $5.00 min_notional) => upsize to ~$5.10 (~0.0495)
    # Remainder ~0.0405 ($4.17 < $5.50 dust merge threshold) => merges into full final exit!
    dec_small = evaluate_grid_take_profit(
        entry_price=Decimal("100"),
        current_price=Decimal("103"),
        initial_qty=Decimal("0.09"),
        remaining_qty=Decimal("0.09"),
        steps=steps,
        executed_steps=[],
        min_notional=Decimal("5.0"),
        fee_rate_pct=Decimal("0.1"),
    )
    assert dec_small.should_sell is True
    assert dec_small.is_final_exit is True
    assert dec_small.sell_qty == Decimal("0.09")

    # Larger $25 position leaves ~$12.87 remainder (> $5.50), so executes cleanly as partial leg 1
    dec_large = evaluate_grid_take_profit(
        entry_price=Decimal("100"),
        current_price=Decimal("103"),
        initial_qty=Decimal("0.25"),
        remaining_qty=Decimal("0.25"),
        steps=steps,
        executed_steps=[],
        min_notional=Decimal("5.0"),
        fee_rate_pct=Decimal("0.1"),
    )
    assert dec_large.should_sell is True
    assert dec_large.is_final_exit is False
    assert dec_large.step_index == 0
    assert dec_large.sell_qty == Decimal("0.125")


def test_executor_partial_grid_tp_rearms_sl_and_db_rollup_prevents_inflation(tmp_path: Path):
    cfg = _make_cfg(enable_sl=True)
    db = DatabaseManager(str(tmp_path / "grid.db"))
    try:
        state = SystemState()
        state.is_running = True
        state.update_balance("USDT", 100.0)
        state.update_balance("BTC", 0.4000)

        rest = MagicMock()
        ws = MagicMock()
        # Partial sell 0.2000 @ 102.5 (= $20.50); later final close 0.2000 @ 105.0 (= $21.00)
        ws.market_sell.side_effect = [
            {
                "orderId": 201,
                "status": "FILLED",
                "type": "MARKET",
                "executedQty": "0.2000",
                "cummulativeQuoteQty": "20.50",
                "fills": [{"price": "102.5", "qty": "0.2000", "commission": "0.02", "commissionAsset": "USDT"}],
            },
            {
                "orderId": 202,
                "status": "FILLED",
                "type": "MARKET",
                "executedQty": "0.2000",
                "cummulativeQuoteQty": "21.00",
                "fills": [{"price": "105.0", "qty": "0.2000", "commission": "0.02", "commissionAsset": "USDT"}],
            },
        ]
        ws.stop_loss_limit_sell.side_effect = [{"orderId": 999}]

        rm = RiskManager(cfg.risk, state, db)
        ex = OrderLifecycleManager(
            config=cfg,
            ws_client=ws,
            rest_client=rest,
            filters=_make_filters(),
            db=db,
            risk_manager=rm,
            state=state,
        )

        pid = db.create_position(
            symbol="BTCUSDT",
            entry_price=100.0,
            quantity=0.4000,
            high_water_mark=100.0,
            stop_loss_price=98.5,
            take_profit_price=104.5,
            entry_fee_usdt=0.04,
            trade_group_id="grp_test_1",
            initial_quantity=0.4000,
        )
        db.update_position(pid, protective_order_id=888)
        state.set_position(
            "BTCUSDT",
            {
                "id": pid,
                "symbol": "BTCUSDT",
                "entry_price": 100.0,
                "quantity": 0.4000,
                "initial_quantity": 0.4000,
                "high_water_mark": 100.0,
                "stop_loss_price": 98.5,
                "take_profit_price": 104.5,
                "entry_fee_usdt": 0.04,
                "protective_order_id": 888,
                "trade_group_id": "grp_test_1",
                "executed_grid_steps_json": "[]",
                "status": "OPEN",
            },
        )

        res1 = ex.on_price_tick("BTCUSDT", 102.5)
        assert res1 is not None
        assert res1["partial"] is True
        assert res1["reason"] == "grid_tp_1"

        pos_after = state.get_position("BTCUSDT")
        assert pos_after is not None
        assert float(pos_after["quantity"]) == pytest.approx(0.2, rel=1e-6)
        assert pos_after["executed_grid_steps_json"] == "[0]"
        assert pos_after["protective_order_id"] == 999
        assert float(pos_after["stop_loss_price"]) > 100.0  # Breakeven ratchet engaged!
        ws.stop_loss_limit_sell.assert_called_once()

        # Simulate remaining free balance updated on exchange
        state.update_balance("BTC", 0.2000)
        res2 = ex.on_price_tick("BTCUSDT", 105.0)
        assert res2 is not None
        assert res2["reason"] == "take_profit"
        assert state.get_position("BTCUSDT") is None

        # Verify anti-inflation rollup combines both legs into 1 logical trade!
        metrics = db.get_performance_metrics()
        assert metrics["total_trades"] == 1
        assert metrics["wins"] == 1
        assert metrics["losses"] == 0
        assert metrics["net_pnl"] > 1.3  # ~0.46 + ~0.96 combined
    finally:
        db.close()


def test_grid_tp_config_validation_rejects_bad_shares_or_order():
    with pytest.raises(ValueError, match="sum to 100.0"):
        _normalize_grid_tp_steps([{"target_pct": 2.0, "sell_share_pct": 40.0}])
    with pytest.raises(ValueError, match="strictly ascending"):
        _normalize_grid_tp_steps(
            [
                {"target_pct": 3.0, "sell_share_pct": 50.0},
                {"target_pct": 2.0, "sell_share_pct": 50.0},
            ]
        )
