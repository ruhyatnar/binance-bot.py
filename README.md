# Binance Spot Trading Bot

Bot trading Binance Spot *bare-metal* berbasis Python 3.11+ (`binance-sdk-spot`, `asyncio`, `FastAPI`, SQLite WAL, dan WebUI SPA tanpa build step) dengan dukungan Binance Testnet, Shadow/Paper Broker lokal, manajemen risiko berlapis, dan Telegram RPC.

> **Peringatan Eksperimental:** Strategi momentum bawaan hanyalah **placeholder** infrastruktur dan **belum lulus** evaluasi *out-of-sample* (WFO/DSR). Jangan menjalankan dengan dana nyata Mainnet sebelum strategi yang digunakan lulus validasi kuantitatif (`scripts/strategy_research.py` / `--wfo`) dan memenuhi *Hard Readiness Arming Gate*. Default template repository adalah `exchange.testnet: true`, `risk.paper_trading: true`, dan `risk.armed_for_live_orders: false`.

## Mulai Cepat

```bash
./install.sh
```

Installer menyiapkan `./venv`, membuat `config/config.yaml` dari template aman bila belum ada, menjalankan `scripts/setup_wizard.py`, serta mengecek lingkungan via `doctor`. Untuk instalasi manual:

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
cp config/config.example.yaml config/config.yaml
./venv/bin/python main.py setup
./venv/bin/python main.py
```

Akses WebUI Control Center di `http://127.0.0.1:8000/ui` (autentikasi menggunakan `BOT_ADMIN_TOKEN` dari `.env`). Untuk VPS remote, gunakan SSH tunnel alih-alih membuka port admin ke Internet:

```bash
ssh -N -L 8000:127.0.0.1:8000 <USER>@<VPS_IP>
```

## Ringkasan Mode Eksekusi

| `testnet` | `paper_trading` | `local_paper_broker_on_testnet` | `armed_for_live_orders` | Backend & Efek |
|---|---|---|---|---|
| `true` | `true` | `false` *(default)* | `false` / `true` | `binance_testnet` (`PAPER`) — kirim order ke Binance Spot Testnet (butuh key Testnet). |
| `true` | `true` | `true` | `false` / `true` | `shadow_local` (`PAPER`) — simulasi lokal di atas L2 Testnet (`bot_shadow_testnet.db`). |
| `false` | `true` | *(diabaikan)* | `false` / `true` | `shadow_local` (`PAPER`) — Mainnet Shadow Mode (`bot_shadow_mainnet.db`). |
| `false` | `false` | *(diabaikan)* | `false` | `binance_live` (`LIVE_DISARMED`) — koneksi Mainnet tanpa membuka order baru. |
| `false` | `false` | *(diabaikan)* | `true` | `binance_live` (`LIVE_ARMED`) — Live Mainnet, dilindungi *Hard Readiness Arming Gate*. |

Penjelasan lengkap matriks, isolasi database/lock, dan readiness gate tersedia di [Arsitektur: Mode Eksekusi dan Isolasi State](docs/ARCHITECTURE.md#5-mode-eksekusi-dan-isolasi-state).

## Perintah CLI dan Skrip Utama

| Perintah | Fungsi |
|---|---|
| `./venv/bin/python main.py` *(atau `run`)* | Menjalankan trading engine, API server, dan WebUI. |
| `./venv/bin/python main.py setup` | Menjalankan wizard setup interaktif/non-interaktif. |
| `./venv/bin/python main.py doctor` | Memeriksa config, `.env` drift, izin `0600`, SQLite WAL, bind safety, dan clock offset. |
| `./venv/bin/python main.py preflight` | Probe *read-only* REST/auth, saldo akun, dan filter simbol Binance. |
| `./venv/bin/python main.py keygen` | Membuat pasangan kunci Ed25519 di `keys/`. |
| `./venv/bin/python main.py download-data` | Mengunduh klines historis publik ke `data/market_history.db`. |
| `./venv/bin/python -m scripts.backtest --help` | Backtest historis, intra-bar detail TF, WFO, Monte Carlo, dan DSR. |
| `./venv/bin/python -m scripts.strategy_research --help` | Screen strategi harian/4h ter-preregistrasi dengan holdout 30% dan uji friksi. |
| `./venv/bin/python -m scripts.validate_strategy` | Uji walk-forward konfigurasi strategi saat ini; wajib lulus sebelum Live Mainnet bisa membuka posisi. |
| `./venv/bin/python -m scripts.soak_watchdog --help` | Pemantau soak paper/shadow jangka panjang via HTTP API. |

Detail opsi lengkap, REST API, WebSocket, Telegram RPC, dan `systemd` tersedia di [Panduan Operasional](docs/OPERATIONS.md).

## Verifikasi dan Pengujian

```bash
./venv/bin/python -m compileall -q config core ml scripts server strategy tests main.py
./venv/bin/ruff check .
./venv/bin/python -m pytest -q
./venv/bin/python scripts/check_env_drift.py
npm run check:js
npx playwright test
```

`npx playwright test` (atau `npm run test:e2e`) otomatis menjalankan `tests/e2e/isolated_server.py` secara terisolasi offline pada direktori sementara tanpa menyentuh `.env`, `config/config.yaml`, `data/bot_audit.db`, ataupun Binance. Jangan mengarahkan `BOT_E2E_URL` ke bot yang sedang aktif bertransaksi.

## Dokumentasi

- [Arsitektur dan Desain Sistem](docs/ARCHITECTURE.md) — peta modul lengkap, alur runtime, transport & order lifecycle, matriks mode eksekusi, Hard Readiness Arming Gate, strategi/risiko, dan persistensi.
- [Panduan Operasional, Konfigurasi, API, dan Troubleshooting](docs/OPERATIONS.md) — instalasi, `.env`, konfigurasi YAML, referensi REST/WebSocket/AI Analyst, WebUI, Telegram RPC, `systemd`, CLI, dan verifikasi.
- [Threat Model](docs/THREAT_MODEL.md) — aset, ancaman, kontrol, dan risiko yang diterima.
- [Troubleshooting](docs/OPERATIONS.md#10-troubleshooting) — diagnosis cepat menggunakan `doctor`, Readiness Gate, `/ws/stream`, Telegram RPC, AI Analyst, dan SQLite WAL.

## Batas Keselamatan Data

Jangan pernah memublikasikan atau meng-commit file runtime lokal: `.env`, `config/config.yaml`, `keys/`, `data/`, dan `logs/`. Hanya template aman `.env.example` dan `config/config.example.yaml` yang dilacak Git.
