# ML Implementation Notes — WP0 (Verifikasi Baseline)

Tidak ada perubahan kode runtime pada WP0. Dokumen ini adalah satu-satunya output.

## 1. Baseline

| Item | Nilai |
|---|---|
| Branch | `ml/wp-0-baseline` (dari `main`) |
| Commit dasar | `2e775eb` (di atas `0350b85`; hanya menambah dokumen ML) |
| Python | 3.11.18 (venv di `/tmp/venv311`, sama dengan CI). Host default 3.14 tidak dipakai. |
| Dependensi | `requirements.txt` + `pytest` + `httpx` (bukan `requirements-dev.txt` persis, lihat §5) |
| `python -m compileall -q config core scripts server strategy tests main.py` | OK |
| `pytest -q` | **494 passed**, 1 warning, ~11 s |
| `scripts/check_env_drift.py` | `ENV_DRIFT_OK` |
| `npm run check:js` | selesai tanpa error |
| Playwright E2E (`npx playwright test`) | **Tidak dijalankan** (bukan bagian `ci.yml`; hanya disebut di OPERATIONS §9) |
| Lint | **Ruff tidak dipakai CI** (`ci.yml` tidak punya langkah lint; tidak ada di `requirements-dev.txt`) |

Warning pytest: `starlette.testclient` meminta `httpx2` (deprecation `httpx`). Jadi `httpx2` di `requirements-dev.txt` punya alasan; paketnya ada di PyPI (v2.18.1, repo mengaku `pydantic/httpx2`). Keaslian belum diverifikasi independen, jangan dihapus tanpa keputusan G1.

## 2. Titik integrasi

Jalur entry di `main.py::trading_engine_loop` (baris ~875):

`scanner.evaluate` (~1234) → cek `state.is_running` / `has_creds` → `executor.risk_manager.can_open_position` (~1261) → `evaluate_portfolio_correlation` (~1314) → `executor.open_position` (readiness gate + preflight di dalamnya).

Titik paling aman untuk WP4 (shadow): tepat setelah `scanner.evaluate`, hanya **mencatat** prediksi/keputusan, dibungkus try/except. Modul `ml/` tidak perlu mengimpor `core/executor.py`: data masuk lewat argumen (closes/candles) dan keluaran hanya berupa record untuk DB. Syarat: `core/database.py` dipakai lewat antarmuka yang sudah ada, bukan lewat executor.

## 3. Migrasi skema SQLite

`core/database.py` memakai `CREATE TABLE IF NOT EXISTS` dan `ALTER TABLE ... ADD COLUMN` (14 kemunculan) tanpa `schema_version`/`user_version`. WP4 cukup menambah tabel baru dengan `CREATE TABLE IF NOT EXISTS` (backward compatible, `trade_audit`/`positions` tidak disentuh). Mekanisme versi skema tidak ada; tidak diperlukan untuk MVP, tapi tercatat sebagai risiko.

## 4. Gap matrix final

Status: EXISTS / PARTIAL / MISSING / NOT VERIFIED. "Bukti" = kode atau test yang saya lihat/jalankan di WP0.

| Area | Status | Bukti / alasan |
|---|---|---|
| Guard risiko portofolio | EXISTS | `core/risk_manager.py` (`max_open_positions` baris ~393, `is_running` ~357); 494 test lulus. Batas **eksposur agregat/open risk total** tidak ditemukan; hanya `max_symbol_allocation_pct` (sizing, ~887/927) → **PARTIAL** untuk konsentrasi agregat |
| State machine posisi/order eksplisit | PARTIAL | Status order Binance (`NEW`/`PARTIALLY_FILLED`/`FILLED`/`CANCELED`) ditangani di `core/executor.py`; tidak ada enum/status `unknown/reconciliation_required` yang ditemukan lewat grep |
| Konflik sinyal serentak/duplikat | PARTIAL | `pending_entry_count()` diteruskan ke `can_open_position`; korelasi pending di `evaluate_portfolio_correlation`. Belum diuji sebagai skenario konflik sinyal |
| Sinkronisasi waktu / recvWindow | EXISTS | `core/rest_client.py` ~536 (offset vs `recvWindow`) |
| Rate limit & backoff | PARTIAL | `core/rest_client.py:27` `_TRANSIENT_BACKOFF_SECONDS = (0.3, 0.8)`, tanpa jitter. Konfirmasi gap |
| Entry diblokir sampai rekonsiliasi startup | PARTIAL | Startup memanggil `reconcile_positions_with_exchange` (main.py ~1901) **sebelum** task engine dibuat (~2033), tapi dibungkus try/except yang hanya `warning` bila gagal → entry tetap jalan jika reconcile gagal |
| Kill switch khusus entry | EXISTS (efek) | `state.is_running=False` memblokir entry (`reason="paused"` di main.py ~1250 dan `risk_manager.py:357`), diatur via API (server/app.py ~665) tanpa membatalkan proteksi. `panic_exit_all()` (executor ~5321) adalah jalur terpisah yang menutup posisi. Tidak ada flag khusus ML (WP7) |
| API key least privilege / withdrawal off | MISSING | grep `withdraw`/restrictions di `core`, `main.py`, `scripts` tidak menemukan apa pun; `doctor` hanya cek permission file |
| Pemisahan key Testnet/Mainnet | NOT VERIFIED | Tidak terlihat validasi eksplisit; DB per mode + `ModeScopedInstanceLock` (`core/instance_lock.py`) ada |
| CORS/CSRF/TLS | NOT VERIFIED | Tidak ada konfigurasi CORS di `server/app.py`; hanya cek Origin pada WebSocket (~2044) dan header `X-Frame-Options`/CSP (~315). TLS di luar scope aplikasi |
| Secret redaction, auth | EXISTS | `server/auth.py`, `require_auth` di endpoint; tests ada dan lulus |
| Backup SQLite | EXISTS | `core/readiness.py` check `sqlite_backup` (~289) |
| Restore drill | NOT VERIFIED | Tidak ada skrip/dokumen restore ditemukan di `core/`, `scripts/`, grep `restore` |
| Runbook operator | PARTIAL | `docs/OPERATIONS.md` §10 Troubleshooting ada; runbook per skenario (exchange outage, DB corrupt, key revoked, dst.) belum ditelusuri penuh |
| Migrasi skema SQLite | PARTIAL | Lihat §3 |
| Lint (Ruff) di CI | MISSING | Lihat §1 |
| Threat model / ADR | MISSING | `docs/` hanya ARCHITECTURE, OPERATIONS, dokumen ML |
| Validasi kuantitatif | EXISTS | `strategy/validation.py::evaluate_validation_gate` (657) dipakai di `server/app.py` ~1756 |
| Pipeline ML | MISSING | Tidak ada `ml/`, `models/`, `requirements-ml.txt` |

Baris WS reconnect, filter simbol, order idempoten, partial fill/cancel race/protective stop berstatus EXISTS menurut keberadaan test yang lulus; **fault-injection menyeluruh belum diverifikasi** (gate WP7).

## 5. Risiko dan hal yang tidak diverifikasi

1. Python lokal default 3.14, CI 3.11; test dijalankan di 3.11 saja.
2. E2E Playwright tidak dijalankan.
3. `requirements-dev.txt` tidak dipasang persis (dipasang `pytest`, `httpx` tanpa pin).
4. Kegagalan reconcile saat startup tidak menghentikan entry (lihat matrix).
5. Tidak ada eksposur agregat total; relevan bila ML menambah frekuensi sinyal.
6. Pembacaan `executor.py` (~330 KB) hanya lewat grep terarah, bukan baca penuh; status "state machine" bisa berubah setelah audit mendalam.
7. Audit security/deployment hanya sebatas grep; bukan audit penuh.

## 6. Usulan untuk G1 (gap non-ML, PR terpisah)

- Jitter pada backoff REST.
- Blok entry bila reconcile startup gagal.
- Cek izin API key (withdrawal off) di `doctor`.
- Flag kill switch khusus entry ML (bagian WP7).
- Skrip/prosedur restore SQLite + drill.
- Batas eksposur agregat di `RiskManager` (sebelum WP7).
- Keputusan `httpx2` (dipertahankan; dibutuhkan starlette TestClient).
- Opsional: Ruff, hanya bila disetujui (di luar scope ML).
