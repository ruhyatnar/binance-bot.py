"""Tests for SQLite WAL hardening, BEGIN IMMEDIATE, and composite_key upsert."""

import sqlite3
from unittest.mock import patch

import pytest

from core.database import SCHEMA_VERSION, DatabaseManager


def test_pragma_busy_timeout_before_wal(tmp_path) -> None:
    db_path = tmp_path / "wal_order.db"
    executed: list[str] = []
    real_connect = sqlite3.connect

    class RecordingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            executed.append(sql.strip())
            return super().execute(sql, *args, **kwargs)

    def fake_connect(*args, **kwargs):
        kwargs["factory"] = RecordingConnection
        return real_connect(*args, **kwargs)

    with patch("core.database.sqlite3.connect", side_effect=fake_connect):
        db = DatabaseManager(str(db_path))
        db.close()

    busy_idx = next(i for i, s in enumerate(executed) if "PRAGMA busy_timeout=5000" in s)
    wal_idx = next(i for i, s in enumerate(executed) if "PRAGMA journal_mode=WAL" in s)
    assert busy_idx < wal_idx


def test_write_transactions_use_begin_immediate(tmp_path) -> None:
    db_path = tmp_path / "begin_immediate.db"
    executed: list[str] = []
    real_connect = sqlite3.connect

    class RecordingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            executed.append(sql.strip())
            return super().execute(sql, *args, **kwargs)

    def fake_connect(*args, **kwargs):
        kwargs["factory"] = RecordingConnection
        return real_connect(*args, **kwargs)

    with patch("core.database.sqlite3.connect", side_effect=fake_connect):
        db = DatabaseManager(str(db_path))
        executed.clear()

        db.upsert_trade_audit(
            order_id="1001",
            symbol="BTCUSDT",
            side="BUY",
            order_type="MARKET",
            price=50000.0,
            quantity=0.01,
            executed_qty=0.01,
            status="FILLED",
        )
        assert "BEGIN IMMEDIATE" in executed

        executed.clear()
        pos_id = db.create_position(
            symbol="BTCUSDT",
            entry_price=50000.0,
            quantity=0.01,
            high_water_mark=50000.0,
            stop_loss_price=49000.0,
            take_profit_price=52000.0,
        )
        assert "BEGIN IMMEDIATE" in executed

        executed.clear()
        db.update_position(pos_id, high_water_mark=51000.0)
        assert "BEGIN IMMEDIATE" in executed

        executed.clear()
        db.close_position(pos_id, realized_pnl=10.0)
        assert "BEGIN IMMEDIATE" in executed

        executed.clear()
        db.set_risk_state("daily_loss", {"pnl": -5.0})
        assert "BEGIN IMMEDIATE" in executed

        db.close()


def test_composite_key_upsert_across_symbols_and_updates(tmp_path) -> None:
    db = DatabaseManager(str(tmp_path / "composite.db"))

    db.upsert_trade_audit(
        order_id="42",
        symbol="btcusdt",
        side="BUY",
        order_type="LIMIT",
        price=50000.0,
        quantity=0.01,
        executed_qty=0.0,
        status="NEW",
    )
    db.upsert_trade_audit(
        order_id="42",
        symbol="ETHUSDT",
        side="BUY",
        order_type="LIMIT",
        price=3000.0,
        quantity=0.1,
        executed_qty=0.1,
        status="FILLED",
    )
    # Update existing BTCUSDT:42 row
    db.upsert_trade_audit(
        order_id="42",
        symbol="BTCUSDT",
        side="BUY",
        order_type="LIMIT",
        price=50000.0,
        quantity=0.01,
        executed_qty=0.01,
        status="FILLED",
    )

    trades = db.get_recent_trades(limit=10)
    assert len(trades) == 2
    by_key = {t["composite_key"]: t for t in trades}
    assert by_key["BTCUSDT:42"]["status"] == "FILLED"
    assert by_key["BTCUSDT:42"]["executed_qty"] == 0.01
    assert by_key["ETHUSDT:42"]["price"] == 3000.0
    db.close()


def test_composite_key_non_destructive_migration(tmp_path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE trade_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT,
            client_order_id TEXT,
            symbol TEXT,
            side TEXT,
            order_type TEXT,
            price REAL,
            quantity REAL,
            executed_qty REAL,
            status TEXT,
            timestamp TEXT
        )
        """
    )
    conn.execute(
        """
        INSERT INTO trade_audit (
            order_id, client_order_id, symbol, side, order_type,
            price, quantity, executed_qty, status, timestamp
        )
        VALUES ('99', 'cid-1', 'solusdt', 'BUY', 'MARKET', 100.0, 1.0, 1.0, 'FILLED', '2026-01-01T00:00:00Z')
        """
    )
    conn.commit()
    conn.close()

    db = DatabaseManager(str(db_path))
    trades = db.get_recent_trades(limit=10)
    assert len(trades) == 1
    assert trades[0]["composite_key"] == "SOLUSDT:99"
    db.close()


def test_schema_version_is_stamped_and_a_newer_file_is_refused(tmp_path):
    path = str(tmp_path / "v.db")
    DatabaseManager(path).close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(RuntimeError, match="schema version"):
        DatabaseManager(path)
