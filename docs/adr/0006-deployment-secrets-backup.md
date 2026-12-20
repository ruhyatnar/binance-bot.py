# ADR-0006: Deployment, secret, backup, alert operator

- Status: **PROVISIONAL — awaiting human G2 sign-off**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
Pemisahan env: DB per mode dan `ModeScopedInstanceLock` sudah ada. Restore drill dan cek izin API key belum ada.

## Keputusan (MVP riset/shadow)
- Artifact model disimpan lokal di `models/` (di-`.gitignore`, hanya `.gitkeep` yang di-commit) dan dimuat hanya dari direktori allowlist dengan validasi SHA-256 checksum.
- Kredensial tetap hanya lewat `.env` / mekanisme secret existing; metadata model, dataset, `report.json`, dan endpoint ML dilarang memuat secret atau path sistem sensitif.
- Dependency ML dipisah di `requirements-ml.txt` (pin eksak, diaudit `pip-audit`); runtime inti tetap berjalan tanpa dependency ML. Catatan status saat ini: langkah `pip-audit` **belum dihubungkan** ke `.github/workflows/ci.yml` (dicatat sebagai backlog CI dan dijalankan manual sebelum rilis/promosi).
- Untuk lingkungan dengan blokir/pembajakan DNS ISP terhadap `api.binance.com` (seperti saat backfill G3-v1), pengunduhan data kline publik Mainnet boleh memakai mirror resmi Binance `https://data-api.binance.vision` (`/api/v3/klines`) dengan verifikasi TLS ketat (`verify=True`) dan **dilarang** jatuh ke endpoint testnet untuk dataset riset/evaluasi Mainnet.
- Backup SQLite existing (`core/database.py`, `max_keep=7`, `PRAGMA quick_check`) tetap dipakai; prosedur restore drill, cek izin API key (withdrawal off) di `doctor`, dan kanal alert ML dicatat untuk G1/WP6.

## Konsekuensi
- Model tidak pernah diunduh dari URL atau input pengguna arbitrer.
- Pengoperasian shadow/paper memerlukan pemisahan config dan artifact per environment.
