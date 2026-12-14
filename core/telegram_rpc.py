"""Bidirectional Telegram RPC controller with strict chat allowlist and async polling."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import httpx

from core.readiness import evaluate_production_readiness

logger = logging.getLogger(__name__)
_PAIR_LOCK_RE = re.compile(r"^(?:\*|[A-Z0-9]{2,20})$")
_MAX_LOCK_MINUTES = 43200.0  # 30 days
_MAX_COMMAND_AGE_SECONDS = 120.0
_TELEGRAM_MAX_MESSAGE_LEN = 3800
_PLACEHOLDER_MARKERS = ("your_", "placeholder", "changeme", "xxx")


def _is_placeholder(value: str | None) -> bool:
    cleaned = (value or "").strip()
    if not cleaned:
        return True
    lower = cleaned.lower()
    return any(marker in lower for marker in _PLACEHOLDER_MARKERS)


def redact_telegram_token(text: str, token: str) -> str:
    """Mask Telegram bot token if present inside error strings or URLs."""
    if token and token in text:
        return text.replace(token, "[REDACTED]")
    return text


class TelegramRpcHandler:
    """Dispatches authorized Telegram slash commands to bot state, risk, and executor."""

    def __init__(
        self,
        *,
        bot_token: str,
        allowed_chat_id: str,
        allowed_user_ids: Sequence[str | int] | str | None = None,
        config: Any,
        state: Any,
        db: Any = None,
        executor: Any = None,
        risk_manager: Any = None,
        rest_client: Any = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._bot_token = str(bot_token or "").strip()
        self._allowed_chat_id = str(allowed_chat_id or "").strip()
        if isinstance(allowed_user_ids, str):
            parsed_users = {u.strip() for u in allowed_user_ids.split(",") if u.strip()}
        elif allowed_user_ids is not None:
            parsed_users = {str(u).strip() for u in allowed_user_ids if str(u).strip()}
        else:
            parsed_users = set()
        self._allowed_user_ids = parsed_users
        self._config = config
        self._state = state
        self._db = db
        self._executor = executor
        self._risk_manager = risk_manager or getattr(executor, "risk_manager", None)
        self._rest_client = rest_client
        self._clock = clock
        self._wall_clock = wall_clock
        self._panic_challenge_until: float = 0.0
        if self._allowed_chat_id and not self._allowed_user_ids:
            try:
                if int(self._allowed_chat_id) <= 0:
                    logger.warning(
                        "Telegram group/channel chat_id=%s has no TELEGRAM_ALLOWED_USER_IDS; RPC commands will be denied",
                        self._allowed_chat_id,
                    )
            except ValueError:
                logger.warning(
                    "Telegram non-numeric chat_id=%s has no TELEGRAM_ALLOWED_USER_IDS; RPC commands will be denied",
                    self._allowed_chat_id,
                )

    def is_authorized_chat(self, chat_id: str | int | None) -> bool:
        clean = str(chat_id or "").strip()
        return bool(self._allowed_chat_id) and clean == self._allowed_chat_id

    def is_authorized_sender(
        self,
        chat_id: str | int | None,
        user_id: str | int | None = None,
    ) -> bool:
        if not self.is_authorized_chat(chat_id):
            return False
        if self._allowed_user_ids:
            uid = str(user_id).strip() if user_id is not None else ""
            return bool(uid) and uid in self._allowed_user_ids
        clean_chat = str(chat_id).strip()
        try:
            chat_num = int(clean_chat)
        except ValueError:
            logger.warning(
                "Denied Telegram RPC command for non-numeric chat_id=%s without TELEGRAM_ALLOWED_USER_IDS",
                clean_chat,
            )
            return False
        if chat_num <= 0:
            logger.warning(
                "Denied Telegram RPC command in group/channel chat_id=%s without TELEGRAM_ALLOWED_USER_IDS",
                clean_chat,
            )
            return False
        if user_id is not None and str(user_id).strip() != clean_chat:
            return False
        return True

    def dispatch_command(
        self,
        chat_id: str | int | None,
        text: str,
        *,
        user_id: str | int | None = None,
        msg_date: int | float | None = None,
    ) -> str:
        """Authorize sender chat/user and freshness, parse command, and return reply text."""
        if not self.is_authorized_sender(chat_id, user_id=user_id):
            logger.warning(
                "Ignored Telegram RPC command from unauthorized chat_id=%s user_id=%s",
                chat_id,
                user_id,
            )
            return ""
        if msg_date is not None:
            try:
                age = float(self._wall_clock()) - float(msg_date)
                if age > _MAX_COMMAND_AGE_SECONDS:
                    logger.warning("Ignored stale Telegram RPC command (age=%.1fs)", age)
                    return ""
            except (TypeError, ValueError):
                return ""

        raw = str(text or "").strip()
        if not raw.startswith("/"):
            return ""
        parts = raw.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]

        if cmd == "/help":
            return (
                "Available commands:\n"
                "/status /balance /positions /profit /tca\n"
                "/cusum /cusum_reset\n"
                "/locks /lock <PAIR|*> <MINUTES> [reason] /unlock <PAIR|*>\n"
                "/pause /resume /reconcile /readiness /panic"
            )

        if cmd == "/status":
            net = "TESTNET" if getattr(getattr(self._config, "exchange", None), "testnet", True) else "MAINNET"
            paper = bool(getattr(getattr(self._config, "risk", None), "paper_trading", True))
            armed = bool(getattr(getattr(self._config, "risk", None), "armed_for_live_orders", False))
            mode = "PAPER" if paper else ("LIVE_ARMED" if armed else "LIVE_DISARMED")
            running = "RUNNING" if getattr(self._state, "is_running", False) else "PAUSED"
            pos_count = len(self._state.get_positions()) if hasattr(self._state, "get_positions") else 0
            return f"Status: {running} | {net} | {mode} | Open Positions: {pos_count}"

        if cmd == "/balance":
            if hasattr(self._state, "get_asset_balance"):
                cash = float(self._state.get_asset_balance("USDT"))
            elif hasattr(self._state, "get_balance"):
                cash = float(self._state.get_balance("USDT"))
            else:
                cash = float(getattr(self._state, "balance_usdt", 0.0) or 0.0)
            mtm = (
                self._risk_manager.compute_mtm_equity()
                if self._risk_manager is not None and callable(getattr(self._risk_manager, "compute_mtm_equity", None))
                else cash
            )
            return f"USDT Free: ${cash:.2f} | Net Equity (MTM): ${mtm:.2f}"

        if cmd == "/positions":
            positions = self._state.get_positions() if hasattr(self._state, "get_positions") else []
            if not positions:
                return "No active open positions."
            lines = []
            for p in positions:
                lines.append(
                    f"#{p.get('id', '?')} {p.get('symbol')} qty={p.get('quantity')} "
                    f"entry={p.get('entry_price')} SL={p.get('stop_loss_price')} TP={p.get('take_profit_price')}"
                )
            return "\n".join(lines)

        if cmd == "/profit":
            daily_pnl = (
                float(self._state.get_daily_pnl())
                if hasattr(self._state, "get_daily_pnl")
                else 0.0
            )
            metrics = (
                self._db.get_performance_metrics()
                if self._db is not None and callable(getattr(self._db, "get_performance_metrics", None))
                else {}
            )
            return (
                f"Daily PnL: {daily_pnl:+.2f} USDT | "
                f"Total Net: {float(metrics.get('net_pnl', 0.0)):+.2f} USDT | "
                f"WR: {float(metrics.get('win_rate_pct', 0.0)):.1f}% | "
                f"PF: {float(metrics.get('profit_factor', 0.0)):.2f} ({int(metrics.get('total_trades', 0))} trades)"
            )

        if cmd == "/tca":
            if self._db is None or not callable(getattr(self._db, "get_tca_summary", None)):
                return "TCA metrics unavailable."
            tca = self._db.get_tca_summary(limit=500)
            return (
                f"TCA ({int(tca.get('sample_orders', 0))} filled orders):\n"
                f"Slippage: mean={float(tca.get('mean_slippage_bps', 0.0)):+.2f} bps | "
                f"p95={float(tca.get('p95_slippage_bps', 0.0)):+.2f} bps | "
                f"spread={float(tca.get('mean_spread_bps', 0.0)):.2f} bps\n"
                f"Maker Rate: {float(tca.get('maker_fill_rate_pct', 0.0)):.1f}% "
                f"({int(tca.get('maker_orders', 0))}M/{int(tca.get('taker_orders', 0))}T) | "
                f"Latency p50={float(tca.get('latency_signal_to_fill_p50_ms', 0.0)):.0f}ms\n"
                f"Fees: ${float(tca.get('total_fees_usdt', 0.0)):.4f} "
                f"(Drag: {float(tca.get('fee_drag_pct', 0.0)):.1f}%)"
            )

        if cmd == "/cusum":
            if self._risk_manager is None:
                return "Risk manager unavailable."
            mon = getattr(self._risk_manager, "cusum_monitor", None)
            if mon is not None and callable(getattr(mon, "get_status", None)):
                c = mon.get_status()
            elif callable(getattr(self._risk_manager, "get_runtime_status", None)):
                c = self._risk_manager.get_runtime_status().get("cusum", {})
            else:
                return "CUSUM drift monitor unavailable."
            return (
                f"CUSUM Drift: {c.get('status', 'NORMAL')} | "
                f"S_t={float(c.get('stat', 0.0)):.2f} / h={float(c.get('threshold_h', 4.0)):.1f} "
                f"(hard={float(c.get('hard_threshold_h', 6.0)):.1f}) | "
                f"Mult={float(c.get('multiplier', 1.0)):.2f}x | "
                f"Trades={int(c.get('trades_observed', 0))}"
            )

        if cmd == "/cusum_reset":
            if self._risk_manager is None or not callable(getattr(self._risk_manager, "reset_cusum", None)):
                return "Risk manager unavailable."
            c = self._risk_manager.reset_cusum()
            return (
                f"CUSUM reset -> {c.get('status', 'NORMAL')} "
                f"(S_t={float(c.get('stat', 0.0)):.2f}, mult={float(c.get('multiplier', 1.0)):.2f}x)"
            )

        if cmd == "/locks":
            if self._risk_manager is None or not callable(getattr(self._risk_manager, "get_active_pair_locks", None)):
                return "Risk manager unavailable."
            locks = self._risk_manager.get_active_pair_locks()
            if not locks:
                return "No active pair locks."
            return "\n".join(
                f"{lk['symbol']} ({int(lk['remaining_seconds'] // 60)}m rem) - {lk['reason']}"
                for lk in locks
            )

        if cmd == "/lock":
            if self._risk_manager is None:
                return "Risk manager unavailable."
            if len(args) < 2:
                return "Usage: /lock <PAIR|*> <MINUTES> [reason]"
            pair = args[0].strip().upper()
            if not _PAIR_LOCK_RE.fullmatch(pair):
                return "Invalid pair format; use e.g. BTCUSDT or *."
            try:
                mins = float(args[1])
                if not math.isfinite(mins) or mins <= 0 or mins > _MAX_LOCK_MINUTES:
                    raise ValueError("out of bounds")
            except ValueError:
                return f"Invalid minutes; must be finite between 0 and {int(_MAX_LOCK_MINUTES)}."
            reason = " ".join(args[2:]) if len(args) > 2 else "telegram_rpc"
            self._risk_manager.lock_pair(pair, mins, reason=reason)
            return f"Locked {pair} for {mins:g}m ({reason})."

        if cmd == "/unlock":
            if self._risk_manager is None:
                return "Risk manager unavailable."
            if len(args) < 1:
                return "Usage: /unlock <PAIR|*>"
            pair = args[0].strip().upper()
            if not _PAIR_LOCK_RE.fullmatch(pair):
                return "Invalid pair format; use e.g. BTCUSDT or *."
            removed = self._risk_manager.unlock_pair(pair)
            return f"Unlocked {pair}." if removed else f"No active lock found for {pair}."

        if cmd == "/pause":
            self._state.is_running = False
            if hasattr(self._state, "add_log"):
                self._state.add_log("WARNING", "Bot paused via Telegram /pause command")
            return "Bot PAUSED."

        if cmd == "/resume":
            if self._config is not None:
                paper = bool(getattr(getattr(self._config, "risk", None), "paper_trading", True))
                is_shadow = bool(
                    getattr(getattr(self._executor, "ws_client", None), "is_paper_broker", False)
                )
                api_key = str(getattr(self._config, "binance_api_key", "") or "")
                if _is_placeholder(api_key) and not (paper and is_shadow):
                    return "Cannot resume: Binance API key is missing or placeholder."
                if not paper:
                    api_secret = str(getattr(self._config, "binance_api_secret", "") or "")
                    priv_path = getattr(self._config, "binance_private_key_path", None)
                    has_priv_file = bool(str(priv_path or "").strip()) and Path(str(priv_path)).is_file()
                    if _is_placeholder(api_secret) and not has_priv_file:
                        return "Cannot resume live mode: Binance API secret or private key is missing."
            self._state.is_running = True
            if hasattr(self._state, "add_log"):
                self._state.add_log("INFO", "Bot RESUMED via Telegram /resume command")
            return "Bot RUNNING."

        if cmd == "/reconcile":
            if self._executor is None:
                return "Executor unavailable."
            ord_res = self._executor.reconcile_open_orders() if callable(getattr(self._executor, "reconcile_open_orders", None)) else {}
            pos_res = self._executor.reconcile_positions_with_exchange() if callable(getattr(self._executor, "reconcile_positions_with_exchange", None)) else {}
            return f"Reconcile done: orders={ord_res} positions={pos_res}"

        if cmd == "/readiness":
            r = evaluate_production_readiness(
                config=self._config,
                state=self._state,
                db=self._db,
                executor=self._executor,
                rest_client=self._rest_client,
            )
            return f"Readiness Score: {r['score']}/100 ({r['status']})"

        if cmd == "/panic":
            now = self._clock()
            if args and args[0].lower() == "confirm":
                if now <= self._panic_challenge_until:
                    if self._executor is None:
                        return "Executor unavailable."
                    self._panic_challenge_until = 0.0
                    res = self._executor.panic_exit_all()
                    return (
                        f"PANIC EXECUTED: canceled={res.get('canceled_orders', 0)} "
                        f"closed={res.get('closed_positions', 0)}"
                    )
                return "Panic confirmation expired or not armed. Send /panic first."
            self._panic_challenge_until = now + 30.0
            return "CONFIRMATION REQUIRED (30s): Send `/panic confirm` to pause bot, cancel all orders, and market-sell all positions."

        return f"Unknown command '{cmd}'. Send /help."


class TelegramRpcRunner:
    """Async long-polling runner for TelegramRpcHandler."""

    def __init__(self, handler: TelegramRpcHandler, bot_token: str) -> None:
        self.handler = handler
        self._bot_token = str(bot_token or "").strip()
        self._offset: int = 0

    async def run(self, shutdown_event: asyncio.Event) -> None:
        if not self._bot_token:
            return
        base_url = f"https://api.telegram.org/bot{self._bot_token}"
        backoff = 2.0
        async with httpx.AsyncClient(timeout=30.0) as client:
            if self._offset == 0:
                try:
                    flush_resp = await client.get(
                        f"{base_url}/getUpdates",
                        params={"offset": -1, "timeout": 0},
                    )
                    flush_resp.raise_for_status()
                    flush_payload = flush_resp.json()
                    flush_updates = flush_payload.get("result") if isinstance(flush_payload, dict) else []
                    if flush_updates:
                        latest_id = max(int(u.get("update_id", 0)) for u in flush_updates)
                        if latest_id >= self._offset:
                            self._offset = latest_id + 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    safe_msg = redact_telegram_token(str(exc), self._bot_token)
                    logger.warning("Telegram RPC startup backlog flush skipped: %s", safe_msg)

            while not shutdown_event.is_set():
                try:
                    resp = await client.get(
                        f"{base_url}/getUpdates",
                        params={"timeout": 25, "offset": self._offset},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    updates = payload.get("result") if isinstance(payload, dict) else []
                    for upd in updates or []:
                        if not isinstance(upd, dict):
                            continue
                        upd_id = int(upd.get("update_id", 0))
                        if upd_id >= self._offset:
                            self._offset = upd_id + 1
                        msg = upd.get("message") or {}
                        if not isinstance(msg, dict) or not msg:
                            continue
                        chat_id = (msg.get("chat") or {}).get("id")
                        user_id = (msg.get("from") or {}).get("id")
                        msg_date = msg.get("date")
                        text = msg.get("text") or ""
                        if not text:
                            continue
                        try:
                            reply = await asyncio.to_thread(
                                self.handler.dispatch_command,
                                chat_id,
                                text,
                                user_id=user_id,
                                msg_date=msg_date,
                            )
                            if reply:
                                for idx in range(0, len(reply), _TELEGRAM_MAX_MESSAGE_LEN):
                                    chunk = reply[idx : idx + _TELEGRAM_MAX_MESSAGE_LEN]
                                    send_resp = await client.post(
                                        f"{base_url}/sendMessage",
                                        json={"chat_id": str(chat_id), "text": chunk},
                                    )
                                    send_resp.raise_for_status()
                        except asyncio.CancelledError:
                            raise
                        except Exception as upd_exc:
                            safe_upd = redact_telegram_token(str(upd_exc), self._bot_token)
                            logger.warning("Telegram RPC update_id=%s handling error: %s", upd_id, safe_upd)
                    backoff = 2.0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    safe_msg = redact_telegram_token(str(exc), self._bot_token)
                    logger.warning("Telegram RPC polling error: %s (retry in %.0fs)", safe_msg, backoff)
                    try:
                        await asyncio.wait_for(shutdown_event.wait(), timeout=backoff)
                    except asyncio.TimeoutError:
                        pass
                    backoff = min(30.0, backoff * 2.0)
