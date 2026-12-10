# Binance Spot Testnet Bot

Bot Spot berbasis Python dengan eksekusi Binance Testnet, paper broker opsional, kontrol risiko, API FastAPI, dan WebUI bawaan. Project ini ditujukan untuk eksperimen dan pengujian; hasil strategi bukan jaminan profit.

> **Peringatan:** konfigurasi lokal dapat mengizinkan order sungguhan pada akun Testnet. Jangan gunakan Mainnet tanpa audit konfigurasi, kredensial terbatas, dan persetujuan sadar. Default template adalah Testnet + paper trading.

## Mulai

```bash
./install.sh
```

Installer membuat virtualenv, mengisi konfigurasi lokal dari template yang aman jika belum ada, dan menjalankan wizard. Secara manual:

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
cp config/config.example.yaml config/config.yaml
./venv/bin/python scripts/setup_wizard.py
./venv/bin/python main.py
```

Buka `http://127.0.0.1:8000/ui`. Simpan kredensial hanya di `.env` atau `keys/`; jangan commit file tersebut. Untuk VPS, gunakan SSH tunnel alih-alih membuka panel administrasi ke Internet.

## Dokumentasi

- [Panduan project](docs/PROJECT_GUIDE.md) — struktur direktori, arsitektur, strategi, workflow operasi/pengembangan, status, dan pekerjaan tertunda.
- [Troubleshooting](docs/PROJECT_GUIDE.md#8-troubleshooting) — diagnosis instalasi, startup, koneksi Binance, WebUI, dan operasi.
- [Rencana Fase 3: pengumpulan dan evaluasi microstructure](docs/superpowers/plans/2026-12-10-phase3-microstructure-draft.md).
- [Rencana Fase 4: integrated replay offline](docs/superpowers/plans/2026-12-10-phase4-integrated-replay-draft.md).

## Pengujian

```bash
./venv/bin/python -m pytest -q
./venv/bin/python -m compileall -q config core scripts server strategy tests main.py
./venv/bin/python scripts/check_env_drift.py
```

WebUI E2E memakai Playwright dan konfigurasi di `playwright.config.ts`; jalankan hanya pada instance uji yang aman, bukan bot yang sedang mengelola order.

## Batas keselamatan data

File runtime (`.env`, `config/config.yaml`, `keys/`, `data/`, `logs/`) dan artefak lokal tidak untuk dipublikasikan. Hanya template `config/config.example.yaml` dan `.env.example` yang boleh masuk Git. Template mengunci Testnet, paper trading aktif, dan live arming nonaktif.
