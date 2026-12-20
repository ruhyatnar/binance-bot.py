"""SQLite WAL local cache for historical Binance klines + incremental public downloader."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import ssl
import threading
import time
from typing import Any, Callable, Optional

import httpx

from core.json_fast import loads as _json_loads

INTERVAL_MS: dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "8h": 28_800_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
    "3d": 259_200_000,
    "1w": 604_800_000,
}


def interval_to_ms(interval: str) -> int:
    """Convert a Binance kline interval string (e.g. '1m', '15m', '1h') to milliseconds."""
    key = (interval or "").strip()
    if key not in INTERVAL_MS:
        raise ValueError(f"Unsupported kline interval: {interval!r}")
    return INTERVAL_MS[key]


def _normalize_candle_row(item: Any, iv_ms: int) -> tuple[int, int, str, str, str, str, str] | None:
    if isinstance(item, dict):
        raw_ot = item.get("open_time")
        if raw_ot is None and item.get("time") is not None:
            raw_ot = int(item["time"]) * 1000
        if raw_ot is None:
            return None
        ot = int(raw_ot)
        ct = int(item["close_time"]) if item.get("close_time") is not None else (ot + iv_ms - 1)
        return (
            ot,
            ct,
            str(item.get("open", item["close"])),
            str(item.get("high", item["close"])),
            str(item.get("low", item["close"])),
            str(item["close"]),
            str(item.get("volume", "0")),
        )
    if isinstance(item, (list, tuple)) and len(item) >= 6:
        ot = int(item[0])
        ct = int(item[6]) if len(item) > 6 and item[6] is not None else (ot + iv_ms - 1)
        return (ot, ct, str(item[1]), str(item[2]), str(item[3]), str(item[4]), str(item[5]))
    return None


def _parse_retry_after(resp_or_exc: Any) -> Optional[float]:
    headers = getattr(resp_or_exc, "headers", None)
    if headers is None:
        resp = getattr(resp_or_exc, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None
    if headers is None:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return None


_MAINNET_PUBLIC_KLINE_BASES: tuple[str, ...] = (
    "https://api.binance.com",
    "https://data-api.binance.vision",
)
_TESTNET_PUBLIC_KLINE_BASES: tuple[str, ...] = (
    "https://testnet.binance.vision",
)


def _default_kline_batch_fetcher(
    symbol: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    *,
    testnet: bool = False,
    client: httpx.Client | None = None,
    max_retries: int = 3,
) -> list[Any]:
    bases = _TESTNET_PUBLIC_KLINE_BASES if testnet else _MAINNET_PUBLIC_KLINE_BASES
    query = (
        f"/api/v3/klines?symbol={symbol.upper()}"
        f"&interval={interval}&startTime={int(start_ms)}&endTime={int(end_ms)}&limit=1000"
    )
    attempts = max(1, int(max_retries))

    def _run_with(active_client: httpx.Client) -> list[Any]:
        for base_idx, base in enumerate(bases):
            has_fallback = base_idx < len(bases) - 1
            url = f"{base}{query}"
            for attempt in range(attempts):
                try:
                    resp = active_client.get(url)
                    status_code = getattr(resp, "status_code", None)
                    if isinstance(status_code, int) and (status_code == 429 or 500 <= status_code < 600):
                        if attempt < attempts - 1:
                            retry_after = _parse_retry_after(resp) if status_code == 429 else None
                            delay = min(
                                60.0,
                                retry_after if retry_after is not None else (0.5 * (2 ** attempt)),
                            )
                            time.sleep(delay)
                            continue
                    resp.raise_for_status()
                    payload = _json_loads(resp.content)
                    return list(payload) if isinstance(payload, list) else []
                except httpx.HTTPStatusError as exc:
                    sc = getattr(exc.response, "status_code", None)
                    if attempt < attempts - 1 and (sc == 429 or (isinstance(sc, int) and 500 <= sc < 600)):
                        retry_after = _parse_retry_after(exc) if sc == 429 else None
                        delay = min(
                            60.0,
                            retry_after if retry_after is not None else (0.5 * (2 ** attempt)),
                        )
                        time.sleep(delay)
                        continue
                    raise
                except (httpx.ConnectError, httpx.ConnectTimeout, ssl.SSLError, ConnectionError):
                    if has_fallback:
                        break
                    if attempt < attempts - 1:
                        time.sleep(0.5 * (2 ** attempt))
                        continue
                    raise
                except (httpx.TimeoutException, httpx.TransportError, TimeoutError):
                    if attempt < attempts - 1:
                        time.sleep(0.5 * (2 ** attempt))
                        continue
                    raise
        return []

    if client is not None:
        return _run_with(client)
    with httpx.Client(timeout=15.0, verify=True) as owned_client:
        return _run_with(owned_client)


def fetch_public_klines(
    symbol: str,
    interval: str = "5m",
    days: int = 30,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    testnet: bool = False,
    sleep_sec: float = 0.05,
    fetcher: Callable[[str, str, int, int], list[Any]] | None = None,
) -> list[dict[str, Any]]:
    """Fetch paginated public Binance klines including exact close_time."""
    sym = symbol.strip().upper()
    iv_ms = interval_to_ms(interval)
    resolved_end = int(end_ms) if end_ms is not None else int(time.time() * 1000)
    resolved_start = (
        int(start_ms)
        if start_ms is not None
        else (resolved_end - max(1, int(days)) * 86_400_000)
    )
    if resolved_start >= resolved_end:
        return []

    candles: list[dict[str, Any]] = []
    cur = resolved_start
    client = httpx.Client(timeout=15.0, verify=True) if fetcher is None else None
    try:
        fetch_fn = fetcher or (
            lambda s, iv, st, en: _default_kline_batch_fetcher(
                s, iv, st, en, testnet=testnet, client=client
            )
        )
        while cur < resolved_end:
            batch = fetch_fn(sym, interval, cur, resolved_end)
            if not batch:
                break
            last_open = cur
            added = 0
            for raw in batch:
                norm = _normalize_candle_row(raw, iv_ms)
                if norm is None:
                    continue
                ot, ct, op, hi, lo, cl, vol = norm
                candles.append(
                    {
                        "open_time": ot,
                        "close_time": ct,
                        "open": op,
                        "high": hi,
                        "low": lo,
                        "close": cl,
                        "volume": vol,
                    }
                )
                last_open = max(last_open, ot)
                added += 1
            if added == 0 or last_open < cur or len(batch) < 1000:
                if last_open <= cur:
                    break
                if len(batch) < 1000:
                    break
            cur = last_open + 1
            if sleep_sec > 0 and cur < resolved_end:
                time.sleep(sleep_sec)
    finally:
        if client is not None:
            client.close()
    return candles


class HistoricalKlineStore:
    """Thread-safe SQLite WAL cache for historical OHLCV klines."""

    def __init__(self, db_path: str | Path = "data/market_history.db") -> None:
        raw_path = str(db_path).strip() or "data/market_history.db"
        if raw_path != ":memory:":
            Path(raw_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.db_path = raw_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(raw_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA cache_size=-4000;")
            self._conn.execute("PRAGMA mmap_size=0;")
            self._conn.execute("PRAGMA journal_size_limit=16777216;")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS klines (
                    symbol TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    open_time INTEGER NOT NULL,
                    close_time INTEGER NOT NULL,
                    open TEXT NOT NULL,
                    high TEXT NOT NULL,
                    low TEXT NOT NULL,
                    close TEXT NOT NULL,
                    volume TEXT NOT NULL,
                    PRIMARY KEY (symbol, interval, open_time)
                )
                """
            )
            self._conn.commit()

    def upsert_klines(self, symbol: str, interval: str, candles: list[Any]) -> int:
        sym = symbol.strip().upper()
        iv = interval.strip()
        iv_ms = interval_to_ms(iv)
        rows: list[tuple[str, str, int, int, str, str, str, str, str]] = []
        for item in candles:
            norm = _normalize_candle_row(item, iv_ms)
            if norm is None:
                continue
            rows.append((sym, iv, *norm))
        if not rows:
            return 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    """
                    INSERT INTO klines (symbol, interval, open_time, close_time, open, high, low, close, volume)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, interval, open_time) DO UPDATE SET
                        close_time = excluded.close_time,
                        open = excluded.open,
                        high = excluded.high,
                        low = excluded.low,
                        close = excluded.close,
                        volume = excluded.volume
                    """,
                    rows,
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return len(rows)

    def load_klines(
        self,
        symbol: str,
        interval: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        sym = symbol.strip().upper()
        iv = interval.strip()
        clauses = ["symbol = ?", "interval = ?"]
        params: list[Any] = [sym, iv]
        if start_ms is not None:
            clauses.append("open_time >= ?")
            params.append(int(start_ms))
        if end_ms is not None:
            clauses.append("open_time <= ?")
            params.append(int(end_ms))
        where_sql = " AND ".join(clauses)

        with self._lock:
            if limit is not None and limit > 0 and start_ms is None:
                sql = (
                    f"SELECT open_time, close_time, open, high, low, close, volume "
                    f"FROM klines WHERE {where_sql} ORDER BY open_time DESC LIMIT ?"
                )
                fetched = self._conn.execute(sql, [*params, int(limit)]).fetchall()
                fetched.reverse()
            elif limit is not None and limit > 0:
                sql = (
                    f"SELECT open_time, close_time, open, high, low, close, volume "
                    f"FROM klines WHERE {where_sql} ORDER BY open_time ASC LIMIT ?"
                )
                fetched = self._conn.execute(sql, [*params, int(limit)]).fetchall()
            else:
                sql = (
                    f"SELECT open_time, close_time, open, high, low, close, volume "
                    f"FROM klines WHERE {where_sql} ORDER BY open_time ASC"
                )
                fetched = self._conn.execute(sql, params).fetchall()

        return [
            {
                "open_time": int(r["open_time"]),
                "close_time": int(r["close_time"]),
                "open": str(r["open"]),
                "high": str(r["high"]),
                "low": str(r["low"]),
                "close": str(r["close"]),
                "volume": str(r["volume"]),
            }
            for r in fetched
        ]

    def get_coverage(self, symbol: str, interval: str) -> dict[str, Any]:
        sym = symbol.strip().upper()
        iv = interval.strip()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt, MIN(open_time) AS min_ot, MAX(open_time) AS max_ot
                FROM klines
                WHERE symbol = ? AND interval = ?
                """,
                (sym, iv),
            ).fetchone()
        return {
            "count": int(row["cnt"]) if row is not None else 0,
            "min_open_time": int(row["min_ot"]) if row is not None and row["min_ot"] is not None else None,
            "max_open_time": int(row["max_ot"]) if row is not None and row["max_ot"] is not None else None,
        }

    def sync_from_binance(
        self,
        symbol: str,
        interval: str,
        *,
        days: int = 30,
        start_ms: int | None = None,
        end_ms: int | None = None,
        testnet: bool = False,
        sleep_sec: float = 0.05,
        fetcher: Callable[[str, str, int, int], list[Any]] | None = None,
    ) -> dict[str, int]:
        sym = symbol.strip().upper()
        iv = interval.strip()
        iv_ms = interval_to_ms(iv)
        resolved_end = int(end_ms) if end_ms is not None else int(time.time() * 1000)
        resolved_start = (
            int(start_ms)
            if start_ms is not None
            else (resolved_end - max(1, int(days)) * 86_400_000)
        )

        with self._lock:
            ot_rows = self._conn.execute(
                """
                SELECT open_time FROM klines
                WHERE symbol = ? AND interval = ? AND open_time >= ? AND open_time <= ?
                ORDER BY open_time ASC
                """,
                (sym, iv, resolved_start, resolved_end),
            ).fetchall()

        existing_ots = [int(r["open_time"]) for r in ot_rows]
        ranges: list[tuple[int, int]] = []
        if not existing_ots:
            ranges.append((resolved_start, resolved_end))
        else:
            first_ot = existing_ots[0]
            if resolved_start + iv_ms <= first_ot:
                ranges.append((resolved_start, first_ot - 1))
            for prev_ot, cur_ot in zip(existing_ots, existing_ots[1:]):
                if cur_ot - prev_ot > iv_ms:
                    gap_start = prev_ot + iv_ms
                    gap_end = cur_ot - 1
                    if gap_start < gap_end:
                        ranges.append((gap_start, gap_end))
            last_ot = existing_ots[-1]
            if last_ot + iv_ms <= resolved_end:
                ranges.append((last_ot + 1, resolved_end))

        fetched = 0
        stored = 0
        for r_start, r_end in ranges:
            if r_start >= r_end:
                continue
            batch = fetch_public_klines(
                sym,
                iv,
                start_ms=r_start,
                end_ms=r_end,
                testnet=testnet,
                sleep_sec=sleep_sec,
                fetcher=fetcher,
            )
            fetched += len(batch)
            stored += self.upsert_klines(sym, iv, batch)

        total = self.get_coverage(sym, iv)["count"]
        return {"fetched": fetched, "stored": stored, "total": total}

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> HistoricalKlineStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def cli_download_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `main.py download-data`."""
    parser = argparse.ArgumentParser(
        prog="main.py download-data",
        description="Download and incrementally cache historical Binance public klines to SQLite.",
    )
    parser.add_argument(
        "--symbols",
        default=None,
        help="Comma-separated symbols (defaults to config/config.yaml exchange.symbols)",
    )
    parser.add_argument("--interval", default="5m", help="Primary kline interval (default: 5m)")
    parser.add_argument("--htf-interval", default=None, help="Optional higher-timeframe interval (e.g. 15m)")
    parser.add_argument("--detail-interval", default=None, help="Optional detail interval (e.g. 1m)")
    parser.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30)")
    parser.add_argument("--testnet", action="store_true", help="Fetch from Spot Testnet instead of Mainnet")
    parser.add_argument(
        "--db-path",
        default="data/market_history.db",
        help="Target SQLite cache path (default: data/market_history.db)",
    )
    parser.add_argument("--config", default="config/config.yaml", help="Config file for default symbols")
    args = parser.parse_args(argv)

    symbols: list[str] = []
    if args.symbols:
        symbols = [s.strip().upper() for s in str(args.symbols).split(",") if s.strip()]
    else:
        cfg_file = Path(args.config)
        if cfg_file.is_file():
            from core.config import load_config

            cfg = load_config(str(cfg_file), env_path=None)
            symbols = [s.upper() for s in cfg.exchange.symbols]
    if not symbols:
        symbols = ["BTCUSDT"]

    intervals: list[str] = []
    for iv in (args.interval, args.htf_interval, args.detail_interval):
        if iv and iv.strip() and iv.strip() not in intervals:
            interval_to_ms(iv.strip())
            intervals.append(iv.strip())

    report: dict[str, Any] = {
        "db_path": args.db_path,
        "testnet": bool(args.testnet),
        "days": int(args.days),
        "results": {},
    }
    with closing(HistoricalKlineStore(args.db_path)) as store:
        for sym in symbols:
            report["results"][sym] = {}
            for iv in intervals:
                report["results"][sym][iv] = store.sync_from_binance(
                    sym,
                    iv,
                    days=int(args.days),
                    testnet=bool(args.testnet),
                )
    print(json.dumps(report, indent=2))
    return 0
