"""Tests for DatabaseManager.get_performance_metrics() caching and invalidation."""

from __future__ import annotations

from core.database import DatabaseManager


def test_get_performance_metrics_uses_cache_until_invalidated(tmp_path) -> None:
    db = DatabaseManager(str(tmp_path / "metrics_cache.db"))
    try:
        pos_id = db.create_position(
            symbol="BTCUSDT",
            entry_price=50000.0,
            quantity=0.01,
            high_water_mark=50000.0,
            stop_loss_price=49000.0,
            take_profit_price=52000.0,
        )
        db.close_position(pos_id, realized_pnl=25.0, status="CLOSED")

        executed_queries: list[str] = []
        assert db._conn is not None
        db._conn.set_trace_callback(executed_queries.append)

        first = db.get_performance_metrics()
        second = db.get_performance_metrics()

        assert first == second
        assert first["total_trades"] == 1
        assert first["net_pnl"] == 25.0
        # Only one SELECT query should have been executed across both calls.
        select_queries = [q for q in executed_queries if "FROM positions" in q]
        assert len(select_queries) == 1
    finally:
        db.close()


def test_close_position_invalidates_metrics_cache(tmp_path) -> None:
    db = DatabaseManager(str(tmp_path / "metrics_invalidate.db"))
    try:
        pos1 = db.create_position(
            symbol="BTCUSDT",
            entry_price=50000.0,
            quantity=0.01,
            high_water_mark=50000.0,
            stop_loss_price=49000.0,
            take_profit_price=52000.0,
        )
        db.close_position(pos1, realized_pnl=25.0, status="CLOSED")

        first = db.get_performance_metrics()
        assert first["total_trades"] == 1
        assert first["net_pnl"] == 25.0

        pos2 = db.create_position(
            symbol="ETHUSDT",
            entry_price=3000.0,
            quantity=0.1,
            high_water_mark=3000.0,
            stop_loss_price=2900.0,
            take_profit_price=3200.0,
        )
        db.close_position(pos2, realized_pnl=-10.0, status="CLOSED")

        updated = db.get_performance_metrics()
        assert updated["total_trades"] == 2
        assert updated["wins"] == 1
        assert updated["losses"] == 1
        assert updated["net_pnl"] == 15.0
        assert updated["expectancy_usdt"] == 7.5
        assert updated["avg_win_usdt"] == 25.0
        assert updated["avg_loss_usdt"] == -10.0
        assert isinstance(updated["sharpe_ratio"], float)
        assert isinstance(updated["sortino_ratio"], float)
        assert updated["sharpe_ratio"] > 0
        assert updated["sortino_ratio"] > 0
        assert len(updated["equity_curve"]) == 2
        assert updated["equity_curve"][0]["equity"] == 25.0
        assert updated["equity_curve"][1]["equity"] == 15.0
        assert isinstance(updated["exit_reason_breakdown"], dict)
    finally:
        db.close()
