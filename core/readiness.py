"""Production readiness 9-check weighted scorecard evaluator."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from pathlib import Path
import sqlite3
from typing import Any, Optional
import urllib.parse

from core.validation_report import check_validation_report, strategy_fingerprint


def _query_shadow_soak_stats(shadow_db: Path, config: Any) -> tuple[int, float]:
    """Completed trade groups and realized PnL opened by the current strategy fingerprint."""
    if not shadow_db.is_file():
        return 0, 0.0
    try:
        fingerprint = strategy_fingerprint(config)
        uri = f"file:{urllib.parse.quote(str(shadow_db.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
            has_pnl = "realized_pnl" in cols
            pnl_expr = "COALESCE(SUM(COALESCE(realized_pnl, 0.0)), 0.0)" if has_pnl else "0.0"
            if "trade_group_id" in cols:
                row = conn.execute(
                    f"""
                    SELECT
                        COUNT(DISTINCT CASE
                            WHEN trade_group_id IS NOT NULL AND trade_group_id != '' THEN trade_group_id
                            ELSE 'pos_' || CAST(id AS TEXT)
                        END),
                        {pnl_expr}
                    FROM positions
                    WHERE status != 'OPEN'
                      AND strategy_hash = ?
                      AND (
                          trade_group_id IS NULL
                          OR trade_group_id = ''
                          OR trade_group_id NOT IN (
                              SELECT DISTINCT trade_group_id FROM positions
                              WHERE status = 'OPEN' AND trade_group_id IS NOT NULL AND trade_group_id != ''
                          )
                      )
                    """,
                    (fingerprint,),
                ).fetchone()
            else:
                row = conn.execute(
                    f"SELECT COUNT(*), {pnl_expr} FROM positions WHERE status != 'OPEN' AND strategy_hash = ?",
                    (fingerprint,),
                ).fetchone()
            trades = int(row[0]) if row and row[0] is not None else 0
            raw_pnl = float(row[1]) if row and row[1] is not None else 0.0
            net_pnl = raw_pnl if math.isfinite(raw_pnl) else 0.0
            return trades, net_pnl
        finally:
            conn.close()
    except Exception:
        return 0, 0.0


def _score_status(score: int, statuses: list[str]) -> str:
    if any(s == "FAIL" for s in statuses) or score < 50:
        return "BLOCKED"
    if any(s == "WARN" for s in statuses) or score < 85:
        return "CAUTION"
    return "READY"


def evaluate_production_readiness(
    *,
    config: Any,
    state: Any = None,
    db: Any = None,
    executor: Any = None,
    rest_client: Any = None,
    backup_dir: Optional[str | Path] = None,
    validation_report: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Compute a 9-check 0-100 operational readiness scorecard."""
    checks: list[dict[str, Any]] = []

    def _add(cid: str, label: str, status: str, weight: int, detail: str) -> None:
        checks.append(
            {
                "id": cid,
                "name": label,
                "status": status,
                "ok": status == "PASS",
                "weight": weight,
                "detail": detail,
            }
        )

    # 1. Database & WAL health (15)
    if db is not None and callable(getattr(db, "get_storage_health", None)):
        sh = db.get_storage_health()
        st_map = {"ok": "PASS", "warn": "WARN", "critical": "FAIL"}
        db_status = st_map.get(str(sh.get("status", "ok")).lower(), "WARN")
        _add(
            "db_health",
            "SQLite WAL Storage",
            db_status,
            15,
            f"{sh.get('total_mb', 0)} MB · avg write {sh.get('avg_write_ms', 0)} ms",
        )
    else:
        _add("db_health", "SQLite WAL Storage", "FAIL", 15, "Database handle unavailable")

    # 2. Admin token entropy (15)
    tok = str(getattr(config, "bot_admin_token", "") or "")
    if len(tok) >= 32 and "placeholder" not in tok.lower() and "changeme" not in tok.lower():
        _add("admin_token", "Admin Token Strength", "PASS", 15, f"{len(tok)} chars configured")
    elif len(tok) >= 16:
        _add("admin_token", "Admin Token Strength", "WARN", 15, f"Short token ({len(tok)} < 32 chars)")
    else:
        _add("admin_token", "Admin Token Strength", "FAIL", 15, "Missing or weak BOT_ADMIN_TOKEN")

    # 3. Core risk guard configuration & grid TP sizing alignment (15)
    ex_cfg = getattr(config, "exchange", None)
    testnet = bool(getattr(ex_cfg, "testnet", True))
    risk = getattr(config, "risk", None)
    paper = bool(getattr(risk, "paper_trading", True))
    is_live_mainnet = (not testnet) and (not paper)
    daily_max = float(getattr(risk, "daily_max_loss_usdt", 0.0) or 0.0)
    sl_pct = float(getattr(risk, "stop_loss_pct", 0.0) or 0.0)
    grid_enabled = bool(getattr(risk, "grid_tp_enabled", False))
    order_quote = float(getattr(risk, "order_quote_usdt", 0.0) or 0.0)
    sizing_mode = str(getattr(risk, "sizing_mode", "fixed") or "fixed").strip().lower()
    if daily_max > 0.0 and sl_pct > 0.0:
        if grid_enabled and sizing_mode in ("fixed", "fixed_usdt") and 0.0 < order_quote < 11.0:
            _add(
                "risk_guards",
                "Risk Circuit Guards",
                "FAIL" if is_live_mainnet else "WARN",
                15,
                f"SL {sl_pct:.2f}% · order_quote_usdt=${order_quote:.2f} too small for Grid TP minNotional (~$11)",
            )
        elif is_live_mainnet and not bool(getattr(risk, "enable_exchange_stop_loss", False)):
            _add(
                "risk_guards",
                "Risk Circuit Guards",
                "FAIL",
                15,
                "Live mainnet needs risk.enable_exchange_stop_loss=true (protects positions if the bot dies)",
            )
        else:
            _add(
                "risk_guards",
                "Risk Circuit Guards",
                "PASS",
                15,
                f"SL {sl_pct:.2f}% · Daily max loss -${daily_max:.2f}",
            )
    else:
        _add("risk_guards", "Risk Circuit Guards", "FAIL", 15, "Missing stop_loss_pct or daily_max_loss_usdt")

    # 4. API weight headroom (10)
    rl = getattr(rest_client, "rate_limiter", None) if rest_client is not None else None
    if rl is not None and callable(getattr(rl, "snapshot", None)):
        snap = rl.snapshot()
        wpct = float(snap.get("weight_pct", 0.0))
        w_st = "FAIL" if wpct >= 90.0 else "WARN" if wpct >= 75.0 else "PASS"
        _add(
            "api_weight",
            "Binance Weight Headroom",
            w_st,
            10,
            f"{snap.get('used_weight_1m', 0)}/{snap.get('max_weight_1m', 6000)} ({wpct:.1f}%)",
        )
    else:
        _add("api_weight", "Binance Weight Headroom", "PASS", 10, "No weight pressure recorded")

    # 5. Exchange symbol filters loaded (15)
    flt_cache = getattr(executor, "filters", None) if executor is not None else None
    symbols = list(getattr(getattr(config, "exchange", None), "symbols", []) or [])
    if state is not None and callable(getattr(state, "get_monitored_symbols", None)):
        mon = state.get_monitored_symbols()
        if mon:
            symbols = list(mon)
    if flt_cache is not None and callable(getattr(flt_cache, "get_filters", None)) and symbols:
        loaded = sum(1 for s in symbols if flt_cache.get_filters(s) is not None)
        if loaded == len(symbols):
            _add("exchange_filters", "Exchange Symbol Filters", "PASS", 15, f"{loaded}/{len(symbols)} loaded")
        elif loaded > 0:
            _add("exchange_filters", "Exchange Symbol Filters", "WARN", 15, f"{loaded}/{len(symbols)} loaded")
        else:
            _add("exchange_filters", "Exchange Symbol Filters", "FAIL", 15, "0 symbol filters loaded")
    else:
        _add("exchange_filters", "Exchange Symbol Filters", "WARN", 15, "Filter cache uninitialized")

    # 6. Binance credentials vs mode (+ optional Live Mainnet shadow soak check) (10)
    api_key = str(getattr(config, "binance_api_key", "") or "").strip()
    api_secret = str(getattr(config, "binance_api_secret", "") or "").strip()
    priv_key_path = str(getattr(config, "binance_private_key_path", "") or "").strip()
    has_api_key = bool(api_key and "placeholder" not in api_key.lower() and "your_" not in api_key.lower())
    has_secret = bool(api_secret and "placeholder" not in api_secret.lower() and "your_" not in api_secret.lower())
    has_key_file = bool(priv_key_path) and Path(priv_key_path).is_file()
    has_signing_cred = has_secret or has_key_file
    local_paper_testnet = bool(getattr(risk, "local_paper_broker_on_testnet", False))
    uses_local_paper = paper and (not testnet or local_paper_testnet)
    is_mainnet_shadow = (not testnet) and uses_local_paper
    min_soak_raw = getattr(risk, "min_shadow_soak_trades", 0)
    min_soak = int(min_soak_raw) if isinstance(min_soak_raw, (int, float)) and not isinstance(min_soak_raw, bool) else 0
    shadow_db = Path(str(getattr(risk, "shadow_db_path", "data/bot_shadow_mainnet.db") or "data/bot_shadow_mainnet.db"))
    if (not uses_local_paper) and (not has_api_key or not has_signing_cred):
        _add(
            "credentials",
            "Exchange Credentials",
            "FAIL",
            10,
            "Exchange trading requires API key and secret or private key",
        )
    elif is_live_mainnet and min_soak <= 0:
        _add(
            "credentials",
            "Exchange Credentials",
            "FAIL",
            10,
            "risk.min_shadow_soak_trades must be at least 1 on Live Mainnet",
        )
    elif is_live_mainnet:
        soak_trades, soak_net_pnl = _query_shadow_soak_stats(shadow_db, config)
        if soak_trades < min_soak:
            _add(
                "credentials",
                "Exchange Credentials",
                "FAIL",
                10,
                f"Shadow soak {soak_trades}/{min_soak} closed trades required before Live Mainnet (net PnL {soak_net_pnl:+.2f} USDT)",
            )
        elif soak_net_pnl <= 0.0:
            _add(
                "credentials",
                "Exchange Credentials",
                "FAIL",
                10,
                f"Shadow soak {soak_trades}/{min_soak} closed trades has non-positive net PnL ({soak_net_pnl:+.2f} USDT <= 0) before Live Mainnet",
            )
        else:
            _add(
                "credentials",
                "Exchange Credentials",
                "PASS",
                10,
                f"API key present · shadow soak {soak_trades}/{min_soak} (net PnL {soak_net_pnl:+.2f} USDT)",
            )
    elif is_mainnet_shadow:
        soak_trades, soak_net_pnl = _query_shadow_soak_stats(shadow_db, config)
        base_msg = (
            "Local shadow broker active (no exchange keys required)"
            if not has_api_key
            else "Local shadow broker active"
        )
        soak_msg = (
            f"shadow soak {soak_trades}/{min_soak} (net PnL {soak_net_pnl:+.2f} USDT)"
            if min_soak > 0
            else f"shadow soak {soak_trades} closed trades (net PnL {soak_net_pnl:+.2f} USDT)"
        )
        _add(
            "credentials",
            "Exchange Credentials",
            "PASS",
            10,
            f"{base_msg} · {soak_msg}",
        )
    elif uses_local_paper and not has_api_key:
        _add(
            "credentials",
            "Exchange Credentials",
            "PASS",
            10,
            "Local shadow broker active (no exchange keys required)",
        )
    else:
        _add(
            "credentials",
            "Exchange Credentials",
            "PASS",
            10,
            "Local shadow broker active" if uses_local_paper else "API key and signing credential present",
        )

    # 7. SQLite online backup freshness (10)
    if backup_dir is not None:
        bdir = Path(backup_dir)
    else:
        db_path_str = str(getattr(db, "db_path", "") or "")
        cfg_db_str = str(getattr(getattr(config, "database", None), "path", "") or "")
        is_shadow_db = (
            (bool(db_path_str) and db_path_str != ":memory:" and "shadow" in Path(db_path_str).stem.lower())
            or ((not db_path_str or db_path_str == ":memory:") and (uses_local_paper or "shadow" in cfg_db_str.lower()))
        )
        bdir = Path("data/backups/shadow" if is_shadow_db else "data/backups")
    latest_age_h: Optional[float] = None
    if bdir.is_dir():
        archives = sorted(bdir.glob("bot_audit_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        if archives:
            latest_age_h = max(0.0, (datetime.now(timezone.utc).timestamp() - archives[0].stat().st_mtime) / 3600.0)
    if latest_age_h is not None and latest_age_h <= 24.0:
        _add("sqlite_backup", "SQLite Backup Freshness", "PASS", 10, f"Latest {latest_age_h:.1f}h ago")
    elif latest_age_h is not None and latest_age_h <= 168.0:
        _add("sqlite_backup", "SQLite Backup Freshness", "WARN", 10, f"Backup {latest_age_h / 24.0:.1f}d old")
    else:
        _add("sqlite_backup", "SQLite Backup Freshness", "WARN", 10, "No recent backup snapshot")

    # 8. Outbound notifications configured (10)
    notif = getattr(config, "notifications", None)
    has_notif = bool(
        notif
        and (
            (getattr(notif, "telegram_bot_token", "") and getattr(notif, "telegram_chat_id", ""))
            or getattr(notif, "discord_webhook_url", "")
            or getattr(notif, "alert_webhook_url", "")
        )
    )
    if has_notif:
        _add("notifications", "Outbound Alerting", "PASS", 10, "Telegram or Webhook active")
    else:
        _add("notifications", "Outbound Alerting", "WARN", 10, "No alert channel configured")

    # 9. Out-of-sample strategy validation: a hard gate on Live Mainnet, weight 0 so the score is unchanged
    if is_live_mainnet:
        ok, detail = check_validation_report(config, validation_report)
        _add("strategy_validation", "Out-of-Sample Validation", "PASS" if ok else "FAIL", 0, detail)
    else:
        _add("strategy_validation", "Out-of-Sample Validation", "PASS", 0, "Not required outside Live Mainnet")

    mult = {"PASS": 1.0, "WARN": 0.55, "FAIL": 0.0}
    total_w = sum(c["weight"] for c in checks) or 100
    raw_score = sum(c["weight"] * mult.get(c["status"], 0.0) for c in checks)
    score = max(0, min(100, int(round((raw_score / total_w) * 100))))
    status = _score_status(score, [c["status"] for c in checks])

    return {
        "score": score,
        "status": status,
        "live_arming_allowed": status != "BLOCKED",
        "checks": checks,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }
