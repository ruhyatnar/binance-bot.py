"""Self-contained offline E2E server for Playwright WebUI tests.

NEVER reads or writes repo `.env`, `config/config.yaml`, `data/bot_audit.db`,
or `keys/`, and NEVER connects to external Binance or notification endpoints.
"""

from __future__ import annotations

import math
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import uvicorn

from core.config import load_config, save_config_atomic
from core.database import DatabaseManager
from core.filters import SymbolFilterCache
from core.history_store import interval_to_ms
from core.notifier import NotifierManager
from core.rate_limiter import OrderCountTracker, WeightGovernor
from core.risk_manager import RiskManager
from core.state import SystemState
from server.app import create_app

E2E_SYMBOLS = ["BTCUSDT", "SOLUSDT", "XRPUSDT"]
_BASE_PRICES = {
    "BTCUSDT": 50000.0,
    "SOLUSDT": 150.0,
    "XRPUSDT": 0.60,
}

_ORIG_SUBPROCESS_RUN = subprocess.run


def _offline_subprocess_run(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    cmd_parts = [str(part) for part in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
    if any(mod in cmd_parts for mod in ("scripts.doctor", "scripts.preflight_probe")):
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="OK (isolated offline E2E stub)\n",
            stderr="",
        )
    return _ORIG_SUBPROCESS_RUN(cmd, *args, **kwargs)


subprocess.run = _offline_subprocess_run


def _generate_klines(
    symbol: str,
    interval: str = "1m",
    limit: int = 500,
    start_time: int | None = None,
    end_time: int | None = None,
) -> list[list[Any]]:
    sym = str(symbol or "BTCUSDT").strip().upper()
    base = _BASE_PRICES.get(sym, 100.0)
    iv_ms = interval_to_ms(interval)
    count = max(1, min(2000, int(limit or 500)))

    now_aligned = (int(time.time() * 1000) // iv_ms) * iv_ms
    if start_time is not None:
        first_open = int(start_time)
    elif end_time is not None:
        first_open = int(end_time) - (count - 1) * iv_ms
    else:
        first_open = now_aligned - (count - 1) * iv_ms

    rows: list[list[Any]] = []
    px = base
    for i in range(count):
        ot = first_open + i * iv_ms
        if end_time is not None and ot > int(end_time):
            break
        wave = math.sin(i * 0.25) * 0.004
        pulse = 0.026 if (i % 18 == 6) else (-0.014 if (i % 18 == 12) else 0.0005)
        nxt = max(base * 0.2, px * (1.0 + wave + pulse))
        hi = max(px, nxt) * 1.0025
        lo = min(px, nxt) * 0.9975
        vol = 120.0 + (i % 7) * 25.0 + (220.0 if i % 18 == 6 else 0.0)
        rows.append([ot, f"{px:.6f}", f"{hi:.6f}", f"{lo:.6f}", f"{nxt:.6f}", f"{vol:.4f}"])
        px = nxt
    return rows


class _OfflineRestClient:
    def __init__(self) -> None:
        self.rate_limiter = WeightGovernor()
        self.order_tracker = OrderCountTracker()

    def get_klines(
        self,
        symbol: str,
        interval: str = "1m",
        limit: int = 500,
        start_time: int | None = None,
        end_time: int | None = None,
    ) -> list[list[Any]]:
        return _generate_klines(
            symbol,
            interval=interval,
            limit=limit,
            start_time=start_time,
            end_time=end_time,
        )


class _OfflineWsClient:
    is_paper_broker = True

    def get_metrics(self) -> dict[str, Any]:
        return {
            "connected": True,
            "ws_stale": False,
            "using_orjson": True,
            "backend": "shadow_local",
        }


class _OfflineExecutor:
    def __init__(
        self,
        *,
        state: SystemState,
        rest_client: _OfflineRestClient,
        risk_manager: RiskManager,
        filters: SymbolFilterCache,
        notifier: NotifierManager,
    ) -> None:
        self.state = state
        self.rest_client = rest_client
        self.ws_client = _OfflineWsClient()
        self.risk_manager = risk_manager
        self.filters = filters
        self.notifier = notifier

    def panic_exit_all(self) -> dict[str, Any]:
        self.state.is_running = False
        self.state.add_log("WARNING", "Panic exit executed (isolated offline E2E)")
        return {"canceled_orders": 0, "closed_positions": 0, "errors": []}

    def reconcile_open_orders(self) -> dict[str, Any]:
        return {"synced": 0, "canceled": 0}

    def reconcile_positions_with_exchange(self) -> dict[str, Any]:
        return {"synced": 0}


def _build_filter_cache(symbols: list[str]) -> SymbolFilterCache:
    cache = SymbolFilterCache()
    exchange_info = {
        "symbols": [
            {
                "symbol": sym,
                "baseAsset": sym[:-4] if sym.endswith("USDT") else sym,
                "quoteAsset": "USDT",
                "quoteAssetPrecision": 8,
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01" if sym == "BTCUSDT" else "0.0001"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.00001" if sym == "BTCUSDT" else "0.01", "minQty": "0.00001"},
                    {"filterType": "NOTIONAL", "minNotional": "5.0"},
                ],
            }
            for sym in symbols
        ]
    }
    cache.load_from_exchange_info(exchange_info)
    return cache


def _seed_state(state: SystemState, symbols: list[str], interval: str) -> None:
    now = time.time()
    state.testnet = True
    state.is_running = True
    state.update_balance("USDT", 1000.0)
    state.set_symbol_sets(symbols, [], symbols)

    for sym in symbols:
        base = _BASE_PRICES.get(sym, 100.0)
        step = max(base * 0.0001, 0.0001)
        bids = [[f"{base - step * (i + 1):.6f}", f"{1.5 + i * 0.25:.4f}"] for i in range(10)]
        asks = [[f"{base + step * (i + 1):.6f}", f"{1.5 + i * 0.25:.4f}"] for i in range(10)]
        state.update_depth(sym, bids, asks)

        raw_klines = _generate_klines(sym, interval=interval, limit=100)
        candles = [
            {
                "open_time": int(row[0]),
                "time": int(row[0]) // 1000,
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
            }
            for row in raw_klines
        ]
        state.set_candles(sym, candles)
        state.update_signal_diagnostic(
            sym,
            {
                "symbol": sym,
                "triggered": False,
                "reason": "monitoring_market_data",
                "feed_status": "fresh",
                "updated_at": now,
                "market_data_updated_at": now,
                "gain_pct": 0.42,
                "volume_ratio": 1.35,
                "spread_pct": 0.02,
                "checks": [
                    {"label": "spread", "ok": True, "detail": "0.02% <= 0.25%"},
                    {"label": "gain", "ok": False, "detail": "0.42% < 2.50%"},
                ],
            },
        )

    state.set_screener_snapshot(
        {
            "enabled": False,
            "mode": "STATIC",
            "scan_interval_minutes": 15,
            "active_symbols": list(symbols),
            "updated_at": now,
            "candidates": [
                {
                    "symbol": sym,
                    "score": 72.5 - idx * 4.0,
                    "quote_volume_24h": 15_000_000.0 - idx * 2_000_000.0,
                    "spread_pct": 0.02,
                    "high_24h": _BASE_PRICES.get(sym, 100.0) * 1.04,
                }
                for idx, sym in enumerate(symbols)
            ],
        }
    )
    state.add_log("INFO", "Isolated offline E2E server initialized")


def _write_isolated_env(env_path: Path, token: str) -> None:
    fd = os.open(str(env_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, f"BOT_ADMIN_TOKEN={token}\n".encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(env_path, 0o600)


def main() -> int:
    port = int(os.environ.get("BOT_E2E_PORT", "18765"))
    admin_token = (os.environ.get("BOT_ADMIN_TOKEN") or "").strip() or secrets.token_hex(24)

    with tempfile.TemporaryDirectory(prefix="binance_bot_e2e_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        tmp_cfg_path = tmp_dir / "config.yaml"
        tmp_env_path = tmp_dir / ".env"
        tmp_db_path = tmp_dir / "e2e_audit.db"
        tmp_shadow_db_path = tmp_dir / "e2e_shadow.db"

        shutil.copyfile(ROOT_DIR / "config" / "config.example.yaml", tmp_cfg_path)
        _write_isolated_env(tmp_env_path, admin_token)

        config = load_config(str(tmp_cfg_path), env_path=None)
        config.exchange.testnet = True
        config.exchange.symbols = list(E2E_SYMBOLS)
        config.risk.paper_trading = True
        config.risk.armed_for_live_orders = False
        config.database.path = str(tmp_db_path)
        config.risk.shadow_db_path = str(tmp_shadow_db_path)
        config.binance_api_key = ""
        config.binance_api_secret = ""
        config.binance_private_key_path = None
        config.notifications.telegram_bot_token = ""
        config.notifications.telegram_chat_id = ""
        config.notifications.discord_webhook_url = ""
        config.notifications.alert_webhook_url = ""
        config.bot_admin_token = admin_token
        save_config_atomic(config, str(tmp_cfg_path))

        with DatabaseManager(config.database.path) as db:
            tmp_backup_dir = (tmp_dir / "backups").resolve()
            db._resolve_backup_dir = lambda backup_dir=None: (  # type: ignore[method-assign]
                Path(backup_dir).resolve() if backup_dir is not None else tmp_backup_dir
            )
            state = SystemState()
            _seed_state(state, E2E_SYMBOLS, config.strategy.kline_interval or "1m")

            rest_client = _OfflineRestClient()
            risk_manager = RiskManager(config.risk, state, db=db)
            filters = _build_filter_cache(E2E_SYMBOLS)
            notifier = NotifierManager([])
            executor = _OfflineExecutor(
                state=state,
                rest_client=rest_client,
                risk_manager=risk_manager,
                filters=filters,
                notifier=notifier,
            )

            def _on_screener_refresh() -> dict[str, Any]:
                snap = state.get_screener_snapshot() or {}
                snap["updated_at"] = time.time()
                snap["active_symbols"] = list(E2E_SYMBOLS)
                state.set_screener_snapshot(snap)
                return snap

            app = create_app(
                config=config,
                state=state,
                executor=executor,
                rest_client=rest_client,
                db=db,
                config_path=str(tmp_cfg_path),
                env_path=str(tmp_env_path),
                on_screener_refresh=_on_screener_refresh,
            )
            uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
