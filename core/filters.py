"""Exchange symbol filter cache with exact Decimal rounding and order validation."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _get_field(obj: Any, *names: str, default: Any = None) -> Any:
    """Retrieve a field by any of the given names from a dict or object."""
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            val = getattr(obj, name)
            if val is not None:
                return val
    return default


def to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if value is None or value == "":
        return default
    if isinstance(value, Decimal):
        return value if value.is_finite() else default
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else default
    except Exception:
        return default


_to_decimal = to_decimal


@dataclass(frozen=True)
class SymbolFilters:
    symbol: str
    base_asset: str
    quote_asset: str
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    min_notional: Decimal
    multiplier_down: Optional[Decimal] = None
    bid_multiplier_down: Optional[Decimal] = None
    ask_multiplier_down: Optional[Decimal] = None
    min_price: Decimal = Decimal("0")
    max_price: Decimal = Decimal("0")
    max_qty: Decimal = Decimal("0")
    market_min_qty: Decimal = Decimal("0")
    market_max_qty: Decimal = Decimal("0")
    market_step_size: Decimal = Decimal("0")
    max_notional: Decimal = Decimal("0")
    quote_precision: int = 8


class SymbolFilterCache:
    """Caches Binance symbol precision/notional filters and rounds prices/quantities."""

    def __init__(self, rest_client: Optional[Any] = None) -> None:
        self.rest_client = rest_client
        self._filters: dict[str, SymbolFilters] = {}
        self._lock = threading.RLock()

    def load(self, symbols: list[str]) -> None:
        if self.rest_client is None:
            raise ValueError("rest_client must be provided to call load()")
        exchange_info = self.rest_client.get_exchange_info(symbols)
        self.load_from_exchange_info(exchange_info)

    def ensure_loaded(self, symbols: list[str]) -> None:
        """Fetch exchange filters only for symbols not yet cached."""
        normalized: list[str] = []
        seen: set[str] = set()
        for sym in symbols:
            upper = sym.strip().upper()
            if upper and upper not in seen:
                seen.add(upper)
                normalized.append(upper)
        with self._lock:
            missing = [s for s in normalized if s not in self._filters]
        if not missing:
            return
        self.load(missing)

    def load_from_exchange_info(self, exchange_info: Any) -> None:
        if hasattr(exchange_info, "to_dict") and callable(exchange_info.to_dict):
            exchange_info = exchange_info.to_dict()
        elif hasattr(exchange_info, "model_dump") and callable(exchange_info.model_dump):
            exchange_info = exchange_info.model_dump(by_alias=True)

        parsed: dict[str, SymbolFilters] = {}
        symbols_list = _get_field(exchange_info, "symbols", default=[]) or []
        for sym_data in symbols_list:
            symbol = str(_get_field(sym_data, "symbol", default="")).upper()
            if not symbol:
                continue

            base_asset = str(_get_field(sym_data, "baseAsset", "base_asset", default=""))
            quote_asset = str(_get_field(sym_data, "quoteAsset", "quote_asset", default=""))
            raw_qp = _get_field(sym_data, "quoteAssetPrecision", "quote_asset_precision", "quotePrecision", "quote_precision", default=8)
            try:
                quote_precision = max(0, min(18, int(raw_qp)))
            except (TypeError, ValueError):
                quote_precision = 8

            tick_size = Decimal("0")
            min_price = Decimal("0")
            max_price = Decimal("0")
            step_size = Decimal("0")
            min_qty = Decimal("0")
            max_qty = Decimal("0")
            market_step_size = Decimal("0")
            market_min_qty = Decimal("0")
            market_max_qty = Decimal("0")
            min_notional = Decimal("0")
            max_notional = Decimal("0")
            bid_multiplier_down: Optional[Decimal] = None
            ask_multiplier_down: Optional[Decimal] = None

            filters = _get_field(sym_data, "filters", default=[]) or []
            for flt in filters:
                ftype = str(_get_field(flt, "filterType", "filter_type", default=""))
                if ftype == "PRICE_FILTER":
                    tick_size = _to_decimal(_get_field(flt, "tickSize", "tick_size"))
                    min_price = _to_decimal(_get_field(flt, "minPrice", "min_price"))
                    max_price = _to_decimal(_get_field(flt, "maxPrice", "max_price"))
                elif ftype == "LOT_SIZE":
                    step_size = _to_decimal(_get_field(flt, "stepSize", "step_size"))
                    min_qty = _to_decimal(_get_field(flt, "minQty", "min_qty"))
                    max_qty = _to_decimal(_get_field(flt, "maxQty", "max_qty"))
                elif ftype == "MARKET_LOT_SIZE":
                    market_step_size = _to_decimal(_get_field(flt, "stepSize", "step_size"))
                    market_min_qty = _to_decimal(_get_field(flt, "minQty", "min_qty"))
                    market_max_qty = _to_decimal(_get_field(flt, "maxQty", "max_qty"))
                elif ftype in ("NOTIONAL", "MIN_NOTIONAL"):
                    min_notional = _to_decimal(_get_field(flt, "minNotional", "min_notional"))
                    apply_max = _get_field(flt, "applyMaxToMarket", "apply_max_to_market", default=True)
                    raw_max_n = _get_field(flt, "maxNotional", "max_notional")
                    if raw_max_n is not None and apply_max is not False:
                        max_notional = _to_decimal(raw_max_n)
                elif ftype == "PERCENT_PRICE_BY_SIDE":
                    raw_bid_down = _get_field(flt, "bidMultiplierDown", "bid_multiplier_down")
                    raw_ask_down = _get_field(flt, "askMultiplierDown", "ask_multiplier_down")
                    if raw_bid_down is not None:
                        bid_multiplier_down = _to_decimal(raw_bid_down)
                    if raw_ask_down is not None:
                        ask_multiplier_down = _to_decimal(raw_ask_down)

            sell_multiplier_down = (
                ask_multiplier_down if ask_multiplier_down is not None else bid_multiplier_down
            )
            parsed[symbol] = SymbolFilters(
                symbol=symbol,
                base_asset=base_asset,
                quote_asset=quote_asset,
                tick_size=tick_size,
                step_size=step_size,
                min_qty=min_qty,
                min_notional=min_notional,
                multiplier_down=sell_multiplier_down,
                bid_multiplier_down=bid_multiplier_down,
                ask_multiplier_down=ask_multiplier_down,
                min_price=min_price,
                max_price=max_price,
                max_qty=max_qty,
                market_min_qty=market_min_qty,
                market_max_qty=market_max_qty,
                market_step_size=market_step_size,
                max_notional=max_notional,
                quote_precision=quote_precision,
            )

        with self._lock:
            self._filters.update(parsed)
            total = len(self._filters)

        logger.info("Loaded filters for %d symbols", total)

    def get_filters(self, symbol: str) -> Optional[SymbolFilters]:
        with self._lock:
            return self._filters.get(symbol.upper())

    def get_base_asset(self, symbol: str) -> str:
        flt = self.get_filters(symbol)
        if flt is None:
            raise KeyError(f"Unknown symbol: {symbol}")
        return flt.base_asset

    def round_price(self, symbol: str, price: Decimal) -> Decimal:
        flt = self.get_filters(symbol)
        if flt is None:
            raise KeyError(f"Unknown symbol: {symbol}")
        d_price = _to_decimal(price)
        if not d_price.is_finite() or d_price < 0:
            return Decimal("0")
        if flt.tick_size <= 0:
            return d_price
        return (d_price / flt.tick_size).to_integral_value(rounding=ROUND_DOWN) * flt.tick_size

    def clamp_stop_limit_price(
        self, symbol: str, ref_price: Decimal, limit_price: Decimal
    ) -> Decimal:
        """Clamp a protective STOP_LOSS_LIMIT sell price against PERCENT_PRICE_BY_SIDE askMultiplierDown."""
        flt = self.get_filters(symbol)
        if flt is None:
            raise KeyError(f"Unknown symbol: {symbol}")
        clamped = _to_decimal(limit_price)
        mult_down = flt.ask_multiplier_down if flt.ask_multiplier_down is not None else flt.multiplier_down
        if mult_down is not None and mult_down > 0:
            min_allowed = _to_decimal(ref_price) * mult_down
            if clamped < min_allowed:
                clamped = min_allowed
            rounded = self.round_price(symbol, clamped)
            if rounded < min_allowed and flt.tick_size > 0:
                rounded = (
                    (min_allowed / flt.tick_size).to_integral_value(rounding=ROUND_UP)
                    * flt.tick_size
                )
            return rounded
        return self.round_price(symbol, clamped)

    def round_qty(self, symbol: str, qty: Decimal, order_type: str = "LIMIT") -> Decimal:
        flt = self.get_filters(symbol)
        if flt is None:
            raise KeyError(f"Unknown symbol: {symbol}")
        d_qty = _to_decimal(qty)
        if not d_qty.is_finite() or d_qty < 0:
            return Decimal("0")
        is_mkt = str(order_type or "").upper() == "MARKET"
        step = flt.market_step_size if (is_mkt and flt.market_step_size > 0) else flt.step_size
        if step <= 0:
            return d_qty
        return (d_qty / step).to_integral_value(rounding=ROUND_DOWN) * step

    def round_quote_qty(self, symbol: str, quote_qty: Decimal) -> Decimal:
        """Round quoteOrderQty down to exchange quoteAssetPrecision to prevent -1111 errors."""
        d_quote = _to_decimal(quote_qty)
        if not d_quote.is_finite() or d_quote <= 0:
            return Decimal("0")
        flt = self.get_filters(symbol)
        prec = flt.quote_precision if flt is not None else 8
        step = Decimal("1").scaleb(-max(0, min(18, prec)))
        return (d_quote / step).to_integral_value(rounding=ROUND_DOWN) * step

    @staticmethod
    def format_decimal(value: Decimal) -> str:
        d = _to_decimal(value)
        if not d.is_finite() or d == 0:
            return "0"
        formatted = format(d, "f")
        if "." in formatted:
            formatted = formatted.rstrip("0").rstrip(".")
        if formatted in ("", "-0"):
            return "0"
        return formatted

    def is_valid_order(
        self,
        symbol: str,
        price: Decimal,
        qty: Decimal,
        order_type: str = "LIMIT",
    ) -> tuple[bool, str]:
        flt = self.get_filters(symbol)
        if flt is None:
            return False, f"Unknown symbol: {symbol}"

        try:
            d_price = price if isinstance(price, Decimal) else Decimal(str(price))
            d_qty = qty if isinstance(qty, Decimal) else Decimal(str(qty))
        except Exception:
            return False, "Non-numeric price or quantity"

        if not d_price.is_finite() or not d_qty.is_finite():
            return False, "Non-finite price or quantity"
        if d_price <= 0:
            return False, f"Invalid price: {d_price}"
        if flt.min_price > 0 and d_price < flt.min_price:
            return False, f"Price {d_price} is below min_price {flt.min_price}"
        if flt.max_price > 0 and d_price > flt.max_price:
            return False, f"Price {d_price} exceeds max_price {flt.max_price}"

        is_mkt = str(order_type or "").upper() == "MARKET"
        eff_min_qty = flt.market_min_qty if (is_mkt and flt.market_min_qty > 0) else flt.min_qty
        eff_max_qty = flt.market_max_qty if (is_mkt and flt.market_max_qty > 0) else flt.max_qty
        eff_step = flt.market_step_size if (is_mkt and flt.market_step_size > 0) else flt.step_size
        if d_qty < eff_min_qty or d_qty <= 0:
            return False, f"Quantity {d_qty} is below min_qty {eff_min_qty}"
        if eff_max_qty > 0 and d_qty > eff_max_qty:
            return False, f"Quantity {d_qty} exceeds max_qty {eff_max_qty}"
        if is_mkt and eff_step > 0 and (d_qty % eff_step) != 0:
            return False, f"Quantity {d_qty} is not aligned to market_step_size {eff_step}"

        notional = d_price * d_qty
        if notional < flt.min_notional:
            return False, f"Notional {notional} is below min_notional {flt.min_notional}"
        if flt.max_notional > 0 and notional > flt.max_notional:
            return False, f"Notional {notional} exceeds max_notional {flt.max_notional}"

        return True, "OK"
