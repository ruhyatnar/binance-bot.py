"""Thread-safe shared runtime state for the Binance Spot Trading Bot."""

from __future__ import annotations

import copy
import math
import threading
import time
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

_MAX_CANDLES_PER_SYMBOL = 500


def _utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SystemState:
    """Thread-safe in-memory state store with copy-on-write section versioning."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._is_running: bool = True
        # Set when the startup sync failed; blocks entries whatever is_running says.
        self.reconcile_required: bool = False
        self._testnet: bool = True
        self.started_at: float = time.time()

        self.balance_usdt: float = 0.0
        self.asset_balances: dict[str, float] = {}

        self.daily_pnl: float = 0.0
        self.daily_pnl_date: str = _utc_today()

        self.depth_by_symbol: dict[str, dict[str, Any]] = {}
        self.candles_by_symbol: dict[str, list[dict[str, Any]]] = {}
        self._candles_tuple_by_symbol: dict[str, tuple[dict[str, Any], ...]] = {}
        self.positions: dict[str, dict[str, Any]] = {}
        self.open_orders: dict[int, dict[str, Any]] = {}
        self.signal_diagnostics: dict[str, dict[str, Any]] = {}

        self.entry_symbols: list[str] = []
        self.pinned_symbols: list[str] = []
        self.monitored_symbols: list[str] = []
        self._symbol_sets_initialized: bool = False
        self.screener_snapshot: dict[str, Any] = {}
        self._screener_high_24h: dict[str, Decimal] = {}

        self._logs: deque[dict[str, Any]] = deque(maxlen=200)
        self._log_seq: int = 0
        self._config_version: int = 1
        self._global_depth_seq: int = 0
        self._global_candle_seq: int = 0
        self._depth_versions: dict[str, int] = {}
        self._candle_versions: dict[str, int] = {}
        self._section_versions: dict[str, int] = {
            "meta": 1,
            "balances": 1,
            "symbols": 0,
            "positions": 0,
            "open_orders": 0,
            "diagnostics": 0,
            "screener": 0,
            "depth": 0,
            "candles": 0,
            "config": 1,
        }
        self._change_listeners: list[Callable[[bool], None]] = []

    # --- Change notifications ---

    def register_change_listener(self, cb: Callable[[bool], None]) -> None:
        with self._lock:
            if cb not in self._change_listeners:
                self._change_listeners.append(cb)

    def unregister_change_listener(self, cb: Callable[[bool], None]) -> None:
        with self._lock:
            self._change_listeners = [item for item in self._change_listeners if item != cb]

    def _notify(self, priority: bool = False) -> None:
        with self._lock:
            listeners = tuple(self._change_listeners)
        for cb in listeners:
            try:
                cb(priority)
            except Exception:
                pass

    # --- Core flags (property-wrapped for instant WS wakeups) ---

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._is_running

    @is_running.setter
    def is_running(self, value: bool) -> None:
        flag = bool(value)
        changed = False
        with self._lock:
            if self._is_running != flag:
                self._is_running = flag
                self._section_versions["meta"] += 1
                changed = True
        if changed:
            self._notify(priority=True)

    @property
    def testnet(self) -> bool:
        with self._lock:
            return self._testnet

    @testnet.setter
    def testnet(self, value: bool) -> None:
        flag = bool(value)
        changed = False
        with self._lock:
            if self._testnet != flag:
                self._testnet = flag
                self._section_versions["meta"] += 1
                changed = True
        if changed:
            self._notify(priority=True)

    def bump_config_version(self) -> int:
        with self._lock:
            self._config_version += 1
            self._section_versions["config"] = self._config_version
            ver = self._config_version
        self._notify(priority=True)
        return ver

    def get_config_version(self) -> int:
        with self._lock:
            return self._config_version

    def _rollover_daily_pnl_if_needed(self) -> bool:
        today = _utc_today()
        if self.daily_pnl_date != today:
            self.daily_pnl_date = today
            self.daily_pnl = 0.0
            self._section_versions["meta"] += 1
            return True
        return False

    # --- Balances ---

    def update_balance(self, asset: str, free: float) -> None:
        asset_key = asset.strip().upper()
        amount = float(free)
        changed = False
        with self._lock:
            prev = self.asset_balances.get(asset_key)
            if prev != amount:
                self.asset_balances[asset_key] = amount
                if asset_key == "USDT":
                    self.balance_usdt = amount
                self._section_versions["balances"] += 1
                changed = True
        if changed:
            self._notify(priority=False)

    def get_asset_balance(self, asset: str) -> float:
        asset_key = asset.strip().upper()
        with self._lock:
            return self.asset_balances.get(asset_key, 0.0)

    # --- Daily PnL ---

    def set_daily_pnl(self, value: float) -> None:
        val = float(value)
        changed = False
        with self._lock:
            today = _utc_today()
            if self.daily_pnl_date != today or self.daily_pnl != val:
                self.daily_pnl_date = today
                self.daily_pnl = val
                self._section_versions["meta"] += 1
                changed = True
        if changed:
            self._notify(priority=False)

    def add_realized_pnl(self, delta: float) -> None:
        d = float(delta)
        with self._lock:
            rolled = self._rollover_daily_pnl_if_needed()
            self.daily_pnl += d
            if d != 0.0 or not rolled:
                self._section_versions["meta"] += 1
        self._notify(priority=True)

    def get_daily_pnl(self) -> float:
        with self._lock:
            self._rollover_daily_pnl_if_needed()
            return self.daily_pnl

    # --- Order Book Depth ---

    def update_depth(self, symbol: str, bids: Any, asks: Any) -> None:
        sym = symbol.strip().upper()
        top_bids = [list(lv) if not isinstance(lv, list) else lv for lv in bids[:10]] if bids else []
        top_asks = [list(lv) if not isinstance(lv, list) else lv for lv in asks[:10]] if asks else []

        best_bid = float(top_bids[0][0]) if top_bids else 0.0
        best_ask = float(top_asks[0][0]) if top_asks else 0.0

        if not (math.isfinite(best_bid) and math.isfinite(best_ask)):
            return
        if best_bid > 0.0 and best_ask > 0.0:
            if best_bid > best_ask:
                return
            mid_price = (best_bid + best_ask) / 2.0
            spread_pct = ((best_ask - best_bid) / best_bid) * 100.0
        else:
            mid_price = best_bid or best_ask or 0.0
            spread_pct = 0.0

        entry = {
            "bids": top_bids,
            "asks": top_asks,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid_price": mid_price,
            "spread_pct": spread_pct,
            "updated_at": time.time(),
        }
        with self._lock:
            self.depth_by_symbol[sym] = entry
            self._global_depth_seq += 1
            self._depth_versions[sym] = self._global_depth_seq
            self._section_versions["depth"] += 1
        self._notify(priority=False)

    def get_depth(self, symbol: str) -> Optional[dict[str, Any]]:
        sym = symbol.strip().upper()
        with self._lock:
            entry = self.depth_by_symbol.get(sym)
        return copy.deepcopy(entry) if entry is not None else None

    # --- Candles ---

    def set_candles(self, symbol: str, candles: list[dict[str, Any]]) -> None:
        sym = symbol.strip().upper()
        copied = [dict(c) for c in candles[-_MAX_CANDLES_PER_SYMBOL:]]
        immutable = tuple(copied)
        with self._lock:
            self.candles_by_symbol[sym] = copied
            self._candles_tuple_by_symbol[sym] = immutable
            self._global_candle_seq += 1
            self._candle_versions[sym] = self._global_candle_seq
            self._section_versions["candles"] += 1
        self._notify(priority=False)

    def upsert_candle(
        self,
        symbol: str,
        candle: dict[str, Any],
        max_candles: int = _MAX_CANDLES_PER_SYMBOL,
    ) -> bool:
        """Insert or update the latest kline bar in-place without dropping historical bars.

        Returns True if a new bar was appended (bar rollover) or False for in-place / ignored updates.
        """
        sym = symbol.strip().upper()
        c = dict(candle)
        open_ts = int(c.get("open_time") or int(c.get("time", 0)) * 1000)
        if "open_time" not in c:
            c["open_time"] = open_ts
        if "time" not in c:
            c["time"] = open_ts // 1000
        appended = False
        with self._lock:
            existing = self.candles_by_symbol.get(sym)
            if not existing:
                updated = [c]
                appended = True
            else:
                last_ts = int(existing[-1].get("open_time") or int(existing[-1].get("time", 0)) * 1000)
                if open_ts == last_ts:
                    if existing[-1].get("has_bar_gap") is True and not c.get("has_bar_gap"):
                        c["has_bar_gap"] = True
                        if "bar_gap_ratio" in existing[-1] and not c.get("bar_gap_ratio"):
                            c["bar_gap_ratio"] = existing[-1]["bar_gap_ratio"]
                    updated = list(existing)
                    updated[-1] = c
                elif open_ts > last_ts:
                    updated = list(existing)
                    updated.append(c)
                    if len(updated) > max_candles:
                        updated = updated[-max_candles:]
                    appended = True
                else:
                    return False
            self.candles_by_symbol[sym] = updated
            self._candles_tuple_by_symbol[sym] = tuple(updated)
            self._global_candle_seq += 1
            self._candle_versions[sym] = self._global_candle_seq
            self._section_versions["candles"] += 1
        self._notify(priority=False)
        return appended

    def get_candles(self, symbol: str) -> list[dict[str, Any]]:
        sym = symbol.strip().upper()
        with self._lock:
            items = self.candles_by_symbol.get(sym, ())
            return [dict(c) for c in items]

    def get_candles_ref(self, symbol: str) -> tuple[int, tuple[dict[str, Any], ...]]:
        """Return (version, immutable_candle_tuple) without allocating per-tick copies."""
        sym = symbol.strip().upper()
        with self._lock:
            return (
                self._candle_versions.get(sym, 0),
                self._candles_tuple_by_symbol.get(sym, ()),
            )

    # --- Positions ---

    def has_position(self, symbol: str) -> bool:
        sym = symbol.strip().upper()
        with self._lock:
            return sym in self.positions

    def set_position(self, symbol: str, pos: dict[str, Any]) -> None:
        sym = symbol.strip().upper()
        pos_copy = copy.deepcopy(pos)
        with self._lock:
            self.positions[sym] = pos_copy
            self._section_versions["positions"] += 1
        self._notify(priority=True)

    def remove_position(self, symbol: str) -> None:
        sym = symbol.strip().upper()
        removed = False
        with self._lock:
            if sym in self.positions:
                self.positions.pop(sym, None)
                self._section_versions["positions"] += 1
                removed = True
        if removed:
            self._notify(priority=True)

    def get_position(self, symbol: str) -> Optional[dict[str, Any]]:
        sym = symbol.strip().upper()
        with self._lock:
            pos = self.positions.get(sym)
        return copy.deepcopy(pos) if pos is not None else None

    def get_positions(self) -> list[dict[str, Any]]:
        with self._lock:
            pos_list = list(self.positions.values())
        return [copy.deepcopy(p) for p in pos_list]

    # --- Open Orders ---

    def upsert_order(self, order_id: int, data: dict[str, Any]) -> None:
        oid = int(order_id)
        data_copy = copy.deepcopy(data)
        with self._lock:
            self.open_orders[oid] = data_copy
            self._section_versions["open_orders"] += 1
        self._notify(priority=True)

    def remove_order(self, order_id: int) -> None:
        oid = int(order_id)
        removed = False
        with self._lock:
            if oid in self.open_orders:
                self.open_orders.pop(oid, None)
                self._section_versions["open_orders"] += 1
                removed = True
        if removed:
            self._notify(priority=True)

    def get_open_orders(self) -> list[dict[str, Any]]:
        with self._lock:
            orders = list(self.open_orders.values())
        return [copy.deepcopy(o) for o in orders]

    # --- Logs ---

    def add_log(self, level: str, message: str) -> None:
        with self._lock:
            self._log_seq += 1
            entry = {
                "seq": self._log_seq,
                "timestamp": _utc_now_iso(),
                "level": level.strip().upper(),
                "message": str(message),
            }
            self._logs.append(entry)
        self._notify(priority=False)

    def update_signal_diagnostic(
        self,
        symbol: str,
        diagnostic: dict[str, Any],
        *,
        copy_data: bool = True,
    ) -> None:
        key = symbol.upper()
        stored = copy.deepcopy(diagnostic) if copy_data else dict(diagnostic)
        with self._lock:
            self.signal_diagnostics[key] = stored
            self._section_versions["diagnostics"] += 1
        self._notify(priority=False)

    def update_signal_diagnostic_feed_status(self, symbol: str, status: str) -> None:
        if status not in {"fresh", "stale", "waiting"}:
            raise ValueError(f"Unsupported signal diagnostic feed status: {status}")
        key = symbol.strip().upper()
        with self._lock:
            previous = self.signal_diagnostics.get(key, {})
            updated = dict(previous)
            updated["feed_status"] = status
            depth = self.depth_by_symbol.get(key)
            market_data_updated_at = depth.get("updated_at") if depth else None
            updated["market_data_updated_at"] = market_data_updated_at
            if not previous:
                updated.update(
                    triggered=False,
                    reason={
                        "fresh": "monitoring_market_data",
                        "stale": "depth_feed_stale",
                        "waiting": "waiting_for_depth",
                    }[status],
                    checks=[],
                )
            if updated == previous:
                return
            self.signal_diagnostics[key] = updated
            self._section_versions["diagnostics"] += 1
        self._notify(priority=False)

    # --- Dynamic Symbol Sets & Screener ---

    def set_symbol_sets(
        self,
        entry_symbols: list[str],
        pinned_symbols: list[str],
        monitored_symbols: list[str],
    ) -> None:
        clean_entry = [s.strip().upper() for s in entry_symbols if s and s.strip()]
        clean_pinned = [s.strip().upper() for s in pinned_symbols if s and s.strip()]
        clean_monitored = [s.strip().upper() for s in monitored_symbols if s and s.strip()]
        changed = False
        with self._lock:
            self._symbol_sets_initialized = True
            if (
                self.entry_symbols != clean_entry
                or self.pinned_symbols != clean_pinned
                or self.monitored_symbols != clean_monitored
            ):
                self.entry_symbols = clean_entry
                self.pinned_symbols = clean_pinned
                self.monitored_symbols = clean_monitored
                self._section_versions["symbols"] += 1
                self._section_versions["balances"] += 1
                changed = True
        if changed:
            self._notify(priority=True)

    def has_symbol_sets(self) -> bool:
        with self._lock:
            return self._symbol_sets_initialized

    def get_entry_symbols(self) -> list[str]:
        with self._lock:
            return list(self.entry_symbols)

    def get_monitored_symbols(self) -> list[str]:
        with self._lock:
            return list(self.monitored_symbols)

    def set_screener_snapshot(self, snapshot: dict[str, Any]) -> None:
        snap_copy = copy.deepcopy(snapshot)
        high_index: dict[str, Decimal] = {}
        for cand in snap_copy.get("candidates") or ():
            if not isinstance(cand, dict):
                continue
            sym = str(cand.get("symbol", "")).strip().upper()
            raw = cand.get("high_24h")
            if sym and raw is not None:
                try:
                    val = Decimal(str(raw))
                    if val > Decimal("0"):
                        high_index[sym] = val
                except Exception:
                    pass
        with self._lock:
            self.screener_snapshot = snap_copy
            self._screener_high_24h = high_index
            self._section_versions["screener"] += 1
        self._notify(priority=True)

    def get_screener_snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap_ref = self.screener_snapshot
        return copy.deepcopy(snap_ref)

    def get_screener_high_24h(self, symbol: str) -> Optional[Decimal]:
        """O(1) cached lookup of 24h high from latest screener snapshot."""
        sym = symbol.strip().upper()
        with self._lock:
            return self._screener_high_24h.get(sym)

    def prune_symbols(self, keep_symbols: set[str]) -> None:
        keep = {s.strip().upper() for s in keep_symbols if s and s.strip()}
        changed_depth = False
        changed_candles = False
        changed_diag = False
        with self._lock:
            for sym in list(self.depth_by_symbol.keys()):
                if sym not in keep:
                    self.depth_by_symbol.pop(sym, None)
                    self._depth_versions.pop(sym, None)
                    changed_depth = True
            for sym in list(self.candles_by_symbol.keys()):
                if sym not in keep:
                    self.candles_by_symbol.pop(sym, None)
                    self._candles_tuple_by_symbol.pop(sym, None)
                    self._candle_versions.pop(sym, None)
                    changed_candles = True
            for sym in list(self.signal_diagnostics.keys()):
                if sym not in keep:
                    self.signal_diagnostics.pop(sym, None)
                    changed_diag = True
            if changed_depth:
                self._section_versions["depth"] += 1
            if changed_candles:
                self._section_versions["candles"] += 1
            if changed_diag:
                self._section_versions["diagnostics"] += 1
        if changed_depth or changed_candles or changed_diag:
            self._notify(priority=False)

    # --- Shared Snapshot & Delta Helpers ---

    @staticmethod
    def _filter_balances(
        asset_balances: dict[str, float],
        monitored_symbols: list[str],
        pos_keys: list[str],
    ) -> dict[str, float]:
        relevant_assets: set[str] = {"USDT"}
        for sym in monitored_symbols + pos_keys:
            s = sym.strip().upper()
            if s.endswith("USDT") and len(s) > 4:
                relevant_assets.add(s[:-4])
            elif s:
                relevant_assets.add(s)
        return {
            asset: bal
            for asset, bal in asset_balances.items()
            if asset in relevant_assets
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._rollover_daily_pnl_if_needed()
            is_running = self._is_running
            testnet = self._testnet
            started_at = self.started_at
            balance_usdt = self.balance_usdt
            daily_pnl = self.daily_pnl
            daily_pnl_date = self.daily_pnl_date
            entry_symbols = list(self.entry_symbols)
            pinned_symbols = list(self.pinned_symbols)
            monitored_symbols = list(self.monitored_symbols)
            logs = list(self._logs)
            asset_balances = dict(self.asset_balances)
            depth_ref = dict(self.depth_by_symbol)
            diag_ref = dict(self.signal_diagnostics)
            pos_ref = list(self.positions.values())
            orders_ref = list(self.open_orders.values())
            pos_keys = list(self.positions.keys())
            latest_candles = {
                sym: (dict(candles[-1]) if candles else None)
                for sym, candles in self.candles_by_symbol.items()
            }

        filtered_balances = self._filter_balances(asset_balances, monitored_symbols, pos_keys)
        now = time.time()
        return {
            "is_running": is_running,
            "testnet": testnet,
            "started_at": started_at,
            "uptime_seconds": max(0.0, now - started_at),
            "balance_usdt": balance_usdt,
            "asset_balances": filtered_balances,
            "daily_pnl": daily_pnl,
            "daily_pnl_date": daily_pnl_date,
            "depth_by_symbol": copy.deepcopy(depth_ref),
            "latest_candles": latest_candles,
            "signal_diagnostics": copy.deepcopy(diag_ref),
            "positions": [copy.deepcopy(p) for p in pos_ref],
            "open_orders": [copy.deepcopy(o) for o in orders_ref],
            "entry_symbols": entry_symbols,
            "pinned_symbols": pinned_symbols,
            "monitored_symbols": monitored_symbols,
            "logs": logs,
            "timestamp": now,
        }

    def snapshot_readonly(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build a zero-deepcopy payload for immediate JSON serialization plus version cursor."""
        with self._lock:
            self._rollover_daily_pnl_if_needed()
            entry_symbols = list(self.entry_symbols)
            pinned_symbols = list(self.pinned_symbols)
            monitored_symbols = list(self.monitored_symbols)
            pos_keys = list(self.positions.keys())
            filtered_balances = self._filter_balances(
                self.asset_balances, monitored_symbols, pos_keys
            )
            now = time.time()
            payload = {
                "is_running": self._is_running,
                "testnet": self._testnet,
                "started_at": self.started_at,
                "uptime_seconds": max(0.0, now - self.started_at),
                "balance_usdt": self.balance_usdt,
                "asset_balances": filtered_balances,
                "daily_pnl": self.daily_pnl,
                "daily_pnl_date": self.daily_pnl_date,
                "depth_by_symbol": dict(self.depth_by_symbol),
                "latest_candles": {
                    sym: (dict(candles[-1]) if candles else None)
                    for sym, candles in self.candles_by_symbol.items()
                },
                "signal_diagnostics": dict(self.signal_diagnostics),
                "positions": list(self.positions.values()),
                "open_orders": list(self.open_orders.values()),
                "entry_symbols": entry_symbols,
                "pinned_symbols": pinned_symbols,
                "monitored_symbols": monitored_symbols,
                "screener": self.screener_snapshot,
                "logs": list(self._logs),
                "log_seq": self._log_seq,
                "config_version": self._config_version,
                "timestamp": now,
            }
            cursor = {
                **self._section_versions,
                "log_seq": self._log_seq,
                "depth_by_sym": dict(self._depth_versions),
                "candle_by_sym": dict(self._candle_versions),
            }
        return payload, cursor

    def build_delta(
        self, cursor: dict[str, Any]
    ) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
        """Return (delta_dict_or_None, next_cursor) containing only sections changed since cursor."""
        with self._lock:
            self._rollover_daily_pnl_if_needed()
            delta: dict[str, Any] = {}

            if self._section_versions["meta"] != cursor.get("meta"):
                delta["is_running"] = self._is_running
                delta["testnet"] = self._testnet
                delta["started_at"] = self.started_at
                delta["daily_pnl"] = self.daily_pnl
                delta["daily_pnl_date"] = self.daily_pnl_date

            if self._section_versions["balances"] != cursor.get("balances"):
                delta["balance_usdt"] = self.balance_usdt
                delta["asset_balances"] = self._filter_balances(
                    self.asset_balances,
                    self.monitored_symbols,
                    list(self.positions.keys()),
                )

            if self._section_versions["symbols"] != cursor.get("symbols"):
                delta["entry_symbols"] = list(self.entry_symbols)
                delta["pinned_symbols"] = list(self.pinned_symbols)
                delta["monitored_symbols"] = list(self.monitored_symbols)

            if self._section_versions["positions"] != cursor.get("positions"):
                delta["positions"] = list(self.positions.values())

            if self._section_versions["open_orders"] != cursor.get("open_orders"):
                delta["open_orders"] = list(self.open_orders.values())

            if self._section_versions["diagnostics"] != cursor.get("diagnostics"):
                delta["signal_diagnostics"] = dict(self.signal_diagnostics)

            if self._section_versions["screener"] != cursor.get("screener"):
                delta["screener"] = self.screener_snapshot

            prev_depth = cursor.get("depth_by_sym") or {}
            changed_depth = {
                sym: self.depth_by_symbol[sym]
                for sym, ver in self._depth_versions.items()
                if prev_depth.get(sym) != ver and sym in self.depth_by_symbol
            }
            removed_depth = [s for s in prev_depth if s not in self._depth_versions]
            if changed_depth:
                delta["depth_by_symbol"] = changed_depth
            if removed_depth:
                delta["depth_removed"] = removed_depth

            prev_candles = cursor.get("candle_by_sym") or {}
            changed_candles = {
                sym: (dict(self.candles_by_symbol[sym][-1]) if self.candles_by_symbol.get(sym) else None)
                for sym, ver in self._candle_versions.items()
                if prev_candles.get(sym) != ver and sym in self.candles_by_symbol
            }
            removed_candles = [s for s in prev_candles if s not in self._candle_versions]
            if changed_candles:
                delta["latest_candles"] = changed_candles
            if removed_candles:
                delta["candles_removed"] = removed_candles

            prev_seq = int(cursor.get("log_seq", 0) or 0)
            if self._log_seq > prev_seq:
                delta["log_seq"] = self._log_seq
                if self._logs and self._logs[0]["seq"] > prev_seq + 1:
                    delta["logs"] = list(self._logs)
                    delta["logs_reset"] = True
                else:
                    new_logs = [entry for entry in self._logs if entry["seq"] > prev_seq]
                    if new_logs:
                        delta["logs_append"] = new_logs

            if self._section_versions["config"] != cursor.get("config"):
                delta["config_version"] = self._config_version

            next_cursor = {
                **self._section_versions,
                "log_seq": self._log_seq,
                "depth_by_sym": dict(self._depth_versions),
                "candle_by_sym": dict(self._candle_versions),
            }
            if not delta:
                return None, next_cursor

            now = time.time()
            delta["frame"] = "delta"
            delta["timestamp"] = now
            delta["uptime_seconds"] = max(0.0, now - self.started_at)
            return delta, next_cursor


system_state = SystemState()
