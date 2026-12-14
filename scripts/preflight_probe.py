from __future__ import annotations

import argparse
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from dotenv import load_dotenv

from core.config import load_config
from core.filters import SymbolFilterCache
from core.rest_client import BinanceRestClient


def _redact_secrets(text: str, *secrets: str) -> str:
    redacted = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            redacted = redacted.replace(secret, "***REDACTED***")
    return redacted


def run_preflight_probe(
    config_path: str = "config/config.yaml",
    env_path: str = ".env",
    max_clock_offset_ms: int = 1000,
) -> int:
    """Run read-only pre-flight checks: config, clock offset, signed account, filters, dry-run rounding."""
    if env_path and Path(env_path).is_file():
        load_dotenv(env_path, override=(str(env_path) != ".env"))
    cfg = load_config(config_path, env_path=env_path)
    api_key = os.getenv("BINANCE_API_KEY", "")
    api_secret = os.getenv("BINANCE_API_SECRET", "")
    private_key_path = os.getenv("BINANCE_PRIVATE_KEY_PATH", "")

    if not api_key or (not api_secret and not private_key_path):
        print(
            "PREFLIGHT_FAIL: BINANCE_API_KEY and (BINANCE_API_SECRET or BINANCE_PRIVATE_KEY_PATH) must be set.",
            file=sys.stderr,
        )
        return 1

    client: BinanceRestClient | None = None
    try:
        client = BinanceRestClient(
            api_key=api_key,
            api_secret=api_secret,
            private_key_path=private_key_path or None,
            testnet=cfg.exchange.testnet,
            timeout_ms=int(float(getattr(cfg.exchange, "request_timeout_sec", 3.0)) * 1000),
            recv_window_ms=cfg.exchange.recv_window_ms,
        )
        local_ms = int(time.time() * 1000)
        server_time_resp = client.get_server_time()
        server_time_ms = (
            int(server_time_resp["serverTime"])
            if isinstance(server_time_resp, dict)
            else int(server_time_resp)
        )
        offset_ms = abs(server_time_ms - local_ms)
        print(f"CLOCK_OFFSET_MS={offset_ms}")
        if offset_ms > max_clock_offset_ms:
            print(f"PREFLIGHT_FAIL: clock offset {offset_ms}ms exceeds {max_clock_offset_ms}ms", file=sys.stderr)
            return 1

        account = client.get_account()
        can_trade = bool(account.get("canTrade", False))
        print(f"ACCOUNT_OK canTrade={can_trade}")

        symbols = cfg.exchange.symbols
        info = client.get_exchange_info(symbols=symbols)
        filters = SymbolFilterCache()
        filters.load_from_exchange_info(info)

        for sym in symbols:
            rounded_qty = filters.round_qty(sym, Decimal("0.01"))
            rounded_price = filters.round_price(sym, Decimal("100.0"))
            print(f"FILTER_OK {sym}: sample_qty={rounded_qty} sample_price={rounded_price}")

        print("PREFLIGHT_OK")
        return 0
    except Exception as exc:
        detail = _redact_secrets(f"{type(exc).__name__}: {exc}", api_key, api_secret)
        print(f"PREFLIGHT_FAIL: {detail}", file=sys.stderr)
        return 1
    finally:
        if client is not None:
            client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only pre-flight probe for Binance Spot Bot.")
    parser.add_argument("--config", default="config/config.yaml", help="Path to config.yaml")
    parser.add_argument("--env", default=".env", help="Path to .env file")
    parser.add_argument("--max-clock-offset-ms", type=int, default=1000, help="Max allowed clock offset in ms")
    args = parser.parse_args(argv)
    return run_preflight_probe(
        config_path=args.config,
        env_path=args.env,
        max_clock_offset_ms=args.max_clock_offset_ms,
    )


if __name__ == "__main__":
    raise SystemExit(main())
