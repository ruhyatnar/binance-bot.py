from __future__ import annotations

import argparse
import os
import socket
import sqlite3
import stat
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.config import load_config
from core.rest_client import BinanceRestClient
from scripts.check_env_drift import check_env_drift as _check_env_drift
from scripts.preflight_probe import _redact_secrets


def check_env_drift(env_path: Path = Path(".env"), example_path: Path = Path(".env.example")) -> tuple[bool, str]:
    """Check .env vs .env.example for missing keys or leaked secrets."""
    ok, issues = _check_env_drift(env_path, example_path)
    if ok:
        return True, "no missing keys or leaked secrets"
    return False, "; ".join(issues)


def check_file_permissions(paths: list[Path]) -> tuple[bool, str]:
    """Verify sensitive files have 0600 permissions (no group/other access)."""
    bad: list[str] = []
    checked = 0
    for p in paths:
        if not p.is_file():
            continue
        checked += 1
        mode = stat.S_IMODE(p.stat().st_mode)
        if mode & 0o077:
            bad.append(f"{p} (mode {oct(mode)})")
    if bad:
        return False, f"insecure permissions (expected 0600): {', '.join(bad)}"
    return True, f"checked {checked} sensitive file(s), permissions OK"


def check_sqlite_wal(db_path: Path) -> tuple[bool, str]:
    """Verify SQLite database supports WAL journal mode."""
    if not db_path.parent.exists():
        return False, f"db parent directory does not exist: {db_path.parent} (run: mkdir -p {db_path.parent})"
    if not db_path.exists():
        if not os.access(db_path.parent, os.W_OK):
            return False, f"db parent directory is not writable: {db_path.parent}"
        return True, "SQLite DB not created yet (WAL enabled on startup)"
    import urllib.parse
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        cur = conn.execute("PRAGMA journal_mode;")
        row = cur.fetchone()
        mode = str(row[0]).lower() if row else ""
        if mode != "wal":
            return False, f"expected WAL journal_mode, got {mode!r}"
        return True, f"SQLite WAL active ({db_path})"
    finally:
        conn.close()


_PLACEHOLDER_MARKERS = ("your_", "placeholder", "changeme", "xxx")


def check_bind_safety(cfg: Any) -> tuple[bool, str]:
    """Verify server bind host is loopback unless a valid BOT_ADMIN_TOKEN is configured."""
    server_cfg = getattr(cfg, "server", None)
    host = (getattr(server_cfg, "host", None) or "127.0.0.1").strip().lower()
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    if host in loopback_hosts:
        return True, f"bind host {host} is loopback"
    auth_token = (getattr(cfg, "bot_admin_token", "") or os.getenv("BOT_ADMIN_TOKEN", "")).strip()
    token_lower = auth_token.lower()
    if len(auth_token) >= 32 and not any(marker in token_lower for marker in _PLACEHOLDER_MARKERS):
        return True, f"bind host {host} has bot_admin_token configured"
    return False, f"unsafe non-loopback bind host {host!r} without valid BOT_ADMIN_TOKEN"


def check_placeholder_secrets(cfg: Any) -> tuple[bool, str]:
    """Fail if any configured non-empty secret contains placeholder markers."""
    fields = ("bot_admin_token", "binance_api_key", "binance_api_secret")
    flagged: list[str] = []
    for field in fields:
        val = (getattr(cfg, field, None) or "").strip()
        if not val:
            continue
        val_lower = val.lower()
        if any(marker in val_lower for marker in _PLACEHOLDER_MARKERS):
            flagged.append(field)
    if flagged:
        return False, f"placeholder secret detected in: {', '.join(flagged)}"
    return True, "no placeholder secrets detected"


def check_port_available(host: str, port: int | None) -> tuple[bool, str]:
    """Check if TCP port is available to bind on the given host."""
    if port is None:
        return True, "skipped"
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((host, int(port)))
        return True, f"port {host}:{port} is available"
    except OSError as exc:
        return False, f"port {host}:{port} unavailable: {exc}"
    finally:
        sock.close()


def check_api_key_restrictions(
    client: BinanceRestClient, *, is_testnet: bool, has_api_key: bool = True
) -> tuple[bool, str]:
    """Fail on Mainnet unless Binance confirms withdrawals are disabled for the API key."""
    if is_testnet:
        return True, "skipped on testnet"
    if not has_api_key:
        return True, "skipped (no API key configured)"
    # binance-sdk-spot has no wallet methods, so sign the /sapi request through its generic sender.
    data = client.client.rest_api.send_signed_request(
        "/sapi/v1/account/apiRestrictions", "GET", {"recvWindow": client.recv_window_ms}
    ).data()
    enabled = data.get("enableWithdrawals") if isinstance(data, dict) else None
    if enabled is True:
        return False, "API key has withdrawals enabled; disable withdrawals immediately"
    if enabled is not False:
        return False, "could not verify withdrawal permission (unexpected apiRestrictions payload)"
    return True, "withdrawals disabled"


def run_doctor(
    config_path: str = "config/config.yaml",
    env_path: str = ".env",
    example_path: str = ".env.example",
    max_clock_offset_ms: int = 1000,
    skip_rest: bool = False,
    skip_port: bool = False,
) -> int:
    """Run diagnostic checks and return 0 if all pass, 1 otherwise."""
    results: list[tuple[str, bool, str]] = []

    # 1. Config validation
    cfg = None
    try:
        cfg = load_config(config_path, env_path=env_path)
        results.append(("config", True, f"loaded {config_path}"))
    except Exception as exc:
        results.append(("config", False, f"failed to load {config_path}: {exc}"))

    # 2. Env drift
    ok, msg = check_env_drift(Path(env_path), Path(example_path))
    results.append(("env_drift", ok, msg))

    # 3. File permissions (0600)
    sensitive_files = [Path(env_path)]
    priv_key = (getattr(cfg, "binance_private_key_path", None) if cfg is not None else None) or os.getenv("BINANCE_PRIVATE_KEY_PATH", "")
    if priv_key:
        sensitive_files.append(Path(priv_key))
    ok, msg = check_file_permissions(sensitive_files)
    results.append(("permissions", ok, msg))

    # 4. SQLite WAL
    db_path_str = "data/bot_audit.db"
    if cfg is not None:
        database_cfg = getattr(cfg, "database", None)
        if database_cfg is not None and getattr(database_cfg, "path", None):
            db_path_str = str(database_cfg.path)
    try:
        ok, msg = check_sqlite_wal(Path(db_path_str))
    except Exception as exc:
        ok, msg = False, f"SQLite check failed: {exc}"
    results.append(("sqlite_wal", ok, msg))

    # 5. Bind safety & placeholder secrets & port availability
    if cfg is not None:
        ok, msg = check_bind_safety(cfg)
        results.append(("bind_safety", ok, msg))

        ok, msg = check_placeholder_secrets(cfg)
        results.append(("placeholder_secrets", ok, msg))

        if skip_port:
            results.append(("port_available", True, "skipped (--skip-port)"))
        else:
            server_cfg = getattr(cfg, "server", None)
            bind_host = (getattr(server_cfg, "host", None) or "127.0.0.1").strip()
            bind_port = getattr(server_cfg, "port", None)
            ok, msg = check_port_available(bind_host, bind_port)
            results.append(("port_available", ok, msg))

    if cfg is not None and cfg.binance_api_key and not os.getenv("BINANCE_KEY_ENVIRONMENT", "").strip():
        results.append(
            ("binance_key_environment", True, "not set; add BINANCE_KEY_ENVIRONMENT=testnet|mainnet to .env")
        )

    # 6. REST ping & clock offset
    if skip_rest:
        results.append(("rest_ping", True, "skipped (--skip-rest)"))
    elif cfg is not None:
        api_key = getattr(cfg, "binance_api_key", None) or os.getenv("BINANCE_API_KEY", "")
        api_secret = getattr(cfg, "binance_api_secret", None) or os.getenv("BINANCE_API_SECRET", "")
        admin_token = getattr(cfg, "bot_admin_token", None) or os.getenv("BOT_ADMIN_TOKEN", "")
        client: BinanceRestClient | None = None
        try:
            client = BinanceRestClient(
                api_key=api_key,
                api_secret=api_secret,
                private_key_path=priv_key or None,
                testnet=cfg.exchange.testnet,
                timeout_ms=int(float(getattr(cfg.exchange, "request_timeout_sec", 3.0)) * 1000),
                recv_window_ms=cfg.exchange.recv_window_ms,
            )
            local_ms = int(time.time() * 1000)
            resp = client.get_server_time()
            server_ms = int(resp["serverTime"]) if isinstance(resp, dict) else int(resp)
            offset_ms = abs(server_ms - local_ms)
            if offset_ms > max_clock_offset_ms:
                results.append(("rest_ping", False, f"clock offset {offset_ms}ms > {max_clock_offset_ms}ms"))
            else:
                results.append(("rest_ping", True, f"REST OK, clock offset {offset_ms}ms"))
            try:
                perm_ok, perm_msg = check_api_key_restrictions(
                    client, is_testnet=bool(cfg.exchange.testnet), has_api_key=bool(api_key)
                )
                results.append(("api_key_restrictions", perm_ok, perm_msg))
            except Exception as exc:
                detail = _redact_secrets(f"{type(exc).__name__}: {exc}", api_key, api_secret, admin_token)
                results.append(("api_key_restrictions", False, f"apiRestrictions check failed: {detail}"))
        except Exception as exc:
            detail = _redact_secrets(f"{type(exc).__name__}: {exc}", api_key, api_secret, admin_token)
            results.append(("rest_ping", False, f"REST ping failed: {detail}"))
        finally:
            if client is not None:
                client.close()

    all_ok = True
    for name, ok, msg in results:
        status = "OK" if ok else "FAIL"
        print(f"[{status}] {name}: {msg}")
        if not ok:
            all_ok = False

    return 0 if all_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run environment and configuration diagnostics.")
    parser.add_argument("--config", default="config/config.yaml", help="Path to config.yaml")
    parser.add_argument("--env", default=".env", help="Path to .env file")
    parser.add_argument("--env-example", default=".env.example", help="Path to .env.example file")
    parser.add_argument("--max-clock-offset-ms", type=int, default=1000, help="Max allowed clock offset in ms")
    parser.add_argument("--skip-rest", action="store_true", help="Skip REST ping and clock offset check")
    parser.add_argument("--skip-port", action="store_true", help="Skip TCP port availability check")
    args = parser.parse_args(argv)
    return run_doctor(
        config_path=args.config,
        env_path=args.env,
        example_path=args.env_example,
        max_clock_offset_ms=args.max_clock_offset_ms,
        skip_rest=args.skip_rest,
        skip_port=args.skip_port,
    )


if __name__ == "__main__":
    raise SystemExit(main())
