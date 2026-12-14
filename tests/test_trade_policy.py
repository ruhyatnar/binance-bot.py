from decimal import Decimal

import pytest

from strategy.trade_policy import (
    BracketLevels,
    ExitDecision,
    compute_bracket,
    evaluate_exit,
    ratchet_stop_loss,
)


def test_compute_bracket_exact_decimal() -> None:
    bracket = compute_bracket(
        entry_price=Decimal("100"),
        tp_pct=Decimal("2.5"),
        sl_pct=Decimal("1.5"),
    )
    assert isinstance(bracket, BracketLevels)
    assert bracket.tp_price == Decimal("102.500")
    assert bracket.sl_price == Decimal("98.500")


def test_ratchet_stop_loss_locks_breakeven_plus_fee_buffer() -> None:
    # Entry 100, current SL 98, HWM 102 (+2% >= 1.5% trigger)
    # Breakeven + 0.2% fee buffer => 100.2
    new_sl = ratchet_stop_loss(
        entry_price=Decimal("100"),
        current_sl=Decimal("98"),
        high_water_mark=Decimal("102"),
        breakeven_trigger_pct=Decimal("1.5"),
        breakeven_fee_buffer_pct=Decimal("0.2"),
    )
    assert new_sl == Decimal("100.200")

    # Never ratchets down if current_sl is already higher
    kept_sl = ratchet_stop_loss(
        entry_price=Decimal("100"),
        current_sl=Decimal("101"),
        high_water_mark=Decimal("102"),
        breakeven_trigger_pct=Decimal("1.5"),
        breakeven_fee_buffer_pct=Decimal("0.2"),
    )
    assert kept_sl == Decimal("101")


def test_evaluate_exit_precedence_sl_over_tp_and_time_stop() -> None:
    # Edge case where SL >= current_price AND TP <= current_price AND time_stop expired:
    # stop_loss must win over trailing_stop, take_profit, and time_stop.
    decision = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("99"),
        high_water_mark=Decimal("105"),
        sl_price=Decimal("99.5"),
        tp_price=Decimal("98"),
        trailing_stop_pct=Decimal("2"),
        opened_at_ts=1000.0,
        now_ts=2000.0,
        time_stop_seconds=600,
    )
    assert isinstance(decision, ExitDecision)
    assert decision.should_exit is True
    assert decision.reason == "stop_loss"


def test_evaluate_exit_time_stop_triggers_when_expired() -> None:
    decision = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("100.5"),
        high_water_mark=Decimal("100.5"),
        sl_price=Decimal("98"),
        tp_price=Decimal("105"),
        trailing_stop_pct=Decimal("0"),
        opened_at_ts=1000.0,
        now_ts=1600.0,
        time_stop_seconds=600,
    )
    assert decision.should_exit is True
    assert decision.reason == "time_stop"
    assert decision.updated_hwm == Decimal("100.5")


def test_trailing_stop_inactive_when_not_in_profit() -> None:
    # HWM equals entry_price (breakeven), current_price dropped 3% (above SL 95)
    # Trailing stop 2% must NOT trigger because updated_hwm <= entry_price.
    decision = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("97"),
        high_water_mark=Decimal("100"),
        sl_price=Decimal("95"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
    )
    assert decision.should_exit is False
    assert decision.reason == ""


def test_trailing_tightening_triggers_on_1r_and_rsi_exhaustion() -> None:
    # entry=100, sl=98 -> 1R = 2. HWM=103 (>= 1R profit).
    # Normal trailing 2% -> trigger = 103 * 0.98 = 100.94.
    # Tightened (0.55 * 2% = 1.1%) -> trigger = 103 * 0.989 = 101.867.
    # At current_price=101.5: normal trailing wouldn't trigger, tightened DOES trigger.
    decision_no_tighten = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("98"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("75"),
        prev_rsi=Decimal("72"),  # still rising -> no tighten
    )
    assert decision_no_tighten.should_exit is False

    decision_tightened = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("98"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("75"),  # exhausted & turning down -> tighten
    )
    assert decision_tightened.should_exit is True
    assert decision_tightened.reason == "trailing_stop"


def test_trailing_tightening_works_after_breakeven_sl_ratchet() -> None:
    # SL has already been ratcheted to breakeven+buffer (100.2 > entry 100).
    # Passing initial_sl_price=98 or stop_loss_pct=2 preserves 1R=2 calculation.
    decision_initial_sl = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("100.2"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("75"),
        initial_sl_price=Decimal("98"),
    )
    assert decision_initial_sl.should_exit is True
    assert decision_initial_sl.reason == "trailing_stop"

    decision_sl_pct_fallback = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("100.2"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("75"),
        stop_loss_pct=Decimal("2"),
    )
    assert decision_sl_pct_fallback.should_exit is True
    assert decision_sl_pct_fallback.reason == "trailing_stop"


def test_trailing_tightening_can_be_disabled_via_threshold_or_factor() -> None:
    kwargs = dict(
        entry_price=Decimal("100"),
        current_price=Decimal("101.5"),
        high_water_mark=Decimal("103"),
        sl_price=Decimal("98"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("75"),
    )
    # Disabling threshold (= 0) skips tightening -> 101.5 > 100.94 normal trail -> hold
    d_zero = evaluate_exit(**kwargs, rsi_exhaustion_threshold=Decimal("0"))
    assert d_zero.should_exit is False

    # Setting tighten_factor=1.0 preserves full trailing distance -> hold
    d_one = evaluate_exit(**kwargs, tighten_factor=Decimal("1.0"))
    assert d_one.should_exit is False


def test_w3_1_monotonic_rsi_exhaustion_trailing_in_software_mode() -> None:
    """In software mode (trailing_amend_step_pct=0), RSI-tightened trailing trigger ratchets SL monotonically."""
    # Entry=100, initial_sl=98 (1R=2), HWM=104 (+4% >= 1R), trailing=2.0%, tighten_factor=0.55 -> 1.1%
    # Normal trail = 104 * 0.98 = 101.92; tightened trail = 104 * 0.989 = 102.856
    bar1 = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("103.5"),
        high_water_mark=Decimal("104"),
        sl_price=Decimal("98"),
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2.0"),
        trailing_activation_pct=Decimal("1.2"),
        initial_sl_price=Decimal("98"),
        stop_loss_pct=Decimal("2.0"),
        rsi=Decimal("71"),
        prev_rsi=Decimal("76"),  # exhausted & turning down -> tighten
        trailing_amend_step_pct=Decimal("0"),
    )
    assert bar1.should_exit is False
    assert bar1.updated_sl == Decimal("104") * (Decimal("1") - Decimal("1.1") / Decimal("100"))
    assert bar1.updated_sl == Decimal("102.856")

    # Next bar: RSI has cooled below threshold (prev_rsi=66 < 70), normal trailing would widen back to 101.92.
    # Pullback to 102.5 is BELOW ratcheted floor 102.856 -> MUST exit as trailing_stop (never widens back!).
    bar2 = evaluate_exit(
        entry_price=Decimal("100"),
        current_price=Decimal("102.5"),
        high_water_mark=bar1.updated_hwm,
        sl_price=bar1.updated_sl,
        tp_price=Decimal("110"),
        trailing_stop_pct=Decimal("2.0"),
        trailing_activation_pct=Decimal("1.2"),
        initial_sl_price=Decimal("98"),
        stop_loss_pct=Decimal("2.0"),
        rsi=Decimal("64"),
        prev_rsi=Decimal("66"),
        trailing_amend_step_pct=Decimal("0"),
    )
    assert bar2.should_exit is True
    assert bar2.reason == "trailing_stop"
    assert bar2.trigger_price == Decimal("102.856")


def test_w3_1_default_exit_geometry_no_premature_trail_and_both_grid_steps_reachable(tmp_path) -> None:
    """Under default RiskConfig, +1 tick does not tighten SL to -1%, and Grid TP Step 1 & 2 both fire."""
    from unittest.mock import MagicMock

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
    from core.filters import SymbolFilterCache, SymbolFilters
    from core.risk_manager import RiskManager
    from core.state import SystemState
    from scripts.backtest import run_backtest

    cfg = AppConfig(
        exchange=ExchangeConfig(symbols=["BTCUSDT"]),
        strategy=StrategyConfig(
            gain_threshold_pct=1.0,
            window_seconds=60,
            min_volume_multiplier=0.0,
            enable_mtf_regime=False,
        ),
        risk=RiskConfig(
            order_quote_usdt=100.0,
            symbol_cooldown_seconds=0,
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "geom.db")),
    )
    # Sanity check coherent defaults
    assert cfg.risk.take_profit_pct == 5.0
    assert cfg.risk.trailing_activation_pct == 1.2
    assert cfg.risk.stop_loss_pct == 1.5
    assert cfg.risk.trailing_stop_pct == 1.0
    assert cfg.risk.armed_for_live_orders is False

    # 1) Live OrderLifecycleManager.on_price_tick check:
    # +1 tick (+0.01%) then pullback to -1.1% must NOT trigger trailing stop (still above -1.5% SL).
    # Then rally to +2.4% gross hits Grid TP Step 1 (+2.2% net), and +4.7% gross hits Grid TP Step 2 (+4.5% net)!
    db = DatabaseManager(cfg.database.path)
    try:
        state = SystemState()
        state.is_running = True
        filters = SymbolFilterCache()
        filters._filters["BTCUSDT"] = SymbolFilters(
            symbol="BTCUSDT",
            base_asset="BTC",
            quote_asset="USDT",
            tick_size=Decimal("0.01"),
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5.0"),
        )
        ws = MagicMock()
        ws.is_paper_broker = True
        rest = MagicMock()
        ws.market_buy.return_value = {
            "orderId": 1,
            "status": "FILLED",
            "executedQty": "1.000",
            "cummulativeQuoteQty": "100.0",
            "fills": [{"price": "100.0", "qty": "1.000", "commission": "0.1", "commissionAsset": "USDT"}],
        }
        ws.market_sell.side_effect = [
            {
                "orderId": 2,
                "status": "FILLED",
                "executedQty": "0.500",
                "cummulativeQuoteQty": "51.20",
                "fills": [{"price": "102.40", "qty": "0.500", "commission": "0.0512", "commissionAsset": "USDT"}],
            },
            {
                "orderId": 3,
                "status": "FILLED",
                "executedQty": "0.500",
                "cummulativeQuoteQty": "52.35",
                "fills": [{"price": "104.70", "qty": "0.500", "commission": "0.05235", "commissionAsset": "USDT"}],
            },
        ]
        ex = OrderLifecycleManager(
            config=cfg,
            ws_client=ws,
            rest_client=rest,
            filters=filters,
            db=db,
            risk_manager=RiskManager(cfg.risk, state, db),
            state=state,
        )
        pos = ex.open_position("BTCUSDT", 100.0)
        assert pos is not None
        assert pos["take_profit_price"] == pytest.approx(105.0)
        assert pos["stop_loss_price"] == pytest.approx(98.5)

        # +1 tick (100.01), then drop to 98.90 (-1.1%, above -1.5% SL) -> MUST NOT exit!
        assert ex.on_price_tick("BTCUSDT", 100.01) is None
        assert ex.on_price_tick("BTCUSDT", 98.90) is None
        assert state.get_position("BTCUSDT") is not None

        # Rally to +2.4% gross (102.40) -> Grid TP Step 1 partial sell (50%)
        ex.on_price_tick("BTCUSDT", 102.40)
        pos_after_1 = state.get_position("BTCUSDT")
        assert pos_after_1 is not None
        assert float(pos_after_1["quantity"]) == pytest.approx(0.5)
        assert pos_after_1.get("executed_grid_steps_json") == "[0]"

        # Rally to +4.7% gross (104.70 < 105.0 outer TP!) -> Grid TP Step 2 final exit!
        exit2 = ex.on_price_tick("BTCUSDT", 104.70)
        assert exit2 is not None
        assert exit2["reason"] == "grid_tp_2_final"
        assert state.get_position("BTCUSDT") is None
    finally:
        db.close()

    # 2) Backtest parity under exact same default config:
    t0 = 1_700_000_000_000
    m1 = 60_000
    candles = [
        {"open_time": t0 + 0 * m1, "open": "98.0", "high": "98.0", "low": "98.0", "close": "98.0", "volume": "100"},
        {"open_time": t0 + 1 * m1, "open": "100.0", "high": "100.0", "low": "100.0", "close": "100.0", "volume": "100"},
        # +0.01% tick then dip to 98.90 (-1.1%): must NOT trigger trailing stop!
        {"open_time": t0 + 2 * m1, "open": "100.01", "high": "100.01", "low": "98.90", "close": "99.50", "volume": "100"},
        # Rally hits Grid TP Step 1 (+2.4% gross = 102.40)
        {"open_time": t0 + 3 * m1, "open": "100.0", "high": "102.50", "low": "99.80", "close": "102.40", "volume": "100"},
        # Rally hits Grid TP Step 2 (+4.7% gross = 104.70 < 105.0 outer TP!)
        {"open_time": t0 + 4 * m1, "open": "102.40", "high": "104.80", "low": "102.00", "close": "104.75", "volume": "100"},
    ]
    res = run_backtest(candles, cfg, simulate_grid_tp=True)
    assert res["total_trades"] == 1
    assert res["trades"][0]["reason"] == "grid_tp_2_final"
    assert res["trades"][0]["exit_price"] == pytest.approx(104.7)

