"""Polymorphic local shadow / paper execution engine backed by live L2 orderbook depth."""

from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal, ROUND_DOWN
import json
import logging
import threading
import time
from typing import Any, Callable, Optional

from core.filters import SymbolFilterCache
from core.json_fast import USING_ORJSON

logger = logging.getLogger(__name__)

_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")
_TERMINAL_STATUSES = frozenset({"FILLED", "CANCELED", "REJECTED", "EXPIRED"})
_WALLET_STATE_KEY = "paper_wallet_v1"
_MAX_HISTORY = 500


def _to_dec(value: Any, default: Decimal = _ZERO) -> Decimal:
    if value is None or isinstance(value, bool):
        return default
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else default
    except Exception:
        return default


def _fmt_dec(d: Decimal) -> str:
    txt = format(d.normalize(), "f")
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return txt or "0"


class PaperBrokerError(RuntimeError):
    """Structured error carrying Binance-compatible negative error code for error_taxonomy."""

    def __init__(self, code: int, message: str, *, data: Optional[dict[str, Any]] = None) -> None:
        super().__init__(f"code={code} {message}")
        self.code = code
        self.data = data


class PaperExecutionBroker:
    """Drop-in local shadow broker implementing SpeedExecutionEngine contract on live L2 depth."""

    is_paper_broker: bool = True

    def __init__(
        self,
        *,
        depth_engine: Any,
        filters: SymbolFilterCache,
        db: Any = None,
        state: Any = None,
        config: Any = None,
        testnet: bool = False,
        initial_usdt: Decimal | float | None = None,
        maker_fee_pct: Decimal | float | None = None,
        taker_fee_pct: Decimal | float | None = None,
        latency_ms: int | None = None,
        on_execution_report: Optional[Callable[[dict[str, Any]], None]] = None,
        buy_fee_in_base: bool = True,
    ) -> None:
        self.depth_engine = depth_engine
        self.filters = filters
        self.db = db
        self.state = state
        self.config = config
        self.testnet = bool(testnet)
        self.buy_fee_in_base = bool(buy_fee_in_base)

        raw_init = (
            initial_usdt
            if initial_usdt is not None
            else getattr(config, "shadow_initial_usdt", 1000.0)
        )
        raw_maker = (
            maker_fee_pct
            if maker_fee_pct is not None
            else getattr(config, "shadow_maker_fee_pct", getattr(config, "estimated_fee_rate_pct", 0.1))
        )
        raw_taker = (
            taker_fee_pct
            if taker_fee_pct is not None
            else getattr(config, "shadow_taker_fee_pct", getattr(config, "estimated_fee_rate_pct", 0.1))
        )
        raw_lat = latency_ms if latency_ms is not None else getattr(config, "shadow_latency_ms", 0)

        self.initial_usdt = max(Decimal("1"), _to_dec(raw_init, Decimal("1000")))
        self.maker_fee_rate = max(_ZERO, _to_dec(raw_maker, Decimal("0.1"))) / _HUNDRED
        self.taker_fee_rate = max(_ZERO, _to_dec(raw_taker, Decimal("0.1"))) / _HUNDRED
        self.latency_ms = max(0, min(5000, int(raw_lat or 0)))

        self._on_execution_report = on_execution_report
        self._lock = threading.RLock()
        self._started = False
        self._balances: dict[str, dict[str, Decimal]] = {
            "USDT": {"free": self.initial_usdt, "locked": _ZERO}
        }
        self._open_orders: dict[int, dict[str, Any]] = {}
        self._order_history: OrderedDict[int, dict[str, Any]] = OrderedDict()
        self._cid_to_oid: dict[str, int] = {}
        self._next_order_id = 9_000_000_001
        self._next_trade_id = 8_000_000_001
        self._orders_filled = 0
        self._latencies_ms: list[float] = []

        self._load_wallet_from_db()
        self._sync_balances_to_state()

    # --- Lifecycle & telemetry contract (SpeedExecutionEngine parity) ---

    def start(self) -> None:
        self._started = True
        self._sync_balances_to_state()

    def stop(self) -> None:
        with self._lock:
            self._persist_wallet_locked()
            self._started = False

    def probe_heartbeat(self) -> bool:
        return True

    def should_rotate(self, _max_age_seconds: int = 82800) -> bool:
        return False

    def rotate(self) -> None:
        return None

    def is_user_stream_stale(self, _stale_seconds: float = 30.0) -> bool:
        return False

    def has_open_orders(self, symbol: Optional[str] = None) -> bool:
        with self._lock:
            if not self._open_orders:
                return False
            if symbol is None:
                return True
            sym_up = symbol.strip().upper()
            return any(rec["symbol"] == sym_up for rec in self._open_orders.values())

    def get_metrics(self) -> dict[str, Any]:
        avg_lat = round(sum(self._latencies_ms) / len(self._latencies_ms), 2) if self._latencies_ms else 0.0
        with self._lock:
            return {
                "execution_backend": "shadow_local",
                "started": self._started,
                "ws_orders_ok": self._orders_filled,
                "rest_failovers": 0,
                "open_shadow_orders": len(self._open_orders),
                "avg_order_latency_ms": avg_lat,
                "last_order_latency_ms": round(self._latencies_ms[-1], 2) if self._latencies_ms else 0.0,
                "using_orjson": USING_ORJSON,
            }

    # --- Persistence & balance sync ---

    def _load_wallet_from_db(self) -> None:
        if self.db is None or not callable(getattr(self.db, "get_risk_state", None)):
            return
        try:
            saved = self.db.get_risk_state(_WALLET_STATE_KEY)
        except Exception as exc:
            logger.warning("Failed loading shadow wallet state: %s", exc)
            return
        if not isinstance(saved, dict):
            return
        raw_bals = saved.get("balances")
        if isinstance(raw_bals, dict) and raw_bals:
            loaded_bals: dict[str, dict[str, Decimal]] = {}
            for asset, entry in raw_bals.items():
                if not isinstance(entry, dict):
                    continue
                free = max(_ZERO, _to_dec(entry.get("free"), _ZERO))
                locked = max(_ZERO, _to_dec(entry.get("locked"), _ZERO))
                # Ephemeral _open_orders are cleared across process restarts, so reclaim stale locks cleanly.
                loaded_bals[str(asset).upper()] = {"free": free + locked, "locked": _ZERO}
            if "USDT" not in loaded_bals:
                loaded_bals["USDT"] = {"free": self.initial_usdt, "locked": _ZERO}
            self._balances = loaded_bals
        if saved.get("next_order_id"):
            self._next_order_id = max(self._next_order_id, int(saved["next_order_id"]))
        if saved.get("next_trade_id"):
            self._next_trade_id = max(self._next_trade_id, int(saved["next_trade_id"]))

    def _persist_wallet_locked(self) -> None:
        if self.db is None or not callable(getattr(self.db, "set_risk_state", None)):
            return
        payload = {
            "balances": {
                asset: {"free": _fmt_dec(vals["free"]), "locked": _fmt_dec(vals["locked"])}
                for asset, vals in self._balances.items()
                if vals["free"] > _ZERO or vals["locked"] > _ZERO or asset == "USDT"
            },
            "next_order_id": self._next_order_id,
            "next_trade_id": self._next_trade_id,
        }
        try:
            self.db.set_risk_state(_WALLET_STATE_KEY, payload)
        except Exception as exc:
            logger.warning("Failed persisting shadow wallet state: %s", exc)

    def _sync_balances_to_state(self, assets: Optional[set[str]] = None) -> None:
        if self.state is None or not callable(getattr(self.state, "update_balance", None)):
            return
        with self._lock:
            items = [
                (a, float(v["free"]))
                for a, v in self._balances.items()
                if assets is None or a in assets
            ]
        for asset, free_val in items:
            self.state.update_balance(asset, free_val)

    def _asset_pair(self, symbol: str) -> tuple[str, str]:
        sym = symbol.strip().upper()
        flt = self.filters.get_filters(sym) if self.filters is not None else None
        if flt is not None and flt.base_asset:
            return flt.base_asset.upper(), (flt.quote_asset or "USDT").upper()
        if sym.endswith("USDT") and len(sym) > 4:
            return sym[:-4], "USDT"
        return sym, "USDT"

    def _round_qty(self, symbol: str, qty: Decimal, order_type: str = "LIMIT") -> Decimal:
        if self.filters is not None and self.filters.get_filters(symbol) is not None:
            try:
                return self.filters.round_qty(symbol, qty, order_type=order_type)
            except TypeError:
                return self.filters.round_qty(symbol, qty)
        return qty.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)

    def _round_price(self, symbol: str, price: Decimal) -> Decimal:
        if self.filters is not None and self.filters.get_filters(symbol) is not None:
            return self.filters.round_price(symbol, price)
        return price.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)

    def _ensure_asset_locked(self, asset: str) -> dict[str, Decimal]:
        key = asset.strip().upper()
        slot = self._balances.get(key)
        if slot is None:
            slot = {"free": _ZERO, "locked": _ZERO}
            self._balances[key] = slot
        return slot

    def _gen_ids_locked(self, prefix: str, client_order_id: Optional[str]) -> tuple[int, str]:
        oid = self._next_order_id
        self._next_order_id += 1
        cid = client_order_id or f"{prefix}-shdw-{oid}"
        return oid, cid

    def _next_tid_locked(self) -> int:
        tid = self._next_trade_id
        self._next_trade_id += 1
        return tid

    def _record_latency(self, elapsed_ms: float) -> None:
        self._latencies_ms.append(elapsed_ms)
        if len(self._latencies_ms) > 50:
            self._latencies_ms.pop(0)

    def _simulate_latency(self) -> None:
        if self.latency_ms > 0:
            time.sleep(self.latency_ms / 1000.0)

    def _save_order_record_locked(self, order: dict[str, Any]) -> None:
        oid = int(order["orderId"])
        cid = str(order.get("clientOrderId", ""))
        snap = dict(order)
        self._order_history[oid] = snap
        while len(self._order_history) > _MAX_HISTORY:
            old_oid, _ = self._order_history.popitem(last=False)
            self._cid_to_oid = {k: v for k, v in self._cid_to_oid.items() if v != old_oid}
        if cid:
            self._cid_to_oid[cid] = oid

    def _to_public_order_dict(self, order: dict[str, Any]) -> dict[str, Any]:
        return {
            "orderId": int(order["orderId"]),
            "clientOrderId": str(order.get("clientOrderId", "")),
            "symbol": str(order["symbol"]),
            "side": str(order["side"]),
            "type": str(order["type"]),
            "status": str(order["status"]),
            "price": _fmt_dec(order["price"]),
            "stopPrice": _fmt_dec(order["stopPrice"]) if "stopPrice" in order and order["stopPrice"] > _ZERO else "0",
            "origQty": _fmt_dec(order["origQty"]),
            "executedQty": _fmt_dec(order["executedQty"]),
            "cummulativeQuoteQty": _fmt_dec(order["cummulativeQuoteQty"]),
            "time": int(order["time"]),
            "updateTime": int(order["updateTime"]),
            "fills": [dict(f) for f in order.get("fills", [])],
        }

    def _walk_asks_for_quote(
        self, sym: str, asks: tuple[Any, ...] | list[Any], target_quote: Decimal, max_price: Optional[Decimal] = None
    ) -> tuple[Decimal, Decimal, list[tuple[Decimal, Decimal]]]:
        """Walk ask levels for a BUY quote notional; returns (filled_qty, spent_quote, legs)."""
        rem_quote = target_quote
        total_qty = _ZERO
        total_quote = _ZERO
        legs: list[tuple[Decimal, Decimal]] = []
        for level in asks:
            if rem_quote <= _ZERO or len(level) < 2:
                break
            px = _to_dec(level[0])
            avail_qty = _to_dec(level[1])
            if px <= _ZERO or avail_qty <= _ZERO:
                continue
            if max_price is not None and px > max_price:
                break
            lvl_quote = px * avail_qty
            take_quote = min(rem_quote, lvl_quote)
            take_qty = take_quote / px
            total_qty += take_qty
            total_quote += take_quote
            rem_quote -= take_quote
            legs.append((px, take_qty))
        rounded_qty = self._round_qty(sym, total_qty, order_type="MARKET")
        if rounded_qty <= _ZERO:
            return _ZERO, _ZERO, []
        if total_qty > _ZERO and rounded_qty < total_qty:
            scale = rounded_qty / total_qty
            scaled_legs: list[tuple[Decimal, Decimal]] = []
            scaled_quote = _ZERO
            qty_left = rounded_qty
            for idx, (px, lq) in enumerate(legs):
                part = qty_left if idx == len(legs) - 1 else (lq * scale)
                scaled_legs.append((px, part))
                scaled_quote += px * part
                qty_left -= part
            return rounded_qty, scaled_quote, scaled_legs
        return rounded_qty, total_quote, legs

    def _walk_asks_for_qty(
        self, sym: str, asks: tuple[Any, ...] | list[Any], target_qty: Decimal, max_price: Optional[Decimal] = None
    ) -> tuple[Decimal, Decimal, list[tuple[Decimal, Decimal]]]:
        rem_qty = target_qty
        total_qty = _ZERO
        total_quote = _ZERO
        legs: list[tuple[Decimal, Decimal]] = []
        for level in asks:
            if rem_qty <= _ZERO or len(level) < 2:
                break
            px = _to_dec(level[0])
            avail_qty = _to_dec(level[1])
            if px <= _ZERO or avail_qty <= _ZERO:
                continue
            if max_price is not None and px > max_price:
                break
            take_qty = min(rem_qty, avail_qty)
            total_qty += take_qty
            total_quote += take_qty * px
            rem_qty -= take_qty
            legs.append((px, take_qty))
        rounded_qty = self._round_qty(sym, total_qty)
        if rounded_qty <= _ZERO:
            return _ZERO, _ZERO, []
        if total_qty > _ZERO and rounded_qty < total_qty:
            vwap = total_quote / total_qty
            return rounded_qty, rounded_qty * vwap, [(vwap, rounded_qty)]
        return rounded_qty, total_quote, legs

    def _walk_bids_for_qty(
        self,
        sym: str,
        bids: tuple[Any, ...] | list[Any],
        target_qty: Decimal,
        min_price: Optional[Decimal] = None,
        order_type: str = "LIMIT",
    ) -> tuple[Decimal, Decimal, list[tuple[Decimal, Decimal]]]:
        rem_qty = target_qty
        total_qty = _ZERO
        total_quote = _ZERO
        legs: list[tuple[Decimal, Decimal]] = []
        for level in bids:
            if rem_qty <= _ZERO or len(level) < 2:
                break
            px = _to_dec(level[0])
            avail_qty = _to_dec(level[1])
            if px <= _ZERO or avail_qty <= _ZERO:
                continue
            if min_price is not None and px < min_price:
                break
            take_qty = min(rem_qty, avail_qty)
            total_qty += take_qty
            total_quote += take_qty * px
            rem_qty -= take_qty
            legs.append((px, take_qty))
        rounded_qty = self._round_qty(sym, total_qty, order_type=order_type)
        if rounded_qty <= _ZERO:
            return _ZERO, _ZERO, []
        if total_qty > _ZERO and rounded_qty < total_qty:
            vwap = total_quote / total_qty
            return rounded_qty, rounded_qty * vwap, [(vwap, rounded_qty)]
        return rounded_qty, total_quote, legs

    # --- Order Execution API (ws_client contract) ---

    def market_buy(
        self,
        symbol: str,
        quote_order_qty: str,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        self._simulate_latency()
        sym = symbol.strip().upper()
        target_quote = _to_dec(quote_order_qty)
        if target_quote <= _ZERO:
            raise PaperBrokerError(-1013, f"Invalid quoteOrderQty {quote_order_qty!r}")

        _, asks = self.depth_engine.get_orderbook(sym)
        if not asks:
            raise PaperBrokerError(-2010, f"No L2 ask depth for {sym}")

        base_asset, quote_asset = self._asset_pair(sym)
        now_ms = int(time.time() * 1000)

        with self._lock:
            filled_qty, spent_quote, legs = self._walk_asks_for_quote(sym, asks, target_quote)
            if filled_qty <= _ZERO or spent_quote <= _ZERO:
                raise PaperBrokerError(-2010, f"Insufficient ask depth for {sym}")

            quote_slot = self._ensure_asset_locked(quote_asset)
            base_slot = self._ensure_asset_locked(base_asset)
            if self.buy_fee_in_base:
                total_comm = filled_qty * self.taker_fee_rate
                comm_asset = base_asset
                if quote_slot["free"] < spent_quote:
                    raise PaperBrokerError(-2010, f"Account has insufficient virtual {quote_asset} balance")
                quote_slot["free"] -= spent_quote
                base_slot["free"] += max(_ZERO, filled_qty - total_comm)
            else:
                total_comm = spent_quote * self.taker_fee_rate
                comm_asset = quote_asset
                if quote_slot["free"] < (spent_quote + total_comm):
                    raise PaperBrokerError(-2010, f"Account has insufficient virtual {quote_asset} balance")
                quote_slot["free"] -= spent_quote + total_comm
                base_slot["free"] += filled_qty

            oid, cid = self._gen_ids_locked("mb", new_client_order_id)
            fills: list[dict[str, Any]] = []
            for idx, (px, lq) in enumerate(legs):
                leg_fee = total_comm * (lq / filled_qty) if idx < len(legs) - 1 else (
                    total_comm - sum((_to_dec(f["commission"]) for f in fills), _ZERO)
                )
                fills.append(
                    {
                        "price": _fmt_dec(px),
                        "qty": _fmt_dec(lq),
                        "commission": _fmt_dec(max(_ZERO, leg_fee)),
                        "commissionAsset": comm_asset,
                        "tradeId": self._next_tid_locked(),
                        "isMaker": False,
                        "time": now_ms,
                    }
                )
            avg_px = spent_quote / filled_qty
            order_rec = {
                "orderId": oid,
                "clientOrderId": cid,
                "symbol": sym,
                "side": "BUY",
                "type": "MARKET",
                "status": "FILLED",
                "price": avg_px,
                "stopPrice": _ZERO,
                "origQty": filled_qty,
                "executedQty": filled_qty,
                "cummulativeQuoteQty": spent_quote,
                "time": now_ms,
                "updateTime": now_ms,
                "fills": fills,
            }
            self._orders_filled += 1
            self._save_order_record_locked(order_rec)
            self._persist_wallet_locked()
            public_order = self._to_public_order_dict(order_rec)

        self._sync_balances_to_state({base_asset, quote_asset})
        self._record_latency((time.perf_counter() - t0) * 1000.0)
        return public_order

    def market_sell(
        self,
        symbol: str,
        quantity: str,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        self._simulate_latency()
        sym = symbol.strip().upper()
        req_qty = self._round_qty(sym, _to_dec(quantity), order_type="MARKET")
        if req_qty <= _ZERO:
            raise PaperBrokerError(-1013, f"Invalid market sell quantity {quantity!r}")

        bids, _ = self.depth_engine.get_orderbook(sym)
        if not bids:
            raise PaperBrokerError(-2010, f"No L2 bid depth for {sym}")

        base_asset, quote_asset = self._asset_pair(sym)
        now_ms = int(time.time() * 1000)

        with self._lock:
            base_slot = self._ensure_asset_locked(base_asset)
            if base_slot["free"] < req_qty:
                raise PaperBrokerError(-2010, f"Account has insufficient virtual {base_asset} balance")

            filled_qty, received_quote, legs = self._walk_bids_for_qty(
                sym, bids, req_qty, order_type="MARKET"
            )
            if filled_qty <= _ZERO or received_quote <= _ZERO:
                raise PaperBrokerError(-2010, f"Insufficient bid depth for {sym}")

            fee_usdt = received_quote * self.taker_fee_rate
            base_slot["free"] -= filled_qty
            quote_slot = self._ensure_asset_locked(quote_asset)
            quote_slot["free"] += max(_ZERO, received_quote - fee_usdt)

            oid, cid = self._gen_ids_locked("ms", new_client_order_id)
            fills: list[dict[str, Any]] = []
            for idx, (px, lq) in enumerate(legs):
                leg_fee = fee_usdt * (lq / filled_qty) if idx < len(legs) - 1 else (
                    fee_usdt - sum((_to_dec(f["commission"]) for f in fills), _ZERO)
                )
                fills.append(
                    {
                        "price": _fmt_dec(px),
                        "qty": _fmt_dec(lq),
                        "commission": _fmt_dec(max(_ZERO, leg_fee)),
                        "commissionAsset": quote_asset,
                        "tradeId": self._next_tid_locked(),
                        "isMaker": False,
                        "time": now_ms,
                    }
                )
            avg_px = received_quote / filled_qty
            order_rec = {
                "orderId": oid,
                "clientOrderId": cid,
                "symbol": sym,
                "side": "SELL",
                "type": "MARKET",
                "status": "FILLED",
                "price": avg_px,
                "stopPrice": _ZERO,
                "origQty": req_qty,
                "executedQty": filled_qty,
                "cummulativeQuoteQty": received_quote,
                "time": now_ms,
                "updateTime": now_ms,
                "fills": fills,
            }
            self._orders_filled += 1
            self._save_order_record_locked(order_rec)
            self._persist_wallet_locked()
            public_order = self._to_public_order_dict(order_rec)

        self._sync_balances_to_state({base_asset, quote_asset})
        self._record_latency((time.perf_counter() - t0) * 1000.0)
        return public_order

    def _level_volume_at(
        self,
        levels: tuple[Any, ...] | list[Any],
        limit_price: Decimal,
    ) -> tuple[Decimal, bool]:
        """Return (volume_at_exact_price, level_present_in_book)."""
        exact_vol = _ZERO
        found = False
        for lvl in levels:
            if len(lvl) < 2:
                continue
            px = _to_dec(lvl[0])
            if px == limit_price:
                exact_vol += _to_dec(lvl[1])
                found = True
        return exact_vol, found

    def _compute_queue_ahead(
        self,
        levels: tuple[Any, ...] | list[Any],
        limit_price: Decimal,
        default_qty: Decimal,
        *,
        side: str = "BUY",
    ) -> tuple[Decimal, Decimal]:
        """Return (queue_ahead_qty, exact_level_vol) at limit_price."""
        ahead_vol = _ZERO
        exact_vol = _ZERO
        is_sell = str(side).strip().upper() == "SELL"
        for lvl in levels:
            if len(lvl) < 2:
                continue
            px = _to_dec(lvl[0])
            qty = _to_dec(lvl[1])
            if px == limit_price:
                exact_vol += qty
                ahead_vol += qty
            elif (px < limit_price) if is_sell else (px > limit_price):
                # Better-priced levels ahead in the book must clear too
                ahead_vol += qty
        if ahead_vol > _ZERO:
            return ahead_vol, exact_vol
        return default_qty, _ZERO

    def _get_live_price_locked(self, sym: str) -> Decimal:
        """Return live market reference price (best_bid, fallback mid/last/best_ask) for validation."""
        bids: Any = ()
        asks: Any = ()
        if self.depth_engine is not None and callable(getattr(self.depth_engine, "get_orderbook", None)):
            try:
                bids, asks = self.depth_engine.get_orderbook(sym)
            except Exception:
                bids, asks = (), ()
        if bids and len(bids[0]) >= 2:
            best_bid = _to_dec(bids[0][0])
            if best_bid > _ZERO:
                return best_bid
        if self.state is not None:
            for attr in ("get_mid_price", "get_last_price", "get_price"):
                fn = getattr(self.state, attr, None)
                if callable(fn):
                    try:
                        px = _to_dec(fn(sym))
                        if px > _ZERO:
                            return px
                    except Exception:
                        pass
        if asks and len(asks[0]) >= 2:
            best_ask = _to_dec(asks[0][0])
            if best_ask > _ZERO:
                return best_ask
        return _ZERO

    def _place_limit_buy_locked(
        self,
        sym: str,
        qty: Decimal,
        price: Decimal,
        *,
        post_only: bool,
        new_client_order_id: Optional[str],
        bids: tuple[Any, ...] | list[Any],
        asks: tuple[Any, ...] | list[Any],
    ) -> dict[str, Any]:
        base_asset, quote_asset = self._asset_pair(sym)
        now_ms = int(time.time() * 1000)
        order_type = "LIMIT_MAKER" if post_only else "LIMIT"
        best_ask = _to_dec(asks[0][0]) if asks and len(asks[0]) >= 2 else None
        oid, cid = self._gen_ids_locked("lb", new_client_order_id)

        if post_only and best_ask is not None and best_ask > _ZERO and price >= best_ask:
            order_rec = {
                "orderId": oid,
                "clientOrderId": cid,
                "symbol": sym,
                "side": "BUY",
                "type": order_type,
                "status": "EXPIRED",
                "price": price,
                "stopPrice": _ZERO,
                "origQty": qty,
                "executedQty": _ZERO,
                "cummulativeQuoteQty": _ZERO,
                "time": now_ms,
                "updateTime": now_ms,
                "fills": [],
            }
            self._save_order_record_locked(order_rec)
            return self._to_public_order_dict(order_rec)

        filled_qty = _ZERO
        spent_quote = _ZERO
        fills: list[dict[str, Any]] = []
        quote_slot = self._ensure_asset_locked(quote_asset)
        base_slot = self._ensure_asset_locked(base_asset)

        max_reserve = (
            qty * price
            if self.buy_fee_in_base
            else (qty * price) * (_ONE + max(self.maker_fee_rate, self.taker_fee_rate))
        )
        if quote_slot["free"] < max_reserve:
            raise PaperBrokerError(-2010, f"Account has insufficient virtual {quote_asset} balance")

        if (not post_only) and best_ask is not None and best_ask > _ZERO and price >= best_ask:
            filled_qty, spent_quote, legs = self._walk_asks_for_qty(sym, asks, qty, max_price=price)
            if filled_qty > _ZERO:
                if self.buy_fee_in_base:
                    total_comm = filled_qty * self.taker_fee_rate
                    comm_asset = base_asset
                    quote_slot["free"] -= spent_quote
                    base_slot["free"] += max(_ZERO, filled_qty - total_comm)
                else:
                    total_comm = spent_quote * self.taker_fee_rate
                    comm_asset = quote_asset
                    quote_slot["free"] -= spent_quote + total_comm
                    base_slot["free"] += filled_qty
                self._orders_filled += 1
                for idx, (px, lq) in enumerate(legs):
                    leg_fee = total_comm * (lq / filled_qty) if idx < len(legs) - 1 else (
                        total_comm - sum((_to_dec(f["commission"]) for f in fills), _ZERO)
                    )
                    fills.append(
                        {
                            "price": _fmt_dec(px),
                            "qty": _fmt_dec(lq),
                            "commission": _fmt_dec(max(_ZERO, leg_fee)),
                            "commissionAsset": comm_asset,
                            "tradeId": self._next_tid_locked(),
                            "isMaker": False,
                            "time": now_ms,
                        }
                    )

        rem_qty = max(_ZERO, qty - filled_qty)
        if rem_qty <= _ZERO:
            order_rec = {
                "orderId": oid,
                "clientOrderId": cid,
                "symbol": sym,
                "side": "BUY",
                "type": order_type,
                "status": "FILLED",
                "price": price,
                "stopPrice": _ZERO,
                "origQty": qty,
                "executedQty": filled_qty,
                "cummulativeQuoteQty": spent_quote,
                "time": now_ms,
                "updateTime": now_ms,
                "fills": fills,
            }
            self._save_order_record_locked(order_rec)
            self._persist_wallet_locked()
            return self._to_public_order_dict(order_rec)

        lock_amount = (
            rem_qty * price
            if self.buy_fee_in_base
            else (rem_qty * price) * (_ONE + self.maker_fee_rate)
        )
        if quote_slot["free"] < lock_amount:
            raise PaperBrokerError(-2010, f"Account has insufficient virtual {quote_asset} balance")
        quote_slot["free"] -= lock_amount
        quote_slot["locked"] += lock_amount

        q_ahead, exact_vol = self._compute_queue_ahead(bids, price, rem_qty, side="BUY")
        _, level_present = self._level_volume_at(bids, price)
        status = "PARTIALLY_FILLED" if filled_qty > _ZERO else "NEW"
        order_rec = {
            "orderId": oid,
            "clientOrderId": cid,
            "symbol": sym,
            "side": "BUY",
            "type": order_type,
            "status": status,
            "price": price,
            "stopPrice": _ZERO,
            "origQty": qty,
            "executedQty": filled_qty,
            "cummulativeQuoteQty": spent_quote,
            "time": now_ms,
            "updateTime": now_ms,
            "fills": fills,
            "locked_quote_remaining": lock_amount,
            "queue_ahead_qty": q_ahead,
            "last_level_vol": exact_vol if level_present else None,
        }
        self._open_orders[oid] = order_rec
        self._save_order_record_locked(order_rec)
        self._persist_wallet_locked()
        return self._to_public_order_dict(order_rec)

    def limit_buy(
        self,
        symbol: str,
        quantity: str,
        price: str,
        time_in_force: str = "GTC",
        post_only: bool = False,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        del time_in_force
        t0 = time.perf_counter()
        self._simulate_latency()
        sym = symbol.strip().upper()
        qty_dec = self._round_qty(sym, _to_dec(quantity))
        price_dec = self._round_price(sym, _to_dec(price))
        if qty_dec <= _ZERO or price_dec <= _ZERO:
            raise PaperBrokerError(-1013, f"Invalid limit buy qty={quantity!r} price={price!r}")
        bids, asks = self.depth_engine.get_orderbook(sym)
        base_asset, quote_asset = self._asset_pair(sym)
        with self._lock:
            res = self._place_limit_buy_locked(
                sym,
                qty_dec,
                price_dec,
                post_only=bool(post_only),
                new_client_order_id=new_client_order_id,
                bids=bids or (),
                asks=asks or (),
            )
        self._sync_balances_to_state({base_asset, quote_asset})
        self._record_latency((time.perf_counter() - t0) * 1000.0)
        return res

    def _place_stop_loss_limit_sell_locked(
        self,
        sym: str,
        qty: Decimal,
        stop_price: Decimal,
        price: Decimal,
        *,
        new_client_order_id: Optional[str],
    ) -> dict[str, Any]:
        live_price = self._get_live_price_locked(sym)
        if live_price > _ZERO and stop_price >= live_price:
            raise PaperBrokerError(-2010, "Stop price would trigger immediately.")
        base_asset, _quote_asset = self._asset_pair(sym)
        now_ms = int(time.time() * 1000)
        base_slot = self._ensure_asset_locked(base_asset)
        if base_slot["free"] < qty:
            raise PaperBrokerError(-2010, f"Insufficient free {base_asset} for STOP_LOSS_LIMIT")
        base_slot["free"] -= qty
        base_slot["locked"] += qty
        oid, cid = self._gen_ids_locked("sll", new_client_order_id)
        order_rec = {
            "orderId": oid,
            "clientOrderId": cid,
            "symbol": sym,
            "side": "SELL",
            "type": "STOP_LOSS_LIMIT",
            "status": "NEW",
            "price": price,
            "stopPrice": stop_price,
            "origQty": qty,
            "executedQty": _ZERO,
            "cummulativeQuoteQty": _ZERO,
            "time": now_ms,
            "updateTime": now_ms,
            "fills": [],
            "stop_triggered": False,
        }
        self._open_orders[oid] = order_rec
        self._save_order_record_locked(order_rec)
        self._persist_wallet_locked()
        return self._to_public_order_dict(order_rec)

    def stop_loss_limit_sell(
        self,
        symbol: str,
        quantity: str,
        stop_price: str,
        price: str,
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        sym = symbol.strip().upper()
        qty_dec = self._round_qty(sym, _to_dec(quantity))
        stop_dec = self._round_price(sym, _to_dec(stop_price))
        price_dec = self._round_price(sym, _to_dec(price))
        if qty_dec <= _ZERO or stop_dec <= _ZERO or price_dec <= _ZERO:
            raise PaperBrokerError(-1013, "Invalid stop_loss_limit_sell parameters")
        base_asset, quote_asset = self._asset_pair(sym)
        with self._lock:
            res = self._place_stop_loss_limit_sell_locked(
                sym, qty_dec, stop_dec, price_dec, new_client_order_id=new_client_order_id
            )
        self._sync_balances_to_state({base_asset, quote_asset})
        self._record_latency((time.perf_counter() - t0) * 1000.0)
        return res

    def _cancel_order_locked(self, sym: str, order_id: int) -> dict[str, Any]:
        rec = self._open_orders.get(int(order_id))
        if rec is None or rec["symbol"] != sym:
            hist = self._order_history.get(int(order_id))
            if hist is not None and hist["symbol"] == sym:
                raise PaperBrokerError(-2011, f"Order {order_id} already {hist['status']}")
            raise PaperBrokerError(-2011, f"Unknown order {order_id} for {sym}")

        self._open_orders.pop(int(order_id), None)
        base_asset, quote_asset = self._asset_pair(sym)
        if rec["side"] == "BUY":
            locked_q = _to_dec(rec.pop("locked_quote_remaining", _ZERO))
            quote_slot = self._ensure_asset_locked(quote_asset)
            release = min(locked_q, quote_slot["locked"])
            quote_slot["locked"] -= release
            quote_slot["free"] += release
        else:
            rem_qty = max(_ZERO, rec["origQty"] - rec["executedQty"])
            base_slot = self._ensure_asset_locked(base_asset)
            release = min(rem_qty, base_slot["locked"])
            base_slot["locked"] -= release
            base_slot["free"] += release

        rec["status"] = "CANCELED"
        rec["updateTime"] = int(time.time() * 1000)
        self._save_order_record_locked(rec)
        self._persist_wallet_locked()
        return self._to_public_order_dict(rec)

    def cancel_order(self, symbol: str, order_id: int) -> dict[str, Any]:
        sym = symbol.strip().upper()
        base_asset, quote_asset = self._asset_pair(sym)
        with self._lock:
            res = self._cancel_order_locked(sym, int(order_id))
        self._sync_balances_to_state({base_asset, quote_asset})
        return res

    def cancel_replace_order(
        self,
        symbol: str,
        cancel_order_id: int,
        side: str,
        order_type: str,
        quantity: str,
        price: str,
        time_in_force: Optional[str] = "GTC",
        stop_price: Optional[str] = None,
        cancel_replace_mode: str = "STOP_ON_FAILURE",
        new_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        del time_in_force
        t0 = time.perf_counter()
        self._simulate_latency()
        sym = symbol.strip().upper()
        norm_side = side.strip().upper()
        norm_type = order_type.strip().upper()
        qty_dec = self._round_qty(sym, _to_dec(quantity))
        px_dec = self._round_price(sym, _to_dec(price))
        stop_dec = self._round_price(sym, _to_dec(stop_price)) if stop_price is not None else _ZERO
        bids, asks = self.depth_engine.get_orderbook(sym)
        base_asset, quote_asset = self._asset_pair(sym)

        cancel_succeeded = False
        cancel_resp: dict[str, Any] = {}
        new_resp: dict[str, Any] = {}
        sync_assets: set[str] = set()
        try:
            with self._lock:
                old_rec = self._open_orders.get(int(cancel_order_id))
                if old_rec is None or old_rec["symbol"] != sym:
                    hist = self._order_history.get(int(cancel_order_id))
                    hist_resp = (
                        self._to_public_order_dict(hist)
                        if (hist is not None and hist["symbol"] == sym)
                        else {}
                    )
                    if cancel_replace_mode.upper() == "STOP_ON_FAILURE":
                        return {
                            "cancelResult": "FAILURE",
                            "newOrderResult": "NOT_ATTEMPTED",
                            "cancelResponse": hist_resp,
                            "newOrderResponse": {},
                        }
                    cancel_resp = hist_resp
                else:
                    cancel_resp = self._cancel_order_locked(sym, int(cancel_order_id))
                    cancel_succeeded = True
                    sync_assets.update({base_asset, quote_asset})

                try:
                    if norm_side == "BUY" and norm_type in ("LIMIT", "LIMIT_MAKER"):
                        new_resp = self._place_limit_buy_locked(
                            sym,
                            qty_dec,
                            px_dec,
                            post_only=(norm_type == "LIMIT_MAKER"),
                            new_client_order_id=new_client_order_id,
                            bids=bids or (),
                            asks=asks or (),
                        )
                    elif norm_side == "SELL" and norm_type == "STOP_LOSS_LIMIT":
                        new_resp = self._place_stop_loss_limit_sell_locked(
                            sym, qty_dec, stop_dec, px_dec, new_client_order_id=new_client_order_id
                        )
                    else:
                        raise PaperBrokerError(-1102, f"Unsupported cancel_replace {norm_side}/{norm_type}")
                    sync_assets.update({base_asset, quote_asset})
                except PaperBrokerError as exc:
                    if cancel_succeeded:
                        raise PaperBrokerError(
                            -2021,
                            "Order cancel-replace partially failed.",
                            data={
                                "cancelResult": "SUCCESS",
                                "newOrderResult": "FAILURE",
                                "cancelResponse": cancel_resp,
                                "newOrderResponse": {"code": exc.code, "msg": str(exc)},
                            },
                        ) from exc
                    raise PaperBrokerError(
                        exc.code,
                        str(exc),
                        data={
                            "cancelResult": "FAILURE",
                            "newOrderResult": "FAILURE",
                            "cancelResponse": cancel_resp,
                            "newOrderResponse": {"code": exc.code, "msg": str(exc)},
                        },
                    ) from exc
        finally:
            if sync_assets:
                self._sync_balances_to_state(sync_assets)

        self._record_latency((time.perf_counter() - t0) * 1000.0)
        return {
            "cancelResult": "SUCCESS" if cancel_succeeded else "FAILURE",
            "newOrderResult": "SUCCESS",
            "cancelResponse": cancel_resp,
            "newOrderResponse": new_resp,
        }

    # --- Tick Matching & ExecutionReport Emission ---

    def _build_exec_report(
        self,
        rec: dict[str, Any],
        *,
        exec_type: str,
        last_qty: Decimal,
        last_price: Decimal,
        commission: Decimal,
        commission_asset: str,
        trade_id: int,
        ts_ms: int,
        is_maker: bool = False,
    ) -> dict[str, Any]:
        return {
            "e": "executionReport",
            "E": ts_ms,
            "T": ts_ms,
            "i": int(rec["orderId"]),
            "s": rec["symbol"],
            "S": rec["side"],
            "o": rec["type"],
            "p": _fmt_dec(rec["price"]),
            "q": _fmt_dec(rec["origQty"]),
            "z": _fmt_dec(rec["executedQty"]),
            "Z": _fmt_dec(rec["cummulativeQuoteQty"]),
            "X": rec["status"],
            "x": exec_type,
            "c": rec["clientOrderId"],
            "t": int(trade_id),
            "l": _fmt_dec(last_qty),
            "L": _fmt_dec(last_price),
            "n": _fmt_dec(commission),
            "N": commission_asset,
            "m": bool(is_maker),
        }

    def on_depth_tick(
        self,
        symbol: str,
        bids: tuple[Any, ...] | list[Any],
        asks: tuple[Any, ...] | list[Any],
        ts_ms: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Evaluate passive LIMIT & STOP_LOSS_LIMIT orders on L2 depth update and emit executionReports."""
        if not bids or not asks:
            return []
        sym = symbol.strip().upper()
        now_ms = int(ts_ms) if ts_ms is not None else int(time.time() * 1000)
        best_bid = _to_dec(bids[0][0])
        best_ask = _to_dec(asks[0][0])
        if best_bid <= _ZERO or best_ask <= _ZERO:
            return []

        base_asset, quote_asset = self._asset_pair(sym)
        reports: list[dict[str, Any]] = []
        changed_assets: set[str] = set()

        with self._lock:
            candidates = [rec for rec in self._open_orders.values() if rec["symbol"] == sym]
            for rec in candidates:
                oid = int(rec["orderId"])
                if rec["side"] == "BUY" and rec["type"] in ("LIMIT", "LIMIT_MAKER"):
                    lim_px = rec["price"]
                    rem_qty = rec["origQty"] - rec["executedQty"]
                    if rem_qty <= _ZERO:
                        self._open_orders.pop(oid, None)
                        continue

                    fill_qty = _ZERO
                    if best_ask < lim_px:
                        # Trade strictly through limit price -> fill full remaining qty at limit price
                        fill_qty = rem_qty
                    elif best_ask > lim_px and best_bid > lim_px:
                        # Resting bid is buried below a higher best_bid (or scrolled off top-10 bids):
                        # never decrement queue_ahead or treat off-book absence as consumption.
                        cur_vol, level_present = self._level_volume_at(bids, lim_px)
                        rec["last_level_vol"] = cur_vol if level_present else None
                        continue
                    else:
                        # Either best_ask == lim_px (touching our bid) OR best_bid <= lim_px (top-of-book bid hit)
                        cur_vol, level_present = self._level_volume_at(bids, lim_px)
                        prev_raw = rec.get("last_level_vol")
                        if prev_raw is None:
                            consumed = _ZERO
                        else:
                            prev_vol = _to_dec(prev_raw, cur_vol)
                            consumed = max(_ZERO, prev_vol - cur_vol)
                        rec["last_level_vol"] = (
                            cur_vol if level_present else (_ZERO if best_bid < lim_px else None)
                        )
                        if best_ask == lim_px and consumed == _ZERO:
                            # Touching our bid level depletes queue using available top ask pressure
                            ask_top_qty = _to_dec(asks[0][1])
                            consumed = ask_top_qty
                        if consumed > _ZERO:
                            q_ahead = _to_dec(rec.get("queue_ahead_qty"), _ZERO)
                            if q_ahead >= consumed:
                                rec["queue_ahead_qty"] = q_ahead - consumed
                            else:
                                overflow = consumed - q_ahead
                                rec["queue_ahead_qty"] = _ZERO
                                fill_qty = min(rem_qty, self._round_qty(sym, overflow))

                    if fill_qty <= _ZERO:
                        continue

                    fill_quote = fill_qty * lim_px
                    if self.buy_fee_in_base:
                        comm_val = fill_qty * self.maker_fee_rate
                        comm_asset = base_asset
                        needed = fill_quote
                        base_credit = max(_ZERO, fill_qty - comm_val)
                    else:
                        comm_val = fill_quote * self.maker_fee_rate
                        comm_asset = quote_asset
                        needed = fill_quote + comm_val
                        base_credit = fill_qty
                    locked_rem = _to_dec(rec.get("locked_quote_remaining"), _ZERO)
                    quote_slot = self._ensure_asset_locked(quote_asset)
                    base_slot = self._ensure_asset_locked(base_asset)

                    spend_from_locked = min(locked_rem, needed, quote_slot["locked"])
                    quote_slot["locked"] -= spend_from_locked
                    rec["locked_quote_remaining"] = max(_ZERO, locked_rem - spend_from_locked)
                    shortfall = needed - spend_from_locked
                    if shortfall > _ZERO and quote_slot["free"] >= shortfall:
                        quote_slot["free"] -= shortfall
                    base_slot["free"] += base_credit

                    rec["executedQty"] += fill_qty
                    rec["cummulativeQuoteQty"] += fill_quote
                    rec["updateTime"] = now_ms
                    tid = self._next_tid_locked()
                    rec.setdefault("fills", []).append(
                        {
                            "price": _fmt_dec(lim_px),
                            "qty": _fmt_dec(fill_qty),
                            "commission": _fmt_dec(comm_val),
                            "commissionAsset": comm_asset,
                            "tradeId": tid,
                            "isMaker": True,
                            "time": now_ms,
                        }
                    )
                    if (rec["origQty"] - rec["executedQty"]) <= _ZERO:
                        rec["status"] = "FILLED"
                        rem_locked = _to_dec(rec.pop("locked_quote_remaining", _ZERO))
                        refund = min(rem_locked, quote_slot["locked"])
                        quote_slot["locked"] -= refund
                        quote_slot["free"] += refund
                        self._open_orders.pop(oid, None)
                        self._orders_filled += 1
                    else:
                        rec["status"] = "PARTIALLY_FILLED"

                    self._save_order_record_locked(rec)
                    self._persist_wallet_locked()
                    changed_assets.update({base_asset, quote_asset})
                    reports.append(
                        self._build_exec_report(
                            rec,
                            exec_type="TRADE",
                            last_qty=fill_qty,
                            last_price=lim_px,
                            commission=comm_val,
                            commission_asset=comm_asset,
                            trade_id=tid,
                            ts_ms=now_ms,
                            is_maker=True,
                        )
                    )

                elif rec["side"] == "SELL" and rec["type"] in ("LIMIT", "LIMIT_MAKER"):
                    lim_px = rec["price"]
                    rem_qty = rec["origQty"] - rec["executedQty"]
                    if rem_qty <= _ZERO:
                        self._open_orders.pop(oid, None)
                        continue

                    fill_qty = _ZERO
                    if best_bid > lim_px:
                        fill_qty = rem_qty
                    elif best_bid < lim_px and best_ask < lim_px:
                        # Resting ask is buried above a cheaper best_ask (or scrolled off top-10 asks):
                        # never decrement queue_ahead when price drops below lim_px.
                        cur_vol, level_present = self._level_volume_at(asks, lim_px)
                        rec["last_level_vol"] = cur_vol if level_present else None
                        continue
                    else:
                        cur_vol, level_present = self._level_volume_at(asks, lim_px)
                        prev_raw = rec.get("last_level_vol")
                        if prev_raw is None:
                            consumed = _ZERO
                        else:
                            prev_vol = _to_dec(prev_raw, cur_vol)
                            consumed = max(_ZERO, prev_vol - cur_vol)
                        rec["last_level_vol"] = (
                            cur_vol if level_present else (_ZERO if best_ask > lim_px else None)
                        )
                        if best_bid == lim_px and consumed == _ZERO:
                            consumed = _to_dec(bids[0][1])
                        if consumed > _ZERO:
                            q_ahead = _to_dec(rec.get("queue_ahead_qty"), _ZERO)
                            if q_ahead >= consumed:
                                rec["queue_ahead_qty"] = q_ahead - consumed
                            else:
                                overflow = consumed - q_ahead
                                rec["queue_ahead_qty"] = _ZERO
                                fill_qty = min(rem_qty, self._round_qty(sym, overflow))

                    if fill_qty <= _ZERO:
                        continue

                    fill_quote = fill_qty * lim_px
                    fee_usdt = fill_quote * self.maker_fee_rate
                    base_slot = self._ensure_asset_locked(base_asset)
                    quote_slot = self._ensure_asset_locked(quote_asset)
                    base_slot["locked"] = max(_ZERO, base_slot["locked"] - fill_qty)
                    quote_slot["free"] += max(_ZERO, fill_quote - fee_usdt)

                    rec["executedQty"] += fill_qty
                    rec["cummulativeQuoteQty"] += fill_quote
                    rec["updateTime"] = now_ms
                    tid = self._next_tid_locked()
                    rec.setdefault("fills", []).append(
                        {
                            "price": _fmt_dec(lim_px),
                            "qty": _fmt_dec(fill_qty),
                            "commission": _fmt_dec(fee_usdt),
                            "commissionAsset": quote_asset,
                            "tradeId": tid,
                            "isMaker": True,
                            "time": now_ms,
                        }
                    )
                    if (rec["origQty"] - rec["executedQty"]) <= _ZERO:
                        rec["status"] = "FILLED"
                        self._open_orders.pop(oid, None)
                        self._orders_filled += 1
                    else:
                        rec["status"] = "PARTIALLY_FILLED"

                    self._save_order_record_locked(rec)
                    self._persist_wallet_locked()
                    changed_assets.update({base_asset, quote_asset})
                    reports.append(
                        self._build_exec_report(
                            rec,
                            exec_type="TRADE",
                            last_qty=fill_qty,
                            last_price=lim_px,
                            commission=fee_usdt,
                            commission_asset=quote_asset,
                            trade_id=tid,
                            ts_ms=now_ms,
                            is_maker=True,
                        )
                    )

                elif rec["side"] == "SELL" and rec["type"] == "STOP_LOSS_LIMIT":
                    stop_px = rec["stopPrice"]
                    lim_px = rec["price"]
                    rem_qty = rec["origQty"] - rec["executedQty"]
                    if rem_qty <= _ZERO:
                        self._open_orders.pop(oid, None)
                        continue
                    if not rec.get("stop_triggered") and best_bid <= stop_px:
                        rec["stop_triggered"] = True
                    if not rec.get("stop_triggered"):
                        continue

                    filled_qty, rec_quote, _ = self._walk_bids_for_qty(sym, bids, rem_qty, min_price=lim_px)
                    if filled_qty <= _ZERO or rec_quote <= _ZERO:
                        continue

                    fee_usdt = rec_quote * self.taker_fee_rate
                    base_slot = self._ensure_asset_locked(base_asset)
                    quote_slot = self._ensure_asset_locked(quote_asset)
                    base_slot["locked"] = max(_ZERO, base_slot["locked"] - filled_qty)
                    quote_slot["free"] += max(_ZERO, rec_quote - fee_usdt)

                    rec["executedQty"] += filled_qty
                    rec["cummulativeQuoteQty"] += rec_quote
                    rec["updateTime"] = now_ms
                    avg_px = rec_quote / filled_qty
                    tid = self._next_tid_locked()
                    rec.setdefault("fills", []).append(
                        {
                            "price": _fmt_dec(avg_px),
                            "qty": _fmt_dec(filled_qty),
                            "commission": _fmt_dec(fee_usdt),
                            "commissionAsset": quote_asset,
                            "tradeId": tid,
                            "isMaker": False,
                            "time": now_ms,
                        }
                    )
                    if (rec["origQty"] - rec["executedQty"]) <= _ZERO:
                        rec["status"] = "FILLED"
                        self._open_orders.pop(oid, None)
                        self._orders_filled += 1
                    else:
                        rec["status"] = "PARTIALLY_FILLED"

                    self._save_order_record_locked(rec)
                    self._persist_wallet_locked()
                    changed_assets.update({base_asset, quote_asset})
                    reports.append(
                        self._build_exec_report(
                            rec,
                            exec_type="TRADE",
                            last_qty=filled_qty,
                            last_price=avg_px,
                            commission=fee_usdt,
                            commission_asset=quote_asset,
                            trade_id=tid,
                            ts_ms=now_ms,
                            is_maker=False,
                        )
                    )

        if changed_assets:
            self._sync_balances_to_state(changed_assets)

        cb = self._on_execution_report
        if cb is not None and reports:
            for rep in reports:
                cb(rep)
        return reports

    # --- Query Contract (shared with PaperRestProxy) ---

    def get_account(self) -> dict[str, Any]:
        with self._lock:
            return {
                "canTrade": True,
                "balances": [
                    {
                        "asset": asset,
                        "free": _fmt_dec(vals["free"]),
                        "locked": _fmt_dec(vals["locked"]),
                    }
                    for asset, vals in sorted(self._balances.items())
                ],
            }

    def get_open_orders(self, symbol: Optional[str] = None) -> list[dict[str, Any]]:
        sym_up = symbol.strip().upper() if symbol else None
        with self._lock:
            return [
                self._to_public_order_dict(rec)
                for rec in self._open_orders.values()
                if sym_up is None or rec["symbol"] == sym_up
            ]

    def get_order(
        self,
        symbol: str,
        order_id: Optional[int] = None,
        orig_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        sym = symbol.strip().upper()
        with self._lock:
            rec: Optional[dict[str, Any]] = None
            if order_id is not None:
                rec = self._open_orders.get(int(order_id)) or self._order_history.get(int(order_id))
            elif orig_client_order_id:
                mapped_oid = self._cid_to_oid.get(orig_client_order_id)
                if mapped_oid is not None:
                    rec = self._open_orders.get(mapped_oid) or self._order_history.get(mapped_oid)
            if rec is None or rec["symbol"] != sym:
                raise PaperBrokerError(-2013, f"Order does not exist for {sym}")
            return self._to_public_order_dict(rec)

    def get_my_trades(
        self,
        symbol: str,
        *,
        order_id: Optional[int] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sym = symbol.strip().upper()
        norm_limit = max(1, min(1000, int(limit)))
        trades: list[dict[str, Any]] = []
        with self._lock:
            if order_id is not None:
                rec = self._open_orders.get(int(order_id)) or self._order_history.get(int(order_id))
                records = [rec] if rec is not None and rec["symbol"] == sym else []
            else:
                records = [rec for rec in self._order_history.values() if rec["symbol"] == sym]
            for rec in records:
                oid = int(rec["orderId"])
                is_buyer = rec.get("side") == "BUY"
                default_maker = rec.get("type") in ("LIMIT", "LIMIT_MAKER")
                fallback_ts = int(rec.get("updateTime") or rec.get("time") or 0)
                for f in rec.get("fills", []):
                    trades.append(
                        {
                            "symbol": sym,
                            "id": int(f.get("tradeId", oid)),
                            "orderId": oid,
                            "price": str(f.get("price", "0")),
                            "qty": str(f.get("qty", "0")),
                            "commission": str(f.get("commission", "0")),
                            "commissionAsset": str(f.get("commissionAsset", "")),
                            "time": int(f.get("time", fallback_ts)),
                            "isBuyer": is_buyer,
                            "isMaker": bool(f["isMaker"]) if "isMaker" in f else default_maker,
                        }
                    )
        return trades[-norm_limit:]

    def test_new_order(self, *, symbol: str, **kwargs: Any) -> dict[str, Any]:
        sym = symbol.strip().upper()
        if self.filters is not None and self.filters.get_filters(sym) is not None:
            px = _to_dec(kwargs.get("price"), _ZERO)
            qty = _to_dec(kwargs.get("quantity"), _ZERO)
            if px > _ZERO and qty > _ZERO:
                otype = str(kwargs.get("order_type") or kwargs.get("type") or "LIMIT").upper()
                ok, reason = self.filters.is_valid_order(sym, px, qty, order_type=otype)
                if not ok:
                    raise PaperBrokerError(-1013, f"Filter failure: {reason}")
        return {}


class PaperRestProxy:
    """Routes account/order REST calls to PaperExecutionBroker and public market data to BinanceRestClient."""

    def __init__(self, public_rest_client: Any, paper_broker: PaperExecutionBroker) -> None:
        self._public = public_rest_client
        self._broker = paper_broker

    def get_account(self) -> dict[str, Any]:
        return self._broker.get_account()

    def get_open_orders(self, symbol: Optional[str] = None) -> list[dict[str, Any]]:
        return self._broker.get_open_orders(symbol=symbol)

    def get_order(
        self,
        symbol: str,
        order_id: Optional[int] = None,
        orig_client_order_id: Optional[str] = None,
    ) -> dict[str, Any]:
        return self._broker.get_order(
            symbol, order_id=order_id, orig_client_order_id=orig_client_order_id
        )

    def cancel_order(self, symbol: str, order_id: int) -> dict[str, Any]:
        return self._broker.cancel_order(symbol, order_id)

    def get_my_trades(
        self,
        symbol: str,
        *,
        order_id: Optional[int] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self._broker.get_my_trades(symbol, order_id=order_id, limit=limit)

    def test_new_order(self, **kwargs: Any) -> dict[str, Any]:
        return self._broker.test_new_order(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._public, name)
