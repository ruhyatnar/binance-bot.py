#!/usr/bin/env bash
set -euo pipefail

# One-click installer for binance-bot.py
# Usage:
#   ./install.sh [--non-interactive] [--no-systemd] [--dir <path>] [--help]

print_help() {
    cat <<EOF
Binance Trading Bot (binance-bot.py) — One-Click Installer

Usage:
  ./install.sh [OPTIONS]

Options:
  --non-interactive   Run without interactive prompts (auto-generate defaults)
  --no-systemd        Skip systemd service installation prompt on Linux
  --dir <path>        Target directory when cloning (default: \$HOME/binance-bot)
  --help              Show this help message and exit
EOF
}

main() {
local NON_INTERACTIVE=0
local NO_SYSTEMD=0
local INSTALL_DIR="${INSTALL_DIR:-$HOME/binance-bot}"
local REPO_URL="${REPO_URL:-https://github.com/ruhyatnar/binance-bot.py.git}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --non-interactive)
            NON_INTERACTIVE=1
            shift
            ;;
        --no-systemd)
            NO_SYSTEMD=1
            shift
            ;;
        --dir)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "[ERROR] --dir requires a path argument" >&2
                exit 1
            fi
            INSTALL_DIR="$2"
            shift 2
            ;;
        --help|-h)
            print_help
            exit 0
            ;;
        *)
            echo "[ERROR] Unknown option: $1" >&2
            print_help >&2
            exit 1
            ;;
    esac
done

echo "============================================================"
echo "  Binance Trading Bot — One-Click Installer"
echo "============================================================"

# 1. Detect if already inside repo; if not (curl | bash mode), clone repo
if [[ -f "main.py" && -f "requirements.txt" ]]; then
    echo "[INFO] Detected existing repository in $(pwd)"
else
    echo "[INFO] Not inside repository. Preparing to clone into: $INSTALL_DIR"
    if ! command -v git >/dev/null 2>&1; then
        echo "[ERROR] 'git' is required to clone the repository but was not found." >&2
        echo "        Install git first (e.g. 'sudo apt-get install -y git' or 'brew install git')." >&2
        exit 1
    fi
    if [[ -d "$INSTALL_DIR/.git" ]]; then
        echo "[INFO] Directory $INSTALL_DIR already contains a git repository. Using it."
    elif [[ -d "$INSTALL_DIR" && -n "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]]; then
        echo "[ERROR] Target directory '$INSTALL_DIR' exists and is not empty." >&2
        exit 1
    else
        git clone "$REPO_URL" "$INSTALL_DIR"
    fi
    cd "$INSTALL_DIR"
fi

# 2. Detect OS
OS_NAME="$(uname -s)"
case "$OS_NAME" in
    Linux|Darwin)
        echo "[INFO] Detected OS: $OS_NAME"
        ;;
    *)
        echo "[WARN] Unsupported OS '$OS_NAME'; proceeding with best-effort Linux/macOS logic."
        ;;
esac

# 3. Find Python >= 3.11
PYTHON_BIN=""
for candidate in python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
        if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
            PYTHON_BIN="$candidate"
            break
        fi
    fi
done

if [[ -z "$PYTHON_BIN" ]]; then
    echo "[ERROR] Python >= 3.11 is required but was not found." >&2
    if [[ "$OS_NAME" == "Darwin" ]]; then
        echo "        Install on macOS: brew install python@3.12" >&2
    else
        echo "        Install on Debian/Ubuntu: sudo apt-get update && sudo apt-get install -y python3.11 python3.11-venv python3-pip" >&2
    fi
    exit 1
fi

PY_VER="$("$PYTHON_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')"
echo "[INFO] Using Python $PY_VER ($PYTHON_BIN)"

# 4. Check venv module
if ! "$PYTHON_BIN" -m venv --help >/dev/null 2>&1; then
    echo "[WARN] Python 'venv' module is missing."
    if [[ "$OS_NAME" == "Linux" ]] && command -v apt-get >/dev/null 2>&1; then
        if [[ "$NON_INTERACTIVE" -eq 1 ]]; then
            echo "[ERROR] Missing python3-venv. Run: sudo apt-get update && sudo apt-get install -y python3-venv python3-pip" >&2
            exit 1
        fi
        read -r -p "Install python3-venv and python3-pip via apt-get now? [Y/n] " ans
        ans="${ans:-Y}"
        if [[ "$ans" =~ ^[Yy]$ ]]; then
            sudo apt-get update && sudo apt-get install -y python3-venv python3-pip
        else
            echo "[ERROR] Cannot continue without python3-venv." >&2
            exit 1
        fi
    else
        echo "[ERROR] Please install the Python venv module for $PYTHON_BIN and re-run." >&2
        exit 1
    fi
fi

# 5. Create/reuse venv and install dependencies
if [[ ! -d "venv" ]]; then
    echo "[INFO] Creating virtual environment in ./venv ..."
    "$PYTHON_BIN" -m venv venv
else
    echo "[INFO] Reusing existing ./venv"
fi

echo "[INFO] Upgrading pip ..."
venv/bin/python -m pip install --upgrade pip

echo "[INFO] Installing requirements.txt ..."
venv/bin/pip install -r requirements.txt

# 6. Ensure runtime directories exist
mkdir -p config data keys logs

# Never overwrite an operator's local configuration. Fresh clones start safe.
if [[ ! -f "config/config.yaml" ]]; then
    if [[ ! -f "config/config.example.yaml" ]]; then
        echo "[ERROR] config/config.example.yaml is missing; cannot initialize safe config." >&2
        exit 1
    fi
    cp "config/config.example.yaml" "config/config.yaml"
    chmod 600 "config/config.yaml"
    echo "[INFO] Created config/config.yaml from the safe Testnet/paper template."
fi

# 7. Run setup wizard
echo "[INFO] Running setup wizard ..."
if [[ "$NON_INTERACTIVE" -eq 1 ]]; then
    PYTHONPATH=. venv/bin/python scripts/setup_wizard.py --non-interactive
else
    PYTHONPATH=. venv/bin/python scripts/setup_wizard.py
fi

# 8. Run doctor diagnostics
echo "[INFO] Running doctor diagnostics ..."
venv/bin/python main.py doctor --skip-rest --skip-port || echo "[WARN] Doctor reported warnings; review output above."

# 9. Offer systemd service installation on Linux
if [[ "$OS_NAME" == "Linux" && "$NO_SYSTEMD" -eq 0 && "$NON_INTERACTIVE" -eq 0 ]] && command -v systemctl >/dev/null 2>&1; then
    echo ""
    read -r -p "Install systemd service (binance-bot.service) via sudo? [y/N] " sys_ans
    if [[ "$sys_ans" =~ ^[Yy]$ ]]; then
        sudo PYTHONPATH=. venv/bin/python -m scripts.setup_wizard --install-service
    fi
fi

# 10. Print final summary
local ADMIN_TOKEN=""
if [[ -f ".env" ]]; then
    ADMIN_TOKEN="$(grep -E '^BOT_ADMIN_TOKEN=' .env | head -n1 | cut -d'=' -f2- | tr -d '"' | tr -d "'" || true)"
fi

echo ""
echo "============================================================"
echo "  Installation Complete!"
echo "============================================================"
echo "  WebUI URL   : http://127.0.0.1:8000/ui"
if [[ -n "$ADMIN_TOKEN" ]]; then
    echo "  Admin Token : ${ADMIN_TOKEN:0:8}... (stored in .env as BOT_ADMIN_TOKEN)"
else
    echo "  Admin Token : (see BOT_ADMIN_TOKEN in .env)"
fi
echo ""
echo "  Start bot manually:"
echo "    venv/bin/python main.py"
if [[ -n "${SSH_CONNECTION:-}" ]]; then
    local VPS_IP
    VPS_IP="$(echo "$SSH_CONNECTION" | awk '{print $3}')"
    echo ""
    echo "  SSH Tunnel (detected remote SSH session):"
    echo "    ssh -L 8000:127.0.0.1:8000 ${USER:-user}@${VPS_IP:-<VPS_IP>}"
fi
echo "============================================================"
}

main "$@"
