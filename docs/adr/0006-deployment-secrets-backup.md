# ADR-0006: Deployment, secret, backup, alert operator

- Status: **PROVISIONAL — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
Pemisahan env: DB per mode dan `ModeScopedInstanceLock` sudah ada. Restore drill dan cek izin API key belum ada.

## Keputusan (MVP riset/shadow)
- Artifact model disimpan lokal di `models/` (di-`.gitignore`, hanya `.gitkeep` yang di-commit) dan dimuat hanya dari direktori allowlist dengan validasi SHA-256 checksum.
- Kredensial tetap hanya lewat `.env` / mekanisme secret existing; metadata model, dataset, `report.json`, dan endpoint ML dilarang memuat secret atau path sistem sensitif.
- Dependency ML dipisah di `requirements-ml.txt` (pin eksak, diaudit `pip-audit`); runtime inti tetap berjalan tanpa dependency ML.
- Backup SQLite existing (`core/database.py`, `max_keep=7`, `PRAGMA quick_check`) tetap dipakai; prosedur restore drill, cek izin API key (withdrawal off) di `doctor`, dan kanal alert ML dicatat untuk G1/WP6.

## Konsekuensi
- Model tidak pernah diunduh dari URL atau input pengguna arbitrer.
- Pengoperasian shadow/paper memerlukan pemisahan config dan artifact per environment.
