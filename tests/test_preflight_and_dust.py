from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.config import AppConfig, DatabaseConfig, ExchangeConfig, RiskConfig, ServerConfig, StrategyConfig
from core.executor import OrderLifecycleManager
from core.filters import SymbolFilterCache, SymbolFilters
from core.risk_manager import RiskManager
from core.state import SystemState


def test_dust_position_marked_closed_dust_without_calling_market_sell() -> None:
    cfg = AppConfig(
        exchange=ExchangeConfig(),
        strategy=StrategyConfig(),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
    )
    filters = SymbolFilterCache()
    filters._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal("10.0"),
    )
    state = SystemState()
    state.set_position(
        "BTCUSDT",
        {
            "id": 42,
            "symbol": "BTCUSDT",
            "entry_price": 50000.0,
            "quantity": 0.00001,
            "high_water_mark": 50000.0,
            "stop_loss_price": 49000.0,
            "take_profit_price": 51000.0,
            "entry_fee_usdt": 0.0,
        },
    )

    db = MagicMock()
    ws_client = MagicMock()
    rest_client = MagicMock()
    notifier = MagicMock()
    risk = RiskManager(cfg, state)

    executor = OrderLifecycleManager(
        config=cfg,
        state=state,
        db=db,
        rest_client=rest_client,
        ws_client=ws_client,
        filters=filters,
        risk_manager=risk,
        notifier=notifier,
    )

    # Trigger stop-loss exit
    result = executor.on_price_tick("BTCUSDT", 48000.0)

    assert result is None
    ws_client.market_sell.assert_not_called()
    db.close_position.assert_called_once_with(
        42,
        realized_pnl=0.0,
        status="CLOSED_DUST",
        exit_reason="dust",
    )
    assert state.get_position("BTCUSDT") is None


def test_exit_below_min_notional_with_nonzero_sell_qty_marks_closed_dust() -> None:
    cfg = AppConfig(
        exchange=ExchangeConfig(),
        strategy=StrategyConfig(),
        risk=RiskConfig(),
        server=ServerConfig(),
        database=DatabaseConfig(),
    )
    filters = SymbolFilterCache()
    filters._filters["BTCUSDT"] = SymbolFilters(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        step_size=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal("10.0"),
    )
    state = SystemState()
    state.set_position(
        "BTCUSDT",
        {
            "id": 43,
            "symbol": "BTCUSDT",
            "entry_price": 50000.0,
            "quantity": 0.0001,
            "high_water_mark": 50000.0,
            "stop_loss_price": 49000.0,
            "take_profit_price": 51000.0,
            "entry_fee_usdt": 0.0,
        },
    )

    db = MagicMock()
    ws_client = MagicMock()
    rest_client = MagicMock()
    notifier = MagicMock()
    risk = RiskManager(cfg, state)

    executor = OrderLifecycleManager(
        config=cfg,
        state=state,
        db=db,
        rest_client=rest_client,
        ws_client=ws_client,
        filters=filters,
        risk_manager=risk,
        notifier=notifier,
    )

    # sell_qty == 0.0001 (> 0 and >= min_qty), but notional 0.0001 * 48000 = 4.80 < min_notional (10.0)
    result = executor.on_price_tick("BTCUSDT", 48000.0)

    assert result is None
    ws_client.market_sell.assert_not_called()
    db.close_position.assert_called_once_with(
        43,
        realized_pnl=0.0,
        status="CLOSED_DUST",
        exit_reason="dust",
    )
    assert state.get_position("BTCUSDT") is None


def test_check_env_drift_detects_missing_or_leaked_keys(tmp_path: Path) -> None:
    from scripts.check_env_drift import check_env_drift

    env_file = tmp_path / ".env"
    example_file = tmp_path / ".env.example"

    env_file.write_text(
        "BINANCE_API_KEY=real_key_123\n"
        "BINANCE_API_SECRET=real_secret_456\n",
        encoding="utf-8",
    )
    example_file.write_text(
        "BINANCE_API_KEY=your_api_key_here\n"
        "BINANCE_API_SECRET=super_secret_leaked_value_999\n"
        "MISSING_IN_ENV=placeholder\n",
        encoding="utf-8",
    )

    ok, issues = check_env_drift(env_file, example_file)
    assert ok is False
    joined = "\n".join(issues)
    assert "MISSING_IN_ENV" in joined
    assert "BINANCE_API_SECRET" in joined
