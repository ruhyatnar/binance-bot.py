"""Pre-registered Donchian ensemble study (public market data only, no credentials).

Rules and pass criteria are fixed in docs/STRATEGY_COMPARISON.md section 4.
Nothing here is fitted or tuned. Weights decided at close[t] are filled at open[t+1].

    python -m scripts.trend_research
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import median, pstdev
from typing import Any

import httpx

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from core import history_store
from core.history_store import HistoricalKlineStore
from scripts import candidate_research as cr
from scripts import strategy_research as sr
from strategy.validation import deflated_sharpe_ratio

HOST = "https://data-api.binance.vision"
LOOKBACKS = (5, 10, 20, 30, 60, 90, 150, 250, 360)
TARGET_VOL, VOL_WINDOW, MAX_WEIGHT, REBALANCE = 0.25, 90, 1.0, 0.20
TOP_N, MIN_AGE, ENTRY_VOLUME, EXIT_VOLUME, MIN_MOVE = 20, 365, 2e6, 1e6, 0.005
NUM_TRIALS = 12
AFTER_PAPER = cr._ms("2025-04-01")
NOT_COINS = frozenset(
    "USDC BUSD TUSD USDP FDUSD DAI SUSD USDS USD1 USDE BFUSD XUSD UST USTC PAX AEUR EURI EUR GBP AUD "
    "TRY BRL WBTC WBETH BETH WBNB PAXG XAUT".split()
)


class Asset:
    """Per-symbol Donchian ensemble state, fed one daily close at a time."""

    def __init__(self) -> None:
        self.closes: list[float] = []
        self.stops: dict[int, float] = {}  # lookback -> trailing stop; present means long

    def step(self, close: float) -> None:
        self.closes.append(close)
        for n in LOOKBACKS:
            if len(self.closes) < n:
                continue
            window = self.closes[-n:]
            high, mid = max(window), (max(window) + min(window)) / 2
            if n in self.stops:
                if close <= self.stops[n]:
                    del self.stops[n]
                else:
                    self.stops[n] = max(self.stops[n], mid)
            elif close >= high and close > mid:
                self.stops[n] = mid

    def weight(self) -> float:
        if len(self.closes) <= VOL_WINDOW or not self.stops:
            return 0.0
        tail = self.closes[-VOL_WINDOW - 1 :]
        vol = pstdev([b / a - 1 for a, b in zip(tail, tail[1:])]) * math.sqrt(365)
        return (min(TARGET_VOL / vol, MAX_WEIGHT) if vol > 0 else MAX_WEIGHT) * len(self.stops) / len(LOOKBACKS)


def simulate(
    data: dict[str, list[dict[str, Any]]], cost: float, *, top_n: int = 0, hold: bool = False
) -> list[dict[str, Any]]:
    """Daily net portfolio returns. ``top_n=0`` splits capital equally over all symbols.

    ``hold=True`` is the buy-and-hold benchmark over the same universe and slots.
    """
    bars = {s: {int(c["open_time"]): c for c in rows} for s, rows in data.items()}
    days = sorted({t for b in bars.values() for t in b})
    assets = {s: Asset() for s in data}
    dollar: dict[str, list[float]] = {s: [] for s in data}
    universe: list[str] = []
    ended: set[str] = set()
    signal: dict[str, float] = {}  # last traded per-asset signal weight, before the capital share
    prev: dict[str, float] = {}
    out: list[dict[str, Any]] = []
    for i, t in enumerate(days[:-2]):
        for s, b in bars.items():
            if t in b:
                assets[s].step(float(b[t]["close"]))
                if top_n:
                    dollar[s].append(float(b[t]["close"]) * float(b[t]["volume"]))
        nxt, after = days[i + 1], days[i + 2]
        month_end = (
            datetime.fromtimestamp(t / 1000, timezone.utc).month
            != datetime.fromtimestamp(nxt / 1000, timezone.utc).month
        )
        if not top_n:
            universe = [s for s in data if t in bars[s]]
        elif month_end:
            ranked = sorted(
                (
                    (median(dollar[s][-30:]), s)
                    for s in data
                    if t in bars[s] and len(assets[s].closes) >= MIN_AGE and median(dollar[s][-30:]) >= ENTRY_VOLUME
                ),
                reverse=True,
            )
            universe = [s for _, s in ranked[:top_n]]
        slots = top_n or len(universe) or 1
        weights: dict[str, float] = {}
        for s in universe:
            if nxt not in bars[s] or s in ended:
                continue
            if top_n:
                c = assets[s].closes[-31:]
                if median(dollar[s][-30:]) < EXIT_VOLUME or median(abs(b / a - 1) for a, b in zip(c, c[1:])) < MIN_MOVE:
                    continue
            if hold:
                target = 1.0 if len(assets[s].closes) > VOL_WINDOW else 0.0
            else:
                target = assets[s].weight()
                old = signal.get(s, 0.0)
                if old > 0 and target > 0 and abs(target - old) <= REBALANCE * old:
                    target = old
            signal[s] = target
            if target > 0:
                weights[s] = target / slots
        for s in list(signal):
            if s not in weights:
                signal.pop(s)
        turnover = sum(abs(weights.get(s, 0.0) - prev.get(s, 0.0)) for s in {*weights, *prev})
        gross = 0.0
        for s, w in weights.items():
            start = float(bars[s][nxt]["open"])
            if after in bars[s]:
                gross += w * (float(bars[s][after]["open"]) / start - 1.0)
            else:  # series ends (delisted): leave at the last close
                gross += w * (float(bars[s][nxt]["close"]) / start - 1.0)
                ended.add(s)
        out.append(
            {
                "t": nxt,
                "ret": gross - turnover * cost,
                "entries": sum(1 for s in weights if prev.get(s, 0.0) <= 0),
                "exposure": sum(weights.values()),
            }
        )
        prev = weights
    return out


def evaluate(data: dict[str, list[dict[str, Any]]], *, top_n: int = 0, holdout_start: int = cr.HOLDOUT_START) -> dict[str, Any]:
    base, stress = ((cr.FEE_BPS + s) / 1e4 for s in cr.SLIPPAGE_BPS)
    out: dict[str, Any] = {}
    for name, hold_flag in (("buy_hold", True), ("donchian", False)):
        rows = simulate(data, base, top_n=top_n, hold=hold_flag)
        hold = [r for r in rows if r["t"] >= holdout_start]
        stressed = [r for r in simulate(data, stress, top_n=top_n, hold=hold_flag) if r["t"] >= holdout_start]
        years: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            years.setdefault(datetime.fromtimestamp(r["t"] / 1000, timezone.utc).year, []).append(r)
        out[name] = {
            "development": cr.metrics([r for r in rows if r["t"] < holdout_start]),
            "holdout": cr.metrics(hold),
            "holdout_stress": cr.metrics(stressed),
            "after_paper": cr.metrics([r for r in rows if r["t"] >= AFTER_PAPER]),
            "years": {y: cr.metrics(v) for y, v in sorted(years.items())},
            "dsr": deflated_sharpe_ratio([r["ret"] for r in hold], num_trials=NUM_TRIALS),
        }
    row = out["donchian"]
    row["checks"] = cr.gate(row, out["buy_hold"]["holdout"])
    row["passed"] = all(row["checks"].values())
    return out


def usdt_symbols() -> list[str]:
    """Every USDT spot pair Binance still lists in exchangeInfo, delisted ones included."""
    info = httpx.get(f"{HOST}/api/v3/exchangeInfo", timeout=60.0).raise_for_status().json()
    bases = {s["baseAsset"]: s["symbol"] for s in info["symbols"] if s["quoteAsset"] == "USDT"}
    leveraged = {
        b for b in bases for tag in ("UP", "DOWN", "BULL", "BEAR") if b.endswith(tag) and b[: -len(tag)] in bases
    }
    # ASCII only: symbols go into a URL and the cache key.
    return sorted(
        sym for base, sym in bases.items()
        if base not in NOT_COINS and base not in leveraged and sym.isascii() and sym.isalnum()
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-db", default="data/research_daily.db")
    parser.add_argument("--output", type=Path, default=Path("data/reports/trend_research.json"))
    args = parser.parse_args(argv)
    history_store._MAINNET_PUBLIC_KLINE_BASES = (HOST,)

    report: dict[str, Any] = {}
    with HistoricalKlineStore(args.cache_db) as store:
        three = {s: cr.load(store, s, "1d", cr.DATA_START, cr.DATA_END) for s in sr.SYMBOLS}
        report["donchian_3"] = evaluate(three)
        universe: dict[str, list[dict[str, Any]]] = {}
        symbols = usdt_symbols()
        for i, sym in enumerate(symbols, 1):
            store.sync_from_binance(sym, "1d", start_ms=cr.DATA_START, end_ms=cr.DATA_END)
            rows = store.load_klines(sym, "1d", start_ms=cr.DATA_START, end_ms=cr.DATA_END)
            if len(rows) >= MIN_AGE:
                universe[sym] = rows
            if i % 50 == 0:
                print(f"loaded {i}/{len(symbols)}", file=sys.stderr, flush=True)
        report["coverage"] = {"usdt_pairs": len(symbols), "with_a_year_of_bars": len(universe)}
        report["donchian_top20"] = evaluate(universe, top_n=TOP_N)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
