"""Order lifecycle execution, position protection, reconciliation, and panic exit."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
import logging
import math
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from core.config import AppConfig
from core.database import DatabaseManager
from core.error_taxonomy import classify_binance_error
from core.filters import SymbolFilterCache, SymbolFilters, to_decimal
from core.notifier import NotifierManager
from core.rest_client import BinanceRestClient
from core.risk_manager import RiskManager
from core.state import SystemState
from core.validation_report import strategy_fingerprint
from core.ws_client import SpeedExecutionEngine
from strategy.trade_policy import GridTpDecision, GridTpStep, evaluate_exit, evaluate_grid_take_profit

logger = logging.getLogger(__name__)

_TERMINAL_ORDER_STATUSES = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})
_ZERO = Decimal("0")
_UNKNOWN_STATE_KEY = "unknown_entries_v1"
# Binance's largest recvWindow: after this, a "not found" order can no longer arrive.
_UNKNOWN_GRACE_SECONDS = 60.0


_to_decimal = to_decimal


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    return float(value)


def _parse_iso_ts(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return None
        return val / 1000.0 if val > 1e12 else val
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _compute_avg_fill_price(
    order: dict[str, Any],
    fallback_price: Decimal,
) -> Decimal:
    """Compute weighted average fill price from fills, cumulative quote qty, or fallback."""
    fills = order.get("fills") or []
    total_qty = _ZERO
    total_quote = _ZERO
    for fill in fills:
        if not isinstance(fill, dict):
            continue
        f_price = _to_decimal(fill.get("price"))
        f_qty = _to_decimal(fill.get("qty"))
        if f_price > _ZERO and f_qty > _ZERO:
            total_qty += f_qty
            total_quote += f_price * f_qty

    if total_qty > _ZERO:
        return total_quote / total_qty

    executed_qty = _to_decimal(order.get("executedQty"))
    cum_quote_qty = _to_decimal(order.get("cummulativeQuoteQty"))
    if executed_qty > _ZERO and cum_quote_qty > _ZERO:
        return cum_quote_qty / executed_qty

    return fallback_price


class OrderLifecycleManager:
    """Coordinates entry, TP/SL/trailing exit, order reconciliation, and panic liquidation."""

    def __init__(
        self,
        config: AppConfig,
        ws_client: SpeedExecutionEngine,
        rest_client: BinanceRestClient,
        filters: SymbolFilterCache,
        db: DatabaseManager,
        risk_manager: RiskManager,
        state: SystemState,
        notifier: Any = None,
    ) -> None:
        self.config = config
        self.ws_client = ws_client
        self.rest_client = rest_client
        self.filters = filters
        self.db = db
        self.risk_manager = risk_manager
        self.state = state
        self.notifier = notifier

        self._lock = threading.RLock()
        self._tracked_orders: dict[int, dict[str, Any]] = {}
        self._pending_entries: dict[str, dict[str, Any]] = {}
        # Quote size of each buy; outlives the pending entry until its position exists.
        self._buy_reservations: dict[str, Decimal] = {}
        # Buys whose outcome is unknown; each blocks its symbol until the exchange answers.
        self._unknown_entries: dict[str, dict[str, Any]] = self._load_unknown_entries()
        self._early_buy_reports: OrderedDict[int, tuple[float, dict[str, Any]]] = OrderedDict()
        self._pending_retry_after: dict[str, float] = {}
        self._in_flight_symbols: set[str] = set()
        self._panic_in_progress = threading.Event()
        self._exit_backoff: dict[str, tuple[int, float]] = {}
        self._insufficient_balance_until: dict[str, float] = {}
        self._insufficient_balance_backoff_s: float = 15.0
        self._last_hwm_persisted: dict[int, tuple[float, float]] = {}
        self._rsi_cache: dict[str, tuple[int, int, Optional[Decimal], Optional[Decimal]]] = {}
        self._readiness_gate_cache: Optional[tuple[float, dict[str, Any]]] = None
        self._ws_order_commissions: OrderedDict[int, dict[str, Any]] = OrderedDict()
        self._sync_audited_orders: OrderedDict[int, tuple[bool, bool, bool, bool]] = OrderedDict()

    def _load_unknown_entries(self) -> dict[str, dict[str, Any]]:
        read = getattr(self.db, "get_risk_state", None)
        saved = read(_UNKNOWN_STATE_KEY) if callable(read) else None
        return dict(saved) if isinstance(saved, dict) else {}

    def _save_unknown_entries(self) -> None:
        write = getattr(self.db, "set_risk_state", None)
        if not callable(write):
            return
        try:
            write(_UNKNOWN_STATE_KEY, self._unknown_entries)
        except Exception as exc:
            logger.error("Failed to persist unknown order state: %s", exc)

    def unknown_entry_symbols(self) -> list[str]:
        with self._lock:
            return sorted(self._unknown_entries)

    def _mark_entry_unknown(self, sym: str, quote_qty: Decimal, exc: Exception, **carry: Any) -> bool:
        """Block ``sym`` when a buy may have reached the exchange; ``carry`` keeps fills already known."""
        if not getattr(exc, "outcome_unknown", False) and classify_binance_error(exc).phase not in (
            "ambiguous",
            "accepted",
        ):
            return False
        client_order_id = str(carry.pop("client_order_id", "") or getattr(exc, "client_order_id", "") or "")
        with self._lock:
            self._unknown_entries[sym] = {
                "client_order_id": client_order_id,
                "quote_usdt": str(quote_qty),
                "since": time.time(),
                **carry,
            }
            self._save_unknown_entries()
        message = f"Buy outcome for {sym} is unknown (clientOrderId={client_order_id or '?'}); symbol blocked until reconciled"
        logger.critical(message)
        self.state.add_log("ERROR", message)
        if self.notifier is not None:
            self._notify("order_unknown", "Unknown order outcome", message, level="CRITICAL")
        return True

    @staticmethod
    def _carried_fills(source: dict[str, Any]) -> dict[str, Any]:
        """JSON-safe fees and trade ids of a pending entry, for an unknown entry."""
        return {
            "prior_fee_usdt": str(source.get("prior_fee_usdt", _ZERO)),
            "prior_fee_base": str(source.get("prior_fee_base", _ZERO)),
            "seen_trade_ids": sorted(source.get("seen_trade_ids", ())),
            "strategy_id": source.get("strategy_id"),
            "regime_tag": source.get("regime_tag"),
        }

    def _resolve_unknown_entries(self) -> None:
        for sym in self.unknown_entry_symbols():
            with self._lock:
                if sym in self._in_flight_symbols:
                    continue
                entry = self._unknown_entries.get(sym)
                if entry is None:
                    continue
                self._in_flight_symbols.add(sym)
            try:
                if self._resolve_unknown_entry(sym, entry):
                    with self._lock:
                        self._unknown_entries.pop(sym, None)
                        self._save_unknown_entries()
                    logger.warning("Unknown order state for %s resolved", sym)
            except Exception as exc:
                logger.warning("Cannot resolve unknown order for %s yet: %s", sym, exc)
            finally:
                with self._lock:
                    self._in_flight_symbols.discard(sym)

    def _final_order(self, sym: str, **lookup: Any) -> Optional[dict[str, Any]]:
        """The order once terminal; cancels a live one and returns None until the next cycle."""
        order = self.rest_client.get_order(sym, **lookup)
        if str(order.get("status", "")).upper() in _TERMINAL_ORDER_STATUSES:
            return order
        self.rest_client.cancel_order(sym, order_id=int(order["orderId"]))
        return None

    def _fold_into_unknown(self, sym: str, entry: dict[str, Any], order: dict[str, Any]) -> None:
        """Add a terminal order's fill to the totals carried by an unknown entry."""
        executed = max(_to_decimal(order.get("executedQty")), _to_decimal(entry.pop("old_qty", 0)))
        quote = max(_to_decimal(order.get("cummulativeQuoteQty")), _to_decimal(entry.pop("old_quote", 0)))
        if executed <= _ZERO:
            return
        price = quote / executed if quote > _ZERO else _compute_avg_fill_price(order, _to_decimal(order.get("price")))
        order_id = int(order["orderId"])
        try:
            trades = self.rest_client.get_my_trades(sym, order_id=order_id) or []
        except Exception as exc:
            # Only the fee depends on this; the position and its stop must not wait for it.
            logger.warning("Fee lookup failed for %s order %s: %s", sym, order_id, exc)
            trades = []
        fees = {
            "prior_fee_usdt": _to_decimal(entry.get("prior_fee_usdt")),
            "prior_fee_base": _to_decimal(entry.get("prior_fee_base")),
            "seen_trade_ids": set(entry.get("seen_trade_ids", ())),
            "strategy_id": entry.get("strategy_id"),
            "regime_tag": entry.get("regime_tag"),
        }
        with self._lock:
            self._accumulate_fills_into_pending_locked(
                sym, fees, [{**t, "tradeId": t.get("id")} for t in trades if isinstance(t, dict)], price
            )
        self._upsert_trade_audit(
            order_id=str(order_id),
            symbol=sym,
            side="BUY",
            order_type=str(order.get("type", "MARKET")).upper(),
            price=float(price),
            quantity=float(_to_decimal(order.get("origQty"), default=executed)),
            executed_qty=float(executed),
            status=str(order.get("status", "FILLED")).upper(),
            client_order_id=str(order.get("clientOrderId") or ""),
            cummulative_quote_qty=float(executed * price),
        )
        # Totals change only after everything that can fail, so a retry never counts a fill twice.
        entry.update(self._carried_fills(fees))
        entry["prior_qty"] = str(_to_decimal(entry.get("prior_qty")) + executed)
        entry["prior_quote"] = str(_to_decimal(entry.get("prior_quote")) + executed * price)

    def _resolve_unknown_entry(self, sym: str, entry: dict[str, Any]) -> bool:
        """True once the exchange has given a final answer and any fill is recorded."""
        with self._lock:
            # A pending entry restored for the same order settles it; two owners would open it twice.
            if not entry.get("handoff") and sym in self._pending_entries:
                return True
        if entry.get("old_order_id"):
            old = self._final_order(sym, order_id=int(entry["old_order_id"]))
            if old is None:
                return False
            self._fold_into_unknown(sym, entry, old)
            entry.pop("old_order_id", None)
            with self._lock:
                self._save_unknown_entries()

        client_order_id = str(entry.get("client_order_id") or "")
        if not client_order_id:
            # shortcut: no id to look up, so the block stays; every live submit path sets one.
            return False
        try:
            order = self._final_order(sym, orig_client_order_id=client_order_id)
            if order is None:
                return False
        except Exception as exc:
            if classify_binance_error(exc).code != -2013:
                raise
            if time.time() - float(entry.get("since", 0.0)) < _UNKNOWN_GRACE_SECONDS:
                return False
            order = None
        # Totals are kept on a copy so a failed finalize does not count this order twice.
        totals = dict(entry)
        if order is not None:
            self._fold_into_unknown(sym, totals, order)

        executed = _to_decimal(totals.get("prior_qty"))
        if executed <= _ZERO:
            return True
        if self.state.get_position(sym) is not None:
            logger.critical("%s: %s bought but a position already exists; reconcile manually", sym, executed)
            return True
        fee_base = _to_decimal(totals.get("prior_fee_base"))
        if self.filters.round_qty(sym, max(_ZERO, executed - fee_base)) <= _ZERO:
            logger.warning("%s: unknown buy nets to dust (%s); releasing the symbol", sym, executed)
            return True
        return (
            self._finalize_opened_position(
                sym,
                executed,
                _to_decimal(totals.get("prior_quote")) / executed,
                fills=[],
                extra_entry_fee_usdt=_to_decimal(totals.get("prior_fee_usdt")),
                extra_base_commission=fee_base,
                strategy_id=totals.get("strategy_id"),
                regime_tag=totals.get("regime_tag"),
            )
            is not None
        )

    def _record_sync_audit(self, order_id: str, tca_kw: dict[str, Any]) -> None:
        try:
            oid = int(order_id)
        except (TypeError, ValueError):
            return
        flags = (
            tca_kw.get("fee_usdt") is not None,
            tca_kw.get("realized_slippage_bps") is not None,
            tca_kw.get("is_maker") is not None,
            tca_kw.get("arrival_mid_price") is not None,
        )
        with self._lock:
            self._sync_audited_orders[oid] = flags
            self._sync_audited_orders.move_to_end(oid)
            while len(self._sync_audited_orders) > 512:
                self._sync_audited_orders.popitem(last=False)

    def _record_trade_result(
        self,
        sym: str,
        pnl_dec: Decimal,
        *,
        is_partial: bool = False,
        notional_usdt: Optional[float] = None,
    ) -> None:
        fn = getattr(self.risk_manager, "record_trade_result", None)
        if not callable(fn):
            return
        try:
            res = fn(sym, pnl_dec, is_partial=is_partial, notional_usdt=notional_usdt)
        except TypeError:
            try:
                res = fn(sym, pnl_dec, is_partial=is_partial)
            except TypeError:
                if is_partial:
                    partial_fn = getattr(self.risk_manager, "record_partial_trade_pnl", None)
                    if callable(partial_fn):
                        partial_fn(pnl_dec)
                    return
                res = fn(sym, pnl_dec)
        if isinstance(res, dict) and res.get("transitioned") and res.get("status") in ("THROTTLED", "PAUSED", "ALERT"):
            status_str = str(res["status"])
            self._notify(
                f"cusum_drift:{status_str}",
                f"CUSUM Alpha-Decay {status_str}",
                f"S_t={res.get('stat', 0):.2f} (h={res.get('threshold_h', 4.0):.1f}, action={res.get('action', 'throttle')}, mult={res.get('multiplier', 1.0):.2f}x)",
                level="CRITICAL" if status_str == "PAUSED" else "WARNING",
            )

    def _flush_pending_partial_pnl(self, sym: str) -> None:
        fn = getattr(self.risk_manager, "flush_pending_partial_pnl", None)
        if not callable(fn):
            return
        res = fn(sym)
        if isinstance(res, dict) and res.get("transitioned") and res.get("status") in ("THROTTLED", "PAUSED", "ALERT"):
            status_str = str(res["status"])
            self._notify(
                f"cusum_drift:{status_str}",
                f"CUSUM Alpha-Decay {status_str}",
                f"S_t={res.get('stat', 0):.2f} (h={res.get('threshold_h', 4.0):.1f}, action={res.get('action', 'throttle')}, mult={res.get('multiplier', 1.0):.2f}x)",
                level="CRITICAL" if status_str == "PAUSED" else "WARNING",
            )

    def _round_qty(self, sym: str, qty: Decimal, *, order_type: str = "LIMIT") -> Decimal:
        try:
            return self.filters.round_qty(sym, qty, order_type=order_type)
        except TypeError:
            return self.filters.round_qty(sym, qty)

    def _get_synced_quote_balance(self, quote_asset: str) -> Optional[Decimal]:
        """Return synced free quote balance from state, or None if balances have never been synced."""
        qa = quote_asset.strip().upper()
        asset_map = getattr(self.state, "asset_balances", None)
        if isinstance(asset_map, dict) and qa in asset_map:
            return _to_decimal(asset_map.get(qa))
        if qa == "USDT":
            raw_b = getattr(self.state, "balance_usdt", None)
            if isinstance(raw_b, (int, float, Decimal)) and not isinstance(raw_b, bool):
                val = _to_decimal(raw_b)
                if val > _ZERO:
                    return val
        return None

    @staticmethod
    def _is_insufficient_balance_error(exc: Exception) -> bool:
        code = classify_binance_error(exc).code
        msg = str(exc).lower()
        if "insufficient" in msg and ("balance" in msg or "funds" in msg):
            return True
        return code == -2010 and ("insufficient" in msg or "balance" in msg)

    def _get_symbol_assets(self, sym: str) -> tuple[str, str]:
        flt = self.filters.get_filters(sym) if isinstance(self.filters, SymbolFilterCache) else None
        if isinstance(flt, SymbolFilters) and flt.base_asset:
            return flt.base_asset.upper(), (flt.quote_asset or "USDT").upper()
        quote = "USDT"
        for q_cand in ("USDT", "USDC", "FDUSD", "BUSD", "TUSD", "BTC", "ETH", "BNB"):
            if sym.endswith(q_cand) and len(sym) > len(q_cand):
                quote = q_cand
                break
        try:
            base = str(self.filters.get_base_asset(sym)).upper()
        except KeyError:
            base = sym[: -len(quote)] if sym.endswith(quote) and len(sym) > len(quote) else sym
        return base, quote

    def _current_depth_snapshot(self, sym: str) -> tuple[Optional[Decimal], Optional[float]]:
        """Return (mid_price_dec, spread_bps) from current L2 depth, or (None, None)."""
        depth = self.state.get_depth(sym) if hasattr(self.state, "get_depth") else None
        if not isinstance(depth, dict):
            return None, None
        mid_dec = _to_decimal(depth.get("mid_price"))
        best_bid = _to_decimal(depth.get("best_bid"))
        best_ask = _to_decimal(depth.get("best_ask"))
        if mid_dec <= _ZERO and best_bid > _ZERO and best_ask > _ZERO:
            mid_dec = (best_bid + best_ask) / Decimal("2")
        spread_bps: Optional[float] = None
        if mid_dec > _ZERO and best_bid > _ZERO and best_ask >= best_bid:
            spread_bps = float(((best_ask - best_bid) / mid_dec) * Decimal("10000"))
        return (mid_dec if mid_dec > _ZERO else None), spread_bps

    def _compute_tca_fields(
        self,
        symbol: str,
        side: str,
        order_type: str,
        fill_price: Decimal,
        executed_qty: Decimal,
        *,
        fills: Optional[list[dict[str, Any]]] = None,
        arrival_mid_price: Optional[Decimal] = None,
        spread_bps: Optional[float] = None,
        signal_price: Optional[Decimal] = None,
        decision_ts_ms: Optional[int] = None,
        submit_ts_ms: Optional[int] = None,
        fill_ts_ms: Optional[int] = None,
        is_maker_override: Optional[int] = None,
        fee_usdt_override: Optional[float] = None,
        fee_asset_override: Optional[str] = None,
        strategy_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Compute standardized Post-Trade TCA attributes for trade_audit/positions."""
        sym = symbol.strip().upper()
        norm_side = side.strip().upper()
        norm_type = order_type.strip().upper()
        snap_mid, snap_spread = self._current_depth_snapshot(sym)
        arr_mid = arrival_mid_price if (arrival_mid_price is not None and arrival_mid_price > _ZERO) else snap_mid
        spread_val = spread_bps if spread_bps is not None else snap_spread

        slippage_bps: Optional[float] = None
        if executed_qty > _ZERO and fill_price > _ZERO and arr_mid is not None and arr_mid > _ZERO:
            arr_f = float(arr_mid)
            fill_f = float(fill_price)
            if norm_side == "BUY":
                slippage_bps = ((fill_f - arr_f) / arr_f) * 10000.0
            else:
                slippage_bps = ((arr_f - fill_f) / arr_f) * 10000.0

        fill_list = [f for f in (fills or []) if isinstance(f, dict)]
        is_maker: Optional[int] = is_maker_override
        if is_maker is None:
            maker_flags = [
                bool(f["isMaker"]) if "isMaker" in f else bool(f["m"])
                for f in fill_list
                if ("isMaker" in f and f["isMaker"] is not None)
                or ("m" in f and f["m"] is not None)
            ]
            if maker_flags:
                is_maker = 1 if sum(1 for m in maker_flags if m) >= (len(maker_flags) / 2.0) else 0
            elif norm_type == "LIMIT_MAKER":
                is_maker = 1
            elif norm_type == "MARKET" or (norm_type == "STOP_LOSS_LIMIT" and executed_qty > _ZERO):
                is_maker = 0

        fee_usdt: Optional[float] = fee_usdt_override
        fee_asset: Optional[str] = fee_asset_override
        if fee_usdt is None and fill_list:
            base_asset, quote_asset = self._get_symbol_assets(sym)
            total_fee = _ZERO
            asset_totals: dict[str, Decimal] = {}
            for fill in fill_list:
                comm = _to_decimal(fill.get("commission"))
                if comm <= _ZERO:
                    continue
                comm_asset = str(fill.get("commissionAsset") or "").strip().upper()
                f_px = _to_decimal(fill.get("price"), default=fill_price)
                conv = self._commission_to_quote_usdt(
                    comm, comm_asset, f_px, base_asset, quote_asset, include_base=True
                )
                if conv <= _ZERO and comm_asset == "BNB":
                    risk_cfg = getattr(getattr(self, "config", None), "risk", None)
                    est_pct = getattr(risk_cfg, "estimated_fee_rate_pct", 0.1) if risk_cfg is not None else 0.1
                    est_rate = _to_decimal(est_pct, Decimal("0.1")) / Decimal("100")
                    f_qty = _to_decimal(fill.get("qty"), default=executed_qty)
                    conv = (f_qty * f_px) * est_rate
                total_fee += conv
                if comm_asset:
                    asset_totals[comm_asset] = asset_totals.get(comm_asset, _ZERO) + (conv if conv > _ZERO else comm)
            fee_usdt = float(total_fee)
            if asset_totals and not fee_asset:
                fee_asset = max(asset_totals.items(), key=lambda kv: kv[1])[0]

        return {
            "signal_price": float(signal_price) if signal_price is not None and signal_price > _ZERO else None,
            "arrival_mid_price": float(arr_mid) if arr_mid is not None and arr_mid > _ZERO else None,
            "decision_ts_ms": int(decision_ts_ms) if decision_ts_ms is not None else None,
            "submit_ts_ms": int(submit_ts_ms) if submit_ts_ms is not None else None,
            "fill_ts_ms": int(fill_ts_ms) if fill_ts_ms is not None else None,
            "realized_slippage_bps": round(slippage_bps, 4) if slippage_bps is not None else None,
            "spread_bps": round(spread_val, 4) if spread_val is not None else None,
            "is_maker": is_maker,
            "fee_usdt": fee_usdt,
            "fee_asset": fee_asset,
            "strategy_id": strategy_id,
        }

    def _upsert_trade_audit(self, *args: Any, **kwargs: Any) -> None:
        try:
            self.db.upsert_trade_audit(*args, **kwargs)
        except TypeError:
            tca_keys = {
                "signal_price",
                "arrival_mid_price",
                "decision_ts_ms",
                "submit_ts_ms",
                "fill_ts_ms",
                "realized_slippage_bps",
                "spread_bps",
                "is_maker",
                "fee_usdt",
                "fee_asset",
                "strategy_id",
            }
            legacy = {k: v for k, v in kwargs.items() if k not in tca_keys}
            self.db.upsert_trade_audit(*args, **legacy)

    def _close_position_record(self, *args: Any, **kwargs: Any) -> None:
        try:
            self.db.close_position(*args, **kwargs)
        except TypeError:
            legacy = {k: v for k, v in kwargs.items() if k != "exit_slippage_bps"}
            self.db.close_position(*args, **legacy)

    def _commission_to_quote_usdt(
        self,
        comm: Decimal,
        comm_asset: str,
        ref_price: Decimal,
        base_asset: str,
        quote_asset: str,
        *,
        include_base: bool = True,
    ) -> Decimal:
        if comm <= _ZERO:
            return _ZERO
        asset_up = comm_asset.strip().upper()
        if asset_up == quote_asset.upper() or asset_up in ("USDT", "USDC", "FDUSD", "BUSD"):
            return comm
        if asset_up == base_asset.upper():
            return (comm * ref_price) if (include_base and ref_price > _ZERO) else _ZERO
        if asset_up == "BNB":
            bnb_price = _ZERO
            if hasattr(self.state, "get_depth"):
                depth = self.state.get_depth("BNBUSDT")
                if isinstance(depth, dict) and float(depth.get("mid_price", 0) or 0) > 0:
                    bnb_price = _to_decimal(depth.get("mid_price"))
            if bnb_price <= _ZERO and hasattr(self.state, "get_candles"):
                candles = self.state.get_candles("BNBUSDT") or []
                if candles and isinstance(candles[-1], dict):
                    bnb_price = _to_decimal(candles[-1].get("close"))
            if bnb_price > _ZERO:
                return comm * bnb_price
        return _ZERO

    def _record_early_buy_report_locked(self, order_id: int, data: dict[str, Any]) -> None:
        now = time.monotonic()
        # Evict expired (>60s) and bound size at 128
        for oid_k in list(self._early_buy_reports.keys()):
            ts_k, _ = self._early_buy_reports[oid_k]
            if (now - ts_k) > 60.0 or len(self._early_buy_reports) >= 128:
                self._early_buy_reports.pop(oid_k, None)
            else:
                break
        existing = self._early_buy_reports.get(order_id)
        reports = existing[1] if existing is not None else []
        if not isinstance(reports, list):
            reports = [reports]
        reports.append(dict(data))
        self._early_buy_reports[order_id] = (now, reports)  # type: ignore[assignment]

    def wait_in_flight_drain(self, timeout: float = 8.0) -> bool:
        """Wait briefly during shutdown for active order execution workers to complete."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if not self.has_in_flight_orders():
                return True
            time.sleep(0.05)
        return not self.has_in_flight_orders()

    def cancel_all_pending_entries(self) -> int:
        """Cancel all resting LIMIT/LIMIT_MAKER entry orders cleanly (e.g. during shutdown)."""
        canceled = 0
        with self._lock:
            items = [
                (sym, dict(entry))
                for sym, entry in self._pending_entries.items()
                if entry.get("order_id") is not None
            ]
        for sym, entry in items:
            oid = int(entry["order_id"])
            final_resp: Optional[dict[str, Any]] = None
            terminal_or_canceled = False
            try:
                if hasattr(self.ws_client, "cancel_order"):
                    resp = self.ws_client.cancel_order(sym, oid)
                else:
                    resp = self.rest_client.cancel_order(sym, oid)
                if isinstance(resp, dict):
                    final_resp = resp
                canceled += 1
                terminal_or_canceled = True
            except Exception as exc:
                if classify_binance_error(exc).code == -2011:
                    terminal_or_canceled = True
                    try:
                        final_resp = self._probe_order_status(sym, oid)
                    except Exception as probe_exc:
                        logger.warning(
                            "Probe pending entry %s/%d after -2011 failed on shutdown: %s",
                            sym,
                            oid,
                            probe_exc,
                        )
                else:
                    logger.warning("Failed to cancel pending entry %s/%d on shutdown: %s", sym, oid, exc)
            if not terminal_or_canceled:
                continue
            has_partial = (
                _to_decimal(entry.get("prior_executed_qty")) > _ZERO
                or _to_decimal(entry.get("current_executed_qty")) > _ZERO
                or (isinstance(final_resp, dict) and _to_decimal(final_resp.get("executedQty")) > _ZERO)
            )
            if has_partial:
                entry.setdefault("prior_executed_qty", _ZERO)
                entry.setdefault("prior_quote_qty", _ZERO)
                entry.setdefault("prior_fee_usdt", _ZERO)
                entry.setdefault("current_executed_qty", _ZERO)
                entry.setdefault("current_quote_qty", _ZERO)
                self._settle_terminated_pending(
                    sym,
                    entry,
                    final_resp,
                    allow_market_fallback=False,
                    ref_price=_to_decimal(entry.get("limit_price")),
                    reason="shutdown_cancel",
                )
            else:
                with self._lock:
                    cur = self._pending_entries.get(sym)
                    if cur is not None and int(cur.get("order_id", -1)) == oid:
                        self._pending_entries.pop(sym, None)
                    self._tracked_orders.pop(oid, None)
                    self.state.remove_order(oid)
        return canceled

    def cancel_order_manual(self, symbol: str, order_id: int) -> dict[str, Any]:
        """Cancel an order via WS/REST, settle any fills, audit terminal status, and clear tracking."""
        sym = symbol.strip().upper()
        oid = int(order_id)
        with self._lock:
            if sym in self._in_flight_symbols:
                raise RuntimeError(f"Order already in flight for {sym}")
            self._in_flight_symbols.add(sym)

        try:
            resp: dict[str, Any]
            try:
                if hasattr(self.ws_client, "cancel_order"):
                    raw = self.ws_client.cancel_order(sym, oid)
                elif hasattr(self.rest_client, "cancel_order"):
                    raw = self.rest_client.cancel_order(sym, oid)
                else:
                    raise RuntimeError("No order cancellation client available")
                resp = raw if isinstance(raw, dict) else {"orderId": oid, "symbol": sym, "status": "CANCELED"}
            except Exception as exc:
                if classify_binance_error(exc).code == -2011:
                    try:
                        probed = self._probe_order_status(sym, oid)
                    except Exception as probe_exc:
                        p_code = classify_binance_error(probe_exc).code
                        p_msg = str(probe_exc)
                        if (
                            p_code in (-2011, -2013)
                            or "Unknown order" in p_msg
                            or "Order does not exist" in p_msg
                        ):
                            raise LookupError(f"Order {oid} for {sym} not found") from probe_exc
                        raise
                    if isinstance(probed, dict) and (
                        probed.get("status") or probed.get("executedQty") is not None
                    ):
                        resp = probed
                    else:
                        raise
                else:
                    raise

            norm_resp = dict(resp)
            norm_resp.setdefault("orderId", oid)
            norm_resp.setdefault("symbol", sym)
            resp_status = str(norm_resp.get("status") or "CANCELED").upper()
            norm_resp["status"] = resp_status
            exec_qty = _to_decimal(norm_resp.get("executedQty"))

            with self._lock:
                pending = self._pending_entries.get(sym)
                if pending is not None and int(pending.get("order_id", -1)) != oid:
                    pending = None
                tracked = dict(self._tracked_orders.get(oid) or {})
                pos = self.state.get_position(sym)
                is_protective = (
                    pos is not None
                    and pos.get("protective_order_id") is not None
                    and int(pos["protective_order_id"]) == oid
                )

            if pending is not None:
                pending.setdefault("prior_executed_qty", _ZERO)
                pending.setdefault("prior_quote_qty", _ZERO)
                pending.setdefault("prior_fee_usdt", _ZERO)
                pending.setdefault("current_executed_qty", _ZERO)
                pending.setdefault("current_quote_qty", _ZERO)
                pending.setdefault("limit_price", _to_decimal(norm_resp.get("price")))
                pending.setdefault("target_qty", _to_decimal(norm_resp.get("origQty")))
                pending.setdefault("target_quote_usdt", _ZERO)
                self._settle_terminated_pending(
                    sym,
                    pending,
                    norm_resp,
                    allow_market_fallback=False,
                    ref_price=_to_decimal(pending.get("limit_price")),
                    reason="manual_cancel",
                )
                return norm_resp

            if is_protective and pos is not None:
                if resp_status == "FILLED" or exec_qty > _ZERO:
                    if resp_status not in _TERMINAL_ORDER_STATUSES:
                        norm_resp["status"] = "CANCELED"
                    self._resolve_dead_protective_order(sym, pos, oid, existing=norm_resp)
                    return norm_resp
                prot_px = _to_decimal(
                    norm_resp.get("price"),
                    default=_to_decimal(tracked.get("price"), default=_to_decimal(pos.get("stop_loss_price"))),
                )
                prot_orig = _to_decimal(
                    norm_resp.get("origQty"),
                    default=_to_decimal(tracked.get("origQty"), default=_to_decimal(pos.get("quantity"))),
                )
                try:
                    self._upsert_trade_audit(
                        order_id=str(norm_resp.get("orderId", oid)),
                        symbol=sym,
                        side=str(norm_resp.get("side") or tracked.get("side") or "SELL").upper(),
                        order_type=str(
                            norm_resp.get("type") or tracked.get("type") or "STOP_LOSS_LIMIT"
                        ).upper(),
                        price=float(prot_px),
                        quantity=float(prot_orig),
                        executed_qty=0.0,
                        status=resp_status,
                        client_order_id=str(norm_resp.get("clientOrderId") or ""),
                        cummulative_quote_qty=float(_to_decimal(norm_resp.get("cummulativeQuoteQty"))),
                    )
                except Exception as audit_exc:
                    logger.warning("Failed updating trade_audit for manual cancel %s/%d: %s", sym, oid, audit_exc)
                with self._lock:
                    self._tracked_orders.pop(oid, None)
                    self.state.remove_order(oid)
                self._clear_protective_order_id(sym, pos, pos.get("id"))
                return norm_resp

            audit_px = _compute_avg_fill_price(
                norm_resp,
                _to_decimal(norm_resp.get("price"), default=_to_decimal(tracked.get("price"))),
            )
            audit_orig = _to_decimal(
                norm_resp.get("origQty"), default=_to_decimal(tracked.get("origQty"), default=exec_qty)
            )
            try:
                self._upsert_trade_audit(
                    order_id=str(norm_resp.get("orderId", oid)),
                    symbol=sym,
                    side=str(norm_resp.get("side") or tracked.get("side") or "BUY").upper(),
                    order_type=str(norm_resp.get("type") or tracked.get("type") or "LIMIT").upper(),
                    price=float(audit_px),
                    quantity=float(audit_orig),
                    executed_qty=float(exec_qty),
                    status=resp_status,
                    client_order_id=str(norm_resp.get("clientOrderId") or ""),
                    cummulative_quote_qty=float(_to_decimal(norm_resp.get("cummulativeQuoteQty"))),
                )
            except Exception as audit_exc:
                logger.warning("Failed updating trade_audit for manual cancel %s/%d: %s", sym, oid, audit_exc)
            with self._lock:
                self._tracked_orders.pop(oid, None)
                self.state.remove_order(oid)
            return norm_resp
        finally:
            with self._lock:
                self._in_flight_symbols.discard(sym)

    def _clear_hwm_tracking(self, pos: Optional[dict[str, Any]], sym: Optional[str] = None) -> None:
        if pos is not None and pos.get("id") is not None:
            self._last_hwm_persisted.pop(int(pos["id"]), None)
        symbol = sym or (str(pos.get("symbol", "")).upper() if pos is not None else "")
        if symbol:
            self._rsi_cache.pop(symbol, None)
            self._exit_backoff.pop(symbol, None)

    def get_active_symbols(self) -> set[str]:
        """Return symbols with in-flight orders, pending limit entries, or tracked open orders."""
        with self._lock:
            tracked = {
                str(o.get("symbol", "")).strip().upper()
                for o in self._tracked_orders.values()
                if o.get("symbol")
            }
            pending = {s.strip().upper() for s in self._pending_entries if s}
            return {s.strip().upper() for s in self._in_flight_symbols if s} | tracked | pending

    def has_in_flight_orders(self) -> bool:
        """Return True if any symbol currently has an order operation in flight."""
        with self._lock:
            return bool(self._in_flight_symbols)

    def has_pending_entries(self) -> bool:
        """Return True if any resting LIMIT/LIMIT_MAKER entry order is awaiting fill."""
        with self._lock:
            return bool(self._pending_entries)

    def pending_entry_count(self) -> int:
        """Return the number of active resting LIMIT/LIMIT_MAKER entry orders."""
        with self._lock:
            return len(self._pending_entries)

    def get_pending_entry_symbols(self) -> set[str]:
        """Return symbols with active resting LIMIT/LIMIT_MAKER entry orders."""
        with self._lock:
            return {s.strip().upper() for s in self._pending_entries if s}

    def _notify(self, event: str, title: str, message: str, level: str = "INFO") -> None:
        if self.notifier is not None:
            if isinstance(self.notifier, NotifierManager):
                self.notifier.notify_async(event, title, message, level=level)
            else:
                self.notifier.notify(event, title, message, level=level)

    def restore_state(self) -> None:
        """Restore persisted open positions, active limit entries, and daily realized PnL into SystemState."""
        open_positions = self.db.get_open_positions()
        get_pending_fn = getattr(self.db, "get_open_entry_audit_orders", None)
        pending_rows_raw: Any = []
        if callable(get_pending_fn):
            try:
                pending_rows_raw = get_pending_fn() or []
            except Exception as exc:
                logger.warning("Failed to load open entry audit orders during restore_state: %s", exc)
                pending_rows_raw = []
        pending_rows = (
            [dict(r) for r in pending_rows_raw if isinstance(r, dict)]
            if isinstance(pending_rows_raw, (list, tuple))
            else []
        )
        pending_rows.sort(
            key=lambda r: (
                int(r.get("id") or 0),
                _parse_iso_ts(r.get("timestamp")) or 0.0,
            ),
            reverse=True,
        )

        restored_pending = 0
        with self._lock:
            now_mono = time.monotonic()
            open_symbols: set[str] = set()
            for pos in open_positions:
                symbol = str(pos.get("symbol", "")).upper()
                if symbol:
                    open_symbols.add(symbol)
                    pos["entry_fee_usdt"] = float(pos.get("entry_fee_usdt") or 0.0)
                    self.state.set_position(symbol, pos)
                    if pos.get("id") is not None:
                        hwm_val = float(pos.get("high_water_mark", pos.get("entry_price", 0.0)))
                        self._last_hwm_persisted[int(pos["id"])] = (hwm_val, now_mono)

            for row in pending_rows:
                sym = str(row.get("symbol") or "").strip().upper()
                if not sym or sym in open_symbols or sym in self._pending_entries:
                    continue
                side = str(row.get("side") or "").strip().upper()
                order_type = str(row.get("order_type") or "").strip().upper()
                status = str(row.get("status") or "").strip().upper()
                if (
                    side != "BUY"
                    or order_type not in ("LIMIT", "LIMIT_MAKER")
                    or status not in ("NEW", "PARTIALLY_FILLED")
                ):
                    continue
                try:
                    oid_int = int(row.get("order_id"))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if self._unknown_entries.get(sym, {}).get("handoff"):
                    continue
                limit_px = _to_decimal(row.get("price"))
                orig_qty = _to_decimal(row.get("quantity"))
                exec_qty = _to_decimal(row.get("executed_qty"))
                cum_quote = _to_decimal(row.get("cummulative_quote_qty"))
                placed_ts = (
                    _parse_iso_ts(row.get("timestamp"))
                    or _parse_iso_ts(row.get("submit_ts_ms"))
                    or time.time()
                )
                sig_px = _to_decimal(row.get("signal_price"), default=limit_px)
                arr_mid = _to_decimal(row.get("arrival_mid_price"), default=limit_px)
                target_quote = (
                    orig_qty * limit_px if (orig_qty > _ZERO and limit_px > _ZERO) else _ZERO
                )
                pending_entry: dict[str, Any] = {
                    "order_id": oid_int,
                    "client_order_id": str(row.get("client_order_id") or ""),
                    "symbol": sym,
                    "order_type": order_type,
                    "signal_price": sig_px,
                    "arrival_mid_price": arr_mid,
                    "spread_bps": float(row["spread_bps"]) if row.get("spread_bps") is not None else None,
                    "decision_ts_ms": int(row["decision_ts_ms"]) if row.get("decision_ts_ms") is not None else None,
                    "submit_ts_ms": int(row["submit_ts_ms"]) if row.get("submit_ts_ms") is not None else None,
                    "strategy_id": row.get("strategy_id"),
                    "regime_tag": row.get("regime_tag"),
                    "limit_price": limit_px,
                    "target_qty": orig_qty,
                    "target_quote_usdt": target_quote,
                    "prior_executed_qty": _ZERO,
                    "prior_quote_qty": _ZERO,
                    "prior_fee_usdt": _to_decimal(row.get("fee_usdt")),
                    "prior_fee_base": _ZERO,
                    "current_executed_qty": exec_qty,
                    "current_quote_qty": cum_quote,
                    "reprice_count": 0,
                    "placed_at": placed_ts,
                    "created_at": placed_ts,
                    "restored": True,
                }
                tracked = {
                    "orderId": oid_int,
                    "order_id": oid_int,
                    "symbol": sym,
                    "side": "BUY",
                    "type": order_type,
                    "price": float(limit_px),
                    "origQty": float(orig_qty),
                    "executedQty": float(exec_qty),
                    "created_at": placed_ts,
                    "status": status,
                }
                self._pending_entries[sym] = pending_entry
                self._buy_reservations[sym] = target_quote
                self._tracked_orders[oid_int] = tracked
                self.state.upsert_order(oid_int, tracked)
                restored_pending += 1

            daily_pnl = self.db.get_daily_realized_pnl()
            self.state.set_daily_pnl(daily_pnl)

        logger.info(
            "Restored state from DB: %d open position(s), %d pending entry order(s), daily_pnl=%.4f USDT",
            len(open_positions),
            restored_pending,
            daily_pnl,
        )

    def handle_execution_report(self, data: dict[str, Any]) -> None:
        """Process a Binance User Data executionReport event."""
        raw_order_id = data.get("i")
        if raw_order_id is None:
            return

        order_id = int(raw_order_id)
        symbol = str(data.get("s", "")).upper()
        side = str(data.get("S", "")).upper()
        order_type = str(data.get("o", "")).upper()
        price = _to_float(data.get("p"))
        orig_qty = _to_float(data.get("q"))
        executed_qty = _to_float(data.get("z"))
        cum_quote = _to_float(data.get("Z"))
        audit_price = price
        if executed_qty > 0.0 and cum_quote > 0.0:
            audit_price = cum_quote / executed_qty
        status = str(data.get("X", "")).upper()
        client_order_id = str(data.get("c", ""))
        fill_ts_ms: Optional[int] = None
        if status in ("FILLED", "PARTIALLY_FILLED") and executed_qty > 0.0:
            raw_t = data.get("T") if data.get("T") is not None else data.get("E")
            fill_ts_ms = int(raw_t) if raw_t is not None else int(time.time() * 1000)

        arr_mid_dec: Optional[Decimal] = None
        spread_bps_val: Optional[float] = None
        with self._lock:
            pending_match = self._pending_entries.get(symbol)
            if (
                pending_match is not None
                and pending_match.get("order_id") is not None
                and int(pending_match["order_id"]) == order_id
            ):
                raw_arr = pending_match.get("arrival_mid_price")
                if raw_arr is not None:
                    arr_mid_dec = _to_decimal(raw_arr)
                spread_bps_val = pending_match.get("spread_bps")
        if arr_mid_dec is None:
            pos_match = self.state.get_position(symbol) if hasattr(self.state, "get_position") else None
            if (
                side == "SELL"
                and order_type == "STOP_LOSS_LIMIT"
                and isinstance(pos_match, dict)
                and pos_match.get("stop_loss_price") is not None
            ):
                arr_mid_dec = _to_decimal(pos_match.get("stop_loss_price"))

        is_maker_override: Optional[int] = (
            (1 if bool(data["m"]) else 0)
            if ("m" in data and data["m"] is not None)
            else None
        )
        ws_comm = _to_decimal(data.get("n"))
        ws_comm_asset = str(data.get("N") or "").strip().upper()
        ws_fills: Optional[list[dict[str, Any]]] = None
        sync_flags: Optional[tuple[bool, bool, bool, bool]] = None
        with self._lock:
            sync_flags = self._sync_audited_orders.get(order_id)
            if str(data.get("x", "")).upper() == "TRADE" and ws_comm > _ZERO and ws_comm_asset:
                comm_rec = self._ws_order_commissions.get(order_id)
                if comm_rec is None:
                    comm_rec = {"seen_tids": set(), "fills": []}
                    self._ws_order_commissions[order_id] = comm_rec
                    while len(self._ws_order_commissions) > 512:
                        self._ws_order_commissions.popitem(last=False)
                self._ws_order_commissions.move_to_end(order_id)
                raw_tid = data.get("t")
                tid = 0
                if raw_tid is not None:
                    try:
                        tid = int(raw_tid)
                    except (TypeError, ValueError):
                        tid = 0
                if tid <= 0 or tid not in comm_rec["seen_tids"]:
                    if tid > 0:
                        comm_rec["seen_tids"].add(tid)
                    comm_rec["fills"].append(
                        {
                            "price": str(audit_price),
                            "qty": str(data.get("l") or executed_qty),
                            "commission": str(ws_comm),
                            "commissionAsset": ws_comm_asset,
                        }
                    )
                ws_fills = list(comm_rec["fills"])
            elif order_id in self._ws_order_commissions and self._ws_order_commissions[order_id]["fills"]:
                ws_fills = list(self._ws_order_commissions[order_id]["fills"])
            elif ws_comm > _ZERO and ws_comm_asset:
                ws_fills = [
                    {
                        "price": str(audit_price),
                        "qty": str(data.get("l") or executed_qty),
                        "commission": str(ws_comm),
                        "commissionAsset": ws_comm_asset,
                    }
                ]
        tca_kw = self._compute_tca_fields(
            symbol,
            side,
            order_type,
            Decimal(str(audit_price)) if audit_price > 0.0 else _ZERO,
            Decimal(str(executed_qty)),
            fills=ws_fills,
            arrival_mid_price=arr_mid_dec,
            spread_bps=spread_bps_val,
            fill_ts_ms=fill_ts_ms,
            is_maker_override=is_maker_override,
        )
        if sync_flags is not None:
            has_fee, has_slip, has_maker, has_arr = sync_flags
            if has_fee:
                tca_kw["fee_usdt"] = None
                tca_kw["fee_asset"] = None
            if has_slip:
                tca_kw["realized_slippage_bps"] = None
            if has_maker:
                tca_kw["is_maker"] = None
            if has_arr:
                tca_kw["arrival_mid_price"] = None
                tca_kw["spread_bps"] = None

        try:
            self._upsert_trade_audit(
                order_id=str(order_id),
                symbol=symbol,
                side=side,
                order_type=order_type,
                price=audit_price,
                quantity=orig_qty,
                executed_qty=executed_qty,
                status=status,
                client_order_id=client_order_id,
                cummulative_quote_qty=cum_quote,
                **tca_kw,
            )
        except Exception as exc:
            logger.error("Trade audit upsert failed for order %s: %s", order_id, exc)

        if side == "SELL" and status == "FILLED":
            try:
                prot_data = dict(data)
                if ws_fills and not prot_data.get("fills"):
                    prot_data["fills"] = ws_fills
                self._close_on_protective_fill(order_id, symbol, prot_data)
            except Exception as exc:
                logger.error("Failed to close position on protective fill %s: %s", order_id, exc)
        elif side == "BUY":
            try:
                self._handle_pending_buy_execution_report(order_id, symbol, status, data)
            except Exception as exc:
                logger.error("Failed to handle pending BUY fill %s: %s", order_id, exc)

        with self._lock:
            if status in _TERMINAL_ORDER_STATUSES:
                self._ws_order_commissions.pop(order_id, None)
                self._tracked_orders.pop(order_id, None)
                self.state.remove_order(order_id)
            else:
                existing = self._tracked_orders.get(order_id)
                created_at = existing["created_at"] if existing is not None else time.time()
                tracked = {
                    "order_id": order_id,
                    "orderId": order_id,
                    "symbol": symbol,
                    "side": side,
                    "type": order_type,
                    "price": price,
                    "origQty": orig_qty,
                    "executedQty": executed_qty,
                    "created_at": created_at,
                    "status": status,
                }
                self._tracked_orders[order_id] = tracked
                self.state.upsert_order(order_id, tracked)

    def _check_pre_trade_slippage(
        self,
        symbol: str,
        quote_usdt: Decimal,
    ) -> tuple[bool, Decimal]:
        """Estimate VWAP slippage from local ask depth; return (allowed, slippage_pct)."""
        depth = self.state.get_depth(symbol) if hasattr(self.state, "get_depth") else None
        asks = depth.get("asks", []) if isinstance(depth, dict) else []
        if not asks or quote_usdt <= _ZERO:
            return True, _ZERO

        best_ask = _to_decimal(asks[0][0])
        if best_ask <= _ZERO:
            return True, _ZERO

        remaining = quote_usdt
        total_base = _ZERO
        total_quote = _ZERO
        for level in asks:
            if len(level) < 2:
                continue
            level_price = _to_decimal(level[0])
            level_qty = _to_decimal(level[1])
            level_quote = level_price * level_qty
            if level_quote <= _ZERO:
                continue
            take_quote = min(remaining, level_quote)
            total_quote += take_quote
            total_base += take_quote / level_price
            remaining -= take_quote
            if remaining <= _ZERO:
                break

        if remaining > _ZERO or total_base <= _ZERO:
            return False, Decimal("100")

        vwap = total_quote / total_base
        slippage_pct = ((vwap - best_ask) / best_ask) * Decimal("100")
        max_slip = Decimal(str(getattr(self.config.risk, "max_slippage_pct", 0.5)))
        return slippage_pct <= max_slip, slippage_pct

    def _compute_limit_buy_price(
        self,
        sym: str,
        fallback_price: Decimal,
        post_only: bool = False,
    ) -> Decimal:
        """Compute tick-rounded limit BUY price from local L2 depth and configured offset."""
        depth = self.state.get_depth(sym) if hasattr(self.state, "get_depth") else None
        best_bid = _to_decimal(depth.get("best_bid")) if isinstance(depth, dict) else _ZERO
        best_ask = _to_decimal(depth.get("best_ask")) if isinstance(depth, dict) else _ZERO
        base = best_bid if best_bid > _ZERO else fallback_price

        raw_offset = getattr(self.config.risk, "limit_entry_offset_bps", 0.0)
        offset_bps = (
            _to_decimal(raw_offset)
            if isinstance(raw_offset, (int, float, Decimal, str)) and not isinstance(raw_offset, bool)
            else _ZERO
        )
        raw_price = base * (Decimal("1") - offset_bps / Decimal("10000"))
        limit_price = self.filters.round_price(sym, raw_price)

        if post_only and best_ask > _ZERO and limit_price >= best_ask:
            sym_flt = self.filters.get_filters(sym)
            if sym_flt is not None and sym_flt.tick_size > _ZERO:
                clamped = best_ask - sym_flt.tick_size
                if clamped > _ZERO:
                    limit_price = self.filters.round_price(sym, clamped)
        return limit_price

    def _compute_symbol_atr(self, sym: str) -> Optional[Decimal]:
        """Compute latest completed-bar ATR(atr_period) from stored candles, or None."""
        candles: Any = None
        if hasattr(self.state, "get_candles_ref"):
            ref = self.state.get_candles_ref(sym)
            if isinstance(ref, tuple) and len(ref) == 2:
                candles = ref[1]
        if not candles and hasattr(self.state, "get_candles"):
            candles = self.state.get_candles(sym)
        raw_atr_p = getattr(getattr(self.config, "strategy", None), "atr_period", 14)
        atr_period = (
            max(2, int(raw_atr_p))
            if isinstance(raw_atr_p, (int, float)) and not isinstance(raw_atr_p, bool)
            else 14
        )
        completed = list(candles[:-1]) if candles and len(candles) > 1 else []
        if len(completed) < atr_period + 1:
            return None
        from strategy.indicators import atr as _calc_atr

        highs = [_to_decimal(c.get("high")) for c in completed]
        lows = [_to_decimal(c.get("low")) for c in completed]
        closes = [_to_decimal(c.get("close")) for c in completed]
        if any(h <= _ZERO or l <= _ZERO or cl <= _ZERO for h, l, cl in zip(highs, lows, closes)):
            return None
        vals = _calc_atr(highs, lows, closes, period=atr_period)
        if not vals or vals[-1] <= _ZERO:
            return None
        return vals[-1]

    def _finalize_opened_position(
        self,
        sym: str,
        executed_qty: Decimal,
        entry_price: Decimal,
        fills: list[dict[str, Any]],
        extra_entry_fee_usdt: Decimal = _ZERO,
        extra_base_commission: Decimal = _ZERO,
        strategy_id: Optional[str] = None,
        regime_tag: Optional[str] = None,
        entry_slippage_bps: Optional[float] = None,
        signal_to_fill_ms: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Persist a newly filled BUY position, register protection, and notify."""
        if executed_qty <= _ZERO:
            return None

        net_qty = executed_qty
        entry_fee_usdt = extra_entry_fee_usdt
        tp_price = sl_price = None
        pos_id = None
        try:
            base_asset, quote_asset = self._get_symbol_assets(sym)
            effective_qty = max(_ZERO, executed_qty - max(_ZERO, extra_base_commission))
            net_qty = self.risk_manager.calculate_net_sell_qty(
                sym,
                effective_qty,
                fills,
                base_asset,
                self.filters,
            )
            if not fills:
                free_base = self._get_free_balance(base_asset)
                # Guard against stale 0 balance right after instant fill while honoring partial fee clamp
                if free_base is not None and _ZERO < free_base < net_qty:
                    net_qty = self.filters.round_qty(sym, free_base)
            if net_qty <= _ZERO:
                logger.warning("Net sellable qty for %s is 0 after commission/rounding", sym)
                return None

            for fill in fills:
                comm = _to_decimal(fill.get("commission"))
                if comm <= _ZERO:
                    continue
                comm_asset = str(fill.get("commissionAsset", "")).upper()
                fill_px = _to_decimal(fill.get("price"), default=entry_price)
                if comm_asset and comm_asset != base_asset:
                    conv = self._commission_to_quote_usdt(
                        comm, comm_asset, fill_px, base_asset, quote_asset, include_base=False
                    )
                    if conv > _ZERO:
                        entry_fee_usdt += conv
                    elif comm_asset == "BNB":
                        est_rate = _to_decimal(getattr(self.config.risk, "estimated_fee_rate_pct", 0.1)) / Decimal("100")
                        entry_fee_usdt += (_to_decimal(fill.get("qty")) * fill_px) * est_rate
            base_dust_qty = max(_ZERO, executed_qty - net_qty)
            if base_dust_qty > _ZERO:
                entry_fee_usdt += base_dust_qty * entry_price

            atr_val = self._compute_symbol_atr(sym)
            try:
                raw_tp, raw_sl = self.risk_manager.compute_protection_levels(entry_price, atr_value=atr_val)
            except TypeError:
                raw_tp, raw_sl = self.risk_manager.compute_protection_levels(entry_price)
            tp_price = self.filters.round_price(sym, raw_tp)
            sl_price = self.filters.round_price(sym, raw_sl)

            trade_group_id = f"grp_{uuid.uuid4().hex[:12]}"
            pos_id = self._create_position_record(
                symbol=sym,
                entry_price=float(entry_price),
                quantity=float(net_qty),
                high_water_mark=float(entry_price),
                stop_loss_price=float(sl_price),
                initial_stop_loss_price=float(sl_price),
                take_profit_price=float(tp_price),
                status="OPEN",
                entry_fee_usdt=float(entry_fee_usdt),
                trade_group_id=trade_group_id,
                initial_quantity=float(net_qty),
                strategy_id=strategy_id,
                regime_tag=regime_tag,
                entry_slippage_bps=entry_slippage_bps,
                signal_to_fill_ms=signal_to_fill_ms,
            )
        except Exception as post_exc:
            logger.critical(
                "Post-fill processing failed for %s (filled qty=%s); tracking position anyway: %s",
                sym,
                executed_qty,
                post_exc,
            )
            trade_group_id = locals().get("trade_group_id") or f"grp_{uuid.uuid4().hex[:12]}"
            if tp_price is None or sl_price is None:
                try:
                    tp_price, sl_price = self.risk_manager.compute_protection_levels(entry_price)
                except Exception:
                    tp_price, sl_price = entry_price * Decimal("1.02"), entry_price * Decimal("0.98")
            if pos_id is None:
                try:
                    pos_id = self._create_position_record(
                        symbol=sym,
                        entry_price=float(entry_price),
                        quantity=float(net_qty),
                        high_water_mark=float(entry_price),
                        stop_loss_price=float(sl_price),
                        initial_stop_loss_price=float(sl_price),
                        take_profit_price=float(tp_price),
                        status="OPEN",
                        trade_group_id=trade_group_id,
                        initial_quantity=float(net_qty),
                        strategy_id=strategy_id,
                        regime_tag=regime_tag,
                        entry_slippage_bps=entry_slippage_bps,
                        signal_to_fill_ms=signal_to_fill_ms,
                    )
                except Exception as db_exc:
                    logger.critical("Emergency DB persist failed for %s: %s", sym, db_exc)
        self._notify(
            f"trade_open:{sym}",
            f"Opened {sym}",
            f"Qty {float(net_qty)} @ {float(entry_price)}",
            level="INFO",
        )

        pos_dict: dict[str, Any] = {
            "id": pos_id,
            "symbol": sym,
            "entry_price": float(entry_price),
            "quantity": float(net_qty),
            "initial_quantity": float(net_qty),
            "high_water_mark": float(entry_price),
            "entry_fee_usdt": float(entry_fee_usdt),
            "stop_loss_price": float(sl_price),
            "initial_stop_loss_price": float(sl_price),
            "take_profit_price": float(tp_price),
            "trade_group_id": trade_group_id,
            "executed_grid_steps_json": "[]",
            "strategy_id": str(strategy_id or ""),
            "regime_tag": str(regime_tag or ""),
            "status": "OPEN",
            "realized_pnl": 0.0,
            "opened_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self.state.set_position(sym, pos_dict)
            self.risk_manager.record_entry(sym)
            if pos_id is not None:
                self._last_hwm_persisted[int(pos_id)] = (float(entry_price), time.monotonic())

        if self.config.risk.enable_exchange_stop_loss:
            try:
                protective_oid_int = self._place_protective_stop(
                    sym, net_qty, sl_price, entry_price
                )
                if protective_oid_int is not None:
                    pos_dict["protective_order_id"] = protective_oid_int
                    if pos_id is not None:
                        self.db.update_position(
                            pos_id, protective_order_id=protective_oid_int
                        )
                    with self._lock:
                        self.state.set_position(sym, pos_dict)
            except Exception as exc:
                logger.warning(
                    "Failed to place exchange protective stop for %s: %s", sym, exc
                )

        logger.info(
            "Opened position %s (id=%s): qty=%s entry=%s TP=%s SL=%s",
            sym,
            pos_id,
            self.filters.format_decimal(net_qty),
            self.filters.format_decimal(entry_price),
            self.filters.format_decimal(tp_price),
            self.filters.format_decimal(sl_price),
        )
        return pos_dict

    def _accumulate_commission_to_pending_locked(
        self,
        sym: str,
        pending: dict[str, Any],
        comm: Decimal,
        comm_asset: str,
        ref_price: Decimal,
        fill_qty: Decimal,
        raw_tid: Any = None,
    ) -> None:
        if raw_tid is not None:
            try:
                tid = int(raw_tid)
                if tid > 0:
                    seen = pending.setdefault("seen_trade_ids", set())
                    if tid in seen:
                        return
                    seen.add(tid)
            except (TypeError, ValueError):
                pass
        if comm <= _ZERO or not comm_asset:
            return
        base_asset, quote_asset = self._get_symbol_assets(sym)
        if comm_asset == base_asset:
            pending["prior_fee_base"] = pending.get("prior_fee_base", _ZERO) + comm
            return
        conv = self._commission_to_quote_usdt(
            comm, comm_asset, ref_price, base_asset, quote_asset, include_base=False
        )
        if conv > _ZERO:
            pending["prior_fee_usdt"] = _to_decimal(pending.get("prior_fee_usdt")) + conv
        elif comm_asset == "BNB":
            est_rate = _to_decimal(getattr(self.config.risk, "estimated_fee_rate_pct", 0.1)) / Decimal("100")
            pending["prior_fee_usdt"] = _to_decimal(pending.get("prior_fee_usdt")) + (fill_qty * ref_price) * est_rate

    def _accumulate_fills_into_pending_locked(
        self,
        sym: str,
        pending: dict[str, Any],
        fills: list[Any],
        fallback_price: Decimal,
    ) -> None:
        for fill in fills or ():
            if not isinstance(fill, dict):
                continue
            self._accumulate_commission_to_pending_locked(
                sym,
                pending,
                _to_decimal(fill.get("commission")),
                str(fill.get("commissionAsset") or "").strip().upper(),
                _to_decimal(fill.get("price"), default=fallback_price),
                _to_decimal(fill.get("qty")),
                raw_tid=fill.get("tradeId"),
            )

    def _accumulate_buy_ws_fee_locked(
        self, sym: str, pending: dict[str, Any], data: dict[str, Any]
    ) -> None:
        if str(data.get("x", "")).upper() != "TRADE":
            return
        self._accumulate_commission_to_pending_locked(
            sym,
            pending,
            _to_decimal(data.get("n")),
            str(data.get("N") or "").strip().upper(),
            _to_decimal(data.get("L"), default=_to_decimal(pending.get("limit_price"))),
            _to_decimal(data.get("l")),
            raw_tid=data.get("t"),
        )

    def _handle_pending_buy_execution_report(
        self,
        order_id: int,
        symbol: str,
        status: str,
        data: dict[str, Any],
    ) -> None:
        """Track partial fills and promote filled pending LIMIT BUY entries into OPEN positions."""
        sym = symbol.upper()
        promote_pending: Optional[dict[str, Any]] = None
        with self._lock:
            pending = self._pending_entries.get(sym)
            if pending is None or int(pending["order_id"]) != order_id:
                self._record_early_buy_report_locked(order_id, data)
                return
            pending["current_executed_qty"] = max(
                pending.get("current_executed_qty", _ZERO), _to_decimal(data.get("z"))
            )
            pending["current_quote_qty"] = max(
                pending.get("current_quote_qty", _ZERO), _to_decimal(data.get("Z"))
            )
            self._accumulate_buy_ws_fee_locked(sym, pending, data)
            if status not in _TERMINAL_ORDER_STATUSES:
                return
            if sym in self._in_flight_symbols:
                pending["terminal_order_id"] = order_id
                pending["terminal_status"] = status
                return
            promote_pending = self._pending_entries.pop(sym)
            self._in_flight_symbols.add(sym)

        try:
            total_qty = promote_pending["prior_executed_qty"] + promote_pending["current_executed_qty"]
            total_quote = promote_pending["prior_quote_qty"] + promote_pending["current_quote_qty"]
            if total_qty > _ZERO:
                avg_price = (
                    (total_quote / total_qty)
                    if total_quote > _ZERO
                    else promote_pending["limit_price"]
                )
                arr_mid_p = _to_decimal(promote_pending.get("arrival_mid_price"))
                entry_slip_p: Optional[float] = None
                if arr_mid_p > _ZERO and avg_price > _ZERO:
                    entry_slip_p = round(((float(avg_price) - float(arr_mid_p)) / float(arr_mid_p)) * 10000.0, 4)
                raw_t = data.get("T") if data.get("T") is not None else data.get("E")
                fill_ms = int(raw_t) if raw_t is not None else int(time.time() * 1000)
                dec_ms = promote_pending.get("decision_ts_ms")
                sig_to_fill = float(fill_ms - int(dec_ms)) if (dec_ms is not None and fill_ms >= int(dec_ms)) else None
                self._finalize_opened_position(
                    sym,
                    total_qty,
                    avg_price,
                    fills=[],
                    extra_entry_fee_usdt=promote_pending["prior_fee_usdt"],
                    extra_base_commission=promote_pending.get("prior_fee_base", _ZERO),
                    strategy_id=promote_pending.get("strategy_id"),
                    regime_tag=promote_pending.get("regime_tag"),
                    entry_slippage_bps=entry_slip_p,
                    signal_to_fill_ms=sig_to_fill,
                )
        finally:
            with self._lock:
                self._in_flight_symbols.discard(sym)

    def _exposure_allows(self, sym: str, quote_usdt: Decimal, price: Decimal = _ZERO) -> bool:
        """True if buying ``quote_usdt`` of ``sym`` stays within the aggregate exposure and open-risk caps."""
        if not self._has_aggregate_cap():
            return True
        with self._lock:
            others: dict[str, Decimal] = {}
            for other in self._in_flight_symbols | set(self._pending_entries) | set(self._unknown_entries):
                if other == sym or self.state.get_position(other) is not None:
                    continue
                entry = self._pending_entries.get(other)
                unknown = self._unknown_entries.get(other)
                others[other] = _to_decimal(
                    entry.get("target_quote_usdt") if entry
                    else unknown.get("quote_usdt") if unknown
                    else self._buy_reservations.get(other)
                )
            allowed, total = self.risk_manager.check_total_exposure(quote_usdt + sum(others.values(), _ZERO))
            if not allowed:
                logger.info(
                    "Skipping buy for %s: exposure %.2f would exceed max_total_exposure_usdt=%s",
                    sym, total, self.config.risk.max_total_exposure_usdt,
                )
                return False
            if float(getattr(self.config.risk, "max_total_open_risk_usdt", 0.0) or 0.0) <= 0:
                return True
            new_risk = quote_usdt * self._stop_fraction(sym, price)
            for other, quote in others.items():
                limit_price = _to_decimal((self._pending_entries.get(other) or {}).get("limit_price"))
                new_risk += quote * self._stop_fraction(other, limit_price)
            allowed, total = self.risk_manager.check_total_open_risk(new_risk)
        if not allowed:
            logger.info(
                "Skipping buy for %s: open risk %.2f would exceed max_total_open_risk_usdt=%s",
                sym, total, self.config.risk.max_total_open_risk_usdt,
            )
        return allowed

    def _has_aggregate_cap(self) -> bool:
        return any(
            float(getattr(self.config.risk, name, 0.0) or 0.0) > 0
            for name in ("max_total_exposure_usdt", "max_total_open_risk_usdt")
        )

    def _stop_fraction(self, sym: str, fallback_price: Decimal) -> Decimal:
        """Share of a new buy lost if its stop filled; 1 when no price is available."""
        price = self._get_market_ref_price(sym, fallback=fallback_price)
        if price <= _ZERO:
            return Decimal(1)
        _, stop = self.risk_manager.compute_protection_levels(price, atr_value=self._compute_symbol_atr(sym))
        return max(_ZERO, price - stop) / price

    def open_position(
        self,
        symbol: str,
        mid_price: float,
        *,
        signal_price: Optional[float] = None,
        decision_ts_ms: Optional[int] = None,
        strategy_id: str = "volatility_v1",
        regime_tag: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Validate risk/filters, execute market or limit buy, and persist opened/pending entry."""
        sym = symbol.strip().upper()
        if mid_price <= 0:
            logger.warning("Cannot open position for %s: invalid mid_price=%s", sym, mid_price)
            return None

        is_mainnet = not bool(getattr(self.config.exchange, "testnet", True))
        is_paper = bool(getattr(self.config.risk, "paper_trading", True))
        is_armed = bool(getattr(self.config.risk, "armed_for_live_orders", False))
        is_local_paper_broker = getattr(self.ws_client, "is_paper_broker", False) is True
        if is_local_paper_broker and not is_paper:
            logger.error("Refusing execution for %s: PaperExecutionBroker attached with paper_trading=False", sym)
            return None
        if is_paper and not is_local_paper_broker and (
            is_mainnet or bool(getattr(self.config.risk, "local_paper_broker_on_testnet", False))
        ):
            logger.warning(
                "Blocked order for %s (paper_trading=%s, armed_for_live_orders=%s, testnet=%s); restart required",
                sym,
                is_paper,
                is_armed,
                not is_mainnet,
            )
            return None
        if is_mainnet and not is_paper and not is_armed:
            logger.warning(
                "Blocked mainnet order for %s (paper_trading=%s, armed_for_live_orders=%s)",
                sym,
                is_paper,
                is_armed,
            )
            return None
        if not is_paper and not is_armed:
            logger.warning(
                "Skipping position open for %s: live trading not armed (armed_for_live_orders=False)",
                sym,
            )
            return None

        enforce_gate = bool(getattr(self.config.risk, "enforce_readiness_arming_gate", True))
        if is_mainnet and not is_paper and is_armed and enforce_gate:
            now_m = time.monotonic()
            cached = self._readiness_gate_cache
            if cached is None or (now_m - cached[0]) >= 30.0:
                from core.readiness import evaluate_production_readiness

                rdy = evaluate_production_readiness(
                    config=self.config,
                    state=self.state,
                    db=self.db,
                    executor=self,
                    rest_client=self.rest_client,
                )
                self._readiness_gate_cache = (now_m, rdy)
            else:
                rdy = cached[1]
            if rdy.get("status") == "BLOCKED":
                reasons = "; ".join(
                    f"{c['id']}: {c['detail']}"
                    for c in rdy.get("checks", [])
                    if c.get("status") == "FAIL"
                )
                logger.critical(
                    "Blocked live mainnet open for %s by Hard Readiness Arming Gate: %s",
                    sym,
                    reasons or "BLOCKED",
                )
                return None

        entry_type = str(getattr(self.config.risk, "entry_order_type", "MARKET") or "MARKET").strip().upper()
        is_limit = entry_type in ("LIMIT", "LIMIT_MAKER")
        post_only = entry_type == "LIMIT_MAKER"
        _base_asset, quote_asset = self._get_symbol_assets(sym)

        with self._lock:
            if self._panic_in_progress.is_set():
                logger.info("Skipping position open for %s: panic exit in progress", sym)
                return None
            if sym in self._in_flight_symbols or sym in self._pending_entries:
                logger.info("Skipping position open for %s: order already in flight or pending", sym)
                return None
            if sym in self._unknown_entries:
                logger.debug("Skipping position open for %s: reconciliation required", sym)
                return None
            bal_until = self._insufficient_balance_until.get(quote_asset, 0.0)
            now_mono = time.monotonic()
            if now_mono < bal_until:
                logger.debug(
                    "Skipping position open for %s: insufficient %s balance backoff active (%.1fs left)",
                    sym,
                    quote_asset,
                    bal_until - now_mono,
                )
                return None

            active_entry_syms = self._in_flight_symbols | set(self._pending_entries) | set(self._unknown_entries)
            pending_opens = sum(
                1 for s_ in active_entry_syms if self.state.get_position(s_) is None
            )
            try:
                allowed, reason = self.risk_manager.can_open_position(
                    sym, pending_entry_count=pending_opens
                )
            except TypeError:
                allowed, reason = self.risk_manager.can_open_position(sym)
            if not allowed:
                logger.info("Skipping position open for %s: %s", sym, reason)
                return None

            max_open = getattr(self.config.risk, "max_open_positions", None)
            if isinstance(max_open, (int, float)) and not isinstance(max_open, bool) and max_open > 0:
                if len(self.state.get_positions()) + pending_opens >= max_open:
                    logger.info("Skipping position open for %s: max_open_positions incl. pending/in-flight", sym)
                    return None

            mid_dec = Decimal(str(mid_price))
            sizing_mode = str(getattr(self.config.risk, "sizing_mode", "fixed") or "fixed").strip().lower()
            atr_val = self._compute_symbol_atr(sym)
            if sizing_mode in ("fixed", "fixed_usdt"):
                quote_qty = Decimal(str(self.config.risk.order_quote_usdt))
                if (
                    bool(getattr(self.config.risk, "cusum_enabled", True))
                    and hasattr(self.risk_manager, "cusum_monitor")
                    and callable(getattr(self.risk_manager.cusum_monitor, "get_size_multiplier", None))
                ):
                    mult_raw = self.risk_manager.cusum_monitor.get_size_multiplier()
                    if (
                        isinstance(mult_raw, (int, float, Decimal))
                        and not isinstance(mult_raw, bool)
                        and float(mult_raw) != 1.0
                    ):
                        quote_qty *= Decimal(str(mult_raw))
                synced_free_quote = self._get_synced_quote_balance(quote_asset)
                if synced_free_quote is not None and synced_free_quote < quote_qty:
                    self._insufficient_balance_until[quote_asset] = (
                        time.monotonic() + self._insufficient_balance_backoff_s
                    )
                    logger.warning(
                        "Skipping position open for %s: insufficient free %s (%s < required %s); backing off %.0fs",
                        sym,
                        quote_asset,
                        synced_free_quote,
                        quote_qty,
                        self._insufficient_balance_backoff_s,
                    )
                    return None
            else:
                try:
                    _, sl_est = self.risk_manager.compute_protection_levels(mid_dec, atr_value=atr_val)
                except TypeError:
                    _, sl_est = self.risk_manager.compute_protection_levels(mid_dec)
                available_usdt = Decimal(str(getattr(self.state, "balance_usdt", 0.0)))
                try:
                    quote_qty = self.risk_manager.calculate_order_quote_usdt(
                        mid_dec, sl_est, available_usdt, atr_value=atr_val
                    )
                except TypeError:
                    quote_qty = self.risk_manager.calculate_order_quote_usdt(
                        mid_dec, sl_est, available_usdt
                    )
            est_qty = quote_qty / mid_dec

            raw_max_notional = getattr(self.config.risk, "max_order_notional_usdt", 0.0)
            max_notional = (
                Decimal(str(raw_max_notional or 0.0))
                if isinstance(raw_max_notional, (int, float, Decimal, str))
                else _ZERO
            )
            if max_notional > _ZERO and quote_qty > max_notional:
                if sizing_mode in ("fixed", "fixed_usdt"):
                    logger.warning(
                        "Skipping position open for %s: quote_qty=%s exceeds max_order_notional_usdt=%s",
                        sym,
                        quote_qty,
                        max_notional,
                    )
                    return None
                logger.info(
                    "Clamping dynamic quote_qty for %s from %s to max_order_notional_usdt=%s",
                    sym,
                    quote_qty,
                    max_notional,
                )
                quote_qty = max_notional
                est_qty = quote_qty / mid_dec

            try:
                if is_limit:
                    rounded_price = self._compute_limit_buy_price(sym, mid_dec, post_only=post_only)
                    if rounded_price <= _ZERO:
                        logger.warning("Skipping limit open for %s: invalid computed limit price", sym)
                        return None
                    rounded_qty = self._round_qty(sym, quote_qty / rounded_price, order_type=entry_type)
                else:
                    rounded_price = self.filters.round_price(sym, mid_dec)
                    rounded_qty = self._round_qty(sym, est_qty, order_type="MARKET")
            except KeyError:
                logger.warning("Skipping position open for %s: symbol filters not loaded", sym)
                return None

            valid, val_reason = self.filters.is_valid_order(
                sym, rounded_price, rounded_qty, order_type=entry_type
            )
            if not valid:
                logger.warning("Order filter validation failed for %s: %s", sym, val_reason)
                return None

            raw_dust_pct = getattr(self.config.risk, "max_step_dust_pct", 0.0)
            max_dust_pct = (
                Decimal(str(raw_dust_pct or 0.0))
                if isinstance(raw_dust_pct, (int, float, Decimal, str))
                else _ZERO
            )
            if max_dust_pct > _ZERO and quote_qty > _ZERO:
                sym_flt = self.filters.get_filters(sym)
                if sym_flt is not None and sym_flt.step_size > _ZERO:
                    step_notional_pct = (sym_flt.step_size * mid_dec / quote_qty) * Decimal("100")
                    if step_notional_pct > max_dust_pct:
                        logger.warning(
                            "Step-size dust guard rejected %s: 1 stepSize=%.4f%% of order > max=%.4f%%",
                            sym,
                            float(step_notional_pct),
                            float(max_dust_pct),
                        )
                        return None

            slip_ok, slip_pct = self._check_pre_trade_slippage(sym, quote_qty)
            if not slip_ok:
                logger.warning(
                    "Pre-trade slippage guard rejected %s: est_slippage=%.4f%% > max=%.4f%%",
                    sym,
                    float(slip_pct),
                    self.config.risk.max_slippage_pct,
                )
                return None

            if isinstance(self.filters, SymbolFilterCache):
                quote_qty = self.filters.round_quote_qty(sym, quote_qty)
            quote_str = self.filters.format_decimal(quote_qty)
            qty_str = self.filters.format_decimal(rounded_qty)
            price_str = self.filters.format_decimal(rounded_price)
            sig_dec = (
                Decimal(str(signal_price))
                if signal_price is not None and signal_price > 0
                else mid_dec
            )
            dec_ts_ms = int(decision_ts_ms) if decision_ts_ms is not None else int(time.time() * 1000)
            arr_mid_dec, spread_bps_val = self._current_depth_snapshot(sym)
            if arr_mid_dec is None or arr_mid_dec <= _ZERO:
                arr_mid_dec = mid_dec
            if not self._exposure_allows(sym, quote_qty, mid_dec):
                return None
            self._buy_reservations[sym] = quote_qty
            self._in_flight_symbols.add(sym)

        try:
            if getattr(self.config.risk, "enable_order_test_preflight", False) and hasattr(
                self.rest_client, "test_new_order"
            ):
                try:
                    if is_limit:
                        pf_kwargs: dict[str, Any] = {
                            "symbol": sym,
                            "side": "BUY",
                            "order_type": entry_type,
                            "quantity": qty_str,
                            "price": price_str,
                        }
                        if not post_only:
                            pf_kwargs["time_in_force"] = "GTC"
                        self.rest_client.test_new_order(**pf_kwargs)
                    else:
                        self.rest_client.test_new_order(
                            symbol=sym,
                            side="BUY",
                            order_type="MARKET",
                            quote_order_qty=quote_str,
                        )
                except Exception as exc:
                    if self._is_insufficient_balance_error(exc):
                        with self._lock:
                            self._insufficient_balance_until[quote_asset] = (
                                time.monotonic() + self._insufficient_balance_backoff_s
                            )
                    logger.warning("Order test preflight failed for %s: %s", sym, exc)
                    return None

            submit_ts_ms = int(time.time() * 1000)
            if is_limit:
                try:
                    order = self.ws_client.limit_buy(
                        sym,
                        qty_str,
                        price_str,
                        post_only=post_only,
                    )
                except Exception as exc:
                    self._mark_entry_unknown(sym, quote_qty, exc)
                    if self._is_insufficient_balance_error(exc):
                        with self._lock:
                            self._insufficient_balance_until[quote_asset] = (
                                time.monotonic() + self._insufficient_balance_backoff_s
                            )
                    raise
                order_id_raw = order.get("orderId")
                order_id = str(order_id_raw or "")
                client_order_id = str(order.get("clientOrderId", ""))
                status = str(order.get("status", "NEW")).upper()
                order_type = str(order.get("type", entry_type)).upper()
                fills = order.get("fills") or []
                executed_qty = _to_decimal(order.get("executedQty"))
                cum_quote = _to_decimal(order.get("cummulativeQuoteQty"))
                orig_qty = _to_decimal(order.get("origQty"), default=rounded_qty)
                audit_price = (
                    _compute_avg_fill_price(order, rounded_price)
                    if executed_qty > _ZERO
                    else rounded_price
                )
                fill_ts_ms = (
                    int(order.get("transactTime") or order.get("updateTime") or int(time.time() * 1000))
                    if executed_qty > _ZERO
                    else None
                )
                tca_kw = self._compute_tca_fields(
                    sym,
                    "BUY",
                    order_type,
                    audit_price,
                    executed_qty,
                    fills=fills,
                    arrival_mid_price=arr_mid_dec,
                    spread_bps=spread_bps_val,
                    signal_price=sig_dec,
                    decision_ts_ms=dec_ts_ms,
                    submit_ts_ms=submit_ts_ms,
                    fill_ts_ms=fill_ts_ms,
                    strategy_id=strategy_id,
                )

                self._upsert_trade_audit(
                    order_id=order_id,
                    symbol=sym,
                    side="BUY",
                    order_type=order_type,
                    price=float(audit_price),
                    quantity=float(orig_qty),
                    executed_qty=float(executed_qty),
                    status=status,
                    client_order_id=client_order_id,
                    cummulative_quote_qty=float(cum_quote),
                    **tca_kw,
                )
                sig_to_fill_ms = (
                    float(fill_ts_ms - dec_ts_ms)
                    if (fill_ts_ms is not None and fill_ts_ms >= dec_ts_ms)
                    else None
                )

                if status == "FILLED":
                    self._record_sync_audit(order_id, tca_kw)
                    return self._finalize_opened_position(
                        sym,
                        executed_qty,
                        audit_price,
                        fills,
                        strategy_id=strategy_id,
                        regime_tag=regime_tag,
                        entry_slippage_bps=tca_kw.get("realized_slippage_bps"),
                        signal_to_fill_ms=sig_to_fill_ms,
                    )

                if status in _TERMINAL_ORDER_STATUSES:
                    if executed_qty > _ZERO:
                        return self._finalize_opened_position(
                            sym,
                            executed_qty,
                            audit_price,
                            fills,
                            strategy_id=strategy_id,
                            regime_tag=regime_tag,
                            entry_slippage_bps=tca_kw.get("realized_slippage_bps"),
                            signal_to_fill_ms=sig_to_fill_ms,
                        )
                    logger.info("Limit buy for %s ended %s with 0 fill (orderId=%s)", sym, status, order_id)
                    return None

                if order_id_raw is None:
                    logger.warning("Limit buy for %s returned no orderId", sym)
                    return None

                oid_int = int(order_id_raw)
                now_ts = time.time()
                tracked = {
                    "orderId": oid_int,
                    "order_id": oid_int,
                    "symbol": sym,
                    "side": "BUY",
                    "type": order_type,
                    "price": float(rounded_price),
                    "origQty": float(orig_qty),
                    "executedQty": float(executed_qty),
                    "created_at": now_ts,
                    "status": status,
                }
                pending_entry = {
                    "order_id": oid_int,
                    "client_order_id": client_order_id,
                    "symbol": sym,
                    "order_type": entry_type,
                    "signal_price": sig_dec,
                    "arrival_mid_price": arr_mid_dec,
                    "spread_bps": spread_bps_val,
                    "decision_ts_ms": dec_ts_ms,
                    "submit_ts_ms": submit_ts_ms,
                    "strategy_id": strategy_id,
                    "regime_tag": regime_tag,
                    "limit_price": rounded_price,
                    "target_qty": orig_qty,
                    "target_quote_usdt": quote_qty,
                    "prior_executed_qty": _ZERO,
                    "prior_quote_qty": _ZERO,
                    "prior_fee_usdt": _ZERO,
                    "prior_fee_base": _ZERO,
                    "current_executed_qty": executed_qty,
                    "current_quote_qty": cum_quote,
                    "reprice_count": 0,
                    "placed_at": now_ts,
                    "created_at": now_ts,
                }
                early_status: Optional[str] = None
                early_last_report: Optional[dict[str, Any]] = None
                with self._lock:
                    if fills:
                        self._accumulate_fills_into_pending_locked(sym, pending_entry, fills, audit_price)
                    early_entry = self._early_buy_reports.pop(oid_int, None)
                    if early_entry is not None:
                        for rep in early_entry[1]:
                            rep_exec = _to_decimal(rep.get("z"))
                            rep_quote = _to_decimal(rep.get("Z"))
                            pending_entry["current_executed_qty"] = max(
                                pending_entry["current_executed_qty"], rep_exec
                            )
                            pending_entry["current_quote_qty"] = max(
                                pending_entry["current_quote_qty"], rep_quote
                            )
                            self._accumulate_buy_ws_fee_locked(sym, pending_entry, rep)
                            rep_status = str(rep.get("X", "")).upper()
                            if rep_status in _TERMINAL_ORDER_STATUSES:
                                early_status = rep_status
                                early_last_report = rep
                    if early_status == "FILLED":
                        pass
                    elif early_status in _TERMINAL_ORDER_STATUSES:
                        pending_entry["terminal_order_id"] = oid_int
                        pending_entry["terminal_status"] = early_status
                        self._pending_entries[sym] = pending_entry
                        self._tracked_orders[oid_int] = tracked
                        self.state.upsert_order(oid_int, tracked)
                    else:
                        self._pending_entries[sym] = pending_entry
                        self._tracked_orders[oid_int] = tracked
                        self.state.upsert_order(oid_int, tracked)
                if early_status == "FILLED":
                    tot_qty = pending_entry["prior_executed_qty"] + pending_entry["current_executed_qty"]
                    tot_quote = pending_entry["prior_quote_qty"] + pending_entry["current_quote_qty"]
                    avg_px = (tot_quote / tot_qty) if tot_quote > _ZERO else rounded_price
                    early_fill_ms = int(
                        (early_last_report.get("T") or early_last_report.get("E"))
                        if isinstance(early_last_report, dict) and (early_last_report.get("T") or early_last_report.get("E"))
                        else time.time() * 1000
                    )
                    early_slip = round(((float(avg_px) - float(arr_mid_dec)) / float(arr_mid_dec)) * 10000.0, 4) if arr_mid_dec > _ZERO else None
                    early_s2f = float(early_fill_ms - dec_ts_ms) if early_fill_ms >= dec_ts_ms else None
                    return self._finalize_opened_position(
                        sym,
                        tot_qty,
                        avg_px,
                        fills=[],
                        extra_entry_fee_usdt=pending_entry["prior_fee_usdt"],
                        extra_base_commission=pending_entry.get("prior_fee_base", _ZERO),
                        strategy_id=strategy_id,
                        regime_tag=regime_tag,
                        entry_slippage_bps=early_slip,
                        signal_to_fill_ms=early_s2f,
                    )
                if early_status in _TERMINAL_ORDER_STATUSES and early_last_report is not None:
                    self._settle_terminated_pending(
                        sym,
                        pending_entry,
                        None,
                        allow_market_fallback=False,
                        ref_price=rounded_price,
                        reason=f"early_ws_{early_status.lower()}",
                    )
                    return None
                logger.info(
                    "Placed pending %s BUY for %s (orderId=%d): qty=%s @ %s (signal=%s)",
                    order_type,
                    sym,
                    oid_int,
                    qty_str,
                    price_str,
                    self.filters.format_decimal(mid_dec),
                )
                return None

            try:
                order = self.ws_client.market_buy(sym, quote_str)
            except Exception as exc:
                self._mark_entry_unknown(sym, quote_qty, exc)
                if self._is_insufficient_balance_error(exc):
                    with self._lock:
                        self._insufficient_balance_until[quote_asset] = (
                            time.monotonic() + self._insufficient_balance_backoff_s
                        )
                raise
            fill_ts_ms = int(order.get("transactTime") or order.get("updateTime") or int(time.time() * 1000))

            order_id = str(order.get("orderId", ""))
            client_order_id = str(order.get("clientOrderId", ""))
            status = str(order.get("status", "FILLED")).upper()
            order_type = str(order.get("type", "MARKET")).upper()
            fills = order.get("fills") or []
            executed_qty = _to_decimal(order.get("executedQty"))
            orig_qty = _to_decimal(order.get("origQty"), default=executed_qty)
            entry_price = _compute_avg_fill_price(order, mid_dec)
            tca_kw = self._compute_tca_fields(
                sym,
                "BUY",
                order_type,
                entry_price,
                executed_qty,
                fills=fills,
                arrival_mid_price=arr_mid_dec,
                spread_bps=spread_bps_val,
                signal_price=sig_dec,
                decision_ts_ms=dec_ts_ms,
                submit_ts_ms=submit_ts_ms,
                fill_ts_ms=fill_ts_ms if executed_qty > _ZERO else None,
                strategy_id=strategy_id,
            )

            self._upsert_trade_audit(
                order_id=order_id,
                symbol=sym,
                side="BUY",
                order_type=order_type,
                price=float(entry_price),
                quantity=float(orig_qty),
                executed_qty=float(executed_qty),
                status=status,
                client_order_id=client_order_id,
                cummulative_quote_qty=float(_to_decimal(order.get("cummulativeQuoteQty"))),
                **tca_kw,
            )
            if status == "FILLED":
                self._record_sync_audit(order_id, tca_kw)

            if executed_qty <= _ZERO:
                logger.warning("Market buy for %s returned executedQty=0 (orderId=%s)", sym, order_id)
                return None

            sig_to_fill_ms = float(fill_ts_ms - dec_ts_ms) if fill_ts_ms >= dec_ts_ms else None
            return self._finalize_opened_position(
                sym,
                executed_qty,
                entry_price,
                fills,
                strategy_id=strategy_id,
                regime_tag=regime_tag,
                entry_slippage_bps=tca_kw.get("realized_slippage_bps"),
                signal_to_fill_ms=sig_to_fill_ms,
            )
        finally:
            with self._lock:
                self._in_flight_symbols.discard(sym)

    def _probe_order_status(self, sym: str, order_id: int) -> dict[str, Any]:
        """Query an order via WS API when supported, falling back to REST."""
        ws_get = getattr(self.ws_client, "get_order", None)
        if callable(ws_get):
            try:
                res = ws_get(sym, order_id=order_id)
                if isinstance(res, dict) and res.get("status"):
                    return res
            except Exception:
                pass
        return self.rest_client.get_order(sym, order_id=order_id)

    def _settle_terminated_pending(
        self,
        sym: str,
        entry: dict[str, Any],
        last_order_resp: Optional[dict[str, Any]],
        *,
        allow_market_fallback: bool,
        ref_price: Decimal,
        reason: str,
    ) -> str:
        """Finalize a terminated pending entry: market fallback, promote partial fill, or clean cancel.

        Returns one of ``"promoted"``, ``"canceled"``.
        """
        old_oid = int(entry["order_id"])
        order_exec = _to_decimal(last_order_resp.get("executedQty")) if isinstance(last_order_resp, dict) else _ZERO
        order_quote = (
            _to_decimal(last_order_resp.get("cummulativeQuoteQty"))
            if isinstance(last_order_resp, dict)
            else _ZERO
        )
        final_cur_exec = max(entry["current_executed_qty"], order_exec)
        final_cur_quote = max(entry["current_quote_qty"], order_quote)
        total_filled = entry["prior_executed_qty"] + final_cur_exec
        total_quote = entry["prior_quote_qty"] + final_cur_quote
        prior_fee = entry["prior_fee_usdt"]

        with self._lock:
            if isinstance(last_order_resp, dict) and last_order_resp.get("fills"):
                self._accumulate_fills_into_pending_locked(
                    sym,
                    entry,
                    last_order_resp.get("fills") or [],
                    _to_decimal(entry.get("limit_price"), default=ref_price),
                )
                prior_fee = entry["prior_fee_usdt"]

        if isinstance(last_order_resp, dict) and (
            last_order_resp.get("status") or last_order_resp.get("orderId") is not None
        ):
            resp_status = str(
                last_order_resp.get("status") or ("FILLED" if order_exec > _ZERO else "CANCELED")
            ).upper()
            resp_otype = str(last_order_resp.get("type") or entry.get("order_type") or "LIMIT").upper()
            resp_fills = last_order_resp.get("fills") or []
            resp_px = (
                _compute_avg_fill_price(last_order_resp, _to_decimal(entry.get("limit_price")))
                if order_exec > _ZERO
                else _to_decimal(entry.get("limit_price"))
            )
            resp_orig = _to_decimal(last_order_resp.get("origQty"), default=_to_decimal(entry.get("target_qty")))
            resp_fill_ms = (
                int(last_order_resp.get("transactTime") or last_order_resp.get("updateTime") or int(time.time() * 1000))
                if order_exec > _ZERO
                else None
            )
            resp_tca = self._compute_tca_fields(
                sym,
                "BUY",
                resp_otype,
                resp_px,
                order_exec,
                fills=resp_fills,
                arrival_mid_price=entry.get("arrival_mid_price"),
                spread_bps=entry.get("spread_bps"),
                signal_price=entry.get("signal_price"),
                decision_ts_ms=entry.get("decision_ts_ms"),
                submit_ts_ms=entry.get("submit_ts_ms"),
                fill_ts_ms=resp_fill_ms,
                strategy_id=entry.get("strategy_id"),
            )
            try:
                self._upsert_trade_audit(
                    order_id=str(last_order_resp.get("orderId", old_oid)),
                    symbol=sym,
                    side="BUY",
                    order_type=resp_otype,
                    price=float(resp_px),
                    quantity=float(resp_orig),
                    executed_qty=float(order_exec),
                    status=resp_status,
                    client_order_id=str(last_order_resp.get("clientOrderId", entry.get("client_order_id", ""))),
                    cummulative_quote_qty=float(order_quote),
                    **resp_tca,
                )
            except Exception as audit_exc:
                logger.warning("Failed updating trade_audit for pending %s/%s: %s", sym, old_oid, audit_exc)
        elif reason.startswith("reconcile_") or entry.get("restored"):
            try:
                self._upsert_trade_audit(
                    order_id=str(old_oid),
                    symbol=sym,
                    side="BUY",
                    order_type=str(entry.get("order_type") or "LIMIT").upper(),
                    price=float(_to_decimal(entry.get("limit_price"))),
                    quantity=float(_to_decimal(entry.get("target_qty"))),
                    executed_qty=float(final_cur_exec),
                    status="CANCELED",
                    client_order_id=str(entry.get("client_order_id") or ""),
                    cummulative_quote_qty=float(final_cur_quote),
                )
            except Exception as audit_exc:
                logger.warning("Failed clearing restored pending audit %s/%s: %s", sym, old_oid, audit_exc)

        with self._lock:
            self._pending_entries.pop(sym, None)
            self._tracked_orders.pop(old_oid, None)
            self.state.remove_order(old_oid)

        market_fills: list[dict[str, Any]] = []
        fill_ts_ms: Optional[int] = (
            int(last_order_resp.get("transactTime") or last_order_resp.get("updateTime"))
            if isinstance(last_order_resp, dict)
            and (last_order_resp.get("transactTime") or last_order_resp.get("updateTime"))
            else None
        )
        if allow_market_fallback and ref_price > _ZERO:
            rem_quote = max(_ZERO, entry["target_quote_usdt"] - total_quote)
            if isinstance(self.filters, SymbolFilterCache):
                rem_quote = self.filters.round_quote_qty(sym, rem_quote)
            est_rem_qty = (
                self._round_qty(sym, rem_quote / ref_price, order_type="MARKET")
                if rem_quote > _ZERO
                else _ZERO
            )
            valid_fb, _ = self.filters.is_valid_order(sym, ref_price, est_rem_qty, order_type="MARKET")
            slip_ok, _ = self._check_pre_trade_slippage(sym, rem_quote)
            if valid_fb and slip_ok and self._exposure_allows(sym, total_quote + rem_quote):
                try:
                    fb_arr_mid, fb_spread = self._current_depth_snapshot(sym)
                    if fb_arr_mid is None:
                        fb_arr_mid = ref_price
                    fb_submit_ms = int(time.time() * 1000)
                    m_order = self.ws_client.market_buy(sym, self.filters.format_decimal(rem_quote))
                    fb_fill_ms = int(m_order.get("transactTime") or m_order.get("updateTime") or int(time.time() * 1000))
                    m_exec = _to_decimal(m_order.get("executedQty"))
                    m_quote = _to_decimal(m_order.get("cummulativeQuoteQty"))
                    m_price = _compute_avg_fill_price(m_order, ref_price)
                    market_fills = m_order.get("fills") or []
                    m_otype = str(m_order.get("type", "MARKET")).upper()
                    fb_tca = self._compute_tca_fields(
                        sym,
                        "BUY",
                        m_otype,
                        m_price,
                        m_exec,
                        fills=market_fills,
                        arrival_mid_price=fb_arr_mid,
                        spread_bps=fb_spread,
                        signal_price=entry.get("signal_price"),
                        decision_ts_ms=entry.get("decision_ts_ms"),
                        submit_ts_ms=fb_submit_ms,
                        fill_ts_ms=fb_fill_ms if m_exec > _ZERO else None,
                        strategy_id=entry.get("strategy_id"),
                    )
                    self._upsert_trade_audit(
                        order_id=str(m_order.get("orderId", "")),
                        symbol=sym,
                        side="BUY",
                        order_type=m_otype,
                        price=float(m_price),
                        quantity=float(_to_decimal(m_order.get("origQty"), default=m_exec)),
                        executed_qty=float(m_exec),
                        status=str(m_order.get("status", "FILLED")).upper(),
                        client_order_id=str(m_order.get("clientOrderId", "")),
                        cummulative_quote_qty=float(m_quote),
                        **fb_tca,
                    )
                    if str(m_order.get("status", "FILLED")).upper() == "FILLED":
                        self._record_sync_audit(str(m_order.get("orderId", "")), fb_tca)
                    if m_exec > _ZERO:
                        total_filled += m_exec
                        total_quote += m_quote if m_quote > _ZERO else (m_exec * m_price)
                        fill_ts_ms = fb_fill_ms
                except Exception as exc:
                    logger.warning("Market fallback after limit timeout failed for %s: %s", sym, exc)
                    # The limit fills travel with the unknown entry so one position covers both orders.
                    if self._mark_entry_unknown(
                        sym,
                        entry["target_quote_usdt"],
                        exc,
                        prior_qty=str(total_filled),
                        prior_quote=str(total_quote),
                        **self._carried_fills(entry),
                    ):
                        return "canceled"

        if total_filled > _ZERO:
            sellable_check = self.filters.round_qty(sym, total_filled)
            if sellable_check > _ZERO:
                avg_price = (total_quote / total_filled) if total_quote > _ZERO else entry["limit_price"]
                arr_s = _to_decimal(entry.get("arrival_mid_price"))
                slip_s = round(((float(avg_price) - float(arr_s)) / float(arr_s)) * 10000.0, 4) if arr_s > _ZERO else None
                dec_ms_s = entry.get("decision_ts_ms")
                s2f_ms_s: Optional[float] = None
                if dec_ms_s is not None:
                    eff_fill_ms = fill_ts_ms if fill_ts_ms is not None else int(time.time() * 1000)
                    if eff_fill_ms >= int(dec_ms_s):
                        s2f_ms_s = float(eff_fill_ms - int(dec_ms_s))
                pos = self._finalize_opened_position(
                    sym,
                    total_filled,
                    avg_price,
                    fills=market_fills,
                    extra_entry_fee_usdt=prior_fee,
                    extra_base_commission=entry.get("prior_fee_base", _ZERO),
                    strategy_id=entry.get("strategy_id"),
                    regime_tag=entry.get("regime_tag"),
                    entry_slippage_bps=slip_s,
                    signal_to_fill_ms=s2f_ms_s,
                )
                if pos is not None:
                    logger.info(
                        "Promoted pending BUY %s to OPEN position (%s): qty=%s avg=%s",
                        sym,
                        reason,
                        self.filters.format_decimal(total_filled),
                        self.filters.format_decimal(avg_price),
                    )
                    return "promoted"

        logger.info("Canceled unfilled pending BUY %s (orderId=%d, reason=%s)", sym, old_oid, reason)
        self._notify(
            f"limit_canceled:{sym}",
            f"Unfilled Limit Canceled: {sym}",
            f"Order {old_oid} canceled ({reason}, reprices={entry.get('reprice_count', 0)})",
            level="INFO",
        )
        return "canceled"

    def _hand_off_pending(self, sym: str, entry: dict[str, Any], new_cid: str, exc: Exception) -> bool:
        """After an ambiguous reprice, let the unknown resolver settle the old and the replacement order."""
        old_oid = int(entry["order_id"])
        marked = self._mark_entry_unknown(
            sym,
            entry["target_quote_usdt"],
            exc,
            client_order_id=new_cid,
            handoff=True,
            old_order_id=old_oid,
            old_qty=str(entry["current_executed_qty"]),
            old_quote=str(entry["current_quote_qty"]),
            prior_qty=str(entry["prior_executed_qty"]),
            prior_quote=str(entry["prior_quote_qty"]),
            **self._carried_fills(entry),
        )
        if marked:
            with self._lock:
                self._pending_entries.pop(sym, None)
                self._tracked_orders.pop(old_oid, None)
                self.state.remove_order(old_oid)
        return marked

    def _cancel_and_settle_pending(
        self,
        sym: str,
        entry: dict[str, Any],
        *,
        allow_market_fallback: bool,
        ref_price: Decimal,
        reason: str,
    ) -> str:
        """Cancel active pending order (handling -2011 race) and settle any fills."""
        old_oid = int(entry["order_id"])
        final_resp: Optional[dict[str, Any]] = None
        try:
            final_resp = self.ws_client.cancel_order(sym, old_oid)
        except Exception as exc:
            if classify_binance_error(exc).code == -2011:
                try:
                    final_resp = self._probe_order_status(sym, old_oid)
                except Exception as probe_exc:
                    logger.warning("Probe after -2011 failed for pending %s/%d: %s", sym, old_oid, probe_exc)
            else:
                logger.warning("Failed to cancel timed-out pending BUY %s/%d: %s", sym, old_oid, exc)
                return "error"
        return self._settle_terminated_pending(
            sym,
            entry,
            final_resp,
            allow_market_fallback=allow_market_fallback,
            ref_price=ref_price,
            reason=reason,
        )

    def check_pending_orders(self, now: Optional[float] = None) -> dict[str, int]:
        """Evaluate unfilled pending LIMIT entry orders for reprice (cancel-replace) or timeout."""
        summary = {"checked": 0, "repriced": 0, "canceled": 0, "promoted": 0}
        now_ts = time.time() if now is None else float(now)
        timeout_s = max(1, int(getattr(self.config.risk, "limit_order_timeout_seconds", 15)))
        max_reprices = max(0, int(getattr(self.config.risk, "limit_order_max_reprices", 2)))
        max_chase = _to_decimal(getattr(self.config.risk, "limit_order_max_chase_pct", 0.3))
        timeout_action = str(
            getattr(self.config.risk, "limit_order_timeout_action", "cancel") or "cancel"
        ).strip().lower()

        smart_cancel_enabled = bool(getattr(self.config.risk, "pending_smart_cancel_enabled", True))
        now_mono = time.monotonic()
        with self._lock:
            if not self._pending_entries:
                return summary
            candidates = [
                (
                    sym,
                    (
                        entry.get("terminal_status") is not None
                        and entry.get("terminal_order_id", entry["order_id"]) == entry["order_id"]
                    ),
                    (now_ts - float(entry.get("placed_at", now_ts))) >= timeout_s,
                )
                for sym, entry in self._pending_entries.items()
                if sym not in self._in_flight_symbols
                and now_mono >= self._pending_retry_after.get(sym, 0.0)
            ]

        for sym, has_terminal, is_timed_out in candidates:
            if not has_terminal and not is_timed_out and not smart_cancel_enabled:
                continue

            if not has_terminal and not is_timed_out:
                with self._lock:
                    if sym in self._in_flight_symbols or sym not in self._pending_entries:
                        continue
                    entry_snap = dict(self._pending_entries[sym])
                depth = self.state.get_depth(sym) if hasattr(self.state, "get_depth") else None
                ref_price = (
                    _to_decimal(depth.get("mid_price"))
                    if isinstance(depth, dict) and float(depth.get("mid_price", 0) or 0) > 0
                    else _to_decimal(entry_snap.get("limit_price"))
                )
                early_smart_reason = self._evaluate_pending_smart_cancel(sym, entry_snap, ref_price, now_ts)
                if early_smart_reason is None:
                    continue
                with self._lock:
                    if sym in self._in_flight_symbols or sym not in self._pending_entries:
                        continue
                    entry = self._pending_entries[sym]
                    self._in_flight_symbols.add(sym)
                summary["checked"] += 1
                try:
                    outcome = self._cancel_and_settle_pending(
                        sym,
                        entry,
                        allow_market_fallback=False,
                        ref_price=ref_price,
                        reason=early_smart_reason,
                    )
                    if outcome in summary:
                        summary[outcome] += 1
                finally:
                    with self._lock:
                        self._in_flight_symbols.discard(sym)
                continue

            with self._lock:
                if sym in self._in_flight_symbols or sym not in self._pending_entries:
                    continue
                entry = self._pending_entries[sym]
                self._in_flight_symbols.add(sym)

            summary["checked"] += 1
            try:
                old_oid = int(entry["order_id"])
                depth = self.state.get_depth(sym) if hasattr(self.state, "get_depth") else None
                ref_price = (
                    _to_decimal(depth.get("mid_price"))
                    if isinstance(depth, dict) and float(depth.get("mid_price", 0) or 0) > 0
                    else _to_decimal(entry.get("limit_price"))
                )

                # If a terminal executionReport for the CURRENT order arrived while in-flight, settle immediately.
                if (
                    entry.get("terminal_status") is not None
                    and entry.get("terminal_order_id", old_oid) == old_oid
                ):
                    outcome = self._settle_terminated_pending(
                        sym,
                        entry,
                        None,
                        allow_market_fallback=False,
                        ref_price=ref_price,
                        reason=f"ws_{str(entry['terminal_status']).lower()}",
                    )
                    summary[outcome] += 1
                    continue

                smart_reason = self._evaluate_pending_smart_cancel(sym, entry, ref_price, now_ts)
                if smart_reason is not None:
                    outcome = self._cancel_and_settle_pending(
                        sym,
                        entry,
                        allow_market_fallback=False,
                        ref_price=ref_price,
                        reason=smart_reason,
                    )
                    if outcome in summary:
                        summary[outcome] += 1
                    continue

                signal_price = entry["signal_price"]
                chase_pct = (
                    ((ref_price - signal_price) / signal_price) * Decimal("100")
                    if signal_price > _ZERO
                    else _ZERO
                )
                chase_exceeded = max_chase > _ZERO and chase_pct > max_chase

                if chase_exceeded or int(entry["reprice_count"]) >= max_reprices:
                    reason = (
                        f"chase_guard({float(chase_pct):.3f}%>{float(max_chase):.3f}%)"
                        if chase_exceeded
                        else "limit_timeout"
                    )
                    outcome = self._cancel_and_settle_pending(
                        sym,
                        entry,
                        allow_market_fallback=(timeout_action == "market_fallback" and not chase_exceeded),
                        ref_price=ref_price,
                        reason=reason,
                    )
                    if outcome in summary:
                        summary[outcome] += 1
                    continue

                entry_type = str(entry["order_type"]).upper()
                post_only = entry_type == "LIMIT_MAKER"
                new_price = self._compute_limit_buy_price(sym, ref_price, post_only=post_only)
                known_filled = entry["prior_executed_qty"] + entry["current_executed_qty"]
                remaining_qty = self.filters.round_qty(sym, max(_ZERO, entry["target_qty"] - known_filled))
                if self._has_aggregate_cap():
                    # A reprice is a new buy: re-check the cap and never pay above the reserved quote.
                    if not self._exposure_allows(sym, entry["target_quote_usdt"]):
                        outcome = self._cancel_and_settle_pending(
                            sym,
                            entry,
                            allow_market_fallback=False,
                            ref_price=ref_price,
                            reason="total_exposure_cap",
                        )
                        if outcome in summary:
                            summary[outcome] += 1
                        continue
                    spent = entry["prior_quote_qty"] + entry["current_quote_qty"]
                    affordable = max(_ZERO, entry["target_quote_usdt"] - spent) / new_price
                    remaining_qty = min(remaining_qty, self.filters.round_qty(sym, affordable))
                rem_valid, _ = self.filters.is_valid_order(sym, new_price, remaining_qty)
                if not rem_valid:
                    outcome = self._cancel_and_settle_pending(
                        sym,
                        entry,
                        allow_market_fallback=False,
                        ref_price=ref_price,
                        reason="remainder_below_min",
                    )
                    if outcome in summary:
                        summary[outcome] += 1
                    continue

                if new_price == entry["limit_price"] and entry["current_executed_qty"] == _ZERO:
                    try:
                        probed = self._probe_order_status(sym, old_oid)
                        probed_status = str(probed.get("status", "")).upper()
                        if probed_status in _TERMINAL_ORDER_STATUSES:
                            outcome = self._settle_terminated_pending(
                                sym,
                                entry,
                                probed,
                                allow_market_fallback=False,
                                ref_price=ref_price,
                                reason=f"probed_{probed_status.lower()}",
                            )
                            if outcome in summary:
                                summary[outcome] += 1
                            continue
                    except Exception:
                        pass
                    with self._lock:
                        entry["placed_at"] = now_ts
                        entry["reprice_count"] = int(entry["reprice_count"]) + 1
                    summary["repriced"] += 1
                    continue

                new_cid = f"cr_{uuid.uuid4().hex[:24]}"
                try:
                    cr = self.ws_client.cancel_replace_order(
                        new_client_order_id=new_cid,
                        symbol=sym,
                        cancel_order_id=old_oid,
                        side="BUY",
                        order_type=entry_type,
                        quantity=self.filters.format_decimal(remaining_qty),
                        price=self.filters.format_decimal(new_price),
                        time_in_force=None if post_only else "GTC",
                        cancel_replace_mode="STOP_ON_FAILURE",
                    )
                except Exception as exc:
                    err_code = classify_binance_error(exc).code
                    err_data = getattr(exc, "data", None)
                    if self._hand_off_pending(sym, entry, new_cid, exc):
                        continue
                    if err_code == -2021:
                        cancel_resp = err_data.get("cancelResponse") if isinstance(err_data, dict) else None
                        outcome = self._settle_terminated_pending(
                            sym,
                            entry,
                            cancel_resp if isinstance(cancel_resp, dict) else None,
                            allow_market_fallback=False,
                            ref_price=ref_price,
                            reason="cancel_replace_new_order_rejected",
                        )
                        if outcome in summary:
                            summary[outcome] += 1
                    elif err_code in (-2022, -2011) or "-2022" in str(exc) or "-2011" in str(exc):
                        try:
                            probed = self._probe_order_status(sym, old_oid)
                            probed_status = str(probed.get("status", "")).upper()
                            if probed_status in _TERMINAL_ORDER_STATUSES:
                                outcome = self._settle_terminated_pending(
                                    sym,
                                    entry,
                                    probed,
                                    allow_market_fallback=False,
                                    ref_price=ref_price,
                                    reason=f"probed_{probed_status.lower()}",
                                )
                                if outcome in summary:
                                    summary[outcome] += 1
                        except Exception as probe_exc:
                            logger.warning("Probe after cancel_replace fail for %s/%d failed: %s", sym, old_oid, probe_exc)
                    else:
                        with self._lock:
                            self._pending_retry_after[sym] = time.monotonic() + 2.0
                        logger.warning("cancel_replace failed for %s/%d: %s", sym, old_oid, exc)
                    continue

                cancel_result = str(cr.get("cancelResult", "")).upper()
                new_result = str(cr.get("newOrderResult", "")).upper()
                cancel_resp = cr.get("cancelResponse") if isinstance(cr.get("cancelResponse"), dict) else {}
                new_resp = cr.get("newOrderResponse") if isinstance(cr.get("newOrderResponse"), dict) else {}

                if cancel_result != "SUCCESS":
                    try:
                        probed = cancel_resp if cancel_resp.get("status") else self._probe_order_status(sym, old_oid)
                        probed_status = str(probed.get("status", "")).upper()
                        if probed_status in _TERMINAL_ORDER_STATUSES:
                            outcome = self._settle_terminated_pending(
                                sym,
                                entry,
                                probed,
                                allow_market_fallback=False,
                                ref_price=ref_price,
                                reason=f"cancel_fail_{probed_status.lower()}",
                            )
                            if outcome in summary:
                                summary[outcome] += 1
                    except Exception as probe_exc:
                        logger.warning("Probe after cancelResult=%s for %s/%d failed: %s", cancel_result, sym, old_oid, probe_exc)
                    continue

                # Cancel succeeded: fold old order fills into prior_* atomically under lock
                with self._lock:
                    old_exec = max(entry["current_executed_qty"], _to_decimal(cancel_resp.get("executedQty")))
                    old_quote = max(entry["current_quote_qty"], _to_decimal(cancel_resp.get("cummulativeQuoteQty")))
                    entry["prior_executed_qty"] += old_exec
                    entry["prior_quote_qty"] += old_quote
                    cancel_fills = cancel_resp.get("fills")
                    if isinstance(cancel_fills, list) and cancel_fills:
                        self._accumulate_fills_into_pending_locked(
                            sym, entry, cancel_fills, _to_decimal(entry.get("limit_price"), default=ref_price)
                        )
                    entry["current_executed_qty"] = _ZERO
                    entry["current_quote_qty"] = _ZERO
                    entry.pop("terminal_status", None)
                    entry.pop("terminal_order_id", None)
                    self._tracked_orders.pop(old_oid, None)
                    self.state.remove_order(old_oid)

                if new_result != "SUCCESS" or new_resp.get("orderId") is None:
                    outcome = self._settle_terminated_pending(
                        sym,
                        entry,
                        None,
                        allow_market_fallback=False,
                        ref_price=ref_price,
                        reason=f"replace_new_{new_result.lower() or 'failed'}",
                    )
                    if outcome in summary:
                        summary[outcome] += 1
                    continue

                new_oid = int(new_resp["orderId"])
                new_status = str(new_resp.get("status", "NEW")).upper()
                new_exec = _to_decimal(new_resp.get("executedQty"))
                new_quote = _to_decimal(new_resp.get("cummulativeQuoteQty"))
                new_fills = new_resp.get("fills") or []
                new_audit_price = (
                    _compute_avg_fill_price(new_resp, new_price) if new_exec > _ZERO else new_price
                )
                rep_otype = str(new_resp.get("type", entry_type)).upper()
                rep_arr_mid, rep_spread = self._current_depth_snapshot(sym)
                rep_fill_ms = (
                    int(new_resp.get("transactTime") or new_resp.get("updateTime") or int(time.time() * 1000))
                    if new_exec > _ZERO
                    else None
                )
                rep_tca = self._compute_tca_fields(
                    sym,
                    "BUY",
                    rep_otype,
                    new_audit_price,
                    new_exec,
                    fills=new_fills,
                    arrival_mid_price=entry.get("arrival_mid_price") or rep_arr_mid,
                    spread_bps=rep_spread,
                    signal_price=entry.get("signal_price"),
                    decision_ts_ms=entry.get("decision_ts_ms"),
                    submit_ts_ms=int(now_ts * 1000),
                    fill_ts_ms=rep_fill_ms,
                    strategy_id=entry.get("strategy_id"),
                )
                self._upsert_trade_audit(
                    order_id=str(new_oid),
                    symbol=sym,
                    side="BUY",
                    order_type=rep_otype,
                    price=float(new_audit_price),
                    quantity=float(_to_decimal(new_resp.get("origQty"), default=remaining_qty)),
                    executed_qty=float(new_exec),
                    status=new_status,
                    client_order_id=str(new_resp.get("clientOrderId", "")),
                    cummulative_quote_qty=float(new_quote),
                    **rep_tca,
                )

                if new_status == "FILLED":
                    self._record_sync_audit(str(new_oid), rep_tca)
                    with self._lock:
                        self._pending_entries.pop(sym, None)
                        self._early_buy_reports.pop(new_oid, None)
                    total_filled = entry["prior_executed_qty"] + new_exec
                    total_quote = entry["prior_quote_qty"] + new_quote
                    avg_price = (total_quote / total_filled) if total_quote > _ZERO else new_price
                    dec_ms = entry.get("decision_ts_ms")
                    rep_s2f = float(rep_fill_ms - int(dec_ms)) if (rep_fill_ms and dec_ms and rep_fill_ms >= int(dec_ms)) else None
                    if self._finalize_opened_position(
                        sym,
                        total_filled,
                        avg_price,
                        fills=new_fills,
                        extra_entry_fee_usdt=entry["prior_fee_usdt"],
                        extra_base_commission=entry.get("prior_fee_base", _ZERO),
                        strategy_id=entry.get("strategy_id"),
                        regime_tag=entry.get("regime_tag"),
                        entry_slippage_bps=rep_tca.get("realized_slippage_bps"),
                        signal_to_fill_ms=rep_s2f,
                    ) is not None:
                        summary["promoted"] += 1
                    continue

                if new_status in _TERMINAL_ORDER_STATUSES:
                    entry["current_executed_qty"] = new_exec
                    entry["current_quote_qty"] = new_quote
                    outcome = self._settle_terminated_pending(
                        sym,
                        entry,
                        new_resp,
                        allow_market_fallback=False,
                        ref_price=ref_price,
                        reason=f"replace_{new_status.lower()}",
                    )
                    if outcome in summary:
                        summary[outcome] += 1
                    continue

                tracked = {
                    "orderId": new_oid,
                    "order_id": new_oid,
                    "symbol": sym,
                    "side": "BUY",
                    "type": str(new_resp.get("type", entry_type)).upper(),
                    "price": float(new_price),
                    "origQty": float(remaining_qty),
                    "executedQty": float(new_exec),
                    "created_at": now_ts,
                    "status": new_status,
                }
                with self._lock:
                    entry["order_id"] = new_oid
                    entry["client_order_id"] = str(new_resp.get("clientOrderId", ""))
                    entry["limit_price"] = new_price
                    entry["current_executed_qty"] = new_exec
                    entry["current_quote_qty"] = new_quote
                    entry["reprice_count"] = int(entry["reprice_count"]) + 1
                    entry["placed_at"] = now_ts
                    entry.pop("terminal_status", None)
                    entry.pop("terminal_order_id", None)
                    early_rep = self._early_buy_reports.pop(new_oid, None)
                    if early_rep is not None:
                        for rep in early_rep[1]:
                            entry["current_executed_qty"] = max(
                                entry["current_executed_qty"], _to_decimal(rep.get("z"))
                            )
                            entry["current_quote_qty"] = max(
                                entry["current_quote_qty"], _to_decimal(rep.get("Z"))
                            )
                            self._accumulate_buy_ws_fee_locked(sym, entry, rep)
                            rep_st = str(rep.get("X", "")).upper()
                            if rep_st in _TERMINAL_ORDER_STATUSES:
                                entry["terminal_order_id"] = new_oid
                                entry["terminal_status"] = rep_st
                    self._pending_retry_after.pop(sym, None)
                    self._tracked_orders[new_oid] = tracked
                    self.state.upsert_order(new_oid, tracked)
                summary["repriced"] += 1
                logger.info(
                    "Repriced pending BUY %s: %d -> %d @ %s (qty=%s, attempt=%d/%d)",
                    sym,
                    old_oid,
                    new_oid,
                    self.filters.format_decimal(new_price),
                    self.filters.format_decimal(remaining_qty),
                    entry["reprice_count"],
                    max_reprices,
                )
            finally:
                with self._lock:
                    self._in_flight_symbols.discard(sym)

        return summary

    def _cancel_tracked_orders_for_symbol(
        self, symbol: str, exclude_order_id: Optional[int] = None
    ) -> None:
        sym = symbol.upper()
        with self._lock:
            oids = [
                oid
                for oid, info in self._tracked_orders.items()
                if info.get("symbol") == sym and oid != exclude_order_id
            ]

        for oid in oids:
            try:
                self.ws_client.cancel_order(sym, oid)
                with self._lock:
                    self._tracked_orders.pop(oid, None)
                    self.state.remove_order(oid)
            except Exception as exc:
                if "-2011" in str(exc):
                    with self._lock:
                        self._tracked_orders.pop(oid, None)
                        self.state.remove_order(oid)
                else:
                    logger.warning("Failed to cancel open order %d for %s: %s", oid, sym, exc)

    @staticmethod
    def _extract_candle_rsi(
        candles: Any, period: int = 14
    ) -> tuple[Optional[Decimal], Optional[Decimal]]:
        rsi_period = max(2, int(period))
        if not candles or len(candles) < rsi_period + 2:
            return None, None
        from strategy.indicators import wilder_rsi

        closes = [
            Decimal(str(c["close"]))
            for c in candles[:-1]
            if isinstance(c, dict) and c.get("close") is not None
        ]
        rsis = wilder_rsi(closes, period=rsi_period) if len(closes) > rsi_period else []
        if len(rsis) >= 2:
            return rsis[-1], rsis[-2]
        if len(rsis) == 1:
            return rsis[-1], None
        return None, None

    def on_price_tick(
        self,
        symbol: str,
        mid_price: float,
        exit_price_ref: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Update high-water mark and evaluate TP/SL/trailing stop exits for an open position."""
        sym = symbol.strip().upper()
        if mid_price <= 0:
            return None
        eval_price = exit_price_ref if (exit_price_ref is not None and exit_price_ref > 0) else mid_price

        hwm_updated_pos_id: Optional[int] = None
        new_hwm: Optional[float] = None
        sl_updated_pos_id: Optional[int] = None
        new_sl: Optional[float] = None

        with self._lock:
            if sym in self._in_flight_symbols:
                return None

            pos = self.state.get_position(sym)
            if pos is None:
                return None

            hwm = float(pos.get("high_water_mark", pos["entry_price"]))
            if eval_price > hwm:
                prev_hwm = hwm
                hwm = float(eval_price)
                pos["high_water_mark"] = hwm
                self.state.set_position(sym, pos)
                if pos.get("id") is not None:
                    pos_id_int = int(pos["id"])
                    now_mono = time.monotonic()
                    if pos_id_int not in self._last_hwm_persisted:
                        self._last_hwm_persisted[pos_id_int] = (prev_hwm, now_mono)
                    last_hwm, last_ts = self._last_hwm_persisted[pos_id_int]
                    pct_increase = (hwm - last_hwm) / last_hwm if last_hwm > 0 else 1.0
                    if pct_increase >= 0.0005 or (now_mono - last_ts) >= 5.0:
                        hwm_updated_pos_id = pos_id_int
                        new_hwm = hwm
                        self._last_hwm_persisted[pos_id_int] = (hwm, now_mono)

            mid_dec = Decimal(str(eval_price))
            entry_dec = Decimal(str(pos["entry_price"]))
            hwm_dec = Decimal(str(hwm))
            tp_dec = Decimal(str(pos["take_profit_price"]))
            sl_dec = Decimal(str(pos["stop_loss_price"]))
            sl_pct_dec = Decimal(str(self.config.risk.stop_loss_pct))
            init_sl_val = _to_decimal(pos.get("initial_stop_loss_price"))
            if init_sl_val > _ZERO:
                initial_sl_dec = init_sl_val
            else:
                initial_sl_dec = entry_dec * (Decimal("1") - sl_pct_dec / Decimal("100"))

            raw_rsi_period = getattr(getattr(self.config, "strategy", None), "rsi_period", 14)
            rsi_period = (
                max(2, int(raw_rsi_period))
                if isinstance(raw_rsi_period, (int, float)) and not isinstance(raw_rsi_period, bool)
                else 14
            )
            curr_rsi: Optional[Decimal] = None
            prev_rsi: Optional[Decimal] = None
            used_ref_cache = False
            if hasattr(self.state, "get_candles_ref") and callable(self.state.get_candles_ref):
                ref_res = self.state.get_candles_ref(sym)
                if isinstance(ref_res, tuple) and len(ref_res) == 2 and isinstance(ref_res[0], int):
                    c_ver, candles = ref_res
                    used_ref_cache = True
                    cached_rsi = self._rsi_cache.get(sym)
                    if cached_rsi is not None and cached_rsi[0] == c_ver and cached_rsi[1] == rsi_period:
                        curr_rsi, prev_rsi = cached_rsi[2], cached_rsi[3]
                    else:
                        curr_rsi, prev_rsi = self._extract_candle_rsi(candles, period=rsi_period)
                        self._rsi_cache[sym] = (c_ver, rsi_period, curr_rsi, prev_rsi)
            if not used_ref_cache and hasattr(self.state, "get_candles"):
                curr_rsi, prev_rsi = self._extract_candle_rsi(
                    self.state.get_candles(sym) or [], period=rsi_period
                )

            opened_at_ts = _parse_iso_ts(pos.get("opened_at"))

            raw_rsi_thresh = getattr(self.config.risk, "trailing_rsi_exhaustion_threshold", 70.0)
            rsi_thresh_dec = (
                Decimal(str(raw_rsi_thresh))
                if isinstance(raw_rsi_thresh, (int, float, Decimal)) and not isinstance(raw_rsi_thresh, bool)
                else Decimal("70")
            )
            raw_tighten = getattr(self.config.risk, "trailing_rsi_tighten_factor", 0.55)
            tighten_dec = (
                Decimal(str(raw_tighten))
                if isinstance(raw_tighten, (int, float, Decimal)) and not isinstance(raw_tighten, bool)
                else Decimal("0.55")
            )

            raw_trail_step = getattr(self.config.risk, "trailing_amend_step_pct", 0.0)
            trailing_amend_step_dec = (
                Decimal(str(raw_trail_step))
                if (
                    bool(getattr(self.config.risk, "enable_exchange_stop_loss", False))
                    and isinstance(raw_trail_step, (int, float, Decimal))
                    and not isinstance(raw_trail_step, bool)
                    and raw_trail_step > 0
                )
                else _ZERO
            )

            decision = evaluate_exit(
                entry_price=entry_dec,
                current_price=mid_dec,
                high_water_mark=hwm_dec,
                sl_price=sl_dec,
                tp_price=tp_dec,
                trailing_stop_pct=Decimal(str(self.config.risk.trailing_stop_pct)),
                breakeven_trigger_pct=Decimal(str(self.config.risk.breakeven_trigger_pct)),
                breakeven_fee_buffer_pct=Decimal(str(self.config.risk.breakeven_fee_buffer_pct)),
                opened_at_ts=opened_at_ts,
                now_ts=time.time(),
                time_stop_seconds=int(self.config.risk.time_stop_seconds),
                rsi=curr_rsi,
                prev_rsi=prev_rsi,
                rsi_exhaustion_threshold=rsi_thresh_dec,
                tighten_factor=tighten_dec,
                initial_sl_price=initial_sl_dec,
                stop_loss_pct=sl_pct_dec,
                trailing_activation_pct=Decimal(
                    str(getattr(self.config.risk, "trailing_activation_pct", 0.0) or 0.0)
                ),
                trailing_amend_step_pct=trailing_amend_step_dec,
            )

            exchange_sl_enabled = bool(getattr(self.config.risk, "enable_exchange_stop_loss", False))
            pending_sl_pos_id: Optional[int] = int(pos["id"]) if pos.get("id") is not None else None
            if decision.updated_sl > sl_dec:
                try:
                    rounded_sl = self.filters.round_price(sym, decision.updated_sl)
                except KeyError:
                    rounded_sl = decision.updated_sl
                if rounded_sl > sl_dec:
                    new_sl = float(rounded_sl)
                    if not exchange_sl_enabled:
                        pos["stop_loss_price"] = new_sl
                        self.state.set_position(sym, pos)
                        sl_updated_pos_id = pending_sl_pos_id

            exit_reason: Optional[str] = decision.reason if decision.should_exit else None
            grid_partial_plan: Optional[tuple[GridTpDecision, Decimal]] = None

            if (
                exit_reason is None
                and getattr(self.config.risk, "grid_tp_enabled", True)
                and time.monotonic() >= self._exit_backoff.get(sym, (0, 0.0))[1]
            ):
                grid_dec, grid_qty, promoted_reason = self._evaluate_grid_tp_candidate(
                    sym, pos, mid_dec, entry_dec
                )
                if promoted_reason is not None:
                    exit_reason = promoted_reason
                elif grid_dec is not None and grid_qty > _ZERO:
                    grid_partial_plan = (grid_dec, grid_qty)

            if exit_reason is not None and time.monotonic() < self._exit_backoff.get(sym, (0, 0.0))[1]:
                exit_reason = None

            defer_sl_persist = False
            if new_sl is not None and exchange_sl_enabled:
                if exit_reason is not None or grid_partial_plan is not None:
                    pos["stop_loss_price"] = new_sl
                    self.state.set_position(sym, pos)
                    sl_updated_pos_id = pending_sl_pos_id
                else:
                    defer_sl_persist = True

            is_dust_exit = False
            dust_pos_id: Optional[int] = None
            dust_raw_qty = _ZERO
            if exit_reason is None:
                pos_id = int(pos["id"]) if pos.get("id") is not None else None
                sell_qty = _ZERO
                if grid_partial_plan is not None:
                    self._in_flight_symbols.add(sym)
            else:
                grid_partial_plan = None
                raw_qty = Decimal(str(pos["quantity"]))
                try:
                    sell_qty = self._round_qty(sym, raw_qty, order_type="MARKET")
                    valid_exit, _exit_reason = self.filters.is_valid_order(
                        sym, mid_dec, sell_qty, order_type="MARKET"
                    )
                    is_valid_exit = sell_qty > _ZERO and valid_exit
                except KeyError:
                    sell_qty = raw_qty
                    is_valid_exit = sell_qty > _ZERO

                if not is_valid_exit:
                    is_dust_exit = True
                    dust_pos_id = int(pos["id"]) if pos.get("id") is not None else None
                    dust_raw_qty = raw_qty
                    self._in_flight_symbols.add(sym)
                else:
                    pos_id = int(pos["id"]) if pos.get("id") is not None else None
                    self._in_flight_symbols.add(sym)

        added_in_flight = grid_partial_plan is not None or exit_reason is not None or is_dust_exit
        try:
            if is_dust_exit:
                self._close_dust_position(
                    sym,
                    pos,
                    dust_pos_id,
                    dust_raw_qty,
                    sell_qty,
                    mid_dec,
                    context_reason=exit_reason,
                )
                return None

            if hwm_updated_pos_id is not None and new_hwm is not None:
                try:
                    self.db.update_position(hwm_updated_pos_id, high_water_mark=new_hwm)
                except Exception as db_exc:
                    logger.warning("Failed to persist HWM update for %s: %s", sym, db_exc)
            if sl_updated_pos_id is not None and new_sl is not None:
                try:
                    self.db.update_position(sl_updated_pos_id, stop_loss_price=new_sl)
                except Exception as db_exc:
                    logger.warning("Failed to persist SL update for %s: %s", sym, db_exc)

            if grid_partial_plan is not None:
                g_dec, g_qty = grid_partial_plan
                try:
                    result = self._execute_grid_partial_tp(
                        sym, pos, g_dec, g_qty, mid_dec, entry_dec, pos_id
                    )
                    self._record_exit_outcome(sym, result is not None)
                    return result
                except Exception as exc:
                    logger.error("Grid partial TP failed for %s: %s", sym, exc)
                    self._record_exit_outcome(sym, False)
                    return None

            if exit_reason is None:
                if defer_sl_persist and new_sl is not None:
                    try:
                        amend_outcome = self._amend_protective_stop(
                            sym,
                            new_sl,
                            old_sl=float(sl_dec),
                            ref_price=float(eval_price),
                        )
                        if amend_outcome in ("amended", "placed"):
                            if pending_sl_pos_id is not None:
                                try:
                                    self.db.update_position(
                                        pending_sl_pos_id, stop_loss_price=new_sl
                                    )
                                except Exception as db_exc:
                                    logger.warning(
                                        "Failed to persist SL update for %s: %s", sym, db_exc
                                    )
                            with self._lock:
                                cur_pos = self.state.get_position(sym)
                                if cur_pos is not None and (
                                    pending_sl_pos_id is None
                                    or cur_pos.get("id") == pending_sl_pos_id
                                ):
                                    cur_pos["stop_loss_price"] = new_sl
                                    self.state.set_position(sym, cur_pos)
                    except Exception as exc:
                        logger.error("Protective stop amend failed for %s: %s", sym, exc)
                return None

            try:
                result = self._exit_position(sym, pos, sell_qty, exit_reason, mid_dec, entry_dec, pos_id)
                self._record_exit_outcome(sym, result is not None)
                return result
            except Exception as exc:
                logger.error("Exit failed for %s (%s); re-arming position: %s", sym, exit_reason, exc)
                self._record_exit_outcome(sym, False)
                return None
        finally:
            if added_in_flight:
                with self._lock:
                    self._in_flight_symbols.discard(sym)

    def _create_position_record(self, **kwargs: Any) -> int:
        # Binds the trade to the strategy that opened it; the readiness soak gate counts only matches.
        try:
            kwargs["strategy_hash"] = strategy_fingerprint(self.config)
        except Exception as exc:
            logger.warning("Cannot fingerprint strategy; trade will not count towards shadow soak: %s", exc)
        try:
            return int(self.db.create_position(**kwargs))
        except TypeError:
            if "initial_stop_loss_price" in kwargs:
                no_init_sl = {k: v for k, v in kwargs.items() if k != "initial_stop_loss_price"}
                try:
                    return int(self.db.create_position(**no_init_sl))
                except TypeError:
                    pass
            legacy = {
                k: v
                for k, v in kwargs.items()
                if k
                not in (
                    "trade_group_id",
                    "initial_quantity",
                    "executed_grid_steps_json",
                    "is_partial_leg",
                    "strategy_id",
                    "regime_tag",
                    "entry_slippage_bps",
                    "signal_to_fill_ms",
                    "initial_stop_loss_price",
                    "strategy_hash",
                )
            }
            return int(self.db.create_position(**legacy))

    def _evaluate_pending_smart_cancel(
        self,
        sym: str,
        entry: dict[str, Any],
        ref_price: Decimal,
        now_ts: float,
    ) -> Optional[str]:
        if not getattr(self.config.risk, "pending_smart_cancel_enabled", True):
            return None
        candles: Any = None
        if hasattr(self.state, "get_candles_ref"):
            ref = self.state.get_candles_ref(sym)
            if isinstance(ref, tuple) and len(ref) == 2:
                candles = ref[1]
        if not candles and hasattr(self.state, "get_candles"):
            candles = self.state.get_candles(sym)
        if not candles or len(candles) < 3:
            return None

        created_at = float(entry.get("created_at", entry.get("placed_at", now_ts)))
        max_bars = int(getattr(self.config.risk, "pending_max_bars_ttl", 6) or 0)
        closed_candles = [c for c in (candles[:-1] if len(candles) > 1 else []) if isinstance(c, dict)]
        if max_bars > 0 and closed_candles:
            bars_after = 0
            for c in closed_candles:
                raw_t = c.get("open_time", c.get("time"))
                if raw_t is None:
                    continue
                ts_sec = float(raw_t) / 1000.0 if float(raw_t) > 1e12 else float(raw_t)
                if ts_sec > created_at:
                    bars_after += 1
            if bars_after >= max_bars:
                return "smart_cancel_expired_bars"

        max_atr_mult = _to_decimal(getattr(self.config.risk, "pending_max_runaway_atr", 1.8) or 0)
        raw_atr_p = getattr(getattr(self.config, "strategy", None), "atr_period", 14)
        atr_period = (
            max(2, int(raw_atr_p))
            if isinstance(raw_atr_p, (int, float)) and not isinstance(raw_atr_p, bool)
            else 14
        )
        if max_atr_mult > _ZERO and len(closed_candles) > atr_period:
            from strategy.indicators import atr as _calc_atr

            highs = [_to_decimal(c.get("high")) for c in closed_candles]
            lows = [_to_decimal(c.get("low")) for c in closed_candles]
            closes_dec = [_to_decimal(c.get("close")) for c in closed_candles]
            atrs = _calc_atr(highs, lows, closes_dec, period=atr_period)
            atr_val = atrs[-1] if atrs else _ZERO
            limit_px = _to_decimal(entry.get("limit_price"))
            if atr_val > _ZERO and limit_px > _ZERO and ref_price > (limit_px + max_atr_mult * atr_val):
                return "smart_cancel_price_runaway"

        if len(closed_candles) >= 9:
            from strategy.indicators import ema as _calc_ema

            closes_dec = [_to_decimal(c.get("close")) for c in closed_candles]
            emas = _calc_ema(closes_dec, period=9)
            if emas:
                ema9 = emas[-1]
                last_bar = closed_candles[-1]
                last_open = _to_decimal(last_bar.get("open"))
                last_close = _to_decimal(last_bar.get("close"))
                if (
                    last_open > _ZERO
                    and last_close < ema9
                    and ((last_open - last_close) / last_open) >= Decimal("0.003")
                ):
                    return "smart_cancel_signal_reversed"

        curr_rsi, prev_rsi = self._extract_candle_rsi(
            candles,
            period=max(2, int(getattr(getattr(self.config, "strategy", None), "rsi_period", 14) or 14)),
        )
        if curr_rsi is not None and prev_rsi is not None and prev_rsi >= Decimal("75") and curr_rsi < prev_rsi:
            return "smart_cancel_momentum_exhaustion"
        return None

    def _evaluate_grid_tp_candidate(
        self,
        sym: str,
        pos: dict[str, Any],
        mid_dec: Decimal,
        entry_dec: Decimal,
    ) -> tuple[Optional[GridTpDecision], Decimal, Optional[str]]:
        raw_steps = getattr(self.config.risk, "grid_tp_steps", []) or []
        steps: list[GridTpStep] = []
        for s in raw_steps:
            if isinstance(s, dict):
                t = _to_decimal(s.get("target_pct"))
                sh = _to_decimal(s.get("sell_share_pct"))
                if t > _ZERO and sh > _ZERO:
                    steps.append(GridTpStep(target_pct=t, sell_share_pct=sh))
        if not steps:
            return None, _ZERO, None

        try:
            done_steps = json.loads(str(pos.get("executed_grid_steps_json") or "[]"))
            if not isinstance(done_steps, list):
                done_steps = []
        except Exception:
            done_steps = []

        rem_qty = _to_decimal(pos.get("quantity"))
        init_qty = _to_decimal(pos.get("initial_quantity"), default=rem_qty)
        if init_qty <= _ZERO:
            init_qty = rem_qty

        flt = self.filters.get_filters(sym)
        raw_min = getattr(flt, "min_notional", None) if flt is not None else None
        min_notional = (
            raw_min
            if isinstance(raw_min, Decimal) and raw_min > _ZERO
            else Decimal("5.0")
        )
        fee_pct = _to_decimal(getattr(self.config.risk, "estimated_fee_rate_pct", 0.1), Decimal("0.1"))

        g_dec = evaluate_grid_take_profit(
            entry_price=entry_dec,
            current_price=mid_dec,
            initial_qty=init_qty,
            remaining_qty=rem_qty,
            steps=steps,
            executed_steps=done_steps,
            min_notional=min_notional,
            fee_rate_pct=fee_pct,
        )
        if not g_dec.should_sell:
            return None, _ZERO, None
        if g_dec.is_final_exit:
            return None, _ZERO, g_dec.reason

        try:
            sell_qty = self._round_qty(sym, g_dec.sell_qty, order_type="MARKET")
            valid_sell, _ = self.filters.is_valid_order(sym, mid_dec, sell_qty, order_type="MARKET")
            rem_after = self.filters.round_qty(sym, max(_ZERO, rem_qty - sell_qty))
            rem_valid, _ = self.filters.is_valid_order(sym, mid_dec, rem_after)
        except KeyError:
            sell_qty = g_dec.sell_qty
            valid_sell = sell_qty > _ZERO
            rem_after = rem_qty - sell_qty
            rem_valid = rem_after > _ZERO

        if not valid_sell or not rem_valid or rem_after <= _ZERO or sell_qty >= rem_qty:
            return None, _ZERO, f"grid_tp_{g_dec.step_index + 1}_final"
        return g_dec, sell_qty, None

    def _close_dust_position(
        self,
        sym: str,
        pos: dict[str, Any],
        pos_id: Optional[int],
        raw_qty: Decimal,
        sell_qty: Decimal,
        mid_dec: Decimal,
        context_reason: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        protective_oid = (
            int(pos["protective_order_id"])
            if pos.get("protective_order_id") is not None
            else None
        )
        self._cancel_tracked_orders_for_symbol(sym, exclude_order_id=protective_oid)
        if protective_oid is not None:
            prot_resp: Optional[dict[str, Any]] = None
            try:
                cancel_res = self.rest_client.cancel_order(sym, protective_oid)
                if isinstance(cancel_res, dict):
                    prot_resp = cancel_res
            except Exception as cancel_exc:
                if classify_binance_error(cancel_exc).code == -2011:
                    try:
                        probed = self._probe_order_status(sym, protective_oid)
                        if isinstance(probed, dict):
                            prot_resp = probed
                    except Exception as probe_exc:
                        logger.warning(
                            "Failed to probe protective order %s after -2011 during dust close for %s: %s",
                            protective_oid,
                            sym,
                            probe_exc,
                        )
                else:
                    logger.warning(
                        "Failed to cancel protective order %s during dust close for %s: %s",
                        protective_oid,
                        sym,
                        cancel_exc,
                    )
            if isinstance(prot_resp, dict):
                prot_st = str(prot_resp.get("status", "")).upper()
                prot_exec = _to_decimal(prot_resp.get("executedQty"))
                if prot_st == "FILLED" or prot_exec > _ZERO:
                    with self._lock:
                        self._tracked_orders.pop(protective_oid, None)
                        self.state.remove_order(protective_oid)
                    entry_dec = _to_decimal(pos.get("entry_price"), default=mid_dec)
                    fills_p = list(prot_resp.get("fills") or [])
                    if not fills_p and callable(getattr(self.rest_client, "get_my_trades", None)):
                        try:
                            my_trades = self.rest_client.get_my_trades(sym, order_id=protective_oid)
                            if isinstance(my_trades, (list, tuple)):
                                prot_px_est = _compute_avg_fill_price(prot_resp, mid_dec)
                                fills_p = [
                                    {
                                        "price": t.get("price", str(prot_px_est)),
                                        "qty": t.get("qty", str(prot_exec)),
                                        "commission": t.get("commission", "0"),
                                        "commissionAsset": t.get("commissionAsset", ""),
                                        "isMaker": t.get("isMaker"),
                                    }
                                    for t in my_trades
                                    if isinstance(t, dict)
                                ]
                        except Exception as tr_exc:
                            logger.warning(
                                "Failed fetching myTrades for protective stop %s/%s during dust close: %s",
                                sym,
                                protective_oid,
                                tr_exc,
                            )
                    enriched_prot = {
                        **prot_resp,
                        "orderId": prot_resp.get("orderId", protective_oid),
                        "type": str(prot_resp.get("type") or "STOP_LOSS_LIMIT").upper(),
                        "fills": fills_p,
                    }
                    if prot_st == "FILLED" and prot_exec <= _ZERO and raw_qty > _ZERO:
                        enriched_prot["executedQty"] = self.filters.format_decimal(raw_qty)
                    settled = self._finalize_exit_order_fill(
                        sym,
                        pos,
                        enriched_prot,
                        raw_qty if raw_qty > _ZERO else prot_exec,
                        "protective_stop",
                        mid_dec,
                        entry_dec,
                        pos_id,
                    )
                    if settled is not None and not settled.get("partial"):
                        return settled
                    if settled is not None and settled.get("partial"):
                        cur_pos = self.state.get_position(sym)
                        if cur_pos is None:
                            return settled
                        pos = cur_pos
                        raw_qty = _to_decimal(pos.get("quantity"))
            with self._lock:
                self._tracked_orders.pop(protective_oid, None)
                self.state.remove_order(protective_oid)
        logger.warning(
            "Position %s (%s) is dust (raw_qty=%s, sell_qty=%s, mid=%s); marking CLOSED_DUST without market_sell",
            sym,
            context_reason,
            raw_qty,
            sell_qty,
            mid_dec,
        )
        if pos_id is not None:
            self.db.close_position(
                pos_id,
                realized_pnl=0.0,
                status="CLOSED_DUST",
                exit_reason="dust",
            )
        with self._lock:
            self.state.remove_position(sym)
            self._clear_hwm_tracking(pos, sym=sym)
            self._flush_pending_partial_pnl(sym)
        self._notify(
            f"dust_close:{sym}",
            f"Closed dust {sym}",
            f"Position qty={raw_qty} below exchange minimums; marked CLOSED_DUST",
        )
        return None

    def _record_partial_leg_db(
        self,
        *,
        position_id: Optional[int],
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
    ) -> None:
        if position_id is None:
            return
        pos_id_int = int(position_id)
        try:
            if hasattr(self.db, "record_grid_partial_leg"):
                partial_kw: dict[str, Any] = {
                    "position_id": pos_id_int,
                    "symbol": symbol,
                    "entry_price": entry_price,
                    "sold_qty": sold_qty,
                    "remaining_qty": remaining_qty,
                    "remaining_entry_fee_usdt": remaining_entry_fee_usdt,
                    "realized_pnl": realized_pnl,
                    "fee_usdt": fee_usdt,
                    "exit_reason": exit_reason,
                    "trade_group_id": trade_group_id,
                    "executed_grid_steps_json": executed_grid_steps_json,
                    "high_water_mark": high_water_mark,
                    "stop_loss_price": stop_loss_price,
                    "take_profit_price": take_profit_price,
                    "exit_slippage_bps": exit_slippage_bps,
                    "strategy_id": strategy_id,
                    "clear_protective_order_id": clear_protective_order_id,
                }
                stripped_clear = False
                try:
                    self.db.record_grid_partial_leg(**partial_kw)
                except TypeError:
                    if "clear_protective_order_id" in partial_kw:
                        partial_kw.pop("clear_protective_order_id", None)
                        stripped_clear = True
                    try:
                        self.db.record_grid_partial_leg(**partial_kw)
                    except TypeError:
                        partial_kw.pop("exit_slippage_bps", None)
                        partial_kw.pop("strategy_id", None)
                        self.db.record_grid_partial_leg(**partial_kw)
                if stripped_clear and clear_protective_order_id:
                    self.db.update_position(pos_id_int, protective_order_id=None)
            else:
                upd_kw: dict[str, Any] = {
                    "quantity": remaining_qty,
                    "entry_fee_usdt": remaining_entry_fee_usdt,
                    "trade_group_id": trade_group_id,
                }
                if clear_protective_order_id:
                    upd_kw["protective_order_id"] = None
                self.db.update_position(pos_id_int, **upd_kw)
        except Exception:
            logger.warning(
                "persist partial leg DB update failed for %s (pos_id=%s)",
                symbol,
                pos_id_int,
                exc_info=True,
            )

    def _audit_protective_partial_order(
        self,
        sym: str,
        pos: dict[str, Any],
        prot_order: Optional[dict[str, Any]],
        protective_oid: Optional[int],
        exec_qty: Decimal,
        fallback_mid: Decimal,
    ) -> tuple[Decimal, Optional[float]]:
        oid = (prot_order or {}).get("orderId") or protective_oid or pos.get("protective_order_id")
        exit_px = (
            _compute_avg_fill_price(prot_order, fallback_mid)
            if isinstance(prot_order, dict)
            else fallback_mid
        )
        if oid is None or exec_qty <= _ZERO:
            return exit_px, None
        otype = str((prot_order or {}).get("type") or "STOP_LOSS_LIMIT").upper()
        status = str((prot_order or {}).get("status") or "PARTIALLY_FILLED").upper()
        orig_qty = _to_decimal(
            (prot_order or {}).get("origQty"),
            default=_to_decimal(pos.get("quantity"), default=exec_qty),
        )
        cum_quote = _to_decimal((prot_order or {}).get("cummulativeQuoteQty"))
        fills = (prot_order or {}).get("fills") or []
        fill_ms = int(
            (prot_order or {}).get("updateTime")
            or (prot_order or {}).get("transactTime")
            or (prot_order or {}).get("time")
            or int(time.time() * 1000)
        )
        prot_sl_ref = _to_decimal(pos.get("stop_loss_price"))
        tca = self._compute_tca_fields(
            sym,
            "SELL",
            otype,
            exit_px,
            exec_qty,
            fills=fills,
            arrival_mid_price=prot_sl_ref if prot_sl_ref > _ZERO else fallback_mid,
            fill_ts_ms=fill_ms,
            strategy_id=pos.get("strategy_id"),
        )
        try:
            self._upsert_trade_audit(
                order_id=str(oid),
                symbol=sym,
                side="SELL",
                order_type=otype,
                price=float(exit_px),
                quantity=float(orig_qty),
                executed_qty=float(exec_qty),
                status=status,
                client_order_id=str((prot_order or {}).get("clientOrderId", "")),
                cummulative_quote_qty=float(cum_quote),
                **tca,
            )
        except Exception as audit_exc:
            logger.warning("Failed to audit protective partial order %s/%s: %s", sym, oid, audit_exc)
        return exit_px, tca.get("realized_slippage_bps")

    def _cancel_protective_stop_for_exit(
        self,
        sym: str,
        pos: dict[str, Any],
        sell_qty: Decimal,
        mid_dec: Decimal,
        entry_dec: Decimal,
        *,
        full_pos_qty: Optional[Decimal] = None,
    ) -> tuple[Optional[dict[str, Any]], Decimal, Decimal, Decimal, Decimal, bool, Optional[dict[str, Any]]]:
        """Cancel protective stop order if present, capturing any HTTP 200 or -2011 fills."""
        protective_oid = pos.get("protective_order_id")
        protective_oid_int = int(protective_oid) if protective_oid is not None else None
        if protective_oid_int is None:
            return None, sell_qty, _ZERO, _ZERO, _ZERO, False, None

        pos_target = full_pos_qty if (full_pos_qty is not None and full_pos_qty > _ZERO) else sell_qty
        order: Optional[dict[str, Any]] = None
        partial_prot_order: Optional[dict[str, Any]] = None
        probed_partial_pnl = _ZERO
        probed_partial_fee = _ZERO
        probed_partial_exec_qty = _ZERO
        was_canceled = False

        def _account_order_fill(resp_order: dict[str, Any]) -> None:
            nonlocal order, partial_prot_order, sell_qty, probed_partial_pnl, probed_partial_fee, probed_partial_exec_qty, was_canceled
            st = str(resp_order.get("status", "")).upper()
            exec_qty = _to_decimal(resp_order.get("executedQty"))
            if st == "FILLED" or (exec_qty > _ZERO and exec_qty >= pos_target):
                order = resp_order
                return
            if exec_qty > _ZERO:
                rem_pos = self.filters.round_qty(sym, max(_ZERO, pos_target - exec_qty))
                if rem_pos <= _ZERO:
                    order = resp_order
                else:
                    if full_pos_qty is not None and full_pos_qty > _ZERO:
                        sell_qty = min(
                            self._round_qty(sym, max(_ZERO, sell_qty - exec_qty), order_type="MARKET"),
                            self._round_qty(sym, rem_pos, order_type="MARKET"),
                        )
                    else:
                        sell_qty = self._round_qty(sym, rem_pos, order_type="MARKET")
                    partial_prot_order = resp_order
                    probed_partial_exec_qty = exec_qty
                    px = _compute_avg_fill_price(resp_order, mid_dec)
                    fills_p = resp_order.get("fills") or []
                    _b, q_asset = self._get_symbol_assets(sym)
                    probed_partial_pnl, probed_partial_fee = self._compute_net_realized_pnl(
                        entry_price=entry_dec,
                        exit_price=px,
                        executed_qty=exec_qty,
                        entry_fee_usdt=_ZERO,
                        exit_fills=fills_p,
                        quote_asset=q_asset,
                        symbol=sym,
                    )
                    was_canceled = True
            else:
                was_canceled = True

        try:
            cancel_resp = self.rest_client.cancel_order(sym, protective_oid_int)
            if isinstance(cancel_resp, dict):
                _account_order_fill(cancel_resp)
            else:
                was_canceled = True
        except Exception as cancel_exc:
            if classify_binance_error(cancel_exc).code == -2011:
                try:
                    probed = self.rest_client.get_order(sym, order_id=protective_oid_int)
                    if isinstance(probed, dict):
                        _account_order_fill(probed)
                except Exception as probe_exc:
                    logger.warning("Probe protective stop %s after -2011 failed for %s: %s", protective_oid_int, sym, probe_exc)
            else:
                logger.warning("Failed to cancel protective order %s for %s: %s", protective_oid_int, sym, cancel_exc)
        with self._lock:
            self._tracked_orders.pop(protective_oid_int, None)
            self.state.remove_order(protective_oid_int)
            if was_canceled or order is not None:
                pos["protective_order_id"] = None
        return order, sell_qty, probed_partial_pnl, probed_partial_fee, probed_partial_exec_qty, was_canceled, partial_prot_order

    def _clear_protective_order_id(
        self, sym: str, pos: dict[str, Any], pos_id: Optional[int]
    ) -> None:
        """Clear stale protective_order_id in memory, state, and DB after cancel/abort."""
        pos["protective_order_id"] = None
        if pos_id is not None:
            try:
                self.db.update_position(int(pos_id), protective_order_id=None)
            except Exception:
                logger.warning("clear protective_order_id failed for position %s", pos_id, exc_info=True)
        with self._lock:
            cur = self.state.get_position(sym)
            if cur is not None:
                cur["protective_order_id"] = None
                self.state.set_position(sym, cur)

    def _apply_protective_partial_fill(
        self,
        sym: str,
        pos: dict[str, Any],
        pos_id: Optional[int],
        pos_qty_before: Decimal,
        prot_partial_qty: Decimal,
        probed_pnl: Decimal,
        entry_dec: Decimal,
        mid_dec: Decimal,
        *,
        was_prot_canceled: bool,
        probed_fee: Decimal = _ZERO,
        prot_order: Optional[dict[str, Any]] = None,
        protective_oid: Optional[int] = None,
    ) -> dict[str, Any]:
        """Persist a partial fill from a canceled protective stop so qty and PnL stay accurate."""
        entry_fee_before = _to_decimal(pos.get("entry_fee_usdt"))
        prot_entry_fee = (
            (entry_fee_before * prot_partial_qty / pos_qty_before)
            if pos_qty_before > _ZERO
            else _ZERO
        )
        prot_net_pnl = probed_pnl - prot_entry_fee
        prot_total_fee = prot_entry_fee + max(_ZERO, probed_fee)
        try:
            rem_after_prot = self.filters.round_qty(sym, max(_ZERO, pos_qty_before - prot_partial_qty))
        except KeyError:
            rem_after_prot = max(_ZERO, pos_qty_before - prot_partial_qty)
        rem_fee_after_prot = max(_ZERO, entry_fee_before - prot_entry_fee)
        trade_group_id = str(
            pos.get("trade_group_id") or (f"pos_{pos_id}" if pos_id else f"grp_{uuid.uuid4().hex[:12]}")
        )
        steps_json = str(pos.get("executed_grid_steps_json") or "[]")
        exit_px, prot_slip = self._audit_protective_partial_order(
            sym, pos, prot_order, protective_oid, prot_partial_qty, mid_dec
        )
        self._record_partial_leg_db(
            position_id=pos_id,
            symbol=sym,
            entry_price=float(entry_dec),
            sold_qty=float(prot_partial_qty),
            remaining_qty=float(rem_after_prot),
            remaining_entry_fee_usdt=float(rem_fee_after_prot),
            realized_pnl=float(prot_net_pnl),
            fee_usdt=float(prot_total_fee),
            exit_reason="protective_stop_partial",
            trade_group_id=trade_group_id,
            executed_grid_steps_json=steps_json,
            high_water_mark=float(pos.get("high_water_mark", entry_dec)),
            stop_loss_price=float(pos.get("stop_loss_price", entry_dec)),
            take_profit_price=float(pos.get("take_profit_price", exit_px)),
            exit_slippage_bps=prot_slip,
            strategy_id=pos.get("strategy_id"),
            clear_protective_order_id=was_prot_canceled,
        )
        with self._lock:
            pos["quantity"] = float(rem_after_prot)
            pos["entry_fee_usdt"] = float(rem_fee_after_prot)
            pos["trade_group_id"] = trade_group_id
            if was_prot_canceled:
                pos["protective_order_id"] = None
            self.state.set_position(sym, pos)
            self.state.add_realized_pnl(float(prot_net_pnl))
            self._record_trade_result(
                sym,
                prot_net_pnl,
                is_partial=True,
                notional_usdt=float(entry_dec * prot_partial_qty),
            )
        return {
            "symbol": sym,
            "reason": "protective_stop_partial",
            "entry_price": float(entry_dec),
            "exit_price": float(exit_px),
            "quantity": float(prot_partial_qty),
            "realized_pnl": float(prot_net_pnl),
            "partial": True,
            "order": None,
        }

    def _rearm_protective_stop_after_abort(
        self, sym: str, pos: dict[str, Any], pos_id: Optional[int], ref_price: Decimal
    ) -> None:
        """Re-arm protective exchange stop when a soft/grid exit aborts after canceling old SL."""
        if not getattr(self.config.risk, "enable_exchange_stop_loss", False):
            self._clear_protective_order_id(sym, pos, pos_id)
            return
        try:
            sl_cur = _to_decimal(pos.get("stop_loss_price"))
            rem_qty = _to_decimal(pos.get("quantity"))
            if sl_cur <= _ZERO or rem_qty <= _ZERO:
                self._clear_protective_order_id(sym, pos, pos_id)
                return
            new_oid = self._place_protective_stop(sym, rem_qty, sl_cur, ref_price)
            pos["protective_order_id"] = new_oid
            if pos_id is not None:
                try:
                    self.db.update_position(int(pos_id), protective_order_id=new_oid)
                except Exception:
                    logger.warning("persist protective_order_id failed for position %s", pos_id, exc_info=True)
            with self._lock:
                cur = self.state.get_position(sym)
                if cur is not None:
                    cur["protective_order_id"] = new_oid
                    self.state.set_position(sym, cur)
            if new_oid is None:
                raise RuntimeError("stop_loss_limit_sell returned None")
        except Exception as exc:
            self._clear_protective_order_id(sym, pos, pos_id)
            logger.critical("CRITICAL: Failed to re-arm protective stop for %s after aborted exit: %s", sym, exc)
            self._notify(
                f"protective_stop_missing:{sym}",
                f"Unprotected position {sym}",
                f"Protective stop canceled during exit attempt and re-arm failed: {exc}",
                level="CRITICAL",
            )

    def _execute_grid_partial_tp(
        self,
        sym: str,
        pos: dict[str, Any],
        g_dec: GridTpDecision,
        sell_qty: Decimal,
        mid_dec: Decimal,
        entry_dec: Decimal,
        pos_id: Optional[int],
    ) -> Optional[dict[str, Any]]:
        pos_qty_before = _to_decimal(pos.get("quantity"))
        prot_oid_before = int(pos["protective_order_id"]) if pos.get("protective_order_id") is not None else None
        prot_order, sell_qty, probed_pnl, probed_fee, prot_partial_qty, was_prot_canceled, partial_prot_order = (
            self._cancel_protective_stop_for_exit(
                sym, pos, sell_qty, mid_dec, entry_dec, full_pos_qty=pos_qty_before
            )
        )
        if prot_order is not None:
            return self._finalize_exit_order_fill(
                sym,
                pos,
                prot_order,
                pos_qty_before if pos_qty_before > _ZERO else sell_qty,
                "protective_stop",
                mid_dec,
                entry_dec,
                pos_id,
            )
        if prot_partial_qty > _ZERO:
            partial_prot_res = self._apply_protective_partial_fill(
                sym,
                pos,
                pos_id,
                pos_qty_before,
                prot_partial_qty,
                probed_pnl,
                entry_dec,
                mid_dec,
                was_prot_canceled=was_prot_canceled,
                probed_fee=probed_fee,
                prot_order=partial_prot_order,
                protective_oid=prot_oid_before,
            )
            probed_pnl = _ZERO
            probed_fee = _ZERO
            if sell_qty <= _ZERO:
                if was_prot_canceled and _to_decimal(pos.get("quantity")) > _ZERO:
                    self._rearm_protective_stop_after_abort(sym, pos, pos_id, mid_dec)
                return partial_prot_res

        base_asset, quote_asset = self._get_symbol_assets(sym)
        free_base = self._get_free_balance(base_asset)
        if free_base is not None and free_base < sell_qty:
            sell_qty = self._round_qty(sym, free_base, order_type="MARKET")
        if sell_qty <= _ZERO:
            if was_prot_canceled:
                self._rearm_protective_stop_after_abort(sym, pos, pos_id, mid_dec)
            return None

        g_arr_mid, g_spread = self._current_depth_snapshot(sym)
        if g_arr_mid is None:
            g_arr_mid = mid_dec
        g_submit_ms = int(time.time() * 1000)
        try:
            order = self.ws_client.market_sell(sym, self.filters.format_decimal(sell_qty))
        except Exception:
            if was_prot_canceled:
                self._rearm_protective_stop_after_abort(sym, pos, pos_id, mid_dec)
            raise
        g_fill_ms = int(order.get("transactTime") or order.get("updateTime") or int(time.time() * 1000))
        exit_price = _compute_avg_fill_price(order, mid_dec)
        executed_qty = _to_decimal(order.get("executedQty"))
        order_id = str(order.get("orderId", ""))
        status = str(order.get("status", "FILLED")).upper()
        g_otype = str(order.get("type", "MARKET")).upper()
        g_fills = order.get("fills") or []
        g_tca = self._compute_tca_fields(
            sym,
            "SELL",
            g_otype,
            exit_price,
            executed_qty,
            fills=g_fills,
            arrival_mid_price=g_arr_mid,
            spread_bps=g_spread,
            signal_price=mid_dec,
            decision_ts_ms=g_submit_ms,
            submit_ts_ms=g_submit_ms,
            fill_ts_ms=g_fill_ms if executed_qty > _ZERO else None,
            strategy_id=pos.get("strategy_id"),
        )
        self._upsert_trade_audit(
            order_id=order_id,
            symbol=sym,
            side="SELL",
            order_type=g_otype,
            price=float(exit_price),
            quantity=float(sell_qty),
            executed_qty=float(executed_qty),
            status=status,
            client_order_id=str(order.get("clientOrderId", "")),
            cummulative_quote_qty=float(_to_decimal(order.get("cummulativeQuoteQty"))),
            **g_tca,
        )
        if status == "FILLED":
            self._record_sync_audit(order_id, g_tca)
        if executed_qty <= _ZERO:
            if was_prot_canceled:
                self._rearm_protective_stop_after_abort(sym, pos, pos_id, mid_dec)
            return None

        pos_qty_dec = _to_decimal(pos.get("quantity"))
        entry_fee_usdt = _to_decimal(pos.get("entry_fee_usdt"))
        part_entry_fee = (entry_fee_usdt * executed_qty / pos_qty_dec) if pos_qty_dec > _ZERO else _ZERO
        rem_entry_fee = max(_ZERO, entry_fee_usdt - part_entry_fee)
        part_pnl_dec, part_total_fee = self._compute_net_realized_pnl(
            entry_price=entry_dec,
            exit_price=exit_price,
            executed_qty=executed_qty,
            entry_fee_usdt=part_entry_fee,
            exit_fills=order.get("fills") or [],
            quote_asset=quote_asset,
            symbol=sym,
        )
        part_pnl_dec += probed_pnl
        part_total_fee += probed_fee
        part_pnl_f = float(part_pnl_dec)
        remaining = self.filters.round_qty(sym, max(_ZERO, pos_qty_dec - executed_qty))

        try:
            done_steps = json.loads(str(pos.get("executed_grid_steps_json") or "[]"))
            if not isinstance(done_steps, list):
                done_steps = []
        except Exception:
            done_steps = []
        if g_dec.step_index not in done_steps:
            done_steps.append(g_dec.step_index)
        steps_json = json.dumps(done_steps)
        trade_group_id = str(pos.get("trade_group_id") or (f"pos_{pos_id}" if pos_id else f"grp_{uuid.uuid4().hex[:12]}"))

        try:
            rem_valid = remaining > _ZERO and self.filters.is_valid_order(sym, exit_price, remaining)[0]
        except KeyError:
            rem_valid = remaining > _ZERO

        if not rem_valid or remaining <= _ZERO:
            final_reason = f"{g_dec.reason}_final"
            final_pnl_dec, final_total_fee = self._compute_net_realized_pnl(
                entry_price=entry_dec,
                exit_price=exit_price,
                executed_qty=executed_qty,
                entry_fee_usdt=entry_fee_usdt,
                exit_fills=order.get("fills") or [],
                quote_asset=quote_asset,
                symbol=sym,
            )
            final_pnl_dec += probed_pnl
            final_total_fee += probed_fee
            unsold_dust_qty = max(_ZERO, pos_qty_dec - executed_qty)
            if unsold_dust_qty > _ZERO and entry_dec > _ZERO:
                final_pnl_dec -= unsold_dust_qty * entry_dec
            final_pnl_f = float(final_pnl_dec)
            if pos_id is not None:
                self._close_position_record(
                    pos_id,
                    realized_pnl=final_pnl_f,
                    status="CLOSED",
                    fee_usdt=float(final_total_fee),
                    exit_reason=final_reason,
                    exit_slippage_bps=g_tca.get("realized_slippage_bps"),
                )
            with self._lock:
                self.state.add_realized_pnl(final_pnl_f)
                self.state.remove_position(sym)
                self._clear_hwm_tracking(pos, sym=sym)
                self._record_trade_result(
                    sym,
                    final_pnl_dec,
                    notional_usdt=float(entry_dec * pos_qty_dec),
                )
            self._notify(
                f"trade_close:{sym}",
                f"Closed {sym}",
                f"PnL {final_pnl_f:+.4f} USDT ({final_reason})",
                level="INFO" if final_pnl_f >= 0 else "WARNING",
            )
            return {
                "symbol": sym,
                "reason": final_reason,
                "entry_price": float(entry_dec),
                "exit_price": float(exit_price),
                "quantity": float(executed_qty),
                "realized_pnl": final_pnl_f,
                "partial": False,
                "order": order,
            }

        self._record_partial_leg_db(
            position_id=pos_id,
            symbol=sym,
            entry_price=float(entry_dec),
            sold_qty=float(executed_qty),
            remaining_qty=float(remaining),
            remaining_entry_fee_usdt=float(rem_entry_fee),
            realized_pnl=part_pnl_f,
            fee_usdt=float(part_total_fee),
            exit_reason=g_dec.reason,
            trade_group_id=trade_group_id,
            executed_grid_steps_json=steps_json,
            high_water_mark=float(pos.get("high_water_mark", entry_dec)),
            stop_loss_price=float(pos.get("stop_loss_price", entry_dec)),
            take_profit_price=float(pos.get("take_profit_price", exit_price)),
            exit_slippage_bps=g_tca.get("realized_slippage_bps"),
            strategy_id=pos.get("strategy_id"),
            clear_protective_order_id=was_prot_canceled,
        )

        with self._lock:
            pos["quantity"] = float(remaining)
            pos["entry_fee_usdt"] = float(rem_entry_fee)
            pos["executed_grid_steps_json"] = steps_json
            pos["trade_group_id"] = trade_group_id
            self.state.set_position(sym, pos)
            self.state.add_realized_pnl(part_pnl_f)
            self._record_trade_result(
                sym,
                part_pnl_dec,
                is_partial=True,
                notional_usdt=float(entry_dec * executed_qty),
            )

        if self.config.risk.enable_exchange_stop_loss:
            try:
                sl_dec_cur = _to_decimal(pos.get("stop_loss_price"))
                new_prot_oid = self._place_protective_stop(sym, remaining, sl_dec_cur, exit_price)
                if new_prot_oid is not None:
                    pos["protective_order_id"] = new_prot_oid
                    if pos_id is not None:
                        self.db.update_position(pos_id, protective_order_id=new_prot_oid)
                    with self._lock:
                        self.state.set_position(sym, pos)
                elif was_prot_canceled:
                    self._clear_protective_order_id(sym, pos, pos_id)
            except Exception as exc:
                logger.warning("Failed to re-place protective SL after grid partial TP for %s: %s", sym, exc)
                if was_prot_canceled:
                    self._clear_protective_order_id(sym, pos, pos_id)
        elif was_prot_canceled:
            self._clear_protective_order_id(sym, pos, pos_id)

        self._notify(
            f"grid_tp:{sym}:{g_dec.step_index}",
            f"Grid TP #{g_dec.step_index + 1} {sym}",
            f"Partial +{part_pnl_f:.4f} USDT; {float(remaining)} remaining",
        )
        return {
            "symbol": sym,
            "reason": g_dec.reason,
            "entry_price": float(entry_dec),
            "exit_price": float(exit_price),
            "quantity": float(executed_qty),
            "realized_pnl": part_pnl_f,
            "partial": True,
            "order": order,
        }

    def _finalize_exit_order_fill(
        self,
        sym: str,
        pos: dict[str, Any],
        order: dict[str, Any],
        sell_qty: Decimal,
        exit_reason: str,
        mid_dec: Decimal,
        entry_dec: Decimal,
        pos_id: Optional[int],
        probed_partial_pnl: Decimal = _ZERO,
        probed_partial_fee: Decimal = _ZERO,
        probed_partial_qty: Decimal = _ZERO,
        submit_ts_ms: Optional[int] = None,
        arrival_mid_price: Optional[Decimal] = None,
        spread_bps: Optional[float] = None,
        partial_prot_order: Optional[dict[str, Any]] = None,
        protective_oid: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        _base_asset, quote_asset = self._get_symbol_assets(sym)
        exit_price = _compute_avg_fill_price(order, mid_dec)
        executed_qty = _to_decimal(order.get("executedQty"))
        order_id = str(order.get("orderId", ""))
        status = str(order.get("status", "FILLED")).upper()
        ex_otype = str(order.get("type", "MARKET")).upper()
        ex_fills = order.get("fills") or []
        if ex_otype.startswith("STOP_LOSS"):
            # The exchange protective stop filled before our software exit; don't mislabel it.
            exit_reason = "exchange_stop"
        ex_fill_ms = (
            int(order.get("transactTime") or order.get("updateTime") or int(time.time() * 1000))
            if executed_qty > _ZERO
            else None
        )
        ex_tca = self._compute_tca_fields(
            sym,
            "SELL",
            ex_otype,
            exit_price,
            executed_qty,
            fills=ex_fills,
            arrival_mid_price=arrival_mid_price or mid_dec,
            spread_bps=spread_bps,
            signal_price=mid_dec,
            decision_ts_ms=submit_ts_ms,
            submit_ts_ms=submit_ts_ms,
            fill_ts_ms=ex_fill_ms,
            strategy_id=pos.get("strategy_id"),
        )

        self._upsert_trade_audit(
            order_id=order_id,
            symbol=sym,
            side="SELL",
            order_type=ex_otype,
            price=float(exit_price),
            quantity=float(sell_qty),
            executed_qty=float(executed_qty),
            status=status,
            client_order_id=str(order.get("clientOrderId", "")),
            cummulative_quote_qty=float(_to_decimal(order.get("cummulativeQuoteQty"))),
            **ex_tca,
        )
        if status == "FILLED":
            self._record_sync_audit(order_id, ex_tca)

        if executed_qty <= _ZERO:
            logger.warning(
                "Market sell for %s (%s) returned executedQty=0 (status=%s, orderId=%s); keeping position open",
                sym,
                exit_reason,
                status,
                order_id,
            )
            return None

        if probed_partial_qty > _ZERO:
            self._audit_protective_partial_order(
                sym, pos, partial_prot_order, protective_oid, probed_partial_qty, mid_dec
            )

        entry_fee_usdt = Decimal(str(pos.get("entry_fee_usdt", "0") or "0"))
        exit_fills = order.get("fills") or []
        pos_qty_dec = Decimal(str(pos["quantity"]))
        if executed_qty < sell_qty:
            remaining = self.filters.round_qty(sym, max(_ZERO, sell_qty - executed_qty))
            try:
                rem_valid = remaining > _ZERO and self.filters.is_valid_order(sym, exit_price, remaining)[0]
            except KeyError:
                rem_valid = remaining > _ZERO
            if rem_valid and pos_qty_dec > _ZERO:
                sold_total = min(pos_qty_dec, executed_qty + max(_ZERO, probed_partial_qty))
                part_fee = entry_fee_usdt * sold_total / pos_qty_dec
                part_pnl, part_total_fee = self._compute_net_realized_pnl(
                    entry_price=entry_dec,
                    exit_price=exit_price,
                    executed_qty=executed_qty,
                    entry_fee_usdt=part_fee,
                    exit_fills=exit_fills,
                    quote_asset=quote_asset,
                    symbol=sym,
                )
                part_pnl += probed_partial_pnl
                part_total_fee += probed_partial_fee
                part_pnl_f = float(part_pnl)
                rem_fee = max(_ZERO, entry_fee_usdt - part_fee)
                trade_group_id = str(
                    pos.get("trade_group_id")
                    or (f"pos_{pos_id}" if pos_id else f"grp_{uuid.uuid4().hex[:12]}")
                )
                steps_json = str(pos.get("executed_grid_steps_json") or "[]")
                self._record_partial_leg_db(
                    position_id=pos_id,
                    symbol=sym,
                    entry_price=float(entry_dec),
                    sold_qty=float(sold_total),
                    remaining_qty=float(remaining),
                    remaining_entry_fee_usdt=float(rem_fee),
                    realized_pnl=part_pnl_f,
                    fee_usdt=float(part_total_fee),
                    exit_reason=exit_reason,
                    trade_group_id=trade_group_id,
                    executed_grid_steps_json=steps_json,
                    high_water_mark=float(pos.get("high_water_mark", entry_dec)),
                    stop_loss_price=float(pos.get("stop_loss_price", entry_dec)),
                    take_profit_price=float(pos.get("take_profit_price", exit_price)),
                    exit_slippage_bps=ex_tca.get("realized_slippage_bps"),
                    strategy_id=pos.get("strategy_id"),
                    clear_protective_order_id=(pos.get("protective_order_id") is None),
                )
                with self._lock:
                    pos["quantity"] = float(remaining)
                    pos["entry_fee_usdt"] = float(rem_fee)
                    pos["trade_group_id"] = trade_group_id
                    self.state.set_position(sym, pos)
                    self.state.add_realized_pnl(part_pnl_f)
                    self._record_trade_result(
                        sym,
                        part_pnl,
                        is_partial=True,
                        notional_usdt=float(entry_dec * sold_total),
                    )
                if getattr(self.config.risk, "enable_exchange_stop_loss", False) and pos.get("protective_order_id") is None:
                    self._rearm_protective_stop_after_abort(
                        sym, pos, pos_id, exit_price if exit_price > _ZERO else mid_dec
                    )
                logger.warning("Partial exit for %s: sold %s, %s remains open", sym, executed_qty, remaining)
                return {
                    "symbol": sym,
                    "reason": exit_reason,
                    "entry_price": float(entry_dec),
                    "exit_price": float(exit_price),
                    "quantity": float(executed_qty),
                    "realized_pnl": part_pnl_f,
                    "partial": True,
                    "order": order,
                }
        net_pnl_dec, total_fee_dec = self._compute_net_realized_pnl(
            entry_price=entry_dec,
            exit_price=exit_price,
            executed_qty=executed_qty,
            entry_fee_usdt=entry_fee_usdt,
            exit_fills=exit_fills,
            quote_asset=quote_asset,
            symbol=sym,
        )
        net_pnl_dec += probed_partial_pnl
        total_fee_dec += probed_partial_fee
        realized_pnl = float(net_pnl_dec)
        if pos_id is not None:
            self._close_position_record(
                pos_id,
                realized_pnl=realized_pnl,
                status="CLOSED",
                fee_usdt=float(total_fee_dec),
                exit_reason=exit_reason,
                exit_slippage_bps=ex_tca.get("realized_slippage_bps"),
            )

        with self._lock:
            self.state.add_realized_pnl(realized_pnl)
            self.state.remove_position(sym)
            self._clear_hwm_tracking(pos, sym=sym)
            self._insufficient_balance_until.pop(quote_asset, None)
            self._record_trade_result(
                sym,
                Decimal(str(realized_pnl)),
                notional_usdt=float(entry_dec * (executed_qty + max(_ZERO, probed_partial_qty))),
            )

        self._notify(
            f"trade_close:{sym}",
            f"Closed {sym}",
            f"PnL {realized_pnl:+.4f} USDT ({exit_reason})",
            level="INFO" if realized_pnl >= 0 else "WARNING",
        )

        logger.info(
            "Closed position %s via %s: qty=%s entry=%s exit=%s pnl=%.4f USDT",
            sym,
            exit_reason,
            self.filters.format_decimal(executed_qty),
            self.filters.format_decimal(entry_dec),
            self.filters.format_decimal(exit_price),
            realized_pnl,
        )
        return {
            "symbol": sym,
            "reason": exit_reason,
            "entry_price": float(entry_dec),
            "exit_price": float(exit_price),
            "quantity": float(executed_qty),
            "realized_pnl": realized_pnl,
            "order": order,
        }

    def _exit_position(
        self,
        sym: str,
        pos: dict[str, Any],
        sell_qty: Decimal,
        exit_reason: str,
        mid_dec: Decimal,
        entry_dec: Decimal,
        pos_id: Optional[int],
    ) -> Optional[dict[str, Any]]:
        """Shared exit path (caller must hold the in-flight guard). Raises on failure."""
        prot_oid_before = int(pos["protective_order_id"]) if pos.get("protective_order_id") is not None else None
        self._cancel_tracked_orders_for_symbol(sym, exclude_order_id=prot_oid_before)
        pos_qty_before = _to_decimal(pos.get("quantity"))

        order, sell_qty, probed_partial_pnl, probed_partial_fee, probed_partial_qty, was_prot_canceled, partial_prot_order = (
            self._cancel_protective_stop_for_exit(sym, pos, sell_qty, mid_dec, entry_dec)
        )

        ex_arr_mid, ex_spread = self._current_depth_snapshot(sym)
        ex_submit_ms: Optional[int] = None
        if order is None:
            base_asset, _quote_asset = self._get_symbol_assets(sym)
            free_base = self._get_free_balance(base_asset)
            if free_base is not None and free_base < sell_qty:
                sell_qty = self._round_qty(sym, free_base, order_type="MARKET")
            if sell_qty <= _ZERO:
                logger.warning(
                    "Skipping market sell for %s (%s): free balance %s is 0 after rounding",
                    sym,
                    exit_reason,
                    free_base,
                )
                partial_prot_res: Optional[dict[str, Any]] = None
                if probed_partial_qty > _ZERO:
                    partial_prot_res = self._apply_protective_partial_fill(
                        sym,
                        pos,
                        pos_id,
                        pos_qty_before,
                        probed_partial_qty,
                        probed_partial_pnl,
                        entry_dec,
                        mid_dec,
                        was_prot_canceled=was_prot_canceled,
                        probed_fee=probed_partial_fee,
                        prot_order=partial_prot_order,
                        protective_oid=prot_oid_before,
                    )
                if was_prot_canceled:
                    self._rearm_protective_stop_after_abort(sym, pos, pos_id, mid_dec)
                return partial_prot_res
            try:
                ex_submit_ms = int(time.time() * 1000)
                order = self.ws_client.market_sell(sym, self.filters.format_decimal(sell_qty))
            except Exception:
                if probed_partial_qty > _ZERO:
                    self._apply_protective_partial_fill(
                        sym,
                        pos,
                        pos_id,
                        pos_qty_before,
                        probed_partial_qty,
                        probed_partial_pnl,
                        entry_dec,
                        mid_dec,
                        was_prot_canceled=was_prot_canceled,
                        probed_fee=probed_partial_fee,
                        prot_order=partial_prot_order,
                        protective_oid=prot_oid_before,
                    )
                if was_prot_canceled:
                    self._rearm_protective_stop_after_abort(sym, pos, pos_id, mid_dec)
                raise

        res = self._finalize_exit_order_fill(
            sym,
            pos,
            order,
            sell_qty,
            exit_reason,
            mid_dec,
            entry_dec,
            pos_id,
            probed_partial_pnl=probed_partial_pnl,
            probed_partial_fee=probed_partial_fee,
            probed_partial_qty=probed_partial_qty,
            submit_ts_ms=ex_submit_ms,
            arrival_mid_price=ex_arr_mid,
            spread_bps=ex_spread,
            partial_prot_order=partial_prot_order,
            protective_oid=prot_oid_before,
        )
        if res is None and probed_partial_qty > _ZERO:
            res = self._apply_protective_partial_fill(
                sym,
                pos,
                pos_id,
                pos_qty_before,
                probed_partial_qty,
                probed_partial_pnl,
                entry_dec,
                mid_dec,
                was_prot_canceled=was_prot_canceled,
                probed_fee=probed_partial_fee,
                prot_order=partial_prot_order,
                protective_oid=prot_oid_before,
            )
        if was_prot_canceled and (res is None or (isinstance(res, dict) and res.get("partial") and res.get("order") is None)):
            self._rearm_protective_stop_after_abort(sym, pos, pos_id, mid_dec)
        return res

    def _record_exit_outcome(self, sym: str, ok: bool) -> None:
        with self._lock:
            if ok:
                self._exit_backoff.pop(sym, None)
            else:
                n = self._exit_backoff.get(sym, (0, 0.0))[0] + 1
                self._exit_backoff[sym] = (n, time.monotonic() + min(30.0, 2.0 ** n))

    def _place_protective_stop(
        self, sym: str, qty: Decimal, stop_price: Decimal, ref_price: Decimal
    ) -> Optional[int]:
        stop_price_dec = self.filters.round_price(sym, stop_price)
        offset_pct = Decimal(str(self.config.risk.exchange_stop_limit_offset_pct))
        raw_limit = stop_price_dec * (Decimal("1") - offset_pct / Decimal("100"))
        limit_dec = self.filters.clamp_stop_limit_price(sym, ref_price, raw_limit)
        if limit_dec > stop_price_dec:
            limit_dec = stop_price_dec
        sell_qty = self.filters.round_qty(sym, qty)
        if stop_price_dec <= _ZERO or limit_dec <= _ZERO or sell_qty <= _ZERO:
            return None
        order = self.ws_client.stop_loss_limit_sell(
            sym,
            self.filters.format_decimal(sell_qty),
            self.filters.format_decimal(stop_price_dec),
            self.filters.format_decimal(limit_dec),
        )
        oid = order.get("orderId")
        if oid is None:
            return None
        oid_int = int(oid)
        tracked = {
            "orderId": oid_int,
            "order_id": oid_int,
            "symbol": sym,
            "side": str(order.get("side") or "SELL").upper(),
            "type": str(order.get("type") or "STOP_LOSS_LIMIT").upper(),
            "price": order.get("price") or self.filters.format_decimal(limit_dec),
            "stopPrice": order.get("stopPrice") or self.filters.format_decimal(stop_price_dec),
            "origQty": order.get("origQty") or self.filters.format_decimal(sell_qty),
            "executedQty": order.get("executedQty", "0"),
            "created_at": time.time(),
            "status": str(order.get("status") or "NEW").upper(),
        }
        with self._lock:
            self._tracked_orders[oid_int] = tracked
            self.state.upsert_order(oid_int, tracked)
        return oid_int

    def _finalize_protective_fill_locked(
        self, pos: dict[str, Any], symbol: str, order_data: dict[str, Any]
    ) -> None:
        """Close position and record realized PnL from a filled exchange STOP_LOSS_LIMIT order."""
        _base_asset, quote_asset = self._get_symbol_assets(symbol)
        # Support both WS executionReport (z/Z/p/n/N) and REST order query (executedQty/cummulativeQuoteQty/price/fills)
        qty = _to_decimal(order_data.get("z") if "z" in order_data else order_data.get("executedQty"))
        if qty <= _ZERO:
            qty = _to_decimal(pos.get("quantity"))
        cum_quote = _to_decimal(
            order_data.get("Z") if "Z" in order_data else order_data.get("cummulativeQuoteQty")
        )
        raw_px = _to_decimal(order_data.get("p") if "p" in order_data else order_data.get("price"))
        entry = _to_decimal(pos.get("entry_price"))
        exit_price = (cum_quote / qty) if qty > _ZERO and cum_quote > _ZERO else (raw_px if raw_px > _ZERO else entry)
        fills = order_data.get("fills") or []
        if not fills and order_data.get("N"):
            fills = [{"commission": str(order_data.get("n", "0")), "commissionAsset": str(order_data.get("N"))}]
        pnl, fee = self._compute_net_realized_pnl(
            entry,
            exit_price,
            qty,
            Decimal(str(pos.get("entry_fee_usdt", "0") or "0")),
            fills,
            quote_asset=quote_asset,
            symbol=symbol,
        )
        pnl_f = float(pnl)
        oid_raw = pos.get("protective_order_id") or order_data.get("i") or order_data.get("orderId")
        if oid_raw is not None:
            try:
                self._tracked_orders.pop(int(oid_raw), None)
                self.state.remove_order(int(oid_raw))
            except (TypeError, ValueError):
                pass
        if pos.get("id") is not None:
            prot_sl = _to_decimal(pos.get("stop_loss_price"))
            prot_slip: Optional[float] = None
            if prot_sl > _ZERO and exit_price > _ZERO:
                prot_slip = round(((float(prot_sl) - float(exit_price)) / float(prot_sl)) * 10000.0, 4)
            self._close_position_record(
                int(pos["id"]),
                realized_pnl=pnl_f,
                status="CLOSED",
                fee_usdt=float(fee),
                exit_reason="exchange_stop",
                exit_slippage_bps=prot_slip,
            )
        self.state.remove_position(symbol)
        self._clear_hwm_tracking(pos, sym=symbol)
        self._insufficient_balance_until.pop(quote_asset, None)
        self.state.add_realized_pnl(pnl_f)
        self._record_trade_result(
            symbol,
            Decimal(str(pnl_f)),
            notional_usdt=float(entry * qty),
        )
        logger.info("Closed position %s via exchange_stop: qty=%s exit=%s pnl=%.4f USDT", symbol, qty, exit_price, pnl_f)
        self._notify(
            f"trade_close:{symbol}",
            f"Closed {symbol}",
            f"PnL {pnl_f:+.4f} USDT (exchange_stop)",
            level="INFO" if pnl_f >= 0 else "WARNING",
        )

    def _get_market_ref_price(
        self,
        sym: str,
        pos: Optional[dict[str, Any]] = None,
        fallback: Optional[Decimal] = None,
    ) -> Decimal:
        depth = self.state.get_depth(sym) if hasattr(self.state, "get_depth") else None
        market_ref = _ZERO
        if isinstance(depth, dict):
            bb = _to_decimal(depth.get("best_bid"))
            mp = _to_decimal(depth.get("mid_price"))
            market_ref = bb if bb > _ZERO else mp
        if market_ref <= _ZERO and fallback is not None and fallback > _ZERO:
            market_ref = fallback
        if market_ref <= _ZERO and hasattr(self.state, "get_candles"):
            candles = self.state.get_candles(sym) or []
            if candles and isinstance(candles[-1], dict):
                market_ref = _to_decimal(candles[-1].get("close"))
        if market_ref <= _ZERO and pos is not None:
            market_ref = _to_decimal(pos.get("entry_price"))
        return market_ref

    def _resolve_dead_protective_order(
        self,
        sym: str,
        pos: dict[str, Any],
        old_oid: int,
        existing: Optional[dict[str, Any]] = None,
        probe_exc: Optional[Exception] = None,
    ) -> str:
        """Probe/inspect a missing or failed protective stop and resolve fill, partial, or clear."""
        if existing is None and probe_exc is None:
            try:
                existing = self._probe_order_status(sym, old_oid)
            except Exception as exc:
                probe_exc = exc

        if probe_exc is not None:
            err_code = classify_binance_error(probe_exc).code
            err_msg = str(probe_exc)
            if err_code in (-2011, -2013) or "Unknown order" in err_msg or "Order does not exist" in err_msg:
                with self._lock:
                    self._tracked_orders.pop(old_oid, None)
                    self.state.remove_order(old_oid)
                self._clear_protective_order_id(sym, pos, pos.get("id"))
                return "cleared"
            logger.warning("Probe protective stop %s for %s failed: %s", old_oid, sym, probe_exc)
            return "unknown"

        if not isinstance(existing, dict) or not existing.get("status"):
            return "unknown"

        st = str(existing.get("status", "")).upper()
        exec_qty = _to_decimal(existing.get("executedQty"))
        pos_qty = _to_decimal(pos.get("quantity"))
        entry_dec = _to_decimal(pos.get("entry_price"))
        try:
            rem_qty = self.filters.round_qty(sym, max(_ZERO, pos_qty - exec_qty))
        except KeyError:
            rem_qty = max(_ZERO, pos_qty - exec_qty)

        exit_px_est = _compute_avg_fill_price(
            existing,
            _to_decimal(pos.get("stop_loss_price"), default=entry_dec),
        )
        rem_is_dust = rem_qty <= _ZERO
        if not rem_is_dust and exit_px_est > _ZERO:
            try:
                rem_is_dust = not self.filters.is_valid_order(sym, exit_px_est, rem_qty)[0]
            except KeyError:
                rem_is_dust = False

        if st == "FILLED" or (exec_qty > _ZERO and (pos_qty <= _ZERO or rem_is_dust)):
            enriched = dict(existing)
            if not enriched.get("fills") and callable(getattr(self.rest_client, "get_my_trades", None)):
                try:
                    my_trades = self.rest_client.get_my_trades(sym, order_id=old_oid)
                    if isinstance(my_trades, (list, tuple)):
                        exit_px_est = _compute_avg_fill_price(
                            enriched,
                            _to_decimal(pos.get("stop_loss_price"), default=entry_dec),
                        )
                        enriched["fills"] = [
                            {
                                "price": t.get("price", str(exit_px_est)),
                                "qty": t.get("qty", str(exec_qty)),
                                "commission": t.get("commission", "0"),
                                "commissionAsset": t.get("commissionAsset", ""),
                                "isMaker": t.get("isMaker"),
                            }
                            for t in my_trades
                            if isinstance(t, dict)
                        ]
                except Exception as tr_exc:
                    logger.warning("Failed to fetch myTrades for protective stop %s/%s: %s", sym, old_oid, tr_exc)
            fallback_px = _to_decimal(pos.get("stop_loss_price"), default=entry_dec)
            self._audit_protective_partial_order(
                sym, pos, enriched, old_oid, exec_qty if exec_qty > _ZERO else pos_qty, fallback_px
            )
            logger.info("Protective stop %s for %s already FILLED", old_oid, sym)
            with self._lock:
                cur = self.state.get_position(sym) or pos
                self._finalize_protective_fill_locked(cur, sym, enriched)
            return "filled"

        if st in ("NEW", "PARTIALLY_FILLED"):
            tracked = {
                "orderId": old_oid,
                "order_id": old_oid,
                "symbol": sym,
                "side": str(existing.get("side") or "SELL").upper(),
                "type": str(existing.get("type") or "STOP_LOSS_LIMIT").upper(),
                "price": existing.get("price", pos.get("stop_loss_price")),
                "stopPrice": existing.get("stopPrice", pos.get("stop_loss_price")),
                "origQty": existing.get("origQty", pos.get("quantity")),
                "executedQty": existing.get("executedQty", "0"),
                "created_at": (
                    float(existing["time"]) / 1000.0 if existing.get("time") else time.time()
                ),
                "status": st,
            }
            with self._lock:
                self._tracked_orders[old_oid] = tracked
                self.state.upsert_order(old_oid, tracked)
            return "live"

        if st in _TERMINAL_ORDER_STATUSES:
            with self._lock:
                self._tracked_orders.pop(old_oid, None)
                self.state.remove_order(old_oid)
            if exec_qty > _ZERO:
                fills_p = list(existing.get("fills") or [])
                px = _compute_avg_fill_price(
                    existing,
                    _to_decimal(pos.get("stop_loss_price"), default=entry_dec),
                )
                if not fills_p and callable(getattr(self.rest_client, "get_my_trades", None)):
                    try:
                        my_trades = self.rest_client.get_my_trades(sym, order_id=old_oid)
                        if isinstance(my_trades, (list, tuple)):
                            fills_p = [
                                {
                                    "price": t.get("price", str(px)),
                                    "qty": t.get("qty", str(exec_qty)),
                                    "commission": t.get("commission", "0"),
                                    "commissionAsset": t.get("commissionAsset", ""),
                                    "isMaker": t.get("isMaker"),
                                }
                                for t in my_trades
                                if isinstance(t, dict)
                            ]
                    except Exception:
                        pass
                enriched_part = {**existing, "fills": fills_p}
                _b, q_asset = self._get_symbol_assets(sym)
                probed_pnl, probed_fee = self._compute_net_realized_pnl(
                    entry_price=entry_dec,
                    exit_price=px,
                    executed_qty=exec_qty,
                    entry_fee_usdt=_ZERO,
                    exit_fills=fills_p,
                    quote_asset=q_asset,
                    symbol=sym,
                )
                self._apply_protective_partial_fill(
                    sym,
                    pos,
                    pos.get("id"),
                    pos_qty,
                    exec_qty,
                    probed_pnl,
                    entry_dec,
                    px,
                    was_prot_canceled=True,
                    probed_fee=probed_fee,
                    prot_order=enriched_part,
                    protective_oid=old_oid,
                )
                return "partial_cleared"
            self._clear_protective_order_id(sym, pos, pos.get("id"))
            return "cleared"

        return "unknown"

    def _amend_protective_stop(
        self,
        sym: str,
        new_sl: float,
        old_sl: Optional[float] = None,
        already_in_flight: bool = False,
        ref_price: Optional[float] = None,
    ) -> str:
        """Atomically cancel-replace the exchange protective stop at a new stop price."""
        with self._lock:
            if not already_in_flight and sym in self._in_flight_symbols:
                return "unchanged"
            pos = self.state.get_position(sym)
            if pos is None:
                return "unchanged"
            raw_oid = pos.get("protective_order_id")
            if raw_oid is None and not self.config.risk.enable_exchange_stop_loss:
                return "unchanged"
            if not already_in_flight:
                self._in_flight_symbols.add(sym)
            old_oid: Optional[int] = int(raw_oid) if raw_oid is not None else None
            pos_id = pos.get("id")
            qty = Decimal(str(pos["quantity"]))
            fb_ref = Decimal(str(ref_price)) if (ref_price is not None and ref_price > 0) else None
            market_ref = self._get_market_ref_price(sym, pos, fallback=fb_ref)
        try:
            new_oid: Optional[int] = None
            old_canceled = False
            placed_fresh = old_oid is None
            retry_new_sl_after_partial = False
            stop_price_dec = self.filters.round_price(sym, Decimal(str(new_sl)))
            if market_ref > _ZERO and stop_price_dec >= market_ref:
                logger.debug(
                    "Skipping protective stop amend for %s: stop=%s >= market_ref=%s",
                    sym,
                    stop_price_dec,
                    market_ref,
                )
                return "unchanged"

            def _cancel_redundant_replacement(target_oid: int) -> None:
                try:
                    self.ws_client.cancel_order(sym, target_oid)
                except Exception as c_exc:
                    logger.warning(
                        "Failed canceling redundant replacement stop %s for %s: %s",
                        target_oid,
                        sym,
                        c_exc,
                    )
                with self._lock:
                    self._tracked_orders.pop(target_oid, None)
                    self.state.remove_order(target_oid)

            if old_oid is not None:
                offset_pct = Decimal(str(self.config.risk.exchange_stop_limit_offset_pct))
                raw_limit = stop_price_dec * (Decimal("1") - offset_pct / Decimal("100"))
                limit_dec = self.filters.clamp_stop_limit_price(sym, market_ref, raw_limit)
                if limit_dec > stop_price_dec:
                    limit_dec = stop_price_dec
                sell_qty = self.filters.round_qty(sym, qty)
                if sell_qty <= _ZERO:
                    return "unchanged"

                try:
                    cr = self.ws_client.cancel_replace_order(
                        symbol=sym,
                        cancel_order_id=old_oid,
                        side="SELL",
                        order_type="STOP_LOSS_LIMIT",
                        quantity=self.filters.format_decimal(sell_qty),
                        price=self.filters.format_decimal(limit_dec),
                        stop_price=self.filters.format_decimal(stop_price_dec),
                        time_in_force="GTC",
                        cancel_replace_mode="STOP_ON_FAILURE",
                    )
                    cancel_res = str(cr.get("cancelResult", "")).upper()
                    new_res = str(cr.get("newOrderResult", "")).upper()
                    cancel_resp = cr.get("cancelResponse") if isinstance(cr.get("cancelResponse"), dict) else {}
                    new_order = cr.get("newOrderResponse") if isinstance(cr.get("newOrderResponse"), dict) else {}

                    if cancel_res != "SUCCESS":
                        dead_res = self._resolve_dead_protective_order(
                            sym,
                            pos,
                            old_oid,
                            existing=cancel_resp if cancel_resp.get("status") else None,
                        )
                        if dead_res == "filled":
                            return "filled"
                        if dead_res in ("cleared", "partial_cleared"):
                            cur_pos = self.state.get_position(sym) or pos
                            pos = cur_pos
                            qty = Decimal(str(cur_pos.get("quantity", 0) or 0))
                            market_ref = self._get_market_ref_price(sym, cur_pos, fallback=fb_ref)
                            if qty <= _ZERO:
                                return "filled"
                            if not self.config.risk.enable_exchange_stop_loss:
                                return "unchanged"
                            old_canceled = True
                            placed_fresh = True
                        else:
                            logger.warning(
                                "Atomic protective stop amend aborted (cancelResult=%s) for %s/%s",
                                cancel_res,
                                sym,
                                old_oid,
                            )
                            return "unchanged"
                    else:
                        old_canceled = True
                        with self._lock:
                            self._tracked_orders.pop(old_oid, None)
                            self.state.remove_order(old_oid)

                        if new_res == "SUCCESS" and new_order.get("orderId") is not None:
                            new_oid = int(new_order["orderId"])
                            tracked = {
                                "orderId": new_oid,
                                "order_id": new_oid,
                                "symbol": sym,
                                "side": str(new_order.get("side") or "SELL").upper(),
                                "type": str(new_order.get("type") or "STOP_LOSS_LIMIT").upper(),
                                "price": new_order.get("price") or self.filters.format_decimal(limit_dec),
                                "stopPrice": new_order.get("stopPrice") or self.filters.format_decimal(stop_price_dec),
                                "origQty": new_order.get("origQty") or self.filters.format_decimal(sell_qty),
                                "executedQty": new_order.get("executedQty", "0"),
                                "created_at": time.time(),
                                "status": str(new_order.get("status") or "NEW").upper(),
                            }
                            with self._lock:
                                self._tracked_orders[new_oid] = tracked
                                self.state.upsert_order(new_oid, tracked)
                        else:
                            logger.error(
                                "Atomic protective stop canceled %s but new stop failed (newOrderResult=%s) for %s",
                                old_oid,
                                new_res,
                                sym,
                            )

                        cancel_exec = _to_decimal(cancel_resp.get("executedQty"))
                        cancel_st = str(cancel_resp.get("status", "")).upper()
                        if cancel_exec > _ZERO or cancel_st == "FILLED":
                            norm_cancel = dict(cancel_resp)
                            norm_cancel["status"] = (
                                cancel_st if cancel_st in _TERMINAL_ORDER_STATUSES else "CANCELED"
                            )
                            dead_res = self._resolve_dead_protective_order(
                                sym, pos, old_oid, existing=norm_cancel
                            )
                            if dead_res == "filled":
                                if new_oid is not None:
                                    _cancel_redundant_replacement(new_oid)
                                return "filled"
                            if dead_res == "partial_cleared":
                                cur_pos = self.state.get_position(sym) or pos
                                pos = cur_pos
                                qty = _to_decimal(cur_pos.get("quantity"))
                                market_ref = self._get_market_ref_price(sym, cur_pos, fallback=fb_ref)
                                if qty <= _ZERO:
                                    if new_oid is not None:
                                        _cancel_redundant_replacement(new_oid)
                                    return "filled"
                                if new_oid is not None:
                                    new_orig_qty = _to_decimal(new_order.get("origQty"), default=sell_qty)
                                    try:
                                        expected_rem = self.filters.round_qty(sym, qty)
                                    except KeyError:
                                        expected_rem = qty
                                    if new_orig_qty != expected_rem:
                                        try:
                                            cancel_new_resp = self.ws_client.cancel_order(sym, new_oid)
                                            with self._lock:
                                                self._tracked_orders.pop(new_oid, None)
                                                self.state.remove_order(new_oid)
                                            new_c_exec = (
                                                _to_decimal(cancel_new_resp.get("executedQty"))
                                                if isinstance(cancel_new_resp, dict)
                                                else _ZERO
                                            )
                                            new_c_st = (
                                                str(cancel_new_resp.get("status", "")).upper()
                                                if isinstance(cancel_new_resp, dict)
                                                else ""
                                            )
                                            if new_c_exec > _ZERO or new_c_st == "FILLED":
                                                norm_new_c = dict(cancel_new_resp)
                                                norm_new_c["status"] = (
                                                    new_c_st if new_c_st in _TERMINAL_ORDER_STATUSES else "CANCELED"
                                                )
                                                nd_res = self._resolve_dead_protective_order(
                                                    sym, pos, new_oid, existing=norm_new_c
                                                )
                                                if nd_res == "filled":
                                                    return "filled"
                                                cur_pos = self.state.get_position(sym) or pos
                                                pos = cur_pos
                                                qty = _to_decimal(cur_pos.get("quantity"))
                                                market_ref = self._get_market_ref_price(sym, cur_pos, fallback=fb_ref)
                                                if qty <= _ZERO:
                                                    return "filled"
                                            new_oid = None
                                            placed_fresh = True
                                            retry_new_sl_after_partial = True
                                        except Exception as cn_exc:
                                            cn_code = classify_binance_error(cn_exc).code
                                            cn_msg = str(cn_exc)
                                            if (
                                                cn_code in (-2011, -2013)
                                                or "Unknown order" in cn_msg
                                                or "Order does not exist" in cn_msg
                                            ):
                                                nd_res = self._resolve_dead_protective_order(sym, pos, new_oid)
                                                if nd_res == "filled":
                                                    return "filled"
                                                if nd_res in ("cleared", "partial_cleared"):
                                                    cur_pos = self.state.get_position(sym) or pos
                                                    pos = cur_pos
                                                    qty = _to_decimal(cur_pos.get("quantity"))
                                                    market_ref = self._get_market_ref_price(
                                                        sym, cur_pos, fallback=fb_ref
                                                    )
                                                    if qty <= _ZERO:
                                                        return "filled"
                                                    new_oid = None
                                                    placed_fresh = True
                                                    retry_new_sl_after_partial = True
                                            else:
                                                logger.critical(
                                                    "CRITICAL: Could not cancel oversized replacement stop %s "
                                                    "(origQty=%s vs rem=%s) for %s: %s",
                                                    new_oid,
                                                    new_orig_qty,
                                                    expected_rem,
                                                    sym,
                                                    cn_exc,
                                                )
                                else:
                                    retry_new_sl_after_partial = True
                except Exception as exc:
                    err_code = classify_binance_error(exc).code
                    err_msg = str(exc)
                    if err_code == -2021:
                        exc_data = exc.data if isinstance(getattr(exc, "data", None), dict) else {}
                        cancel_res_exc = str(exc_data.get("cancelResult", "")).upper()
                        cancel_resp_exc = (
                            exc_data.get("cancelResponse")
                            if isinstance(exc_data.get("cancelResponse"), dict)
                            else {}
                        )
                        if cancel_res_exc == "FAILURE":
                            dead_res = self._resolve_dead_protective_order(
                                sym,
                                pos,
                                old_oid,
                                existing=cancel_resp_exc if cancel_resp_exc.get("status") else None,
                            )
                            if dead_res == "filled":
                                return "filled"
                            if dead_res in ("cleared", "partial_cleared"):
                                cur_pos = self.state.get_position(sym) or pos
                                pos = cur_pos
                                qty = _to_decimal(cur_pos.get("quantity"))
                                market_ref = self._get_market_ref_price(sym, cur_pos, fallback=fb_ref)
                                if qty <= _ZERO:
                                    return "filled"
                                if not self.config.risk.enable_exchange_stop_loss:
                                    return "unchanged"
                                old_canceled = True
                                placed_fresh = True
                            else:
                                logger.warning(
                                    "Atomic protective stop -2021 cancelResult=FAILURE for %s/%s: %s",
                                    sym,
                                    old_oid,
                                    exc,
                                )
                                return "unchanged"
                        else:
                            logger.error(
                                "Atomic protective stop partial failure (-2021) for %s at %s: %s",
                                sym,
                                new_sl,
                                exc,
                            )
                            if "status" not in cancel_resp_exc and "executedQty" not in cancel_resp_exc:
                                dead_res = self._resolve_dead_protective_order(sym, pos, old_oid)
                                if dead_res == "filled":
                                    return "filled"
                                if dead_res == "live":
                                    return "unchanged"
                                if dead_res == "partial_cleared":
                                    cur_pos = self.state.get_position(sym) or pos
                                    pos = cur_pos
                                    qty = _to_decimal(cur_pos.get("quantity"))
                                    market_ref = self._get_market_ref_price(sym, cur_pos, fallback=fb_ref)
                                    if qty <= _ZERO:
                                        return "filled"
                                    old_canceled = True
                                    retry_new_sl_after_partial = True
                                elif dead_res == "cleared":
                                    old_canceled = True
                                elif cancel_res_exc == "SUCCESS":
                                    old_canceled = True
                                    with self._lock:
                                        self._tracked_orders.pop(old_oid, None)
                                        self.state.remove_order(old_oid)
                                else:
                                    logger.warning(
                                        "Could not confirm cancel outcome after -2021 for %s/%s; preserving stop",
                                        sym,
                                        old_oid,
                                    )
                                    return "unchanged"
                            else:
                                # Cancel succeeded with cancelResponse payload -> reconcile any partial/full fill, then replace/restore
                                old_canceled = True
                                with self._lock:
                                    self._tracked_orders.pop(old_oid, None)
                                    self.state.remove_order(old_oid)
                                cancel_exec = _to_decimal(cancel_resp_exc.get("executedQty"))
                                cancel_st = str(cancel_resp_exc.get("status", "")).upper()
                                if cancel_exec > _ZERO or cancel_st == "FILLED":
                                    norm_cancel = dict(cancel_resp_exc)
                                    norm_cancel["status"] = (
                                        cancel_st if cancel_st in _TERMINAL_ORDER_STATUSES else "CANCELED"
                                    )
                                    dead_res = self._resolve_dead_protective_order(
                                        sym, pos, old_oid, existing=norm_cancel
                                    )
                                    if dead_res == "filled":
                                        return "filled"
                                    if dead_res == "partial_cleared":
                                        cur_pos = self.state.get_position(sym) or pos
                                        pos = cur_pos
                                        qty = _to_decimal(cur_pos.get("quantity"))
                                        market_ref = self._get_market_ref_price(sym, cur_pos, fallback=fb_ref)
                                        if qty <= _ZERO:
                                            return "filled"
                                        retry_new_sl_after_partial = True
                    elif (
                        err_code in (-2011, -2013, -2022)
                        or "Unknown order" in err_msg
                        or "Order does not exist" in err_msg
                    ):
                        dead_res = self._resolve_dead_protective_order(sym, pos, old_oid)
                        if dead_res == "filled":
                            return "filled"
                        if dead_res in ("cleared", "partial_cleared"):
                            cur_pos = self.state.get_position(sym) or pos
                            pos = cur_pos
                            qty = Decimal(str(cur_pos.get("quantity", 0) or 0))
                            market_ref = self._get_market_ref_price(sym, cur_pos, fallback=fb_ref)
                            if qty <= _ZERO:
                                return "filled"
                            if not self.config.risk.enable_exchange_stop_loss:
                                return "unchanged"
                            old_canceled = True
                            placed_fresh = True
                        else:
                            logger.warning(
                                "Could not atomically amend protective stop %s for %s: %s",
                                old_oid,
                                sym,
                                exc,
                            )
                            return "unchanged"
                    else:
                        logger.warning("Could not atomically amend protective stop %s for %s: %s", old_oid, sym, exc)
                        return "unchanged"

            if (placed_fresh or retry_new_sl_after_partial) and new_oid is None:
                if market_ref > _ZERO and stop_price_dec >= market_ref:
                    logger.error(
                        "Cannot place protective stop for %s at %s: market_ref=%s already breached stop",
                        sym,
                        stop_price_dec,
                        market_ref,
                    )
                else:
                    try:
                        new_oid = self._place_protective_stop(sym, qty, Decimal(str(new_sl)), market_ref)
                    except Exception as exc:
                        logger.error("Failed to place protective stop for %s at %s: %s", sym, new_sl, exc)

            restored_old_sl = False
            if (
                new_oid is None
                and old_canceled
                and (not placed_fresh or retry_new_sl_after_partial)
                and old_sl is not None
                and old_sl != new_sl
            ):
                old_sl_dec = self.filters.round_price(sym, Decimal(str(old_sl)))
                if market_ref > _ZERO and old_sl_dec >= market_ref:
                    logger.error(
                        "Cannot restore fallback protective stop for %s at %s: market_ref=%s already breached stop",
                        sym,
                        old_sl_dec,
                        market_ref,
                    )
                else:
                    try:
                        new_oid = self._place_protective_stop(sym, qty, Decimal(str(old_sl)), market_ref)
                        if new_oid is not None:
                            restored_old_sl = True
                    except Exception as fb_exc:
                        logger.error("Fallback protective stop restore failed for %s at %s: %s", sym, old_sl, fb_exc)
            if new_oid is None:
                logger.critical(
                    "CRITICAL: Position %s is UNPROTECTED (protective stop canceled, re-place failed; new_sl=%s old_sl=%s)",
                    sym,
                    new_sl,
                    old_sl,
                )
                self._notify(
                    f"protective_stop_missing:{sym}",
                    f"Unprotected position {sym}",
                    f"Protective stop canceled but re-place failed (new_sl={new_sl}); no active exchange stop",
                    level="CRITICAL",
                )
            if pos_id is not None:
                self.db.update_position(int(pos_id), protective_order_id=new_oid)
            with self._lock:
                cur = self.state.get_position(sym)
                if cur is not None:
                    cur["protective_order_id"] = new_oid
                    self.state.set_position(sym, cur)
            if new_oid is None:
                return "unprotected"
            if restored_old_sl:
                return "restored"
            return "placed" if placed_fresh else "amended"
        finally:
            if not already_in_flight:
                with self._lock:
                    self._in_flight_symbols.discard(sym)

    def _close_on_protective_fill(self, order_id: int, symbol: str, data: dict[str, Any]) -> None:
        with self._lock:
            if symbol in self._in_flight_symbols:
                return  # active exit path will account for this fill
            cands = list(self.state.get_positions())
            try:
                cands += [dict(p) for p in self.db.get_open_positions()]
            except Exception:
                logger.warning("load open positions from DB failed", exc_info=True)
            pos = next(
                (
                    p for p in cands
                    if p.get("protective_order_id") is not None
                    and int(p["protective_order_id"]) == order_id
                ),
                None,
            )
            if pos is None:
                return
            self._finalize_protective_fill_locked(pos, symbol, data)

    def reconcile_open_orders(self) -> dict[str, Any]:
        """Sync open orders with Binance and cancel stale orders exceeding timeout."""
        self._resolve_unknown_entries()
        exchange_orders = self.rest_client.get_open_orders() or []
        now = time.time()
        timeout = self.config.risk.order_timeout_seconds
        canceled_ids: list[int] = []
        failed_ids: list[int] = []
        stale_orders: list[tuple[int, str, float]] = []

        live_exchange_ids: set[int] = set()
        with self._lock:
            for order in exchange_orders:
                raw_id = order.get("orderId")
                if raw_id is None:
                    continue
                oid = int(raw_id)
                live_exchange_ids.add(oid)
                sym = str(order.get("symbol", "")).upper()
                side = str(order.get("side", "")).upper()
                status = str(order.get("status", "NEW")).upper()

                existing = self._tracked_orders.get(oid)
                if existing is not None:
                    created_at = existing["created_at"]
                    merged = dict(existing)
                elif order.get("time"):
                    created_at = float(order["time"]) / 1000.0
                    merged = {}
                else:
                    created_at = now
                    merged = {}

                merged.update(
                    {
                        "orderId": oid,
                        "order_id": oid,
                        "symbol": sym,
                        "side": side,
                        "type": str(order.get("type") or merged.get("type") or "").upper(),
                        "price": order.get("price", merged.get("price")),
                        "stopPrice": order.get("stopPrice", merged.get("stopPrice")),
                        "origQty": order.get("origQty", merged.get("origQty")),
                        "executedQty": order.get("executedQty", merged.get("executedQty")),
                        "created_at": created_at,
                        "status": status,
                    }
                )
                self._tracked_orders[oid] = merged
                self.state.upsert_order(oid, order)

            for gone_oid, info in list(self._tracked_orders.items()):
                if gone_oid in live_exchange_ids:
                    continue
                gone_sym = str(info.get("symbol", "")).upper()
                if gone_sym in self._in_flight_symbols:
                    continue
                self._tracked_orders.pop(gone_oid, None)
                self.state.remove_order(gone_oid)

            pos_candidates = [
                dict(pos)
                for pos in self.state.get_positions()
                if str(pos.get("symbol", "")).upper() not in self._in_flight_symbols
            ]
            pending_candidates = [
                (sym, dict(entry))
                for sym, entry in self._pending_entries.items()
                if sym not in self._in_flight_symbols
            ]

        for pos in pos_candidates:
            sym = str(pos.get("symbol", "")).upper()
            if not sym:
                continue
            prot_raw = pos.get("protective_order_id")
            needs_prot_check = (
                prot_raw is not None and int(prot_raw) not in live_exchange_ids
            ) or (
                prot_raw is None and bool(self.config.risk.enable_exchange_stop_loss)
            )
            if not needs_prot_check:
                continue
            with self._lock:
                if sym in self._in_flight_symbols:
                    continue
                self._in_flight_symbols.add(sym)
            try:
                cur_pos = self.state.get_position(sym)
                if cur_pos is None:
                    continue
                cur_prot_raw = cur_pos.get("protective_order_id")
                if cur_prot_raw is not None:
                    cur_oid = int(cur_prot_raw)
                    if cur_oid not in live_exchange_ids:
                        res = self._resolve_dead_protective_order(sym, cur_pos, cur_oid)
                        if res in ("filled", "live", "unknown"):
                            continue
                        cur_pos = self.state.get_position(sym)
                        if cur_pos is None:
                            continue

                if (
                    bool(self.config.risk.enable_exchange_stop_loss)
                    and cur_pos.get("protective_order_id") is None
                ):
                    sl_dec = _to_decimal(cur_pos.get("stop_loss_price"))
                    rem_qty = _to_decimal(cur_pos.get("quantity"))
                    market_ref = self._get_market_ref_price(sym, cur_pos)
                    if (
                        sl_dec > _ZERO
                        and rem_qty > _ZERO
                        and market_ref > _ZERO
                        and sl_dec < market_ref
                    ):
                        try:
                            sell_qty = self.filters.round_qty(sym, rem_qty)
                            valid_sl, _ = self.filters.is_valid_order(
                                sym, sl_dec, sell_qty, order_type="STOP_LOSS_LIMIT"
                            )
                            can_place = sell_qty > _ZERO and valid_sl
                        except KeyError:
                            sell_qty = rem_qty
                            can_place = sell_qty > _ZERO
                        if can_place:
                            try:
                                new_oid = self._place_protective_stop(sym, sell_qty, sl_dec, market_ref)
                                if new_oid is not None:
                                    cur_pos["protective_order_id"] = new_oid
                                    if cur_pos.get("id") is not None:
                                        self.db.update_position(
                                            int(cur_pos["id"]), protective_order_id=new_oid
                                        )
                                    with self._lock:
                                        latest = self.state.get_position(sym)
                                        if latest is not None:
                                            latest["protective_order_id"] = new_oid
                                            self.state.set_position(sym, latest)
                                    logger.info(
                                        "Re-armed missing protective stop %s for %s at %s",
                                        new_oid,
                                        sym,
                                        sl_dec,
                                    )
                            except Exception as rearm_exc:
                                logger.warning(
                                    "Failed to re-arm protective stop for %s during reconcile: %s",
                                    sym,
                                    rearm_exc,
                                )
            finally:
                with self._lock:
                    self._in_flight_symbols.discard(sym)

        for sym, entry in pending_candidates:
            oid_raw = entry.get("order_id")
            if oid_raw is None:
                continue
            oid_int = int(oid_raw)
            if oid_int in live_exchange_ids:
                continue
            with self._lock:
                if sym in self._in_flight_symbols:
                    continue
                cur_entry = self._pending_entries.get(sym)
                if cur_entry is None or int(cur_entry.get("order_id", -1)) != oid_int:
                    continue
                self._in_flight_symbols.add(sym)
            try:
                try:
                    probed = self._probe_order_status(sym, oid_int)
                except Exception as probe_exc:
                    err_code = classify_binance_error(probe_exc).code
                    err_msg = str(probe_exc)
                    if (
                        err_code in (-2011, -2013)
                        or "Unknown order" in err_msg
                        or "Order does not exist" in err_msg
                    ):
                        ref_px = self._get_market_ref_price(
                            sym, fallback=_to_decimal(cur_entry.get("limit_price"))
                        )
                        self._settle_terminated_pending(
                            sym,
                            cur_entry,
                            None,
                            allow_market_fallback=False,
                            ref_price=ref_px,
                            reason="reconcile_missing",
                        )
                    else:
                        logger.warning(
                            "Probe pending entry %s/%d during reconcile failed: %s",
                            sym,
                            oid_int,
                            probe_exc,
                        )
                    continue

                if isinstance(probed, dict) and probed.get("status"):
                    st = str(probed.get("status", "")).upper()
                    if st in _TERMINAL_ORDER_STATUSES:
                        ref_px = self._get_market_ref_price(
                            sym, fallback=_to_decimal(cur_entry.get("limit_price"))
                        )
                        self._settle_terminated_pending(
                            sym,
                            cur_entry,
                            probed,
                            allow_market_fallback=False,
                            ref_price=ref_px,
                            reason=f"reconcile_{st.lower()}",
                        )
                    else:
                        with self._lock:
                            cur_entry["current_executed_qty"] = max(
                                _to_decimal(cur_entry.get("current_executed_qty")),
                                _to_decimal(probed.get("executedQty")),
                            )
                            cur_entry["current_quote_qty"] = max(
                                _to_decimal(cur_entry.get("current_quote_qty")),
                                _to_decimal(probed.get("cummulativeQuoteQty")),
                            )
                            tracked = {
                                "orderId": oid_int,
                                "order_id": oid_int,
                                "symbol": sym,
                                "side": "BUY",
                                "type": str(
                                    probed.get("type") or cur_entry.get("order_type") or "LIMIT"
                                ).upper(),
                                "price": float(
                                    _to_decimal(
                                        probed.get("price"),
                                        default=_to_decimal(cur_entry.get("limit_price")),
                                    )
                                ),
                                "origQty": float(
                                    _to_decimal(
                                        probed.get("origQty"),
                                        default=_to_decimal(cur_entry.get("target_qty")),
                                    )
                                ),
                                "executedQty": float(_to_decimal(cur_entry.get("current_executed_qty"))),
                                "created_at": float(cur_entry.get("created_at", time.time())),
                                "status": st,
                            }
                            self._tracked_orders[oid_int] = tracked
                            self.state.upsert_order(oid_int, tracked)
            finally:
                with self._lock:
                    self._in_flight_symbols.discard(sym)

        with self._lock:
            active_protective_ids = {
                int(pos["protective_order_id"])
                for pos in self.state.get_positions()
                if pos.get("protective_order_id") is not None
            }
            active_pending_ids = {
                int(entry["order_id"])
                for entry in self._pending_entries.values()
                if entry.get("order_id") is not None
            }
            protected_ids = active_protective_ids | active_pending_ids
            for oid, info in list(self._tracked_orders.items()):
                if oid in protected_ids:
                    continue
                age = now - float(info.get("created_at", now))
                if age >= timeout:
                    stale_orders.append((oid, str(info.get("symbol", "")).upper(), age))

        for oid, sym, age in stale_orders:
            try:
                self.ws_client.cancel_order(sym, oid)
                with self._lock:
                    self._tracked_orders.pop(oid, None)
                    self.state.remove_order(oid)
                canceled_ids.append(oid)
                logger.info(
                    "Canceled timed-out order %d for %s (age=%.1fs >= %ds)",
                    oid,
                    sym,
                    age,
                    timeout,
                )
            except Exception as exc:
                err_str = str(exc)
                if classify_binance_error(exc).code == -2011 or "-2011" in err_str:
                    with self._lock:
                        self._tracked_orders.pop(oid, None)
                        self.state.remove_order(oid)
                    canceled_ids.append(oid)
                    logger.info(
                        "Removed unknown order %d for %s (-2011) from tracking",
                        oid,
                        sym,
                    )
                else:
                    failed_ids.append(oid)
                    logger.warning(
                        "Failed to cancel timed-out order %d for %s (retaining for retry): %s",
                        oid,
                        sym,
                        err_str,
                    )

        with self._lock:
            remaining = len(self._tracked_orders)

        return {
            "open_orders": remaining,
            "canceled": canceled_ids,
            "failed": failed_ids,
        }

    def panic_exit_all(self) -> dict[str, Any]:
        """Halt trading, cancel all open orders, and market-sell all open positions."""
        self.state.is_running = False
        self._panic_in_progress.set()
        logger.warning("PANIC EXIT triggered: halting bot and liquidating all open positions")
        self._notify("panic_exit", "PANIC EXIT", "Halting bot and liquidating all open positions", level="CRITICAL")

        canceled_orders = 0
        closed_positions = 0
        errors: list[str] = []
        try:
            # Wait briefly for any active open_position / exit in-flight workers to settle before snapshotting
            self.wait_in_flight_drain(timeout=3.0)

            with self._lock:
                pending_snapshot = {
                    sym: dict(entry) for sym, entry in self._pending_entries.items()
                }

            # 1. Fetch and cancel all open orders (network calls outside self._lock)
            open_orders_ok = True
            try:
                open_orders = self.rest_client.get_open_orders() or []
            except Exception as exc:
                open_orders_ok = False
                msg = f"Failed to fetch open orders during panic exit: {exc}"
                logger.error(msg)
                errors.append(msg)
                with self._lock:
                    open_orders = self.state.get_open_orders()

            cancel_responses: dict[int, dict[str, Any]] = {}
            cancel_unknown_ids: set[int] = set()
            cancel_failed_ids: set[int] = set()
            cancel_attempted_ids: set[int] = set()
            for order in open_orders:
                raw_id = order.get("orderId") if "orderId" in order else order.get("order_id")
                sym = str(order.get("symbol", "")).upper()
                if raw_id is None or not sym:
                    continue
                oid = int(raw_id)
                cancel_attempted_ids.add(oid)
                try:
                    cancel_resp = self.ws_client.cancel_order(sym, oid)
                    if isinstance(cancel_resp, dict):
                        cancel_responses[oid] = cancel_resp
                    with self._lock:
                        self._tracked_orders.pop(oid, None)
                        self.state.remove_order(oid)
                    canceled_orders += 1
                except Exception as exc:
                    err_str = str(exc)
                    if classify_binance_error(exc).code == -2011 or "-2011" in err_str:
                        cancel_unknown_ids.add(oid)
                        with self._lock:
                            self._tracked_orders.pop(oid, None)
                            self.state.remove_order(oid)
                    else:
                        cancel_failed_ids.add(oid)
                        msg = f"Failed to cancel order {oid} ({sym}): {err_str}"
                        logger.error(msg)
                        errors.append(msg)

            with self._lock:
                self._pending_entries.clear()

            # 2. Fetch account balances (with graceful fallback)
            free_balances: dict[str, Decimal] = {}
            locked_balances: dict[str, Decimal] = {}
            try:
                account = self.rest_client.get_account() or {}
                with self._lock:
                    for bal in account.get("balances", []):
                        asset = str(bal.get("asset", "")).upper()
                        free = _to_decimal(bal.get("free"))
                        locked = _to_decimal(bal.get("locked"))
                        if asset:
                            free_balances[asset] = free
                            locked_balances[asset] = locked
                            self.state.update_balance(asset, float(free))
            except Exception as exc:
                msg = f"Failed to fetch account balances during panic exit (using fallback): {exc}"
                logger.warning(msg)
                errors.append(msg)

            # 3. Collect all open positions from DB and state (deduplicated by symbol)
            positions_by_symbol: dict[str, dict[str, Any]] = {}
            try:
                for pos in self.db.get_open_positions():
                    sym = str(pos.get("symbol", "")).upper()
                    if sym:
                        positions_by_symbol[sym] = pos
            except Exception as exc:
                msg = f"Failed to read open positions from DB during panic exit: {exc}"
                logger.error(msg)
                errors.append(msg)

            with self._lock:
                for pos in self.state.get_positions():
                    sym = str(pos.get("symbol", "")).upper()
                    if sym and sym not in positions_by_symbol:
                        positions_by_symbol[sym] = pos

            # 3.5 Reconcile & promote partially/fully filled pending BUY entries so Step 4 liquidates them
            for sym, entry in pending_snapshot.items():
                raw_oid = entry.get("order_id")
                oid_int: Optional[int] = int(raw_oid) if raw_oid is not None else None
                final_resp: Optional[dict[str, Any]] = (
                    cancel_responses.get(oid_int) if oid_int is not None else None
                )
                probe_uncertain = False
                if oid_int is not None:
                    if (not open_orders_ok) and (oid_int not in cancel_attempted_ids):
                        cancel_attempted_ids.add(oid_int)
                        try:
                            resp = self.ws_client.cancel_order(sym, oid_int)
                            if isinstance(resp, dict):
                                final_resp = resp
                            with self._lock:
                                self._tracked_orders.pop(oid_int, None)
                                self.state.remove_order(oid_int)
                            canceled_orders += 1
                        except Exception as exc:
                            err_str = str(exc)
                            if classify_binance_error(exc).code == -2011 or "-2011" in err_str:
                                cancel_unknown_ids.add(oid_int)
                                with self._lock:
                                    self._tracked_orders.pop(oid_int, None)
                                    self.state.remove_order(oid_int)
                            else:
                                cancel_failed_ids.add(oid_int)
                                probe_uncertain = True
                                msg = f"Failed to cancel pending entry {oid_int} ({sym}): {err_str}"
                                logger.error(msg)
                                errors.append(msg)
                    needs_probe = (
                        (oid_int in cancel_unknown_ids)
                        or (oid_int not in cancel_attempted_ids)
                        or (final_resp is None and oid_int not in cancel_failed_ids)
                        or (
                            isinstance(final_resp, dict)
                            and "executedQty" not in final_resp
                            and "cummulativeQuoteQty" not in final_resp
                            and oid_int not in cancel_failed_ids
                        )
                    )
                    if needs_probe:
                        try:
                            probed = self._probe_order_status(sym, oid_int)
                            if isinstance(probed, dict) and (
                                probed.get("status") or probed.get("executedQty") is not None
                            ):
                                final_resp = probed
                        except Exception as probe_exc:
                            probe_uncertain = True
                            logger.warning(
                                "Probe pending entry %s/%s during panic exit failed: %s",
                                sym,
                                oid_int,
                                probe_exc,
                            )
                    if oid_int in cancel_failed_ids or final_resp is None:
                        probe_uncertain = True

                order_exec = (
                    _to_decimal(final_resp.get("executedQty"))
                    if isinstance(final_resp, dict)
                    else _ZERO
                )
                order_quote = (
                    _to_decimal(final_resp.get("cummulativeQuoteQty"))
                    if isinstance(final_resp, dict)
                    else _ZERO
                )
                order_fills = (
                    final_resp.get("fills")
                    if (isinstance(final_resp, dict) and isinstance(final_resp.get("fills"), list))
                    else []
                )
                if isinstance(final_resp, dict) and (
                    final_resp.get("status")
                    or final_resp.get("orderId") is not None
                    or order_exec > _ZERO
                ):
                    buy_otype = str(
                        final_resp.get("type") or entry.get("order_type") or "LIMIT"
                    ).upper()
                    buy_status = str(
                        final_resp.get("status")
                        or ("FILLED" if order_exec > _ZERO else "CANCELED")
                    ).upper()
                    buy_orig_qty = _to_decimal(
                        final_resp.get("origQty"), default=_to_decimal(entry.get("target_qty"))
                    )
                    buy_px = (
                        _compute_avg_fill_price(final_resp, _to_decimal(entry.get("limit_price")))
                        if order_exec > _ZERO
                        else _to_decimal(entry.get("limit_price"))
                    )
                    buy_fill_ms = (
                        int(
                            final_resp.get("transactTime")
                            or final_resp.get("updateTime")
                            or int(time.time() * 1000)
                        )
                        if order_exec > _ZERO
                        else None
                    )
                    buy_tca = self._compute_tca_fields(
                        sym,
                        "BUY",
                        buy_otype,
                        buy_px,
                        order_exec,
                        fills=order_fills,
                        arrival_mid_price=entry.get("arrival_mid_price"),
                        spread_bps=entry.get("spread_bps"),
                        signal_price=entry.get("signal_price"),
                        decision_ts_ms=entry.get("decision_ts_ms"),
                        submit_ts_ms=entry.get("submit_ts_ms"),
                        fill_ts_ms=buy_fill_ms,
                        strategy_id=entry.get("strategy_id"),
                    )
                    try:
                        self._upsert_trade_audit(
                            order_id=str(final_resp.get("orderId", oid_int or "")),
                            symbol=sym,
                            side="BUY",
                            order_type=buy_otype,
                            price=float(buy_px),
                            quantity=float(buy_orig_qty),
                            executed_qty=float(order_exec),
                            status=buy_status,
                            client_order_id=str(
                                final_resp.get("clientOrderId", entry.get("client_order_id", ""))
                            ),
                            cummulative_quote_qty=float(order_quote),
                            **buy_tca,
                        )
                    except Exception as audit_exc:
                        logger.warning(
                            "Failed auditing pending entry %s/%s during panic exit: %s",
                            sym,
                            oid_int,
                            audit_exc,
                        )
                    if order_fills:
                        with self._lock:
                            self._accumulate_fills_into_pending_locked(sym, entry, order_fills, buy_px)
                        order_fills_accumulated = True
                    else:
                        order_fills_accumulated = False
                else:
                    order_fills_accumulated = False
                    if order_fills:
                        fb_buy_px = (
                            _compute_avg_fill_price(final_resp, _to_decimal(entry.get("limit_price")))
                            if isinstance(final_resp, dict) and order_exec > _ZERO
                            else _to_decimal(entry.get("limit_price"))
                        )
                        with self._lock:
                            self._accumulate_fills_into_pending_locked(sym, entry, order_fills, fb_buy_px)
                        order_fills_accumulated = True

                final_cur_exec = max(_to_decimal(entry.get("current_executed_qty")), order_exec)
                final_cur_quote = max(_to_decimal(entry.get("current_quote_qty")), order_quote)
                total_filled = _to_decimal(entry.get("prior_executed_qty")) + final_cur_exec
                total_quote = _to_decimal(entry.get("prior_quote_qty")) + final_cur_quote

                base_asset, _quote_asset = self._get_symbol_assets(sym)
                wallet_free = free_balances.get(base_asset)
                if (
                    total_filled <= _ZERO
                    and probe_uncertain
                    and wallet_free is not None
                    and wallet_free > _ZERO
                    and sym not in positions_by_symbol
                ):
                    cand_qty = min(_to_decimal(entry.get("target_qty"), default=wallet_free), wallet_free)
                    if cand_qty > _ZERO:
                        total_filled = cand_qty
                        total_quote = cand_qty * _to_decimal(entry.get("limit_price"))

                if total_filled <= _ZERO:
                    continue

                avg_price = (
                    (total_quote / total_filled)
                    if total_quote > _ZERO
                    else _to_decimal(entry.get("limit_price"))
                )
                effective_qty = max(
                    _ZERO, total_filled - max(_ZERO, _to_decimal(entry.get("prior_fee_base")))
                )
                try:
                    net_qty = self.risk_manager.calculate_net_sell_qty(
                        sym,
                        effective_qty,
                        [] if order_fills_accumulated else order_fills,
                        base_asset,
                        self.filters,
                    )
                except Exception:
                    net_qty = effective_qty
                if wallet_free is not None and _ZERO < wallet_free < net_qty and sym not in positions_by_symbol:
                    try:
                        net_qty = self.filters.round_qty(sym, wallet_free)
                    except KeyError:
                        net_qty = wallet_free
                if net_qty <= _ZERO or avg_price <= _ZERO:
                    continue

                entry_fee_usdt = _to_decimal(entry.get("prior_fee_usdt"))
                base_dust_qty = max(_ZERO, total_filled - net_qty)
                if base_dust_qty > _ZERO:
                    entry_fee_usdt += base_dust_qty * avg_price

                if sym not in positions_by_symbol:
                    atr_val = self._compute_symbol_atr(sym)
                    try:
                        raw_tp, raw_sl = self.risk_manager.compute_protection_levels(
                            avg_price, atr_value=atr_val
                        )
                    except Exception:
                        try:
                            raw_tp, raw_sl = self.risk_manager.compute_protection_levels(avg_price)
                        except Exception:
                            raw_tp, raw_sl = avg_price * Decimal("1.02"), avg_price * Decimal("0.98")
                    try:
                        tp_price = self.filters.round_price(sym, raw_tp)
                        sl_price = self.filters.round_price(sym, raw_sl)
                    except KeyError:
                        tp_price, sl_price = raw_tp, raw_sl

                    trade_group_id = f"grp_{uuid.uuid4().hex[:12]}"
                    arr_mid_p = _to_decimal(entry.get("arrival_mid_price"))
                    entry_slip_p: Optional[float] = None
                    if arr_mid_p > _ZERO and avg_price > _ZERO:
                        entry_slip_p = round(
                            ((float(avg_price) - float(arr_mid_p)) / float(arr_mid_p)) * 10000.0,
                            4,
                        )
                    pos_id: Optional[int] = None
                    try:
                        pos_id = self._create_position_record(
                            symbol=sym,
                            entry_price=float(avg_price),
                            quantity=float(net_qty),
                            high_water_mark=float(avg_price),
                            stop_loss_price=float(sl_price),
                            initial_stop_loss_price=float(sl_price),
                            take_profit_price=float(tp_price),
                            status="OPEN",
                            entry_fee_usdt=float(entry_fee_usdt),
                            trade_group_id=trade_group_id,
                            initial_quantity=float(net_qty),
                            strategy_id=entry.get("strategy_id"),
                            regime_tag=entry.get("regime_tag"),
                            entry_slippage_bps=entry_slip_p,
                        )
                    except Exception as db_exc:
                        logger.warning(
                            "Failed persisting promoted pending BUY %s during panic exit: %s",
                            sym,
                            db_exc,
                        )
                    pos_dict: dict[str, Any] = {
                        "id": pos_id,
                        "symbol": sym,
                        "entry_price": float(avg_price),
                        "quantity": float(net_qty),
                        "initial_quantity": float(net_qty),
                        "high_water_mark": float(avg_price),
                        "entry_fee_usdt": float(entry_fee_usdt),
                        "stop_loss_price": float(sl_price),
                        "initial_stop_loss_price": float(sl_price),
                        "take_profit_price": float(tp_price),
                        "trade_group_id": trade_group_id,
                        "executed_grid_steps_json": "[]",
                        "strategy_id": str(entry.get("strategy_id") or ""),
                        "regime_tag": str(entry.get("regime_tag") or ""),
                        "status": "OPEN",
                        "realized_pnl": 0.0,
                        "opened_at": datetime.now(timezone.utc).isoformat(),
                    }
                    with self._lock:
                        self.state.set_position(sym, pos_dict)
                    positions_by_symbol[sym] = pos_dict
                    logger.warning(
                        "Promoted partially filled pending BUY %s (qty=%s @ %s) for panic liquidation",
                        sym,
                        net_qty,
                        avg_price,
                    )
                else:
                    existing_pos = positions_by_symbol[sym]
                    old_q = _to_decimal(existing_pos.get("quantity"))
                    old_px = _to_decimal(existing_pos.get("entry_price"))
                    merged_q = old_q + net_qty
                    merged_px = (
                        ((old_q * old_px + net_qty * avg_price) / merged_q)
                        if merged_q > _ZERO
                        else avg_price
                    )
                    merged_fee = _to_decimal(existing_pos.get("entry_fee_usdt")) + entry_fee_usdt
                    existing_pos["quantity"] = float(merged_q)
                    existing_pos["entry_price"] = float(merged_px)
                    existing_pos["entry_fee_usdt"] = float(merged_fee)
                    if existing_pos.get("id") is not None:
                        try:
                            self.db.update_position(
                                int(existing_pos["id"]),
                                quantity=float(merged_q),
                                entry_price=float(merged_px),
                                entry_fee_usdt=float(merged_fee),
                            )
                        except Exception as db_exc:
                            logger.warning(
                                "Failed updating merged position %s during panic exit: %s",
                                sym,
                                db_exc,
                            )
                    with self._lock:
                        self.state.set_position(sym, existing_pos)

            # 4. Liquidate each open position
            for sym, pos in positions_by_symbol.items():
                acquired = False
                for _attempt in range(10):
                    with self._lock:
                        if sym not in self._in_flight_symbols:
                            self._in_flight_symbols.add(sym)
                            acquired = True
                            break
                    time.sleep(0.2)
                if not acquired:
                    msg = f"Skipped panic sell for {sym}: order still in-flight after retries"
                    logger.warning(msg)
                    errors.append(msg)
                    continue
                try:
                    pos_qty = _to_decimal(pos.get("quantity"))
                    entry_dec = _to_decimal(pos.get("entry_price"))
                    base_asset, quote_asset = self._get_symbol_assets(sym)
                    with self._lock:
                        depth = self.state.get_depth(sym)
                    fallback_exit = (
                        Decimal(str(depth["mid_price"]))
                        if depth and depth.get("mid_price", 0) > 0
                        else entry_dec
                    )

                    # Reconcile protective stop order before dust/liquidation logic
                    prot_cancel_failed = False
                    prot_probe_uncertain = False
                    raw_prot_oid = pos.get("protective_order_id")
                    if raw_prot_oid is not None:
                        prot_oid = int(raw_prot_oid)
                        prot_resp: Optional[dict[str, Any]] = cancel_responses.get(prot_oid)
                        if (not open_orders_ok) and (prot_oid not in cancel_attempted_ids):
                            cancel_attempted_ids.add(prot_oid)
                            try:
                                c_resp = self.ws_client.cancel_order(sym, prot_oid)
                                if isinstance(c_resp, dict):
                                    prot_resp = c_resp
                                    cancel_responses[prot_oid] = c_resp
                                with self._lock:
                                    self._tracked_orders.pop(prot_oid, None)
                                    self.state.remove_order(prot_oid)
                                canceled_orders += 1
                                try:
                                    acct_ref = self.rest_client.get_account() or {}
                                    for b_item in acct_ref.get("balances", []):
                                        if str(b_item.get("asset", "")).upper() == base_asset:
                                            free_balances[base_asset] = _to_decimal(b_item.get("free"))
                                            locked_balances[base_asset] = _to_decimal(b_item.get("locked"))
                                            break
                                except Exception:
                                    pass
                            except Exception as c_exc:
                                err_str = str(c_exc)
                                if classify_binance_error(c_exc).code == -2011 or "-2011" in err_str:
                                    cancel_unknown_ids.add(prot_oid)
                                    with self._lock:
                                        self._tracked_orders.pop(prot_oid, None)
                                        self.state.remove_order(prot_oid)
                                else:
                                    cancel_failed_ids.add(prot_oid)
                                    msg = f"Failed to cancel protective stop {prot_oid} ({sym}): {err_str}"
                                    logger.error(msg)
                                    errors.append(msg)

                        if prot_oid in cancel_failed_ids:
                            prot_cancel_failed = True
                        else:
                            needs_prot_probe = (
                                (prot_oid in cancel_unknown_ids)
                                or (prot_oid not in cancel_attempted_ids)
                                or (
                                    isinstance(prot_resp, dict)
                                    and "executedQty" not in prot_resp
                                    and "status" not in prot_resp
                                )
                            )
                            if needs_prot_probe:
                                try:
                                    probed = self._probe_order_status(sym, prot_oid)
                                    if isinstance(probed, dict) and (
                                        probed.get("status") or probed.get("executedQty") is not None
                                    ):
                                        prot_resp = probed
                                    else:
                                        prot_probe_uncertain = True
                                        msg = (
                                            f"Probe protective stop {prot_oid} ({sym}) during panic exit "
                                            f"returned invalid response: {probed!r}"
                                        )
                                        logger.warning(msg)
                                        errors.append(msg)
                                except Exception as p_exc:
                                    p_code = classify_binance_error(p_exc).code
                                    p_msg = str(p_exc)
                                    if (
                                        p_code in (-2011, -2013)
                                        or "Unknown order" in p_msg
                                        or "Order does not exist" in p_msg
                                    ):
                                        logger.info(
                                            "Protective stop %s (%s) not found on exchange (%s) during panic exit",
                                            prot_oid,
                                            sym,
                                            p_exc,
                                        )
                                    else:
                                        prot_probe_uncertain = True
                                        msg = (
                                            f"Probe protective stop {prot_oid} ({sym}) during panic exit failed: {p_exc}"
                                        )
                                        logger.warning(msg)
                                        errors.append(msg)

                            if isinstance(prot_resp, dict) and (
                                prot_resp.get("status") or prot_resp.get("executedQty") is not None
                            ):
                                prot_st = str(prot_resp.get("status", "")).upper()
                                prot_exec = _to_decimal(prot_resp.get("executedQty"))
                                if prot_st in ("NEW", "PARTIALLY_FILLED"):
                                    prot_cancel_failed = True
                                elif prot_st == "FILLED" or prot_exec > _ZERO:
                                    prot_px = _compute_avg_fill_price(
                                        prot_resp,
                                        _to_decimal(pos.get("stop_loss_price"), default=fallback_exit),
                                    )
                                    fills_p = list(prot_resp.get("fills") or [])
                                    if not fills_p and callable(getattr(self.rest_client, "get_my_trades", None)):
                                        try:
                                            my_trades = self.rest_client.get_my_trades(sym, order_id=prot_oid)
                                            if isinstance(my_trades, (list, tuple)):
                                                fills_p = [
                                                    {
                                                        "price": t.get("price", str(prot_px)),
                                                        "qty": t.get("qty", str(prot_exec)),
                                                        "commission": t.get("commission", "0"),
                                                        "commissionAsset": t.get("commissionAsset", ""),
                                                        "isMaker": t.get("isMaker"),
                                                    }
                                                    for t in my_trades
                                                    if isinstance(t, dict)
                                                ]
                                        except Exception as tr_exc:
                                            logger.warning(
                                                "Failed fetching myTrades for protective stop %s/%s: %s",
                                                sym,
                                                prot_oid,
                                                tr_exc,
                                            )
                                    enriched_prot = {
                                        **prot_resp,
                                        "orderId": prot_resp.get("orderId", prot_oid),
                                        "type": str(prot_resp.get("type") or "STOP_LOSS_LIMIT").upper(),
                                        "fills": fills_p,
                                    }
                                    if prot_st == "FILLED" and prot_exec <= _ZERO and pos_qty > _ZERO:
                                        enriched_prot["executedQty"] = self.filters.format_decimal(pos_qty)
                                        prot_exec = pos_qty
                                    try:
                                        rem_after_prot = self._round_qty(
                                            sym, max(_ZERO, pos_qty - prot_exec), order_type="MARKET"
                                        )
                                    except KeyError:
                                        rem_after_prot = max(_ZERO, pos_qty - prot_exec)
                                    rem_is_dust = rem_after_prot <= _ZERO
                                    if not rem_is_dust:
                                        try:
                                            rem_is_dust = not self.filters.is_valid_order(
                                                sym,
                                                prot_px if prot_px > _ZERO else fallback_exit,
                                                rem_after_prot,
                                                order_type="MARKET",
                                            )[0]
                                        except KeyError:
                                            rem_is_dust = False
                                    if prot_st == "FILLED" or pos_qty <= _ZERO or rem_is_dust:
                                        with self._lock:
                                            self._tracked_orders.pop(prot_oid, None)
                                            self.state.remove_order(prot_oid)
                                        settled = self._finalize_exit_order_fill(
                                            sym,
                                            pos,
                                            enriched_prot,
                                            pos_qty,
                                            "exchange_stop",
                                            prot_px if prot_px > _ZERO else fallback_exit,
                                            entry_dec,
                                            pos.get("id"),
                                        )
                                        if settled is not None and not settled.get("partial"):
                                            closed_positions += 1
                                            continue
                                        if settled is not None and settled.get("partial"):
                                            pos = self.state.get_position(sym) or pos
                                            pos_qty = _to_decimal(pos.get("quantity"))
                                    else:
                                        probed_pnl, probed_fee = self._compute_net_realized_pnl(
                                            entry_price=entry_dec,
                                            exit_price=prot_px,
                                            executed_qty=prot_exec,
                                            entry_fee_usdt=_ZERO,
                                            exit_fills=fills_p,
                                            quote_asset=quote_asset,
                                            symbol=sym,
                                        )
                                        self._apply_protective_partial_fill(
                                            sym,
                                            pos,
                                            pos.get("id"),
                                            pos_qty,
                                            prot_exec,
                                            probed_pnl,
                                            entry_dec,
                                            prot_px,
                                            was_prot_canceled=True,
                                            probed_fee=probed_fee,
                                            prot_order=enriched_prot,
                                            protective_oid=prot_oid,
                                        )
                                        pos_qty = _to_decimal(pos.get("quantity"))
                                elif prot_st in _TERMINAL_ORDER_STATUSES:
                                    self._clear_protective_order_id(sym, pos, pos.get("id"))

                    avail_qty = pos_qty
                    locked_base = locked_balances.get(base_asset, _ZERO)
                    try:
                        if base_asset in free_balances:
                            avail_qty = min(pos_qty, free_balances[base_asset])
                        else:
                            with self._lock:
                                state_bal = Decimal(str(self.state.get_asset_balance(base_asset)))
                            if state_bal > _ZERO:
                                avail_qty = min(pos_qty, state_bal)
                        sell_qty = self._round_qty(sym, avail_qty, order_type="MARKET")
                    except KeyError:
                        sell_qty = avail_qty

                    try:
                        valid_panic, _ = self.filters.is_valid_order(sym, fallback_exit, sell_qty, order_type="MARKET")
                        is_dust_panic = sell_qty <= _ZERO or not valid_panic
                    except KeyError:
                        is_dust_panic = sell_qty <= _ZERO

                    if is_dust_panic:
                        if locked_base > _ZERO or prot_cancel_failed or prot_probe_uncertain:
                            msg = (
                                f"CRITICAL: Cannot panic-liquidate {sym}: {base_asset} has locked={locked_base} "
                                f"(free={free_balances.get(base_asset, _ZERO)}, "
                                f"prot_cancel_failed={prot_cancel_failed}, "
                                f"prot_probe_uncertain={prot_probe_uncertain}); "
                                f"keeping position OPEN to prevent orphaning live inventory"
                            )
                            logger.critical(msg)
                            self._notify(
                                f"panic_locked_inventory:{sym}",
                                f"CRITICAL: Panic Exit Blocked for {sym}",
                                msg,
                                level="CRITICAL",
                            )
                            errors.append(msg)
                            continue
                        if pos.get("id") is not None:
                            self.db.close_position(
                                int(pos["id"]),
                                realized_pnl=0.0,
                                status="CLOSED_DUST",
                                exit_reason="dust",
                            )
                        with self._lock:
                            self.state.remove_position(sym)
                            self._clear_hwm_tracking(pos, sym=sym)
                            self._flush_pending_partial_pnl(sym)
                        closed_positions += 1
                        logger.warning("Panic closed dust position %s: qty=%s below exchange minimums", sym, sell_qty)
                        continue

                    p_arr_mid, p_spread = self._current_depth_snapshot(sym)
                    if p_arr_mid is None:
                        p_arr_mid = fallback_exit
                    p_submit_ms = int(time.time() * 1000)
                    order = self.ws_client.market_sell(sym, self.filters.format_decimal(sell_qty))
                    p_fill_ms = int(order.get("transactTime") or order.get("updateTime") or int(time.time() * 1000))
                    exit_price = _compute_avg_fill_price(order, fallback_exit)
                    executed_qty = _to_decimal(order.get("executedQty"))
                    order_id = str(order.get("orderId", ""))
                    status = str(order.get("status", "FILLED")).upper()
                    p_otype = str(order.get("type", "MARKET")).upper()
                    exit_fills = order.get("fills") or []
                    p_tca = self._compute_tca_fields(
                        sym,
                        "SELL",
                        p_otype,
                        exit_price,
                        executed_qty,
                        fills=exit_fills,
                        arrival_mid_price=p_arr_mid,
                        spread_bps=p_spread,
                        signal_price=fallback_exit,
                        decision_ts_ms=p_submit_ms,
                        submit_ts_ms=p_submit_ms,
                        fill_ts_ms=p_fill_ms if executed_qty > _ZERO else None,
                        strategy_id=pos.get("strategy_id"),
                    )

                    self._upsert_trade_audit(
                        order_id=order_id,
                        symbol=sym,
                        side="SELL",
                        order_type=p_otype,
                        price=float(exit_price),
                        quantity=float(sell_qty),
                        executed_qty=float(executed_qty),
                        status=status,
                        client_order_id=str(order.get("clientOrderId", "")),
                        cummulative_quote_qty=float(_to_decimal(order.get("cummulativeQuoteQty"))),
                        **p_tca,
                    )
                    if status == "FILLED":
                        self._record_sync_audit(order_id, p_tca)

                    if executed_qty <= _ZERO:
                        msg = (
                            f"Panic sell for {sym} returned executedQty=0 "
                            f"(status={status}, orderId={order_id}); position left open"
                        )
                        logger.warning(msg)
                        errors.append(msg)
                        continue

                    entry_fee_usdt = Decimal(str(pos.get("entry_fee_usdt", "0") or "0"))
                    exit_fills = order.get("fills") or []
                    if executed_qty < sell_qty or (locked_base > _ZERO and executed_qty < pos_qty):
                        try:
                            remaining = self._round_qty(
                                sym, max(_ZERO, pos_qty - executed_qty), order_type="MARKET"
                            )
                        except KeyError:
                            remaining = max(_ZERO, pos_qty - executed_qty)
                        try:
                            rem_valid = (
                                remaining > _ZERO
                                and self.filters.is_valid_order(sym, exit_price, remaining, order_type="MARKET")[0]
                            )
                        except KeyError:
                            rem_valid = remaining > _ZERO
                        if rem_valid and pos_qty > _ZERO:
                            part_fee = entry_fee_usdt * executed_qty / pos_qty
                            part_pnl, part_total_fee = self._compute_net_realized_pnl(
                                entry_price=entry_dec,
                                exit_price=exit_price,
                                executed_qty=executed_qty,
                                entry_fee_usdt=part_fee,
                                exit_fills=exit_fills,
                                quote_asset=quote_asset,
                                symbol=sym,
                            )
                            rem_fee = max(_ZERO, entry_fee_usdt - part_fee)
                            pos_id_int = int(pos["id"]) if pos.get("id") is not None else None
                            trade_group_id = str(
                                pos.get("trade_group_id")
                                or (f"pos_{pos_id_int}" if pos_id_int else f"grp_{uuid.uuid4().hex[:12]}")
                            )
                            steps_json = str(pos.get("executed_grid_steps_json") or "[]")
                            self._record_partial_leg_db(
                                position_id=pos_id_int,
                                symbol=sym,
                                entry_price=float(entry_dec),
                                sold_qty=float(executed_qty),
                                remaining_qty=float(remaining),
                                remaining_entry_fee_usdt=float(rem_fee),
                                realized_pnl=float(part_pnl),
                                fee_usdt=float(part_total_fee),
                                exit_reason="PANIC_CLOSE_PARTIAL",
                                trade_group_id=trade_group_id,
                                executed_grid_steps_json=steps_json,
                                high_water_mark=float(pos.get("high_water_mark", entry_dec)),
                                stop_loss_price=float(pos.get("stop_loss_price", entry_dec)),
                                take_profit_price=float(pos.get("take_profit_price", exit_price)),
                                exit_slippage_bps=p_tca.get("realized_slippage_bps"),
                                strategy_id=pos.get("strategy_id"),
                                clear_protective_order_id=True,
                            )
                            with self._lock:
                                pos["quantity"] = float(remaining)
                                pos["entry_fee_usdt"] = float(rem_fee)
                                pos["trade_group_id"] = trade_group_id
                                pos["protective_order_id"] = None
                                self.state.set_position(sym, pos)
                                self.state.add_realized_pnl(float(part_pnl))
                                self._record_trade_result(
                                    sym,
                                    part_pnl,
                                    is_partial=True,
                                    notional_usdt=float(entry_dec * executed_qty),
                                )
                            msg = f"Partial panic sell for {sym}: sold {executed_qty}, {remaining} remains open"
                            logger.warning(msg)
                            errors.append(msg)
                            continue

                    net_pnl_dec, total_fee_dec = self._compute_net_realized_pnl(
                        entry_price=entry_dec,
                        exit_price=exit_price,
                        executed_qty=executed_qty,
                        entry_fee_usdt=entry_fee_usdt,
                        exit_fills=exit_fills,
                        quote_asset=quote_asset,
                        symbol=sym,
                    )
                    realized_pnl = float(net_pnl_dec)
                    if pos.get("id") is not None:
                        self._close_position_record(
                            int(pos["id"]),
                            realized_pnl=realized_pnl,
                            status="CLOSED",
                            fee_usdt=float(total_fee_dec),
                            exit_reason="PANIC_CLOSE",
                            exit_slippage_bps=p_tca.get("realized_slippage_bps"),
                        )

                    with self._lock:
                        self.state.remove_position(sym)
                        self._clear_hwm_tracking(pos, sym=sym)
                        self.state.add_realized_pnl(realized_pnl)
                        self._record_trade_result(
                            sym,
                            Decimal(str(realized_pnl)),
                            notional_usdt=float(entry_dec * executed_qty),
                        )
                    closed_positions += 1
                    logger.warning(
                        "Panic closed %s: qty=%s exit=%s pnl=%.4f USDT",
                        sym,
                        self.filters.format_decimal(executed_qty),
                        self.filters.format_decimal(exit_price),
                        realized_pnl,
                    )
                except Exception as exc:
                    msg = f"Failed to panic close position {sym}: {exc}"
                    logger.error(msg)
                    errors.append(msg)
                finally:
                    with self._lock:
                        self._in_flight_symbols.discard(sym)

            return {
                "canceled_orders": canceled_orders,
                "closed_positions": closed_positions,
                "errors": errors,
            }
        finally:
            self._panic_in_progress.clear()

    def _get_free_balance(self, asset: str) -> Optional[Decimal]:
        """Fetch free balance for an asset from REST account info, returning None on error."""
        try:
            account = self.rest_client.get_account() or {}
        except Exception as exc:
            logger.debug("Could not fetch account balances for %s: %s", asset, exc)
            return None
        target = asset.strip().upper()
        for item in account.get("balances", []):
            if str(item.get("asset", "")).strip().upper() == target:
                return _to_decimal(item.get("free"))
        return None

    def _compute_net_realized_pnl(
        self,
        entry_price: Decimal,
        exit_price: Decimal,
        executed_qty: Decimal,
        entry_fee_usdt: Decimal,
        exit_fills: list[dict[str, Any]],
        quote_asset: str = "USDT",
        symbol: str = "",
    ) -> tuple[Decimal, Decimal]:
        """Compute net realized PnL after deducting quote, base, or BNB exit commissions."""
        gross_pnl = (exit_price - entry_price) * executed_qty
        base_asset = ""
        if symbol:
            base_asset, resolved_q = self._get_symbol_assets(symbol)
            if not quote_asset:
                quote_asset = resolved_q
        exit_fee_usdt = _ZERO
        for fill in exit_fills:
            comm = _to_decimal(fill.get("commission", "0"))
            comm_asset = str(fill.get("commissionAsset", "")).upper()
            fill_px = _to_decimal(fill.get("price"), default=exit_price)
            conv = self._commission_to_quote_usdt(
                comm, comm_asset, fill_px, base_asset, quote_asset, include_base=True
            )
            if conv > _ZERO:
                exit_fee_usdt += conv
            elif comm > _ZERO and comm_asset == "BNB":
                risk_cfg = getattr(getattr(self, "config", None), "risk", None)
                est_pct = getattr(risk_cfg, "estimated_fee_rate_pct", 0.1) if risk_cfg is not None else 0.1
                est_rate = _to_decimal(est_pct, Decimal("0.1")) / Decimal("100")
                fill_q = _to_decimal(fill.get("qty"), default=executed_qty)
                exit_fee_usdt += (fill_q * fill_px) * est_rate
        total_fee_usdt = entry_fee_usdt + exit_fee_usdt
        net_pnl = gross_pnl - total_fee_usdt
        return net_pnl, total_fee_usdt

    def reconcile_positions_with_exchange(self) -> dict[str, int]:
        """Reconcile DB open positions and orphan balances against exchange account."""
        account = self.rest_client.get_account()
        balances: dict[str, Decimal] = {}
        for item in account.get("balances", []):
            asset = str(item.get("asset", "")).upper()
            if not asset:
                continue
            free = _to_decimal(item.get("free"))
            locked = _to_decimal(item.get("locked"))
            balances[asset] = free + locked

        closed_stale = 0
        adopted_orphans = 0
        ignored_manual = 0

        open_positions = self.db.get_open_positions()
        open_symbols: set[str] = set()

        for pos in open_positions:
            symbol = str(pos.get("symbol", "")).upper()
            if not symbol:
                continue
            open_symbols.add(symbol)
            with self._lock:
                if symbol in self._in_flight_symbols:
                    continue
                self._in_flight_symbols.add(symbol)

            try:
                try:
                    base_asset = self.filters.get_base_asset(symbol).strip().upper()
                except KeyError:
                    base_asset = ""
                if not base_asset:
                    base_asset = symbol[:-4] if symbol.endswith("USDT") else symbol
                actual_balance = balances.get(base_asset, _ZERO)
                sym_filters = self.filters.get_filters(symbol)
                min_qty = (
                    _to_decimal(getattr(sym_filters, "min_qty", None))
                    if sym_filters is not None
                    else _ZERO
                )
                is_empty_balance = (
                    actual_balance <= _ZERO
                    if (sym_filters is None or min_qty <= _ZERO)
                    else actual_balance < min_qty
                )

                if is_empty_balance:
                    try:
                        acct2 = self.rest_client.get_account()
                        recheck = _ZERO
                        for item in acct2.get("balances", []):
                            if str(item.get("asset", "")).upper() == base_asset:
                                recheck = _to_decimal(item.get("free")) + _to_decimal(item.get("locked"))
                    except Exception as exc:
                        logger.warning("Reconcile recheck failed for %s; keeping position: %s", symbol, exc)
                        continue
                    still_held = (
                        recheck > _ZERO
                        if (sym_filters is None or min_qty <= _ZERO)
                        else recheck >= min_qty
                    )
                    if still_held:
                        continue

                    realized_pnl = 0.0
                    total_fee = 0.0
                    exit_reason = "reconciled_empty"
                    exit_slippage_bps: Optional[float] = None
                    had_fill = False
                    protective_oid = pos.get("protective_order_id")
                    if protective_oid is not None:
                        try:
                            probed = self.rest_client.get_order(symbol, order_id=int(protective_oid))
                            if str(probed.get("status", "")).upper() == "FILLED":
                                exec_qty = _to_decimal(probed.get("executedQty"))
                                if exec_qty > _ZERO:
                                    entry_dec = _to_decimal(pos.get("entry_price"))
                                    exit_price = _compute_avg_fill_price(probed, entry_dec)
                                    entry_fee_usdt = Decimal(str(pos.get("entry_fee_usdt", "0") or "0"))
                                    _base_asset, quote_asset = self._get_symbol_assets(symbol)
                                    exit_fills = list(probed.get("fills") or [])
                                    if not exit_fills and callable(getattr(self.rest_client, "get_my_trades", None)):
                                        try:
                                            my_trades = (
                                                self.rest_client.get_my_trades(
                                                    symbol, order_id=int(protective_oid)
                                                )
                                                or []
                                            )
                                            exit_fills = [
                                                {
                                                    "price": t.get("price", str(exit_price)),
                                                    "qty": t.get("qty", str(exec_qty)),
                                                    "commission": t.get("commission", "0"),
                                                    "commissionAsset": t.get("commissionAsset", ""),
                                                    "isMaker": t.get("isMaker"),
                                                }
                                                for t in my_trades
                                                if isinstance(t, dict)
                                            ]
                                        except Exception as tr_exc:
                                            logger.warning(
                                                "Failed to fetch myTrades for reconciled order %s/%s: %s",
                                                symbol,
                                                protective_oid,
                                                tr_exc,
                                            )
                                    net_pnl_dec, total_fee_dec = self._compute_net_realized_pnl(
                                        entry_price=entry_dec,
                                        exit_price=exit_price,
                                        executed_qty=exec_qty,
                                        entry_fee_usdt=entry_fee_usdt,
                                        exit_fills=exit_fills,
                                        quote_asset=quote_asset,
                                        symbol=symbol,
                                    )
                                    prot_sl_ref = _to_decimal(pos.get("stop_loss_price"))
                                    rec_fill_ms = int(probed.get("updateTime") or probed.get("time") or int(time.time() * 1000))
                                    rec_otype = str(probed.get("type", "STOP_LOSS_LIMIT")).upper()
                                    rec_tca = self._compute_tca_fields(
                                        symbol,
                                        "SELL",
                                        rec_otype,
                                        exit_price,
                                        exec_qty,
                                        fills=exit_fills,
                                        arrival_mid_price=prot_sl_ref if prot_sl_ref > _ZERO else exit_price,
                                        fill_ts_ms=rec_fill_ms,
                                        strategy_id=pos.get("strategy_id"),
                                    )
                                    self._upsert_trade_audit(
                                        order_id=str(probed.get("orderId", protective_oid)),
                                        symbol=symbol,
                                        side="SELL",
                                        order_type=rec_otype,
                                        price=float(exit_price),
                                        quantity=float(_to_decimal(probed.get("origQty"), default=exec_qty)),
                                        executed_qty=float(exec_qty),
                                        status="FILLED",
                                        client_order_id=str(probed.get("clientOrderId", "")),
                                        cummulative_quote_qty=float(
                                            _to_decimal(probed.get("cummulativeQuoteQty"))
                                        ),
                                        **rec_tca,
                                    )
                                    exit_slippage_bps = rec_tca.get("realized_slippage_bps")
                                    realized_pnl = float(net_pnl_dec)
                                    total_fee = float(total_fee_dec)
                                    exit_reason = "protective_stop_reconciled"
                                    had_fill = True
                        except Exception as probe_exc:
                            logger.warning(
                                "Failed to probe protective order %s during reconcile for %s: %s",
                                protective_oid,
                                symbol,
                                probe_exc,
                            )

                    self._close_position_record(
                        position_id=int(pos["id"]),
                        realized_pnl=realized_pnl,
                        fee_usdt=total_fee,
                        exit_reason=exit_reason,
                        exit_slippage_bps=exit_slippage_bps,
                    )
                    with self._lock:
                        self.state.remove_position(symbol)
                        self._clear_hwm_tracking(pos)
                        if had_fill:
                            self.state.add_realized_pnl(realized_pnl)
                            self._record_trade_result(
                                symbol,
                                Decimal(str(realized_pnl)),
                                notional_usdt=float(entry_dec * exec_qty),
                            )
                    closed_stale += 1
                    logger.warning(
                        "Reconciled stale position %s (id=%s): exchange balance %s < min_qty %s (pnl=%.4f)",
                        symbol,
                        pos.get("id"),
                        actual_balance,
                        min_qty,
                        realized_pnl,
                    )
            finally:
                with self._lock:
                    self._in_flight_symbols.discard(symbol)

        if self.config.risk.enable_orphan_adoption:
            since_iso = (
                datetime.now(timezone.utc)
                - timedelta(hours=self.config.risk.orphan_adopt_window_hours)
            ).isoformat()

            monitored = (
                self.state.get_monitored_symbols()
                if hasattr(self.state, "get_monitored_symbols")
                else []
            )
            candidate_symbols = {
                s.strip().upper()
                for s in (list(self.config.exchange.symbols) + list(monitored))
                if s and s.strip()
            }
            for symbol in sorted(candidate_symbols):
                if symbol in open_symbols:
                    continue
                with self._lock:
                    if (
                        symbol in self._in_flight_symbols
                        or symbol in self._pending_entries
                        or symbol in self._unknown_entries
                        or self.state.get_position(symbol) is not None
                    ):
                        continue
                    self._in_flight_symbols.add(symbol)
                try:
                    base_asset, _ = self._get_symbol_assets(symbol)
                    actual_balance = balances.get(base_asset, _ZERO)
                    sym_filters = self.filters.get_filters(symbol)
                    min_qty = sym_filters.min_qty if sym_filters is not None else _ZERO

                    if actual_balance < min_qty or actual_balance <= _ZERO:
                        continue

                    recent_buys = self.db.get_recent_bot_buys(symbol, since_iso)
                    matched_buy: Optional[dict[str, Any]] = None
                    for buy in recent_buys:
                        buy_ts = str(buy.get("timestamp", ""))
                        if isinstance(self.db, DatabaseManager) and self.db.is_buy_consumed_by_position_or_exit(symbol, buy_ts):
                            continue
                        exec_qty = _to_decimal(buy.get("executed_qty"))
                        if exec_qty <= _ZERO:
                            continue
                        diff_ratio = abs(actual_balance - exec_qty) / exec_qty
                        if diff_ratio <= Decimal("0.05"):
                            matched_buy = buy
                            break

                    if matched_buy is not None:
                        entry_price = _to_decimal(matched_buy.get("price"))
                        if entry_price <= _ZERO:
                            cum_quote = _to_decimal(matched_buy.get("cummulative_quote_qty"))
                            exec_qty = _to_decimal(matched_buy.get("executed_qty"))
                            if exec_qty > _ZERO and cum_quote > _ZERO:
                                entry_price = cum_quote / exec_qty
                        if entry_price <= _ZERO:
                            logger.warning(
                                "Skipping orphan adoption for %s: invalid entry_price=%s",
                                symbol,
                                entry_price,
                            )
                            continue
                        entry_fee_usdt = _ZERO
                        raw_fee_usdt = matched_buy.get("fee_usdt")
                        if raw_fee_usdt is not None:
                            entry_fee_usdt = max(_ZERO, _to_decimal(raw_fee_usdt))
                        if entry_fee_usdt <= _ZERO:
                            _b_asset, q_asset = self._get_symbol_assets(symbol)
                            raw_comm = _to_decimal(matched_buy.get("commission"))
                            comm_asset = str(
                                matched_buy.get("commissionAsset")
                                or matched_buy.get("commission_asset")
                                or matched_buy.get("fee_asset")
                                or ""
                            ).strip().upper()
                            if raw_comm > _ZERO:
                                if not comm_asset or comm_asset == q_asset:
                                    entry_fee_usdt = raw_comm
                                else:
                                    conv = self._commission_to_quote_usdt(
                                        raw_comm, comm_asset, entry_price, _b_asset, q_asset, include_base=True
                                    )
                                    if conv > _ZERO:
                                        entry_fee_usdt = conv
                                    elif comm_asset == "BNB":
                                        est_rate = _to_decimal(
                                            getattr(self.config.risk, "estimated_fee_rate_pct", 0.1)
                                        ) / Decimal("100")
                                        entry_fee_usdt = (actual_balance * entry_price) * est_rate
                            elif isinstance(matched_buy.get("fills"), list):
                                for fill in matched_buy["fills"]:
                                    if not isinstance(fill, dict):
                                        continue
                                    f_comm = _to_decimal(fill.get("commission"))
                                    if f_comm <= _ZERO:
                                        continue
                                    f_asset = str(fill.get("commissionAsset", "")).strip().upper()
                                    f_px = _to_decimal(fill.get("price"), default=entry_price)
                                    conv = self._commission_to_quote_usdt(
                                        f_comm, f_asset, f_px, _b_asset, q_asset, include_base=True
                                    )
                                    if conv > _ZERO:
                                        entry_fee_usdt += conv
                        atr_val = self._compute_symbol_atr(symbol)
                        try:
                            take_profit, stop_loss = self.risk_manager.compute_protection_levels(
                                entry_price, atr_value=atr_val
                            )
                        except TypeError:
                            take_profit, stop_loss = self.risk_manager.compute_protection_levels(entry_price)
                        try:
                            take_profit = self.filters.round_price(symbol, take_profit)
                            stop_loss = self.filters.round_price(symbol, stop_loss)
                        except KeyError:
                            pass
                        qty_float = float(actual_balance)
                        entry_float = float(entry_price)
                        sl_float = float(stop_loss)
                        tp_float = float(take_profit)
                        entry_fee_float = float(entry_fee_usdt)
                        opened_at_iso = datetime.now(timezone.utc).isoformat()
                        pos_id = self._create_position_record(
                            symbol=symbol,
                            entry_price=entry_float,
                            quantity=qty_float,
                            high_water_mark=entry_float,
                            stop_loss_price=sl_float,
                            initial_stop_loss_price=sl_float,
                            take_profit_price=tp_float,
                            entry_fee_usdt=entry_fee_float,
                        )
                        adopted_pos: dict[str, Any] = {
                            "id": pos_id,
                            "symbol": symbol,
                            "side": "BUY",
                            "quantity": qty_float,
                            "entry_price": entry_float,
                            "entry_fee_usdt": entry_fee_float,
                            "high_water_mark": entry_float,
                            "stop_loss_price": sl_float,
                            "initial_stop_loss_price": sl_float,
                            "take_profit_price": tp_float,
                            "status": "OPEN",
                            "opened_at": opened_at_iso,
                        }
                        self.state.set_position(symbol, adopted_pos)
                        if pos_id is not None:
                            with self._lock:
                                self._last_hwm_persisted[int(pos_id)] = (entry_float, time.monotonic())
                        if self.config.risk.enable_exchange_stop_loss:
                            market_ref = self._get_market_ref_price(symbol, adopted_pos, fallback=entry_price)
                            if market_ref > _ZERO and stop_loss >= market_ref:
                                logger.warning(
                                    "Skipping protective stop for adopted orphan %s: stop_loss=%s >= market_ref=%s (next tick will handle exit)",
                                    symbol,
                                    stop_loss,
                                    market_ref,
                                )
                            else:
                                try:
                                    oid = self._place_protective_stop(
                                        symbol, actual_balance, stop_loss, market_ref
                                    )
                                    if oid is not None:
                                        adopted_pos["protective_order_id"] = oid
                                        if pos_id is not None:
                                            self.db.update_position(
                                                int(pos_id), protective_order_id=oid
                                            )
                                        with self._lock:
                                            self.state.set_position(symbol, adopted_pos)
                                except Exception as stop_exc:
                                    logger.warning(
                                        "Failed to place protective stop for adopted orphan %s: %s",
                                        symbol,
                                        stop_exc,
                                    )
                        adopted_orphans += 1
                        logger.info(
                            "Adopted orphan position %s (qty=%s, entry=%s) from bot order %s",
                            symbol,
                            qty_float,
                            entry_float,
                            matched_buy.get("order_id"),
                        )
                    else:
                        ignored_manual += 1
                        logger.info(
                            "Ignored manual/unproven balance for %s (balance=%s): no recent bot BUY proof",
                            symbol,
                            actual_balance,
                        )
                finally:
                    with self._lock:
                        self._in_flight_symbols.discard(symbol)

        return {
            "closed_stale": closed_stale,
            "adopted_orphans": adopted_orphans,
            "ignored_manual": ignored_manual,
        }

    def _find_open_position(self, position_id: int) -> Optional[dict[str, Any]]:
        for pos in self.db.get_open_positions():
            if int(pos.get("id", -1)) == int(position_id):
                return dict(pos)
        return None

    def _close_manual_sync(self, position_id: int) -> dict[str, Any]:
        with self._lock:
            pos = self._find_open_position(position_id)
            if pos is None:
                raise LookupError(f"Open position {position_id} not found")
            sym = str(pos["symbol"]).upper()
            state_pos = self.state.get_position(sym)
            if state_pos is not None and int(state_pos.get("id", -1)) == int(position_id):
                pos = {**pos, **state_pos}
            if sym in self._in_flight_symbols:
                raise RuntimeError(f"Order already in flight for {sym}")
            raw_qty = _to_decimal(pos.get("quantity", 0))
            if raw_qty <= _ZERO:
                raise ValueError(f"Position {position_id} ({sym}) has zero quantity")
            depth = self.state.get_depth(sym)
            entry_dec = _to_decimal(pos.get("entry_price"))
            mid = _to_decimal(depth.get("mid_price")) if depth else _ZERO
            mid_dec = mid if mid > _ZERO else entry_dec
            try:
                sell_qty = self._round_qty(sym, raw_qty, order_type="MARKET")
                valid_exit, _reason = self.filters.is_valid_order(
                    sym, mid_dec, sell_qty, order_type="MARKET"
                )
                is_dust = sell_qty <= _ZERO or not valid_exit
            except KeyError:
                sell_qty = raw_qty
                is_dust = sell_qty <= _ZERO
            self._in_flight_symbols.add(sym)
        try:
            if is_dust:
                settled_dust = self._close_dust_position(
                    sym,
                    pos,
                    int(position_id),
                    raw_qty,
                    sell_qty,
                    mid_dec,
                    context_reason="manual",
                )
                if settled_dust is not None:
                    return {
                        "position_id": int(position_id),
                        "symbol": sym,
                        "status": "PARTIAL" if settled_dust.get("partial") else "CLOSED",
                        "partial": bool(settled_dust.get("partial", False)),
                        "realized_pnl": settled_dust["realized_pnl"],
                        "order": settled_dust.get("order"),
                    }
                return {
                    "position_id": int(position_id),
                    "symbol": sym,
                    "status": "CLOSED_DUST",
                    "partial": False,
                    "realized_pnl": 0.0,
                    "order": None,
                }
            result = self._exit_position(sym, pos, sell_qty, "manual", mid_dec, entry_dec, int(position_id))
            if result is None:
                raise RuntimeError(f"Manual close of {sym} did not fill; position left open")
            status_out = "PARTIAL" if result.get("partial") else "CLOSED"
            return {
                "position_id": int(position_id),
                "symbol": sym,
                "status": status_out,
                "partial": bool(result.get("partial", False)),
                "realized_pnl": result["realized_pnl"],
                "order": result["order"],
            }
        finally:
            with self._lock:
                self._in_flight_symbols.discard(sym)

    async def close_position_manual(self, position_id: int) -> dict[str, Any]:
        """Manually close an open position via the shared exit path (run in a thread)."""
        return await asyncio.to_thread(self._close_manual_sync, position_id)

    def update_position_stops(
        self,
        position_id: int,
        stop_loss_price: Optional[float] = None,
        take_profit_price: Optional[float] = None,
    ) -> dict[str, Any]:
        """Update stop_loss_price and/or take_profit_price for an open position."""
        if stop_loss_price is None and take_profit_price is None:
            raise ValueError("At least one of stop_loss_price or take_profit_price must be provided")
        updates: dict[str, Any] = {}
        for name, val in (("stop_loss_price", stop_loss_price), ("take_profit_price", take_profit_price)):
            if val is None:
                continue
            f = float(val)
            if not math.isfinite(f) or f <= 0:
                raise ValueError(f"{name} must be a finite number > 0")
            updates[name] = f

        sl_changed = False
        prev_sl: Optional[float] = None
        prev_tp: Optional[float] = None
        with self._lock:
            pos = self._find_open_position(position_id)
            if pos is None:
                raise LookupError(f"Open position {position_id} not found")
            sym = str(pos["symbol"]).upper()
            if sym in self._in_flight_symbols:
                raise RuntimeError(f"Order already in flight for {sym}")
            for col in ("stop_loss_price", "take_profit_price"):
                if col in updates:
                    try:
                        rounded_val = float(self.filters.round_price(sym, Decimal(str(updates[col]))))
                        if rounded_val > 0:
                            updates[col] = rounded_val
                    except KeyError:
                        pass
            depth = self.state.get_depth(sym)
            mid_px = (
                float(depth["mid_price"])
                if depth and float(depth.get("mid_price", 0) or 0) > 0
                else 0.0
            )
            best_bid = (
                float(depth["best_bid"])
                if depth and float(depth.get("best_bid", 0) or 0) > 0
                else 0.0
            )
            tp_ref = mid_px if mid_px > 0 else float(pos["entry_price"])
            sl_ref = best_bid if best_bid > 0 else tp_ref
            prev_sl = float(pos["stop_loss_price"])
            prev_tp = float(pos["take_profit_price"])
            sl = updates.get("stop_loss_price", prev_sl)
            tp = updates.get("take_profit_price", prev_tp)
            if not (sl < sl_ref and tp_ref < tp):
                raise ValueError(
                    f"Require stop_loss ({sl}) < market_ref ({sl_ref}) and price ({tp_ref}) < take_profit ({tp})"
                )
            self.db.update_position(int(position_id), **updates)
            state_pos = self.state.get_position(sym)
            if state_pos is not None and int(state_pos.get("id", -1)) == int(position_id):
                state_pos.update(updates)
                self.state.set_position(sym, state_pos)
            sl_changed = "stop_loss_price" in updates and pos.get("protective_order_id") is not None or (
                "stop_loss_price" in updates and self.config.risk.enable_exchange_stop_loss
            )
            if sl_changed:
                self._in_flight_symbols.add(sym)

        if sl_changed:
            try:
                amend_outcome = self._amend_protective_stop(
                    sym, updates["stop_loss_price"], old_sl=prev_sl, already_in_flight=True
                )
                if amend_outcome == "filled":
                    raise LookupError("Position already closed while updating stop-loss")
                if amend_outcome == "unprotected":
                    logger.critical(
                        "CRITICAL: update_position_stops for %s (id=%s) left position UNPROTECTED (sl=%s prev_sl=%s)",
                        sym,
                        position_id,
                        updates["stop_loss_price"],
                        prev_sl,
                    )
                    self._notify(
                        f"protective_stop_missing:{sym}",
                        f"Unprotected position {sym}",
                        f"Manual SL update to {updates['stop_loss_price']} could not re-arm exchange protective stop",
                        level="CRITICAL",
                    )
                    raise RuntimeError(
                        "Exchange protective stop could not be re-armed; position is unprotected"
                    )
                if amend_outcome in ("unchanged", "restored") and pos.get("protective_order_id") is not None:
                    # Rollback local SL change since existing/restored exchange protective order stays at prev_sl
                    with self._lock:
                        self.db.update_position(int(position_id), stop_loss_price=prev_sl)
                        st_pos = self.state.get_position(sym)
                        if st_pos is not None and int(st_pos.get("id", -1)) == int(position_id):
                            st_pos["stop_loss_price"] = prev_sl
                            self.state.set_position(sym, st_pos)
                    raise RuntimeError(f"Failed to amend exchange protective stop for {sym}; reverted SL to {prev_sl}")
            finally:
                with self._lock:
                    self._in_flight_symbols.discard(sym)

        return {
            "position_id": int(position_id),
            "symbol": sym,
            "stop_loss_price": updates.get("stop_loss_price", prev_sl),
            "take_profit_price": updates.get("take_profit_price", prev_tp),
        }
