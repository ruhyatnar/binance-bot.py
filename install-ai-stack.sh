#!/usr/bin/env bash
# ==============================================================================
# Interactive Installer: AI Code Intelligence & Testing Suite
# Target Environments : Claude Code, Antigravity (agy), Kilo Code
# Integrated Stack    : Codegraph + Context7 + Ponytail + OMC + Playwright
# ==============================================================================

set -e

# ANSI Color Codes
CYAN='\033[0;36m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BOLD='\033[1m'
NC='\033[0m' # No Color

clear
echo -e "${CYAN}${BOLD}"
echo "╔════════════════════════════════════════════════════════════════════╗"
echo "║          AI CODE INTELLIGENCE & TESTING SUITE INSTALLER            ║"
echo "║         (Claude Code • Antigravity (agy) • Kilo Code)              ║"
echo "╚════════════════════════════════════════════════════════════════════╝"
echo -e "${NC}"

# 1. Pengecekan Prasyarat Sistem
echo -e "${BOLD}[1/4] Memeriksa dependensi sistem...${NC}"

if ! command -v node >/dev/null 2>&1; then
    echo -e "${RED}✗ Node.js belum terpasang. Harap instal Node.js v20+ atau v22+ terlebih dahulu.${NC}"
    exit 1
fi

if ! command -v npm >/dev/null 2>&1; then
    echo -e "${RED}✗ npm tidak ditemukan.${NC}"
    exit 1
fi

NODE_VER=$(node -v | cut -d'v' -f2 | cut -d'.' -f1)
if [ "$NODE_VER" -lt 20 ]; then
    echo -e "${YELLOW}! Peringatan: Node.js versi saat ini $(node -v). Disarankan v20+ atau v22+ untuk kestabilan MCP & multi-agent.${NC}"
fi

echo -e "${GREEN}✓ Node.js $(node -v) & npm $(npm -v) terdeteksi.${NC}"

if command -v tmux >/dev/null 2>&1; then
    echo -e "${GREEN}✓ tmux terdeteksi (siap untuk multi-agent worker panes).${NC}"
else
    echo -e "${YELLOW}! Catatan: tmux belum terpasang (diperlukan jika menggunakan fitur omc team multi-worker).${NC}"
fi
echo ""

# 2. Pilihan Paket Komponen
echo ""
echo -e "${BOLD}[2/3] Pilih konfigurasi paket:${NC}"
echo "1) Full Stack (Codegraph + Context7 + Ponytail + OMC + Playwright) [Rekomendasi Bebas Bentrok]"
echo "2) Custom (Pilih komponen satu per satu)"
read -p "Masukkan pilihan [1-2] (default: 1): " PKG_CHOICE
PKG_CHOICE=${PKG_CHOICE:-1}

INSTALL_CODEGRAPH=true
INSTALL_CONTEXT7=true
INSTALL_PONYTAIL=true
INSTALL_OMC=true
INSTALL_PLAYWRIGHT=true

if [ "$PKG_CHOICE" == "2" ]; then
    read -p "Instal Codegraph (AST Codebase Graph via SQLite)? [Y/n]: " c_cg
    [[ "$c_cg" =~ ^[Nn] ]] && INSTALL_CODEGRAPH=false

    read -p "Instal Context7 (Live Docs & Third-Party Library APIs)? [Y/n]: " c_c7
    [[ "$c_c7" =~ ^[Nn] ]] && INSTALL_CONTEXT7=false

    read -p "Instal Ponytail (YAGNI & Senior Dev Minimalist Rules)? [Y/n]: " c_pt
    [[ "$c_pt" =~ ^[Nn] ]] && INSTALL_PONYTAIL=false

    read -p "Instal oh-my-claudecode (Multi-agent Orchestrator & agy worker)? [Y/n]: " c_omc
    [[ "$c_omc" =~ ^[Nn] ]] && INSTALL_OMC=false

    read -p "Instal Playwright (CLI, MCP & Headless Browser Engine)? [Y/n]: " c_pw
    [[ "$c_pw" =~ ^[Nn] ]] && INSTALL_PLAYWRIGHT=false
fi

echo ""
echo -e "${BOLD}[3/3] Memulai Instalasi & Konfigurasi Otomatis...${NC}"
echo "---------------------------------------------------------"

# --- A. CODEGRAPH ---
if [ "$INSTALL_CODEGRAPH" = true ]; then
    echo -e "${CYAN}▶ [1/5] Memasang & Mengintegrasikan Codegraph...${NC}"
    if npx @colbymchenry/codegraph install --yes; then
        echo -e "${GREEN}✓ Codegraph berhasil dikonfigurasi sebagai MCP Server.${NC}"
    else
        echo -e "${YELLOW}! Codegraph gagal dipasang (lanjut ke komponen berikutnya).${NC}"
    fi
fi

# --- B. CONTEXT7 ---
if [ "$INSTALL_CONTEXT7" = true ]; then
    echo -e "${CYAN}▶ [2/5] Memasang Context7 (Live Docs & Third-Party API)...${NC}"
    if npm install -g ctx7; then
        if command -v ctx7 >/dev/null 2>&1; then
            echo -e "${YELLOW}Menjalankan setup Context7...${NC}"
            ctx7 setup || echo -e "${YELLOW}! Setup Context7 mengembalikan kode non-nol.${NC}"
        fi
        echo -e "${GREEN}✓ Context7 terkonfigurasi.${NC}"
    else
        echo -e "${YELLOW}! Gagal menginstal paket npm ctx7.${NC}"
    fi
fi

# --- C. OH-MY-CLAUDECODE (OMC) ---
if [ "$INSTALL_OMC" = true ]; then
    echo -e "${CYAN}▶ [3/5] Memasang oh-my-claudecode (OMC)...${NC}"
    if npm install -g oh-my-claude-sisyphus@latest; then
        if command -v omc >/dev/null 2>&1; then
            omc setup || echo -e "${YELLOW}! Setup omc mengembalikan kode non-nol.${NC}"
        fi
        echo -e "${GREEN}✓ oh-my-claudecode terpasang.${NC}"
    else
        echo -e "${YELLOW}! Gagal menginstal oh-my-claude-sisyphus.${NC}"
    fi
fi

# --- D. PLAYWRIGHT ---
if [ "$INSTALL_PLAYWRIGHT" = true ]; then
    echo -e "${CYAN}▶ [4/5] Memasang Playwright CLI, Agent Skills, dan Browser...${NC}"
    if npm install -g @playwright/cli@latest; then
        if command -v playwright-cli >/dev/null 2>&1; then
            playwright-cli install --skills || echo -e "${YELLOW}! playwright-cli --skills mengembalikan kode non-nol.${NC}"
        fi
        echo -e "${YELLOW}Mengunduh browser engine Chromium untuk pengujian headless...${NC}"
        npx playwright install chromium || echo -e "${YELLOW}! Unduhan browser Chromium gagal.${NC}"
        if command -v claude >/dev/null 2>&1; then
            echo -e "${YELLOW}Mendaftarkan Playwright MCP ke Claude Code...${NC}"
            claude mcp add playwright npx -y @playwright/mcp@latest || true
        fi
        echo -e "${GREEN}✓ Playwright CLI, Skills, dan MCP siap digunakan.${NC}"
    else
        echo -e "${YELLOW}! Gagal menginstal @playwright/cli.${NC}"
    fi
fi

# --- E. INJEKSI ATURAN OTOMATIS KE CLAUDE.md & AGENTS.md ---
echo -e "${CYAN}▶ [5/5] Menyinkronkan Aturan ke CLAUDE.md dan AGENTS.md...${NC}"

# Rule Content untuk Context7 & Codegraph
read -r -d '' BASE_RULES << 'EOF' || true

# --- AI Intelligence & Context Rules ---
- Always use Codegraph (codegraph_explore) to navigate internal repository architecture, symbols, callers, and dependencies before attempting broad file scans.
- Always use Context7 when external library/API documentation, code generation, framework setup, or configuration examples are needed without waiting for explicit requests.
EOF

# Ponytail Rule Content
read -r -d '' PONYTAIL_RULES << 'EOF' || true

# --- Ponytail Engineering Principles (YAGNI & Minimal Code) ---
- Think like the laziest senior developer: the best code is the code you never wrote.
- Reuse existing components, functions, and libraries in the repository before writing new ones.
- Never write redundant wrappers, premature abstractions, or install unnecessary dependencies.
- Retain trust-boundary validations, security checks, and error handling.
- Accompany non-trivial logic with a concise test.
EOF

# Playwright Rule Content
read -r -d '' PLAYWRIGHT_RULES << 'EOF' || true

# --- Playwright Web Testing & Automation Rules ---
- For browser automation or UI testing tasks, prioritize using playwright-cli or Playwright MCP over manual browser steps.
- When writing tests with @playwright/test, prioritize resilient locators (getByRole, getByLabel, getByTestId) and web-first auto-waiting assertions.
- Capture execution traces or screenshots upon test failure for quick diagnosis.
EOF

# Pastikan file tujuan ada
touch CLAUDE.md
touch AGENTS.md

# Tulis ke CLAUDE.md (dibaca oleh Claude Code)
if ! grep -q "Context7" CLAUDE.md 2>/dev/null; then
    echo "$BASE_RULES" >> CLAUDE.md
fi
if [ "$INSTALL_PONYTAIL" = true ] && ! grep -q "Ponytail" CLAUDE.md 2>/dev/null; then
    echo "$PONYTAIL_RULES" >> CLAUDE.md
fi
if [ "$INSTALL_PLAYWRIGHT" = true ] && ! grep -q "Playwright" CLAUDE.md 2>/dev/null; then
    echo "$PLAYWRIGHT_RULES" >> CLAUDE.md
fi

# Tulis ke AGENTS.md (dibaca oleh Antigravity/agy, Kilo Code, dan orkestrator agen lainnya)
if ! grep -q "Context7" AGENTS.md 2>/dev/null; then
    echo "$BASE_RULES" >> AGENTS.md
fi
if [ "$INSTALL_PONYTAIL" = true ] && ! grep -q "Ponytail" AGENTS.md 2>/dev/null; then
    echo "$PONYTAIL_RULES" >> AGENTS.md
fi
if [ "$INSTALL_PLAYWRIGHT" = true ] && ! grep -q "Playwright" AGENTS.md 2>/dev/null; then
    echo "$PLAYWRIGHT_RULES" >> AGENTS.md
fi

echo -e "${GREEN}✓ Berkas CLAUDE.md dan AGENTS.md telah disinkronkan.${NC}"

# Inisialisasi basis data awal Codegraph jika dipilih
if [ "$INSTALL_CODEGRAPH" = true ]; then
    echo -e "${CYAN}▶ Menginisialisasi repositori dengan Codegraph...${NC}"
    npx @colbymchenry/codegraph init || true
fi

echo ""
echo -e "${GREEN}${BOLD}════════════════════════════════════════════════════════════════════${NC}"
echo -e "${GREEN}${BOLD}         SELURUH SETUP & PLAYWRIGHT SIAP DIGUNAKAN!                 ${NC}"
echo -e "${GREEN}${BOLD}════════════════════════════════════════════════════════════════════${NC}"
echo ""
echo -e "${BOLD}Alur Kerja Otomatis Anda Sekarang:${NC}"
echo "1. ${CYAN}Codegraph:${NC} Memetakan fungsi dan relasi kode lokal secara instan (< 1 dtk)."
echo "2. ${CYAN}Context7:${NC} Mengambil dokumentasi pustaka luar secara mandiri tanpa halusinasi API."
echo "3. ${CYAN}Ponytail:${NC} Menjaga kode tetap ringkas, hemat token, dan aman via CLAUDE.md & AGENTS.md."
echo "4. ${CYAN}Playwright:${NC} Siap menguji UI web secara otomatis via 'playwright-cli' atau MCP."
echo "5. ${CYAN}OMC:${NC} Orkestrator multi-agent (Claude Code, agy, Kilo Code)."
echo ""
