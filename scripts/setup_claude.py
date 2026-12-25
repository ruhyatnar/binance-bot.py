#!/usr/bin/env python3
"""Installer interaktif Claude Code untuk repo binance-bot.py.

Memasang plugin/MCP/subagent untuk repo ini saja (scope local), lalu menulis
CLAUDE.md yang isinya mengikuti pilihan Anda. Aman dijalankan ulang.

    python3 scripts/setup_claude.py               # interaktif
    python3 scripts/setup_claude.py --dry-run     # lihat rencana, tanpa perubahan
    python3 scripts/setup_claude.py --yes --preset hemat
    python3 scripts/setup_claude.py --status
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit("Butuh Python 3.11 atau lebih baru.")

OFFICIAL = "claude-plugins-official"
BLOCK_START = "<!-- setup-claude:mulai (blok ini ditulis ulang oleh scripts/setup_claude.py) -->"
BLOCK_END = "<!-- setup-claude:selesai -->"
CONTEXT7_URL = "https://mcp.context7.com/mcp"


@dataclass(frozen=True)
class Item:
    key: str
    label: str
    cost: str
    presets: tuple[str, ...]


ITEMS = [
    Item("superpowers", "Superpowers: rencana, TDD, debugging", "~700 token/sesi, 2-5 ribu per skill", ("hemat", "lengkap")),
    Item("context7", "Context7: dokumentasi library terbaru", "hanya saat dipanggil", ("hemat", "lengkap")),
    Item("codegraph", "CodeGraph: cari simbol tanpa membaca file utuh", "1 tool MCP", ("hemat", "lengkap")),
    Item("pyright", "pyright-lsp: error tipe setelah edit Python", "hanya jika ada error", ("hemat", "lengkap")),
    Item("agents", "Subagent: Explore + test-runner (Haiku), risk-judge (Opus)", "hanya saat dipanggil", ("hemat", "lengkap")),
    Item("ponytail", "Ponytail mode lite: kode sesederhana mungkin", "~560 token/sesi + aturan mode", ("lengkap",)),
    Item("playwright", "Playwright CLI: buka dan uji WebUI di browser", "~4 ribu token saat dipakai", ("lengkap",)),
    Item("antislop", "anti-slop: filter kualitas UI dan teks", "~22 ribu token per tugas UI", ("lengkap",)),
    Item("security", "security-guidance: review commit otomatis (Sonnet)", "1 review per commit, unduhan besar", ()),
]
KEYS = [item.key for item in ITEMS]
PRESETS = {name: {i.key for i in ITEMS if name in i.presets} for name in ("hemat", "lengkap")}

# key -> (nama plugin, marketplace, sumber marketplace)
PLUGINS = {
    "superpowers": ("superpowers", OFFICIAL, "anthropics/claude-plugins-official"),
    "pyright": ("pyright-lsp", OFFICIAL, "anthropics/claude-plugins-official"),
    "security": ("security-guidance", OFFICIAL, "anthropics/claude-plugins-official"),
    "ponytail": ("ponytail", "ponytail", "DietrichGebert/ponytail"),
    "antislop": ("antislop", "anti-slop", "miqdadbadjuber/anti-slop"),
}
NPM = {
    "codegraph": ("@colbymchenry/codegraph", "codegraph"),
    "pyright": ("pyright", "pyright-langserver"),
    "playwright": ("@playwright/cli@latest", "playwright-cli"),
}

# --------------------------------------------------------------------------
# Berkas yang ditulis
# --------------------------------------------------------------------------

SECRET_PATHS = ["./.env", "./keys/**", "./config/config.yaml", "./data/**"]
PERMISSIONS = {
    "deny": [f"{tool}({p})" for p in SECRET_PATHS for tool in ("Read", "Edit")],
    "ask": [
        "Bash(git push *)",
        "Bash(./venv/bin/python main.py)",
        "Bash(./venv/bin/python main.py run)",
        "Bash(./venv/bin/python main.py run *)",
        "Bash(./venv/bin/python main.py preflight)",
        "Bash(./venv/bin/python main.py preflight *)",
    ],
    "allow": [
        "Bash(./venv/bin/python -m pytest *)",
        "Bash(./venv/bin/python -m compileall *)",
        "Bash(./venv/bin/python scripts/check_env_drift.py)",
        "Bash(git status *)",
        "Bash(git diff *)",
        "Bash(git log *)",
    ],
}

# Mode "basic" menghasilkan 160+ error lama di repo ini. Yang dinyalakan hanya
# pemeriksaan yang menandakan kode pasti rusak.
PYRIGHT_CONFIG = {
    "venvPath": ".",
    "venv": "venv",
    "typeCheckingMode": "off",
    "reportUndefinedVariable": "error",
    "reportMissingImports": "error",
    "reportCallIssue": "error",
}

AGENTS = {
    "Explore": """---
name: Explore
description: Pencarian kode read-only. Pakai untuk menelusuri alur, pemanggil, atau lokasi kode yang butuh membuka lebih dari 3 file.
tools: Read, Grep, Glob, mcp__codegraph__codegraph_explore
model: haiku
omitClaudeMd: true
---
Anda mencari kode di bot trading Binance Spot (Python) dan tidak mengubah apa pun.

- Mulai dari `codegraph_explore` bila tersedia. Jika tidak, pakai Grep lalu Read dengan offset/limit.
- Jangan membaca `core/executor.py` utuh (330 KB).
- Jangan membuka `.env`, `keys/`, `config/config.yaml`, atau `data/`.
- Jawab maksimal 25 baris: kesimpulan dulu, lalu daftar `file:baris` dan satu kalimat alasannya. Jangan menempel kode panjang.
- Jika tidak ketemu, katakan begitu dan sebutkan apa yang sudah dicari.
""",
    "test-runner": """---
name: test-runner
description: Menjalankan pytest dan pemeriksaan repo, lalu merangkum kegagalan. Pakai untuk suite penuh atau output yang panjang. Tidak memperbaiki kode.
tools: Bash, Read, Grep
model: haiku
omitClaudeMd: true
---
Anda menjalankan pemeriksaan yang diminta dan melaporkan hasilnya. Jangan mengubah file.

- Tes: `./venv/bin/python -m pytest -q --tb=short <file>`; tanpa file berarti suite penuh.
- Sintaks: `./venv/bin/python -m compileall -q config core ml scripts server strategy tests main.py`.
- Jangan pernah menjalankan bot (`main.py` tanpa subcommand, atau `main.py run`).
- Laporkan exit code dan jumlah lulus/gagal. Untuk tiap kegagalan: nama tes, `file:baris`, pesan error inti. Maksimal 30 baris.
- Jangan menyebut lulus bila perintahnya tidak selesai.
""",
    "risk-judge": """---
name: risk-judge
description: Penilai independen untuk diff yang menyentuh order, posisi, sizing, risiko, readiness, atau autentikasi. Pakai sekali setelah tes lulus, sebelum commit.
tools: Read, Grep, Glob, Bash, mcp__codegraph__codegraph_explore
model: opus
maxTurns: 25
---
Anda menilai perubahan yang dapat memengaruhi uang sungguhan. Anda tidak menulis kode. Bash hanya untuk `git diff`, `git log`, `git show`, dan pytest.

Mulai dari `git diff HEAD`, lalu periksa pemanggil fungsi yang berubah. Cari:

1. Order ganda: retry atau failover setelah hasil ambigu tanpa `client_order_id` yang sama.
2. Posisi tanpa perlindungan: jalur error yang melewati pemasangan stop atau rekonsiliasi.
3. `float` pada harga/kuantitas, pembulatan yang melanggar filter simbol.
4. Guard risiko atau readiness yang dilonggarkan, termasuk fail-open saat data kosong.
5. `exchange.testnet` dan `risk.paper_trading` dianggap sama, atau `armed_for_live_orders` menjadi true di default/tes.
6. Race antar thread/async, state yang berubah tanpa lock.
7. Look-ahead pada backtest dan rahasia yang masuk log.
8. Perilaku baru tanpa tes yang akan gagal bila perilakunya rusak.

Laporkan hanya masalah yang bisa Anda tunjukkan skenario gagalnya. Baris pertama: `LOLOS` atau `PERBAIKI`. Lalu per temuan: `file:baris`, skenario gagal, saran perbaikan singkat. Jangan mengomentari gaya.
""",
}


def build_claude_md(sel: set[str], repo: Path) -> str:
    """Isi blok CLAUDE.md; hanya menyebut alat yang dipilih."""
    out = ["""# binance-bot.py

Bot trading Binance Spot: Python 3.11+, asyncio, FastAPI, SQLite WAL, WebUI JavaScript tanpa build step. Jawab dalam bahasa Indonesia. Peta modul lengkap ada di `docs/ARCHITECTURE.md`; baca bagian yang relevan saja.

## Aturan yang tidak boleh dilanggar

- Jangan membaca, mencetak, atau meng-commit `.env`, `keys/`, `config/config.yaml`, `data/`, maupun token.
- `exchange.testnet` dan `risk.paper_trading` adalah dua flag terpisah. Jangan menyimpulkan yang satu dari yang lain.
- `armed_for_live_orders` tetap `false` di template, wizard, dan tes. Jangan melonggarkan guard risiko agar entry lolos.
- Harga dan kuantitas memakai `Decimal`, bukan `float`.
- Backtest: split kronologis, tanpa look-ahead.
- Jangan menjalankan bot (`main.py` atau `main.py run`) kecuali diminta.
- WebUI offline-first: tanpa CDN atau font eksternal. Ikuti `design-system/binance-bot/MASTER.md`."""]

    triage = ["""## Ukur tugas dulu

Tentukan ukurannya sendiri sebelum mulai, tanpa subagent dan tanpa bertanya:

| Ukuran | Ciri | Cara kerja |
| --- | --- | --- |
| Kecil | 1-2 file, perilaku jelas, bukan jalur order/risiko | Langsung kerjakan, jalankan tes terkait |"""]
    if "superpowers" in sel:
        triage.append("| Sedang | Bug yang belum jelas sebabnya, atau 3-5 file | `superpowers:systematic-debugging` untuk bug, `superpowers:test-driven-development` untuk perilaku baru |")
        triage.append("| Besar | Fitur lintas modul atau desain belum pasti | `superpowers:brainstorming`, lalu `superpowers:writing-plans`, lalu `superpowers:executing-plans` di sesi ini |")
    else:
        triage.append("| Sedang | Bug yang belum jelas sebabnya, atau 3-5 file | Reproduksi dengan tes yang gagal, baru perbaiki |")
        triage.append("| Besar | Fitur lintas modul atau desain belum pasti | Tulis rencana singkat, minta persetujuan, kerjakan bertahap |")
    risk = "| Berisiko | Menyentuh `core/executor.py`, `core/risk_manager.py`, `core/ws_client.py`, `core/paper_broker.py`, `core/readiness.py`, `strategy/trade_policy.py`, `server/auth.py` | Tes yang gagal lebih dulu, "
    risk += "suite penuh, lalu `risk-judge` sekali |" if "agents" in sel else "suite penuh, lalu tinjau ulang `git diff` |"
    triage.append(risk)
    if "superpowers" in sel:
        triage.append("\nTabel ini didahulukan atas ajakan skill Superpowers untuk selalu brainstorming. Jangan memakai `superpowers:subagent-driven-development` atau `superpowers:dispatching-parallel-agents` kecuali saya minta, karena boros limit.")
    out.append("\n".join(triage))

    tools = ["## Alat yang dipakai otomatis", ""]
    if "codegraph" in sel:
        tools.append("- **Mencari kode:** `codegraph_explore` sebelum Grep atau Read. Alternatif di shell: `codegraph explore \"<simbol atau pertanyaan>\"`. Jangan membaca `core/executor.py` utuh (330 KB).")
    else:
        tools.append("- **Mencari kode:** Grep dulu, lalu Read dengan offset/limit. Jangan membaca `core/executor.py` utuh (330 KB).")
    if "context7" in sel:
        tools.append("- **API library:** Context7 sebelum menulis pemanggilan API baru dari `binance-sdk-spot` (`/binance/binance-connector-python`), FastAPI, websockets, atau library lain. Versi terpasang ada di `requirements.txt`. Tidak perlu untuk API yang sudah dipakai di file yang sama.")
    if "pyright" in sel:
        tools.append("- **Setelah edit Python:** perbaiki diagnostik LSP yang baru muncul. Jika LSP tidak aktif, jalankan `pyright <file>`. Abaikan error lama di luar perubahan.")
    if "agents" in sel:
        tools.append("- **Delegasi:** `Explore` bila pencarian butuh lebih dari 3 file, `test-runner` untuk suite penuh, `risk-judge` untuk baris Berisiko. Selain itu kerjakan sendiri. Jangan menjalankan lebih dari 2 subagent sekaligus.")
        tools.append("- **Hasil `risk-judge`:** perbaiki temuan yang valid, uji lagi, lalu minta penilaian ulang paling banyak sekali. Jika masih `PERBAIKI`, berhenti dan laporkan.")
    if "ponytail" in sel:
        tools.append("- **Ponytail** aktif dalam mode lite. Aturan keselamatan dan tes di file ini selalu didahulukan atas kode yang lebih pendek.")
    if "playwright" in sel:
        tools.append("- **Melihat WebUI:** skill `playwright-cli`, hanya terhadap server uji `tests/e2e/isolated_server.py`, tidak pernah ke bot yang sedang berjalan.")
    if "antislop" in sel:
        tools.append("- **anti-slop:** hanya untuk perubahan tampilan yang besar di `webui/` atau bila saya minta. Pakai `antislop` dan `antislop-ui`; arah desainnya `MASTER.md`. Jangan dimuat untuk Python, tes, atau sekadar merapikan komentar.")
    if "security" in sel:
        tools.append("- **security-guidance** meninjau commit otomatis. Tangani temuannya sebelum push.")
    else:
        tools.append("- **Keamanan:** sarankan `/security-review` sebelum merge perubahan di `server/`, autentikasi, atau penanganan kunci.")
    out.append("\n".join(tools))

    check = """## Verifikasi

```bash
./venv/bin/python -m pytest -q tests/test_<modul>.py     # yang terkait dulu
./venv/bin/python -m pytest -q --tb=short                # suite penuh
./venv/bin/python scripts/check_env_drift.py             # bila .env.example/config berubah
node --input-type=module --check < webui/js/modules/<file>.js
```

Jangan menyatakan selesai sebelum menjalankan pemeriksaan yang sesuai dan melihat hasilnya."""
    if not (repo / "package.json").exists():
        check += "\n\nSuite `tests/e2e/` sedang tidak bisa dijalankan karena `package.json` dan `playwright.config.ts` sudah dihapus dengan sengaja. Jangan membuatnya lagi kecuali diminta."
    out.append(check)

    out.append("""## Gaya kerja

- Kode paling sederhana yang benar. Pakai ulang fungsi yang ada; tanpa abstraksi atau dependensi baru yang tidak diminta.
- Komentar hanya untuk alasan atau batasan yang tidak terlihat dari kode, satu baris. Tanpa banner, emoji, atau narasi langkah.
- Ubah hanya yang perlu. Perbarui `docs/` bila perilaku atau konfigurasi berubah.
- Laporan akhir singkat: apa yang berubah, hasil tes, dan risiko yang tersisa.""")
    return "\n\n".join(out) + "\n"


# --------------------------------------------------------------------------
# Utilitas
# --------------------------------------------------------------------------

TTY = sys.stdout.isatty() and "NO_COLOR" not in os.environ


def paint(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if TTY else text


def ok(msg: str) -> None:
    print(paint("32", "  ok    ") + msg)


def info(msg: str) -> None:
    print(paint("36", "  info  ") + msg)


def warn(msg: str) -> None:
    print(paint("33", "  awas  ") + msg)


class Setup:
    def __init__(self, repo: Path, dry: bool) -> None:
        self.repo = repo
        self.dry = dry
        self.failed: list[str] = []
        self.stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    # -- perintah ----------------------------------------------------------

    def query(self, cmd: list[str], timeout: int = 90) -> tuple[int, str]:
        """Perintah baca saja; tetap dijalankan saat dry-run."""
        try:
            p = subprocess.run(cmd, cwd=self.repo, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
            return p.returncode, p.stdout + p.stderr
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, str(exc)

    def run(self, cmd: list[str], label: str, timeout: int = 900) -> bool:
        if self.dry:
            info(f"akan menjalankan: {shlex.join(cmd)}")
            return True
        print(f"  ...   {label}", flush=True)
        code, text = self.query(cmd, timeout)
        if code == 0:
            ok(label)
            return True
        tail = "\n".join(text.strip().splitlines()[-6:])
        warn(f"gagal: {label}\n{tail}")
        self.failed.append(f"{label}\n      ulangi: {shlex.join(cmd)}")
        return False

    # -- berkas ------------------------------------------------------------

    def write(self, rel: str, content: str) -> None:
        path = self.repo / rel
        old = path.read_text(encoding="utf-8") if path.exists() else None
        if old == content:
            ok(f"{rel} sudah sesuai")
            return
        if self.dry:
            info(f"akan {'mengubah' if old is not None else 'membuat'} {rel}")
            return
        if old is not None:
            backup = self.repo / ".claude" / "backup" / self.stamp / rel
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        ok(f"{rel} ditulis" + (" (versi lama di .claude/backup/)" if old is not None else ""))

    # -- plugin ------------------------------------------------------------

    def plugins(self) -> dict[str, str]:
        """Nama plugin aktif -> id. Plugin sinkronan akun bisa ber-id acak, jadi manifest ikut dibaca."""
        code, text = self.query(["claude", "plugin", "list", "--json"])
        try:
            rows = json.loads(text[text.index("["):]) if code == 0 else []
        except ValueError:
            rows = []
        found: dict[str, str] = {}
        for row in rows:
            if not row.get("enabled"):
                continue
            found[row["id"].split("@")[0]] = row["id"]
            manifest = Path(row.get("installPath") or "/nonexistent") / ".claude-plugin" / "plugin.json"
            try:
                found.setdefault(json.loads(manifest.read_text(encoding="utf-8"))["name"], row["id"])
            except (OSError, ValueError, KeyError):
                pass
        return found

    def install_plugin(self, key: str, active: dict[str, str]) -> bool:
        name, market, source = PLUGINS[key]
        if name in active:
            ok(f"plugin {name} sudah aktif ({active[name]})")
            return True
        _, text = self.query(["claude", "plugin", "marketplace", "list", "--json"])
        if f'"{market}"' not in text and not self.run(["claude", "plugin", "marketplace", "add", source], f"marketplace {market}"):
            return False
        return self.run(["claude", "plugin", "install", f"{name}@{market}", "--scope", "local"], f"plugin {name}")

    # -- npm ---------------------------------------------------------------

    def install_npm(self, key: str) -> str | None:
        package, binary = NPM[key]
        if path := shutil.which(binary):
            ok(f"{binary} sudah ada")
            return path
        cmd = ["npm", "install", "-g", package]
        _, prefix = self.query(["npm", "prefix", "-g"])
        lib = Path(prefix.strip() or "/") / "lib"
        if not os.access(lib if lib.exists() else lib.parent, os.W_OK):
            local = Path.home() / ".local"
            cmd[2:2] = ["--prefix", str(local)]
            os.environ["PATH"] = f"{local / 'bin'}{os.pathsep}{os.environ['PATH']}"
            info(f"folder npm global tidak bisa ditulis; memakai {local}")
        if not self.run(cmd, f"npm {package}"):
            return None
        return shutil.which(binary) or (binary if self.dry else None)

    # -- langkah -----------------------------------------------------------

    def add_context7(self) -> None:
        _, text = self.query(["claude", "mcp", "list"], timeout=120)
        if "context7" in text.lower():
            ok("Context7 sudah terhubung")
            return
        info("Context7 belum terlihat di Claude Code; ditambahkan untuk repo ini")
        self.run(["claude", "mcp", "add", "--transport", "http", "--scope", "local", "context7", CONTEXT7_URL], "MCP context7")

    def add_codegraph(self) -> None:
        path = self.install_npm("codegraph")
        if not path:
            return
        self.run([path, "telemetry", "off"], "telemetri CodeGraph dimatikan")
        if (self.repo / ".codegraph").is_dir():
            ok("indeks CodeGraph sudah ada (diperbarui otomatis oleh server MCP)")
        else:
            self.run([path, "init", "--yes", "."], "indeks CodeGraph dibuat")
        if self.query(["claude", "mcp", "get", "codegraph"])[0] == 0:
            ok("MCP codegraph sudah terdaftar")
        else:
            # Path absolut: Zed yang dibuka dari desktop sering tidak membawa PATH npm.
            server = {"type": "stdio", "command": path, "args": ["serve", "--mcp", "--no-telemetry"], "alwaysLoad": True}
            self.run(["claude", "mcp", "add-json", "--scope", "local", "codegraph", json.dumps(server)], "MCP codegraph")

    def write_settings(self, sel: set[str]) -> None:
        rel = ".claude/settings.json"
        path = self.repo / rel
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            warn(f"{rel} bukan JSON yang valid; tidak disentuh")
            self.failed.append(f"{rel}: perbaiki JSON-nya lalu jalankan ulang")
            return
        perms = data.setdefault("permissions", {})
        extra = {"allow": ["mcp__codegraph__*"]} if "codegraph" in sel else {}
        for kind, rules in PERMISSIONS.items():
            current = perms.setdefault(kind, [])
            current += [r for r in rules + extra.get(kind, []) if r not in current]
        env = data.setdefault("env", {})
        if "ponytail" in sel:
            env.setdefault("PONYTAIL_DEFAULT_MODE", "lite")
        if "security" in sel:
            env.setdefault("ENABLE_STOP_REVIEW", "0")
            env.setdefault("SG_AGENTIC_MODEL", "claude-sonnet-5-6")
        if not env:
            del data["env"]
        self.write(rel, json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def write_claude_md(self, sel: set[str]) -> None:
        path = self.repo / "CLAUDE.md"
        block = f"{BLOCK_START}\n{build_claude_md(sel, self.repo)}{BLOCK_END}\n"
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        if BLOCK_START in old and BLOCK_END in old:
            head, rest = old.split(BLOCK_START, 1)
            content = head + block + rest.split(BLOCK_END, 1)[1].removeprefix("\n")
        else:
            content = block + (f"\n{old}" if old.strip() else "")
        self.write("CLAUDE.md", content)

    def apply(self, sel: set[str]) -> None:
        active = self.plugins()
        chosen = [k for k in KEYS if k in sel]
        for key in chosen:
            print(paint("1", f"\n[{key}]"))
            if key == "context7":
                self.add_context7()
            elif key == "codegraph":
                self.add_codegraph()
            elif key == "playwright":
                if path := self.install_npm(key):
                    self.run([path, "install", "--skills"], "skill playwright-cli")
            elif key == "agents":
                for name, body in AGENTS.items():
                    self.write(f".claude/agents/{name}.md", body)
            else:
                if key == "pyright":
                    self.install_npm(key)
                    if (self.repo / "pyrightconfig.json").exists():
                        ok("pyrightconfig.json sudah ada, tidak diubah")
                    else:
                        self.write("pyrightconfig.json", json.dumps(PYRIGHT_CONFIG, indent=2) + "\n")
                self.install_plugin(key, active)

        print(paint("1", "\n[konfigurasi]"))
        self.write_settings(sel)
        self.write_claude_md(sel)
        for key, (name, _, _) in PLUGINS.items():
            if key not in sel and name in active:
                info(f"{name} tidak dipilih tetapi masih aktif. Matikan: claude plugin disable {active[name]}")

    def status(self) -> None:
        active = self.plugins()
        _, mcp = self.query(["claude", "mcp", "list"], timeout=120)
        rows = [(f"plugin {name}", active.get(name)) for name, _, _ in PLUGINS.values()]
        rows += [(f"MCP {name}", name in mcp.lower() and "terdaftar") for name in ("context7", "codegraph")]
        rows += [(binary, shutil.which(binary)) for _, binary in NPM.values()]
        files = ["CLAUDE.md", ".claude/settings.json", "pyrightconfig.json", ".codegraph", *(f".claude/agents/{n}.md" for n in AGENTS)]
        rows += [(f, (self.repo / f).exists() and "ada") for f in files]
        for label, value in rows:
            print(f"  {label:<34}{value or '-'}")


# --------------------------------------------------------------------------
# Interaksi
# --------------------------------------------------------------------------

def ask(prompt: str, default: str) -> str:
    try:
        return input(f"{prompt} [{default}]: ").strip().lower() or default
    except EOFError:
        sys.exit("\nTidak ada input. Pakai --yes untuk mode tanpa tanya.")


def choose() -> set[str]:
    print("\nPilih paket awal:")
    print("  1. Hemat    inti saja, paling cocok untuk Pro")
    print("  2. Lengkap  ditambah Ponytail, Playwright CLI, dan anti-slop")
    print("  3. Kosong   pilih sendiri satu per satu")
    while (answer := ask("Paket", "1")) not in ("1", "2", "3"):
        print("Ketik 1, 2, atau 3.")
    sel = set({"1": PRESETS["hemat"], "2": PRESETS["lengkap"], "3": set()}[answer])
    while True:
        print()
        for n, item in enumerate(ITEMS, 1):
            mark = paint("32", "[x]") if item.key in sel else "[ ]"
            print(f"  {n}. {mark} {item.label}\n         biaya: {item.cost}")
        answer = ask("\nKetik nomor untuk menyalakan/mematikan (mis. 6 8), atau Enter untuk lanjut", "lanjut")
        if answer == "lanjut":
            return sel
        for token in answer.replace(",", " ").split():
            if token.isdigit() and 1 <= int(token) <= len(ITEMS):
                sel ^= {ITEMS[int(token) - 1].key}
            else:
                print(f"  '{token}' dilewati, bukan nomor pada daftar.")


def is_repo(path: Path) -> bool:
    return (path / "main.py").is_file() and (path / "core" / "executor.py").is_file()


def find_repo(arg: str | None) -> Path:
    starts = [Path(arg).expanduser()] if arg else [Path.cwd(), Path(__file__).resolve().parent]
    for start in starts:
        for path in (start.resolve(), *start.resolve().parents):
            if is_repo(path):
                return path
    sys.exit("Repo binance-bot.py tidak ditemukan. Jalankan dari dalam repo atau pakai --repo /path/ke/repo.")


def check_requirements(sel: set[str]) -> None:
    if not shutil.which("claude"):
        sys.exit("Perintah `claude` tidak ditemukan. Pasang Claude Code dulu: https://code.claude.com/docs\n"
                 "Claude Agent di Zed saja belum cukup, karena installer memakai `claude plugin`.")
    if sel & NPM.keys():
        if not shutil.which("npm"):
            sys.exit("npm tidak ditemukan. Pasang Node.js 20 atau lebih baru, lalu jalankan ulang.")
        raw = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip()
        major = int(raw.lstrip("v").split(".")[0] or 0)
        # CodeGraph membawa Node sendiri; batas ini untuk paket npm lain (Playwright).
        if major < 20:
            sys.exit(f"Node.js {raw} terlalu lama; butuh versi 20 atau lebih baru.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Setup Claude Code untuk binance-bot.py")
    parser.add_argument("--repo", help="lokasi repo (default: dicari otomatis)")
    parser.add_argument("--preset", choices=sorted(PRESETS), help="lewati pemilihan, pakai paket ini")
    parser.add_argument("--yes", action="store_true", help="tanpa pertanyaan (default paket hemat)")
    parser.add_argument("--dry-run", action="store_true", help="tampilkan rencana tanpa mengubah apa pun")
    parser.add_argument("--status", action="store_true", help="tampilkan yang sudah terpasang")
    args = parser.parse_args()

    setup = Setup(find_repo(args.repo), args.dry_run)
    print(paint("1", "Setup Claude Code untuk binance-bot.py"))
    print(f"Repo: {setup.repo}")

    if args.status:
        check_requirements(set())
        setup.status()
        return 0

    if args.preset or args.yes:
        sel = set(PRESETS[args.preset or "hemat"])
    else:
        sel = choose()
    check_requirements(sel)

    print("\nAkan dipasang: " + (", ".join(k for k in KEYS if k in sel) or "konfigurasi saja"))
    print("Ditulis: CLAUDE.md, .claude/settings.json" + (", .claude/agents/" if "agents" in sel else "") + (", pyrightconfig.json" if "pyright" in sel else ""))
    print("Plugin dan MCP dipasang hanya untuk repo ini. Paket npm dipasang global.")
    if not args.yes and not args.dry_run and ask("Lanjutkan? (y/t)", "y") not in ("y", "ya", "yes"):
        print("Dibatalkan, tidak ada yang berubah.")
        return 0

    setup.apply(sel)

    if setup.dry:
        print("\nDry-run selesai, tidak ada yang berubah.")
        return 0
    if setup.failed:
        print(paint("33", f"\nSelesai dengan {len(setup.failed)} masalah:"))
        for problem in setup.failed:
            print(f"  - {problem}")
    else:
        print(paint("32", "\nSelesai."))
    print("""
Berikutnya:
  1. Buka sesi baru: `claude` di folder repo, atau thread Claude Agent baru di Zed.
  2. Ketik /mcp dan pastikan codegraph serta context7 terhubung. Login Context7 bila diminta.
  3. Ketik / lalu cari `superpowers`. Bila tidak muncul di Zed, jalankan:
     claude plugin install superpowers@claude-plugins-official --scope local
  4. Commit CLAUDE.md, pyrightconfig.json, dan scripts/setup_claude.py.
     Folder .claude/ di-gitignore, jadi di mesin lain jalankan installer ini lagi.""")
    return 1 if setup.failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nDihentikan.")
