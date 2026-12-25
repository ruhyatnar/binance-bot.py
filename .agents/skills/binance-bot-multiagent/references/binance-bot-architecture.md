# `binance-bot.py` Architecture & Verification Reference

Quick reference for the 6-agent workflow. The full module map is `docs/ARCHITECTURE.md`; project rules are `CLAUDE.md` (`AGENTS.md` links to it) and win over this file.

## Module Ownership

| Path | Ownership |
| :--- | :--- |
| `main.py` | Entrypoint, CLI commands (`doctor`, `preflight`), startup/shutdown wiring, loops, server launch |
| `core/config.py` | YAML/env loading and config validation |
| `core/executor.py` | Order & position lifecycle, stop/TP/trailing, reconciliation (over 300 KB — always use surgical `edit_file`) |
| `core/risk_manager.py` | Position sizing, notional/exposure/open-risk/drawdown/loss-streak/cooldown guards |
| `core/paper_broker.py` | Local paper-trading simulator (independent of `exchange.testnet`) |
| `core/ws_client.py`, `core/rest_client.py`, `core/depth_manager.py` | Binance WebSocket API execution, REST fallback, market-data/depth/kline caches |
| `core/state.py`, `core/database.py`, `core/history_store.py`, `core/instance_lock.py` | Runtime state, SQLite WAL audit DB (`data/bot_audit.db`), single-instance lock |
| `core/rate_limiter.py`, `core/readiness.py`, `core/error_taxonomy.py`, `core/notifier.py`, `core/telegram_rpc.py` | Resilience, live readiness gate, error classification, notifications & RPC |
| `strategy/` | `scanner.py`, `indicators.py`, `filters.py`, `pair_screener.py`, `correlation.py`, `trade_policy.py`, `drift_monitor.py`, `validation.py` |
| `ml/` | Offline ML research only; must never import order paths |
| `server/` | FastAPI control plane (`app.py`, ~100 KB), token auth & rate limiting (`auth.py`), `ai_analyst.py` |
| `webui/` | Static HTML/CSS/ES-module JS (`js/main.js`, `js/modules/*.js`) — no build step |
| `scripts/` | `setup_wizard.py`, `doctor.py`, `preflight_probe.py`, `check_env_drift.py`, `keygen.py`, `backtest.py`, `soak_watchdog.py`, `validate_strategy.py`, `strategy_research.py`, `candidate_research.py`, `trend_research.py`, `ml_train.py`, `restore_db.py` |
| `config/` | `config.example.yaml` (Git-tracked safe template), `config.yaml` (local operator runtime config, gitignored) |
| `tests/` | Backend pytest suite and `tests/e2e/` Playwright specs |

## Critical Trading & Security Invariants

1. **Flag independence**: `exchange.testnet` selects Binance Testnet vs Mainnet; `risk.paper_trading` selects local paper simulation vs real exchange orders. Never assume one implies the other.
2. **Live arming gate**: `armed_for_live_orders` must remain `false` in `config/config.example.yaml`, setup wizards, and tests. Never relax hard risk limits to force entries.
3. **Secret & runtime boundaries**: Never read, log, edit, or commit `.env`, `keys/`, `*.pem`, `*.key`, `config/config.yaml`, `data/bot_audit.db`, `-wal`/`-shm`, or `BOT_ADMIN_TOKEN`.
4. **Backtest integrity**: Enforce chronological train/test splits and prevent look-ahead bias in `scripts/backtest.py` and `strategy/validation.py`.
5. **E2E isolation**: Run Playwright E2E (`npx playwright test`) without `BOT_E2E_URL` so it starts the offline `tests/e2e/isolated_server.py`; never point it at a running bot.

## Standard Verification Suite

```bash
# Fast local checks (compileall + env drift + read-only doctor + JS syntax)
./.agents/skills/binance-bot-multiagent/scripts/verify_bot.sh --fast

# Targeted pytest + fast checks
./.agents/skills/binance-bot-multiagent/scripts/verify_bot.sh tests/test_risk_manager_enhancements.py

# Full verification (fast checks + entire pytest suite)
./.agents/skills/binance-bot-multiagent/scripts/verify_bot.sh
```
