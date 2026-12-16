---
name: binance-bot-multiagent
description: >-
  Use this skill when the user asks to develop, debug, refactor, audit, backtest,
  or improve /home/ruhyatnar/binance-bot.py (coding, strategy, risk, API, or WebUI)
  using the 6-agent pipeline (architecture, researcher, planner, executor,
  debugger_tester, reviewer) natively inside agy CLI without external API keys.
---

# Binance Bot 6-Agent Workflow (agy-native)

Orchestrate the 6 specialized agents for `/home/ruhyatnar/binance-bot.py` directly inside `agy` using zero external API keys and full workspace tool access (Codegraph, Context7, Playwright, file tools, and shell commands).

For module ownership, trading invariants, and verification details, consult [binance-bot-architecture.md](./references/binance-bot-architecture.md).

## Modes

Choose the mode matching the user's request:
- **Full Pipeline** (implement feature, fix bug, refactor, add test):
  `bot-architecture` -> `bot-researcher` -> `bot-planner` -> `bot-executor` -> `bot-debugger-tester` -> `bot-reviewer`
- **Audit / Plan-Only Mode** (architecture review, trading risk audit, strategy design, investigation without editing files):
  `bot-architecture` -> `bot-researcher` -> `bot-planner` (optionally `bot-reviewer` for audit verdict) — STOP before `bot-executor`.

## Registered Custom Agents

The 6 agents are pre-defined in `/home/ruhyatnar/binance-bot.py/.agents/agents/` with `inheritMcp: true` and `inheritCustomizations: true`:

| Stage | `TypeName` | Tools & Policy | Role |
| :--- | :--- | :--- | :--- |
| 1 | `bot-architecture` | `read_file`, `search_web`, MCP (`commandExecutionPolicy: off`) | Module boundaries, trading/risk invariants, YAGNI guidance |
| 2 | `bot-researcher` | `read_file`, `search_web`, MCP (`commandExecutionPolicy: off`) | Codegraph + Context7 lookup, exact symbols, existing tests |
| 3 | `bot-planner` | `read_file`, `search_web`, MCP (`commandExecutionPolicy: off`) | Minimal numbered implementation & verification plan |
| 4 | `bot-executor` | `read_file`, `edit_file`, `write_file`, `run_command`, `search_web`, MCP (`auto`) | Surgical code edits (`edit_file`) & concise tests |
| 5 | `bot-debugger-tester` | `read_file`, `run_command`, `search_web`, MCP (`auto`) | Runs `./venv/bin/python` tests, compileall, drift, doctor, JS/Playwright |
| 6 | `bot-reviewer` | `read_file`, `run_command` (read-only git), `search_web`, MCP (`auto`) | Audits `git diff`, risk safety, tests -> `APPROVED:` / `CHANGES_REQUESTED:` |

> **Fallback**: If invoking from outside `/home/ruhyatnar/binance-bot.py` where `.agents/agents/` is not discovered, define the missing role first via `define_subagent` with `EnableMCPTools: true`, `EnableWriteTools: false` (stages 1, 2, 3, 6) or `EnableWriteTools: true` (stages 4, 5).

## Orchestration Procedure

1. **Architecture (`bot-architecture`)**:
   - Invoke via `invoke_subagent(TypeName="bot-architecture", Role="System Architect", Prompt=<user task + repo path>)`.
   - Wait for concise architectural guidance and safety constraints.

2. **Researcher (`bot-researcher`)**:
   - Invoke via `invoke_subagent(TypeName="bot-researcher", Role="Codebase Researcher", Prompt=<task + Architecture output>)`.
   - Must use `codegraph_explore` first and Context7 for external APIs.

3. **Planner (`bot-planner`)**:
   - Invoke via `invoke_subagent(TypeName="bot-planner", Role="Implementation Planner", Prompt=<task + Architecture + Researcher outputs>)`.
   - Produces a numbered plan + exact verification commands.
   - **If Audit / Plan-Only mode**: present the plan to the user and stop here.

4. **Executor (`bot-executor`)**:
   - Invoke via `invoke_subagent(TypeName="bot-executor", Role="Code Executor", Prompt=<task + Plan + any prior Review Feedback & Test Results>)`.
   - Applies minimal surgical changes and adds concise regression tests.

5. **Debugger/Tester (`bot-debugger-tester`)**:
   - Invoke via `invoke_subagent(TypeName="bot-debugger-tester", Role="Debugger and Tester", Prompt=<task + Plan verification section + Execution Log>)`.
   - Runs the verification helper script [verify_bot.sh](./scripts/verify_bot.sh) (or targeted `./venv/bin/python -m pytest -q tests/<file>.py`) and reports exact exit codes and diagnostics.

6. **Reviewer (`bot-reviewer`)**:
   - Invoke via `invoke_subagent(TypeName="bot-reviewer", Role="Safety Reviewer", Prompt=<task + Plan + Execution Log + Test Results>)`.
   - Inspects `git status` and `git diff`, checks trading safety invariants, and outputs `APPROVED:` or `CHANGES_REQUESTED:`.
   - If `CHANGES_REQUESTED:` (maximum **2** review iterations): loop back to **Executor** passing BOTH `review_feedback` AND `test_results`, then re-run **Debugger/Tester** and **Reviewer**.

## Non-Negotiable Safety Rules

- NEVER inspect, print, modify, or commit `.env`, `keys/`, `config/config.yaml`, `data/bot_audit.db`, or secrets/tokens.
- NEVER conflate `exchange.testnet` and `risk.paper_trading`, and NEVER enable `armed_for_live_orders` in defaults, templates, wizards, or tests.
- NEVER weaken hard risk limits or run mutative Playwright/API tests against a live trading bot instance.
- Always run Python verification via `./venv/bin/python`, never global `python` or bare `pytest`.
