"""SQLite persistence layer for trade audits and positions."""

from __future__ import annotations

import copy
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
import urllib.parse
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from typing import Any, Iterator, Optional

from core.json_fast import dumps_str as _json_dumps, loads as _json_loads

logger = logging.getLogger(__name__)
_BACKUP_NAME_RE = re.compile(r"^bot_audit_\d{8}T\d{6}Z(?:_[a-zA-Z0-9_-]{1,24})?\.db$")

_POSITION_UPDATABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "symbol",
        "entry_price",
        "quantity",
        "high_water_mark",
        "stop_loss_price",
        "initial_stop_loss_price",
        "take_profit_price",
        "status",
        "realized_pnl",
        "opened_at",
        "closed_at",
        "protective_order_id",
        "entry_fee_usdt",
        "trade_group_id",
        "initial_quantity",
        "executed_grid_steps_json",
        "is_partial_leg",
        "strategy_id",
        "regime_tag",
        "entry_slippage_bps",
        "exit_slippage_bps",
        "signal_to_fill_ms",
    }
)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile on a non-decreasing list."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# Bump when a migration changes the schema; an older build then refuses the newer file.
SCHEMA_VERSION = 1


class DatabaseManager:
    """Thread-safe SQLite manager with WAL mode for trade audits and positions."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._metrics_cache: Optional[dict[str, Any]] = None
        self._tca_cache: dict[int, dict[str, Any]] = {}
        self._write_latencies_ms: deque[float] = deque(maxlen=50)
        self._write_count: int = 0
        self._conn: Optional[sqlite3.Connection] = sqlite3.connect(
            db_path,
            check_same_thread=False,
        )
        try:
            self._conn.row_factory = sqlite3.Row
            self._initialize()
        except Exception:
            self.close()
            raise

    def _initialize(self) -> None:
        with self._lock:
            assert self._conn is not None
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA cache_size=-4000;")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.execute("PRAGMA mmap_size=0;")
            self._conn.execute("PRAGMA journal_size_limit=16777216;")
            found = int(self._conn.execute("PRAGMA user_version;").fetchone()[0])
            if found > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database {self.db_path} has schema version {found}, this build supports {SCHEMA_VERSION}"
                )

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trade_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT,
                    composite_key TEXT UNIQUE,
                    client_order_id TEXT,
                    symbol TEXT,
                    side TEXT,
                    order_type TEXT,
                    price REAL,
                    quantity REAL,
                    executed_qty REAL,
                    cummulative_quote_qty REAL DEFAULT 0,
                    status TEXT,
                    timestamp TEXT
                )
                """
            )
            audit_cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(trade_audit)").fetchall()
            }
            if "composite_key" not in audit_cols:
                self._conn.execute(
                    "ALTER TABLE trade_audit ADD COLUMN composite_key TEXT"
                )
                self._conn.execute(
                    """
                    UPDATE trade_audit
                    SET composite_key = UPPER(COALESCE(symbol, '')) || ':' || COALESCE(order_id, '')
                    WHERE composite_key IS NULL OR composite_key = ''
                    """
                )
            if "cummulative_quote_qty" not in audit_cols:
                self._conn.execute(
                    "ALTER TABLE trade_audit ADD COLUMN cummulative_quote_qty REAL DEFAULT 0"
                )
            for col_name, col_def in (
                ("signal_price", "REAL"),
                ("arrival_mid_price", "REAL"),
                ("decision_ts_ms", "INTEGER"),
                ("submit_ts_ms", "INTEGER"),
                ("fill_ts_ms", "INTEGER"),
                ("realized_slippage_bps", "REAL"),
                ("spread_bps", "REAL"),
                ("is_maker", "INTEGER"),
                ("fee_usdt", "REAL"),
                ("fee_asset", "TEXT"),
                ("strategy_id", "TEXT DEFAULT 'volatility_v1'"),
            ):
                if col_name not in audit_cols:
                    self._conn.execute(
                        f"ALTER TABLE trade_audit ADD COLUMN {col_name} {col_def}"
                    )
            self._conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_trade_audit_composite_key
                ON trade_audit(composite_key)
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trade_audit_status_id
                ON trade_audit(status, id DESC)
                """
            )

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT,
                    entry_price REAL,
                    quantity REAL,
                    high_water_mark REAL,
                    stop_loss_price REAL,
                    take_profit_price REAL,
                    status TEXT,
                    realized_pnl REAL,
                    opened_at TEXT,
                    closed_at TEXT
                )
                """
            )
            existing_cols = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(positions)").fetchall()
            }
            if "fee_usdt" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN fee_usdt REAL DEFAULT 0.0"
                )
            if "exit_reason" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN exit_reason TEXT DEFAULT ''"
                )
            if "protective_order_id" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN protective_order_id INTEGER"
                )
            if "entry_fee_usdt" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN entry_fee_usdt REAL DEFAULT 0.0"
                )
            if "trade_group_id" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN trade_group_id TEXT DEFAULT ''"
                )
            if "initial_quantity" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN initial_quantity REAL DEFAULT 0.0"
                )
            if "executed_grid_steps_json" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN executed_grid_steps_json TEXT DEFAULT '[]'"
                )
            if "strategy_hash" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN strategy_hash TEXT DEFAULT ''"
                )
            if "is_partial_leg" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE positions ADD COLUMN is_partial_leg INTEGER DEFAULT 0"
                )
            for col_name, col_def in (
                ("initial_stop_loss_price", "REAL"),
                ("strategy_id", "TEXT DEFAULT 'volatility_v1'"),
                ("regime_tag", "TEXT DEFAULT ''"),
                ("entry_slippage_bps", "REAL"),
                ("exit_slippage_bps", "REAL"),
                ("signal_to_fill_ms", "REAL"),
            ):
                if col_name not in existing_cols:
                    self._conn.execute(
                        f"ALTER TABLE positions ADD COLUMN {col_name} {col_def}"
                    )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS risk_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT,
                    updated_at TEXT
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pair_locks (
                    symbol TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_positions_status_closed_at
                ON positions(status, closed_at)
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_positions_trade_group_id
                ON positions(trade_group_id)
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trade_audit_sym_side_ts
                ON trade_audit(symbol, side, timestamp)
                """
            )
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
            self._conn.commit()
        logger.info("Initialized SQLite database at %s", self.db_path)

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database connection is closed")
        return self._conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute a write transaction using BEGIN IMMEDIATE and record latency."""
        t0 = time.perf_counter()
        conn = self._require_conn()
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._write_latencies_ms.append(round(elapsed_ms, 3))
            self._write_count += 1
        except Exception:
            conn.rollback()
            raise

    # --- Trade Audit ---

    def upsert_trade_audit(
        self,
        order_id: str,
        symbol: str,
        side: str,
        order_type: str,
        price: float,
        quantity: float,
        executed_qty: float,
        status: str,
        client_order_id: str = "",
        timestamp: Optional[str] = None,
        cummulative_quote_qty: float = 0.0,
        *,
        signal_price: Optional[float] = None,
        arrival_mid_price: Optional[float] = None,
        decision_ts_ms: Optional[int] = None,
        submit_ts_ms: Optional[int] = None,
        fill_ts_ms: Optional[int] = None,
        realized_slippage_bps: Optional[float] = None,
        spread_bps: Optional[float] = None,
        is_maker: Optional[int] = None,
        fee_usdt: Optional[float] = None,
        fee_asset: Optional[str] = None,
        strategy_id: Optional[str] = None,
    ) -> None:
        ts = timestamp or _utc_now_iso()
        norm_symbol = symbol.strip().upper()
        norm_order_id = str(order_id)
        composite_key = f"{norm_symbol}:{norm_order_id}"
        with self._lock:
            with self._write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO trade_audit (
                        order_id, composite_key, client_order_id, symbol, side, order_type,
                        price, quantity, executed_qty, cummulative_quote_qty, status, timestamp,
                        signal_price, arrival_mid_price, decision_ts_ms, submit_ts_ms, fill_ts_ms,
                        realized_slippage_bps, spread_bps, is_maker, fee_usdt, fee_asset, strategy_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(composite_key) DO UPDATE SET
                        order_id = excluded.order_id,
                        client_order_id = excluded.client_order_id,
                        symbol = excluded.symbol,
                        side = excluded.side,
                        order_type = excluded.order_type,
                        price = excluded.price,
                        quantity = excluded.quantity,
                        executed_qty = excluded.executed_qty,
                        cummulative_quote_qty = excluded.cummulative_quote_qty,
                        status = excluded.status,
                        timestamp = excluded.timestamp,
                        signal_price = COALESCE(excluded.signal_price, trade_audit.signal_price),
                        arrival_mid_price = COALESCE(excluded.arrival_mid_price, trade_audit.arrival_mid_price),
                        decision_ts_ms = COALESCE(excluded.decision_ts_ms, trade_audit.decision_ts_ms),
                        submit_ts_ms = COALESCE(excluded.submit_ts_ms, trade_audit.submit_ts_ms),
                        fill_ts_ms = COALESCE(excluded.fill_ts_ms, trade_audit.fill_ts_ms),
                        realized_slippage_bps = COALESCE(excluded.realized_slippage_bps, trade_audit.realized_slippage_bps),
                        spread_bps = COALESCE(excluded.spread_bps, trade_audit.spread_bps),
                        is_maker = COALESCE(excluded.is_maker, trade_audit.is_maker),
                        fee_usdt = COALESCE(excluded.fee_usdt, trade_audit.fee_usdt),
                        fee_asset = COALESCE(excluded.fee_asset, trade_audit.fee_asset),
                        strategy_id = COALESCE(excluded.strategy_id, trade_audit.strategy_id)
                    """,
                    (
                        norm_order_id,
                        composite_key,
                        str(client_order_id),
                        norm_symbol,
                        side.strip().upper(),
                        order_type.strip().upper(),
                        float(price),
                        float(quantity),
                        float(executed_qty),
                        float(cummulative_quote_qty),
                        status.strip().upper(),
                        ts,
                        float(signal_price) if signal_price is not None else None,
                        float(arrival_mid_price) if arrival_mid_price is not None else None,
                        int(decision_ts_ms) if decision_ts_ms is not None else None,
                        int(submit_ts_ms) if submit_ts_ms is not None else None,
                        int(fill_ts_ms) if fill_ts_ms is not None else None,
                        float(realized_slippage_bps) if realized_slippage_bps is not None else None,
                        float(spread_bps) if spread_bps is not None else None,
                        int(is_maker) if is_maker is not None else None,
                        float(fee_usdt) if fee_usdt is not None else None,
                        str(fee_asset) if fee_asset is not None else None,
                        str(strategy_id) if strategy_id is not None else None,
                    ),
                )
            self._metrics_cache = None
            self._tca_cache.clear()

    def get_recent_trades(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                "SELECT * FROM trade_audit ORDER BY id DESC LIMIT ?",
                (int(limit),),
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_recent_trade_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent trade_audit rows ordered newest first."""
        return self.get_recent_trades(limit=limit)

    def get_open_entry_audit_orders(self) -> list[dict[str, Any]]:
        """Return active BUY LIMIT/LIMIT_MAKER audit orders ordered oldest first."""
        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                """
                SELECT * FROM trade_audit
                WHERE status IN ('NEW', 'PARTIALLY_FILLED')
                  AND side = 'BUY'
                  AND order_type IN ('LIMIT', 'LIMIT_MAKER')
                ORDER BY id ASC
                """
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_recent_bot_buys(self, symbol: str, since_iso: str) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                """
                SELECT * FROM trade_audit
                WHERE symbol = ? AND side = 'BUY' AND status = 'FILLED' AND timestamp >= ?
                ORDER BY id DESC
                """,
                (symbol.upper(), since_iso),
            )
            return [dict(row) for row in cursor.fetchall()]

    def is_buy_consumed_by_position_or_exit(self, symbol: str, buy_timestamp_iso: str) -> bool:
        """Return True if a position or SELL fill already occurred at or after this BUY timestamp."""
        sym = symbol.strip().upper()
        buy_ts = str(buy_timestamp_iso or "").strip()
        if not buy_ts:
            return False
        # Allow 5s clock/insert slack before recorded audit timestamp when matching opened_at
        try:
            dt = datetime.fromisoformat(buy_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            slack_iso = (dt - timedelta(seconds=5)).isoformat()
        except ValueError:
            slack_iso = buy_ts
        with self._lock:
            conn = self._require_conn()
            pos_row = conn.execute(
                """
                SELECT 1 FROM positions
                WHERE symbol = ? AND (opened_at >= ? OR (closed_at IS NOT NULL AND closed_at >= ?))
                LIMIT 1
                """,
                (sym, slack_iso, buy_ts),
            ).fetchone()
            if pos_row is not None:
                return True
            sell_row = conn.execute(
                """
                SELECT 1 FROM trade_audit
                WHERE symbol = ? AND side = 'SELL' AND status IN ('FILLED', 'PARTIALLY_FILLED') AND timestamp >= ?
                LIMIT 1
                """,
                (sym, buy_ts),
            ).fetchone()
            return sell_row is not None

    # --- Positions ---

    def create_position(
        self,
        symbol: str,
        entry_price: float,
        quantity: float,
        high_water_mark: float,
        stop_loss_price: float,
        take_profit_price: float,
        status: str = "OPEN",
        entry_fee_usdt: float = 0.0,
        trade_group_id: str = "",
        initial_quantity: Optional[float] = None,
        executed_grid_steps_json: str = "[]",
        is_partial_leg: int = 0,
        strategy_id: Optional[str] = None,
        regime_tag: Optional[str] = None,
        entry_slippage_bps: Optional[float] = None,
        signal_to_fill_ms: Optional[float] = None,
        initial_stop_loss_price: Optional[float] = None,
        strategy_hash: str = "",
    ) -> int:
        opened_at = _utc_now_iso()
        init_qty = float(quantity) if initial_quantity is None else float(initial_quantity)
        init_sl = float(stop_loss_price) if initial_stop_loss_price is None else float(initial_stop_loss_price)
        with self._lock:
            with self._write_tx() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO positions (
                        symbol, entry_price, quantity, high_water_mark,
                        stop_loss_price, initial_stop_loss_price, take_profit_price, status,
                        realized_pnl, opened_at, closed_at, entry_fee_usdt,
                        trade_group_id, initial_quantity, executed_grid_steps_json, is_partial_leg,
                        strategy_id, regime_tag, entry_slippage_bps, signal_to_fill_ms, strategy_hash
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        symbol.strip().upper(),
                        float(entry_price),
                        float(quantity),
                        float(high_water_mark),
                        float(stop_loss_price),
                        init_sl,
                        float(take_profit_price),
                        status.strip().upper(),
                        0.0,
                        opened_at,
                        None,
                        float(entry_fee_usdt),
                        str(trade_group_id or ""),
                        init_qty,
                        str(executed_grid_steps_json or "[]"),
                        int(is_partial_leg),
                        str(strategy_id or "volatility_v1"),
                        str(regime_tag or ""),
                        float(entry_slippage_bps) if entry_slippage_bps is not None else None,
                        float(signal_to_fill_ms) if signal_to_fill_ms is not None else None,
                        str(strategy_hash or ""),
                    ),
                )
            self._metrics_cache = None
            self._tca_cache.clear()
            return int(cursor.lastrowid)

    def record_grid_partial_leg(
        self,
        *,
        position_id: int,
        symbol: str,
        entry_price: float,
        sold_qty: float,
        remaining_qty: float,
        remaining_entry_fee_usdt: float,
        realized_pnl: float,
        fee_usdt: float,
        exit_reason: str,
        trade_group_id: str,
        executed_grid_steps_json: str,
        high_water_mark: float,
        stop_loss_price: float,
        take_profit_price: float,
        exit_slippage_bps: Optional[float] = None,
        strategy_id: Optional[str] = None,
        clear_protective_order_id: bool = False,
    ) -> int:
        """Atomically reduce open position qty and append a closed partial leg row."""
        now_iso = _utc_now_iso()
        with self._lock:
            with self._write_tx() as conn:
                update_sql = """
                    UPDATE positions
                    SET quantity = ?, entry_fee_usdt = ?, executed_grid_steps_json = ?,
                        trade_group_id = ?, high_water_mark = ?, stop_loss_price = ?
                """
                if clear_protective_order_id:
                    update_sql += ", protective_order_id = NULL"
                update_sql += " WHERE id = ?"
                conn.execute(
                    update_sql,
                    (
                        float(remaining_qty),
                        float(remaining_entry_fee_usdt),
                        str(executed_grid_steps_json),
                        str(trade_group_id),
                        float(high_water_mark),
                        float(stop_loss_price),
                        int(position_id),
                    ),
                )
                cursor = conn.execute(
                    """
                    INSERT INTO positions (
                        symbol, entry_price, quantity, high_water_mark,
                        stop_loss_price, take_profit_price, status,
                        realized_pnl, fee_usdt, exit_reason, opened_at, closed_at,
                        entry_fee_usdt, trade_group_id, initial_quantity,
                        executed_grid_steps_json, is_partial_leg,
                        strategy_id, exit_slippage_bps, strategy_hash
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'CLOSED_PARTIAL', ?, ?, ?, ?, ?, 0.0, ?, ?, ?, 1, ?, ?,
                        (SELECT strategy_hash FROM positions WHERE id = ?))
                    """,
                    (
                        symbol.strip().upper(),
                        float(entry_price),
                        float(sold_qty),
                        float(high_water_mark),
                        float(stop_loss_price),
                        float(take_profit_price),
                        float(realized_pnl),
                        float(fee_usdt),
                        str(exit_reason),
                        now_iso,
                        now_iso,
                        str(trade_group_id),
                        float(sold_qty),
                        str(executed_grid_steps_json),
                        str(strategy_id or "volatility_v1"),
                        float(exit_slippage_bps) if exit_slippage_bps is not None else None,
                        int(position_id),
                    ),
                )
            self._metrics_cache = None
            self._tca_cache.clear()
            return int(cursor.lastrowid)

    def update_position(self, position_id: int, **fields: Any) -> None:
        if not fields:
            return
        invalid_cols = set(fields.keys()) - _POSITION_UPDATABLE_COLUMNS
        if invalid_cols:
            raise ValueError(f"Invalid position column(s): {sorted(invalid_cols)}")

        assignments = ", ".join(f"{col} = ?" for col in fields)
        values = list(fields.values()) + [int(position_id)]

        with self._lock:
            with self._write_tx() as conn:
                conn.execute(
                    f"UPDATE positions SET {assignments} WHERE id = ?",
                    values,
                )
            self._metrics_cache = None
            self._tca_cache.clear()

    def close_position(
        self,
        position_id: int,
        realized_pnl: float,
        status: str = "CLOSED",
        fee_usdt: float = 0.0,
        exit_reason: str = "",
        exit_slippage_bps: Optional[float] = None,
    ) -> None:
        closed_at = _utc_now_iso()
        with self._lock:
            with self._write_tx() as conn:
                conn.execute(
                    """
                    UPDATE positions
                    SET realized_pnl = ?, status = ?, closed_at = ?, fee_usdt = ?, exit_reason = ?,
                        exit_slippage_bps = COALESCE(?, exit_slippage_bps)
                    WHERE id = ?
                    """,
                    (
                        float(realized_pnl),
                        status.strip().upper(),
                        closed_at,
                        float(fee_usdt),
                        exit_reason,
                        float(exit_slippage_bps) if exit_slippage_bps is not None else None,
                        int(position_id),
                    ),
                )
            self._metrics_cache = None
            self._tca_cache.clear()

    def get_open_positions(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY id ASC"
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_daily_realized_pnl(self, date_str: Optional[str] = None) -> float:
        target_date = date_str or _utc_today()
        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                """
                SELECT COALESCE(SUM(realized_pnl), 0.0) AS total_pnl
                FROM positions
                WHERE status != 'OPEN' AND closed_at LIKE ?
                """,
                (f"{target_date}%",),
            )
            row = cursor.fetchone()
            return float(row["total_pnl"]) if row is not None else 0.0

    def get_recent_closed_positions(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                "SELECT * FROM positions WHERE status != 'OPEN' ORDER BY id DESC LIMIT ?",
                (int(limit),),
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_closed_positions(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.get_recent_closed_positions(limit=limit)

    @staticmethod
    def _parse_iso_dt(raw: Any) -> Optional[datetime]:
        if isinstance(raw, str) and raw.strip():
            s = raw.strip().replace("Z", "+00:00")
            try:
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except ValueError:
                return None
        return None

    @staticmethod
    def _parse_iso_ts(raw: Any, fallback: int) -> int:
        if isinstance(raw, (int, float)):
            val = float(raw)
            return int(val / 1000) if val > 1e12 else int(val)
        dt = DatabaseManager._parse_iso_dt(raw)
        if dt is not None:
            return int(dt.timestamp())
        return fallback

    def get_performance_metrics(self) -> dict[str, Any]:
        with self._lock:
            if self._metrics_cache is not None:
                return copy.deepcopy(self._metrics_cache)
            conn = self._require_conn()
            cursor = conn.execute(
                "SELECT id, realized_pnl, exit_reason, status, closed_at, "
                "trade_group_id, is_partial_leg FROM positions "
                "WHERE status != 'OPEN' "
                "AND (trade_group_id IS NULL OR trade_group_id = '' "
                "OR trade_group_id NOT IN ("
                "SELECT DISTINCT trade_group_id FROM positions "
                "WHERE status = 'OPEN' AND trade_group_id IS NOT NULL AND trade_group_id != ''"
                ")) "
                "ORDER BY COALESCE(closed_at, opened_at) ASC, id ASC"
            )
            raw_rows = cursor.fetchall()
            grouped_order: list[str] = []
            groups: dict[str, dict[str, Any]] = {}
            for row in raw_rows:
                gid = str(row["trade_group_id"] or "").strip()
                key = gid if gid else f"pos_{row['id']}"
                pnl_val = float(row["realized_pnl"] or 0.0)
                reason = str(row["exit_reason"] or row["status"] or "unknown").strip().lower() or "unknown"
                is_partial = bool(row["is_partial_leg"] or 0)
                closed_at = row["closed_at"]
                if key not in groups:
                    grouped_order.append(key)
                    groups[key] = {
                        "pnl": pnl_val,
                        "reason": reason,
                        "closed_at": closed_at,
                        "is_partial": is_partial,
                    }
                else:
                    g = groups[key]
                    g["pnl"] += pnl_val
                    if not is_partial or g["is_partial"]:
                        g["reason"] = reason
                        g["closed_at"] = closed_at or g["closed_at"]
                        g["is_partial"] = is_partial

            rolled_rows = [groups[k] for k in grouped_order]
            pnls = [float(r["pnl"]) for r in rolled_rows]

            total_trades = len(pnls)
            if total_trades == 0:
                metrics: dict[str, Any] = {
                    "total_trades": 0,
                    "wins": 0,
                    "losses": 0,
                    "win_rate_pct": 0.0,
                    "net_pnl": 0.0,
                    "max_drawdown": 0.0,
                    "profit_factor": 0.0,
                    "sharpe_ratio": 0.0,
                    "sortino_ratio": 0.0,
                    "expectancy_usdt": 0.0,
                    "avg_win_usdt": 0.0,
                    "avg_loss_usdt": 0.0,
                    "exit_reason_breakdown": {},
                    "equity_curve": [],
                }
                self._metrics_cache = copy.deepcopy(metrics)
                return metrics

            wins = sum(1 for p in pnls if p > 0)
            losses = sum(1 for p in pnls if p < 0)
            win_rate_pct = round((wins / total_trades) * 100.0, 2)
            net_pnl = round(sum(pnls), 4)

            gross_profit = sum(p for p in pnls if p > 0)
            gross_loss = abs(sum(p for p in pnls if p < 0))
            if gross_loss > 0:
                profit_factor = round(gross_profit / gross_loss, 4)
            elif gross_profit > 0:
                profit_factor = 999.99
            else:
                profit_factor = 0.0
            expectancy_usdt = round(sum(pnls) / total_trades, 4)
            avg_win_usdt = round(gross_profit / wins, 4) if wins > 0 else 0.0
            avg_loss_usdt = round(-gross_loss / losses, 4) if losses > 0 else 0.0

            mean_pnl = sum(pnls) / total_trades
            variance = sum((p - mean_pnl) ** 2 for p in pnls) / total_trades
            std_dev = math.sqrt(variance) if variance > 0 else 0.0
            sharpe_ratio = round(mean_pnl / std_dev, 4) if std_dev > 0 else 0.0

            downside_sq = sum((min(0.0, p)) ** 2 for p in pnls) / total_trades
            downside_dev = math.sqrt(downside_sq) if downside_sq > 0 else 0.0
            sortino_ratio = round(mean_pnl / downside_dev, 4) if downside_dev > 0 else 0.0

            cumulative = 0.0
            peak = 0.0
            max_drawdown = 0.0
            exit_reason_breakdown: dict[str, int] = {}
            equity_curve: list[dict[str, Any]] = []
            prev_t = 0
            now_base = int(time.time()) - total_trades * 60

            for idx, r in enumerate(rolled_rows):
                p = float(r["pnl"])
                cumulative += p
                if cumulative > peak:
                    peak = cumulative
                dd = peak - cumulative
                if dd > max_drawdown:
                    max_drawdown = dd

                reason = str(r["reason"] or "unknown")
                exit_reason_breakdown[reason] = exit_reason_breakdown.get(reason, 0) + 1

                parsed_t = self._parse_iso_ts(r["closed_at"], now_base + idx * 60)
                t_val = max(prev_t + 1, parsed_t)
                prev_t = t_val
                equity_curve.append(
                    {
                        "time": t_val,
                        "equity": round(cumulative, 4),
                        "pnl": round(p, 4),
                    }
                )

            metrics = {
                "total_trades": total_trades,
                "wins": wins,
                "losses": losses,
                "win_rate_pct": win_rate_pct,
                "net_pnl": net_pnl,
                "max_drawdown": round(max_drawdown, 4),
                "profit_factor": profit_factor,
                "sharpe_ratio": sharpe_ratio,
                "sortino_ratio": sortino_ratio,
                "expectancy_usdt": expectancy_usdt,
                "avg_win_usdt": avg_win_usdt,
                "avg_loss_usdt": avg_loss_usdt,
                "exit_reason_breakdown": exit_reason_breakdown,
                "equity_curve": equity_curve,
            }
            self._metrics_cache = copy.deepcopy(metrics)
            return metrics

    @staticmethod
    def _summarize_tca_group(rows: list[sqlite3.Row]) -> dict[str, Any]:
        slips = sorted(float(r["realized_slippage_bps"]) for r in rows if r["realized_slippage_bps"] is not None)
        makers = sum(1 for r in rows if r["is_maker"] == 1)
        takers = sum(1 for r in rows if r["is_maker"] == 0)
        tagged = makers + takers
        lats = sorted(
            float(r["fill_ts_ms"] - r["decision_ts_ms"])
            for r in rows
            if r["fill_ts_ms"] is not None and r["decision_ts_ms"] is not None and r["fill_ts_ms"] >= r["decision_ts_ms"]
        )
        if not lats:
            lats = sorted(
                float(r["fill_ts_ms"] - r["submit_ts_ms"])
                for r in rows
                if r["fill_ts_ms"] is not None and r["submit_ts_ms"] is not None and r["fill_ts_ms"] >= r["submit_ts_ms"]
            )
        fees = sum(float(r["fee_usdt"]) for r in rows if r["fee_usdt"] is not None)
        return {
            "orders": len(rows),
            "mean_slippage_bps": round(sum(slips) / len(slips), 3) if slips else 0.0,
            "p95_slippage_bps": round(_percentile(slips, 95.0), 3) if slips else 0.0,
            "maker_rate_pct": round(100.0 * makers / tagged, 2) if tagged > 0 else 0.0,
            "p50_latency_ms": round(_percentile(lats, 50.0), 2) if lats else 0.0,
            "fees_usdt": round(fees, 6),
        }

    def get_tca_summary(self, limit: int = 500) -> dict[str, Any]:
        """Compute Post-Trade Execution Quality & TCA summary over recent filled orders."""
        norm_limit = max(1, min(5000, int(limit)))
        with self._lock:
            cached = self._tca_cache.get(norm_limit)
            if cached is not None:
                return copy.deepcopy(cached)
            conn = self._require_conn()
            order_rows = conn.execute(
                """
                SELECT symbol, side, order_type, realized_slippage_bps, spread_bps,
                       is_maker, fee_usdt, decision_ts_ms, submit_ts_ms, fill_ts_ms, strategy_id, timestamp
                FROM trade_audit
                WHERE status IN ('FILLED', 'PARTIALLY_FILLED') AND executed_qty > 0
                ORDER BY id DESC
                LIMIT ?
                """,
                (norm_limit,),
            ).fetchall()
            pos_rows: list[sqlite3.Row] = []
            if order_rows:
                parsed_order_dts = [
                    dt for r in order_rows if (dt := self._parse_iso_dt(r["timestamp"])) is not None
                ]
                if parsed_order_dts:
                    cutoff_dt = min(parsed_order_dts)
                    sql_floor = (cutoff_dt - timedelta(days=1)).isoformat()
                    raw_pos = conn.execute(
                        """
                        SELECT realized_pnl, fee_usdt, closed_at, opened_at
                        FROM positions
                        WHERE status != 'OPEN' AND (closed_at IS NULL OR closed_at >= ?)
                        ORDER BY id DESC
                        """,
                        (sql_floor,),
                    ).fetchall()
                    for pr in raw_pos:
                        eff_dt = self._parse_iso_dt(pr["closed_at"]) or self._parse_iso_dt(pr["opened_at"])
                        if eff_dt is not None and eff_dt >= cutoff_dt:
                            pos_rows.append(pr)
                else:
                    raw_timestamps = [str(r["timestamp"]) for r in order_rows if r["timestamp"]]
                    if raw_timestamps:
                        cutoff_str = min(raw_timestamps)
                        pos_rows = conn.execute(
                            """
                            SELECT realized_pnl, fee_usdt, closed_at, opened_at
                            FROM positions
                            WHERE status != 'OPEN' AND COALESCE(closed_at, opened_at) >= ?
                            ORDER BY id DESC
                            """,
                            (cutoff_str,),
                        ).fetchall()
                    else:
                        pos_rows = conn.execute(
                            """
                            SELECT realized_pnl, fee_usdt
                            FROM positions
                            WHERE status != 'OPEN'
                            ORDER BY id DESC
                            LIMIT ?
                            """,
                            (norm_limit,),
                        ).fetchall()

            slips = sorted(float(r["realized_slippage_bps"]) for r in order_rows if r["realized_slippage_bps"] is not None)
            spreads = [float(r["spread_bps"]) for r in order_rows if r["spread_bps"] is not None]
            maker_orders = sum(1 for r in order_rows if r["is_maker"] == 1)
            taker_orders = sum(1 for r in order_rows if r["is_maker"] == 0)
            tagged = maker_orders + taker_orders

            sig_lats = sorted(
                float(r["fill_ts_ms"] - r["decision_ts_ms"])
                for r in order_rows
                if r["fill_ts_ms"] is not None and r["decision_ts_ms"] is not None and r["fill_ts_ms"] >= r["decision_ts_ms"]
            )
            sub_lats = sorted(
                float(r["fill_ts_ms"] - r["submit_ts_ms"])
                for r in order_rows
                if r["fill_ts_ms"] is not None and r["submit_ts_ms"] is not None and r["fill_ts_ms"] >= r["submit_ts_ms"]
            )

            audit_fee_vals = [float(r["fee_usdt"]) for r in order_rows if r["fee_usdt"] is not None]
            pos_fees = sum(float(r["fee_usdt"] or 0.0) for r in pos_rows)
            total_fees_usdt = sum(audit_fee_vals) if audit_fee_vals else pos_fees
            net_pnl_usdt = sum(float(r["realized_pnl"] or 0.0) for r in pos_rows)
            gross_pnl_usdt = net_pnl_usdt + (pos_fees if pos_rows else 0.0)
            fee_drag_pct = (
                (total_fees_usdt / abs(gross_pnl_usdt)) * 100.0
                if abs(gross_pnl_usdt) > 1e-9
                else 0.0
            )

            sym_groups: dict[str, list[sqlite3.Row]] = {}
            type_groups: dict[str, list[sqlite3.Row]] = {}
            for r in order_rows:
                sym = str(r["symbol"] or "").upper() or "UNKNOWN"
                otype = str(r["order_type"] or "").upper() or "UNKNOWN"
                sym_groups.setdefault(sym, []).append(r)
                type_groups.setdefault(otype, []).append(r)

            by_symbol = [
                {"symbol": sym, **self._summarize_tca_group(grp)}
                for sym, grp in sorted(sym_groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
            ]
            by_order_type = [
                {"order_type": otype, **self._summarize_tca_group(grp)}
                for otype, grp in sorted(type_groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
            ]

            summary: dict[str, Any] = {
                "sample_orders": len(order_rows),
                "mean_slippage_bps": round(sum(slips) / len(slips), 3) if slips else 0.0,
                "p95_slippage_bps": round(_percentile(slips, 95.0), 3) if slips else 0.0,
                "mean_spread_bps": round(sum(spreads) / len(spreads), 3) if spreads else 0.0,
                "maker_fill_rate_pct": round(100.0 * maker_orders / tagged, 2) if tagged > 0 else 0.0,
                "maker_orders": maker_orders,
                "taker_orders": taker_orders,
                "latency_signal_to_fill_p50_ms": round(_percentile(sig_lats, 50.0), 2) if sig_lats else 0.0,
                "latency_signal_to_fill_p95_ms": round(_percentile(sig_lats, 95.0), 2) if sig_lats else 0.0,
                "latency_submit_to_fill_p50_ms": round(_percentile(sub_lats, 50.0), 2) if sub_lats else 0.0,
                "latency_submit_to_fill_p95_ms": round(_percentile(sub_lats, 95.0), 2) if sub_lats else 0.0,
                "total_fees_usdt": round(total_fees_usdt, 6),
                "gross_pnl_usdt": round(gross_pnl_usdt, 4),
                "net_pnl_usdt": round(net_pnl_usdt, 4),
                "fee_drag_pct": round(fee_drag_pct, 2),
                "by_symbol": by_symbol,
                "by_order_type": by_order_type,
            }
            self._tca_cache[norm_limit] = copy.deepcopy(summary)
            return summary

    def get_risk_state(self, key: str) -> Optional[dict[str, Any]]:
        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                "SELECT value_json FROM risk_state WHERE key = ?",
                (key,),
            )
            row = cursor.fetchone()
            if row is None or not row["value_json"]:
                return None
            return _json_loads(row["value_json"])

    def set_risk_state(self, key: str, value: dict[str, Any]) -> None:
        updated_at = _utc_now_iso()
        payload = _json_dumps(value)
        with self._lock:
            with self._write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO risk_state (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, payload, updated_at),
                )
            self._metrics_cache = None
            self._tca_cache.clear()

    def upsert_pair_lock(self, symbol: str, expires_at: float, reason: str = "manual") -> None:
        sym = symbol.strip().upper() or "*"
        created_at = _utc_now_iso()
        with self._lock:
            with self._write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO pair_locks (symbol, expires_at, reason, created_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(symbol) DO UPDATE SET
                        expires_at = excluded.expires_at,
                        reason = excluded.reason,
                        created_at = excluded.created_at
                    """,
                    (sym, float(expires_at), str(reason or "manual"), created_at),
                )

    def delete_pair_lock(self, symbol: str) -> bool:
        sym = symbol.strip().upper() or "*"
        with self._lock:
            with self._write_tx() as conn:
                cur = conn.execute("DELETE FROM pair_locks WHERE symbol = ?", (sym,))
                return cur.rowcount > 0

    def get_active_pair_locks(self, now_ts: Optional[float] = None) -> list[dict[str, Any]]:
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            conn = self._require_conn()
            cursor = conn.execute(
                "SELECT symbol, expires_at, reason, created_at FROM pair_locks WHERE expires_at > ? ORDER BY symbol ASC",
                (now,),
            )
            return [
                {
                    "symbol": str(row["symbol"]),
                    "expires_at": float(row["expires_at"]),
                    "remaining_seconds": max(0.0, float(row["expires_at"]) - now),
                    "reason": str(row["reason"]),
                    "created_at": str(row["created_at"]),
                }
                for row in cursor.fetchall()
            ]

    def get_storage_health(
        self,
        warn_mb: float = 50.0,
        critical_mb: float = 250.0,
        warn_write_ms: float = 100.0,
    ) -> dict[str, Any]:
        """Inspect DB + WAL disk usage and recent write transaction latency."""
        with self._lock:
            db_bytes = 0
            wal_bytes = 0
            if self.db_path != ":memory:":
                p = Path(self.db_path)
                if p.is_file():
                    db_bytes = p.stat().st_size
                wal_p = Path(f"{self.db_path}-wal")
                if wal_p.is_file():
                    wal_bytes = wal_p.stat().st_size

            total_mb = round((db_bytes + wal_bytes) / (1024.0 * 1024.0), 3)
            samples = list(self._write_latencies_ms)
            last_ms = round(samples[-1], 3) if samples else 0.0
            avg_ms = round(sum(samples) / len(samples), 3) if samples else 0.0
            max_ms = round(max(samples), 3) if samples else 0.0
            write_count = int(self._write_count)

        alerts: list[str] = []
        status = "ok"
        if total_mb >= critical_mb:
            status = "critical"
            alerts.append(f"SQLite + WAL size {total_mb:.1f} MB >= {critical_mb:.0f} MB critical threshold")
        elif total_mb >= warn_mb:
            status = "warn"
            alerts.append(f"SQLite + WAL size {total_mb:.1f} MB >= {warn_mb:.0f} MB warning threshold")

        if last_ms >= warn_write_ms * 3.0:
            status = "critical"
            alerts.append(f"Last SQLite write took {last_ms:.1f} ms")
        elif avg_ms >= warn_write_ms and status == "ok":
            status = "warn"
            alerts.append(f"Avg SQLite write latency {avg_ms:.1f} ms >= {warn_write_ms:.0f} ms")

        return {
            "status": status,
            "db_bytes": int(db_bytes),
            "wal_bytes": int(wal_bytes),
            "total_mb": total_mb,
            "last_write_ms": last_ms,
            "avg_write_ms": avg_ms,
            "max_write_ms": max_ms,
            "write_count": write_count,
            "alerts": alerts,
        }

    def _resolve_backup_dir(self, backup_dir: Optional[str | Path] = None) -> Path:
        if backup_dir is not None:
            return Path(backup_dir).resolve()
        if self.db_path != ":memory:" and "shadow" in Path(self.db_path).stem.lower():
            return Path("data/backups/shadow").resolve()
        return Path("data/backups").resolve()

    def create_backup(
        self,
        backup_dir: Optional[str | Path] = None,
        max_keep: int = 7,
        label: str = "",
    ) -> dict[str, Any]:
        """Create an atomic WAL-safe online SQLite backup via native sqlite3 backup()."""
        root = self._resolve_backup_dir(backup_dir)
        root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_label = re.sub(r"[^a-zA-Z0-9_-]", "", str(label or ""))[:24]
        filename = f"bot_audit_{stamp}_{safe_label}.db" if safe_label else f"bot_audit_{stamp}.db"
        if not _BACKUP_NAME_RE.match(filename):
            raise ValueError(f"Invalid backup filename: {filename!r}")

        dest = (root / filename).resolve()
        dest.relative_to(root)
        tmp_dest = (root / f".{filename}.{secrets.token_hex(6)}.tmp").resolve()
        tmp_dest.relative_to(root)

        fd = -1
        try:
            fd = os.open(tmp_dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.close(fd)
            fd = -1
            if self.db_path == ":memory:":
                with self._lock:
                    src_conn = self._require_conn()
                    dst_conn = sqlite3.connect(str(tmp_dest))
                    try:
                        src_conn.backup(dst_conn, pages=100, sleep=0.01)
                        chk = dst_conn.execute("PRAGMA quick_check;").fetchone()
                        if not chk or str(chk[0]).lower() != "ok":
                            raise RuntimeError(f"SQLite backup integrity check failed: {chk}")
                    finally:
                        dst_conn.close()
            else:
                db_abs = Path(self.db_path).resolve()
                uri = f"file:{urllib.parse.quote(str(db_abs))}?mode=ro"
                src_ro = sqlite3.connect(uri, uri=True, timeout=30.0)
                try:
                    dst_conn = sqlite3.connect(str(tmp_dest))
                    try:
                        src_ro.backup(dst_conn, pages=100, sleep=0.01)
                        chk = dst_conn.execute("PRAGMA quick_check;").fetchone()
                        if not chk or str(chk[0]).lower() != "ok":
                            raise RuntimeError(f"SQLite backup integrity check failed: {chk}")
                    finally:
                        dst_conn.close()
                finally:
                    src_ro.close()
            os.chmod(tmp_dest, 0o600)
            os.replace(tmp_dest, dest)
        except Exception:
            if fd >= 0:
                os.close(fd)
            tmp_dest.unlink(missing_ok=True)
            raise

        size_bytes = dest.stat().st_size if dest.is_file() else 0

        keep = max(1, int(max_keep))
        archives = sorted(root.glob("bot_audit_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        pruned = 0
        for stale in archives[keep:]:
            try:
                stale.unlink()
                pruned += 1
            except OSError:
                pass

        return {
            "filename": filename,
            "path": str(dest),
            "size_bytes": int(size_bytes),
            "created_at": _utc_now_iso(),
            "pruned": pruned,
        }

    def list_backups(self, backup_dir: Optional[str | Path] = None) -> list[dict[str, Any]]:
        """Return backup snapshots ordered newest first."""
        root = self._resolve_backup_dir(backup_dir)
        if not root.is_dir():
            return []
        items = []
        for p in sorted(root.glob("bot_audit_*.db"), key=lambda path: path.stat().st_mtime, reverse=True):
            if not _BACKUP_NAME_RE.match(p.name):
                continue
            stat = p.stat()
            items.append(
                {
                    "filename": p.name,
                    "size_bytes": int(stat.st_size),
                    "created_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                }
            )
        return items

    def close(self) -> None:
        with self._lock:
            self._metrics_cache = None
            self._tca_cache.clear()
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> DatabaseManager:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
