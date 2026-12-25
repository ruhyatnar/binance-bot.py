#!/usr/bin/env bash
set -euo pipefail

# Safe verification runner for /home/ruhyatnar/binance-bot.py
# Usage:
#   verify_bot.sh [--fast] [pytest args...]
#
#   --fast   Run compileall, check_env_drift, read-only doctor, and JS check only (skip pytest)
#   args     Optional pytest targets/flags (defaults to full suite: -q)

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
cd "$REPO_ROOT"

PYTHON="$REPO_ROOT/venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  echo "ERROR: $PYTHON not found or not executable. Run ./install.sh or create venv first." >&2
  exit 2
fi

FAST_ONLY=false
PYTEST_ARGS=()
for arg in "$@"; do
  if [[ "$arg" == "--fast" ]]; then
    FAST_ONLY=true
  else
    PYTEST_ARGS+=("$arg")
  fi
done

echo "[1/5] Byte-compile and lint..."
"$PYTHON" -m compileall -q config core ml scripts server strategy tests main.py
"$PYTHON" -m ruff check .

echo "[2/5] Environment template drift check..."
"$PYTHON" scripts/check_env_drift.py

echo "[3/5] Local read-only doctor (--skip-rest --skip-port)..."
"$PYTHON" main.py doctor --skip-rest --skip-port

if command -v node >/dev/null 2>&1 && [[ -f "$REPO_ROOT/package.json" ]]; then
  echo "[4/5] WebUI JS syntax check..."
  npm run --silent check:js
else
  echo "[4/5] Skipping WebUI JS syntax check (node or package.json unavailable)."
fi

if [[ "$FAST_ONLY" == "true" ]]; then
  echo "[5/5] Skipping pytest (--fast specified)."
  echo "ALL FAST CHECKS PASSED."
  exit 0
fi

echo "[5/5] Running pytest..."
if [[ ${#PYTEST_ARGS[@]} -eq 0 ]]; then
  "$PYTHON" -m pytest -q
else
  "$PYTHON" -m pytest -q "${PYTEST_ARGS[@]}"
fi

echo "ALL VERIFICATION CHECKS PASSED."
