# ML Implementation Notes — WP0 (Verifikasi Baseline)

> **Historical Snapshot (WP0 Completed):** Dokumen ini adalah arsip snapshot verifikasi baseline WP0 (di atas commit `2e775eb` / `0350b85`) dan dipertahankan di lokasi ini agar seluruh tautan dari ADR dan dokumentasi tetap valid. Untuk status milestone aktif (Track A, Track B / G3 `STOP`, Track C), lihat [ML_EXECUTION_PLAN.md](ML_EXECUTION_PLAN.md); untuk spesifikasi WP2/WP3 dan hasil G3-v1, lihat [ML_STRATEGY.md](ML_STRATEGY.md).

Tidak ada perubahan kode runtime pada WP0. Dokumen ini adalah satu-satunya output WP0.

## 1. Baseline

| Item | Nilai |
|---|---|
| Branch | `ml/wp-0-baseline` (dari `main`) |
| Commit dasar | `2e775eb` (di atas `0350b85`; hanya menambah dokumen ML) |
| Python | 3.11.18 (venv di `/tmp/venv311`, sama dengan CI). Host default 3.14 tidak dipakai. |
| Dependensi | `requirements.txt` + `pytest` + `httpx` (bukan `requirements-dev.txt` persis, lihat §5) |
| `python -m compileall -q config core scripts server strategy tests main.py` | OK |
| `pytest -q` | **494 passed**, 1 warning, ~11 s |
| `scripts/check_env_drift.py` | `ENV_DRIFT_OK` (saat review ulang dijalankan dengan `--env .env.example --example .env.example` agar tidak menyentuh `.env` lokal) |
| `npm run check:js` | selesai tanpa error |
| Playwright E2E (`npx playwright test`) | **Tidak dijalankan** (bukan bagian `ci.yml`; hanya disebut di OPERATIONS §9) |
| Lint | **Ruff tidak dipakai CI** (`ci.yml` tidak punya langkah lint; tidak ada di `requirements-dev.txt`) |

Warning pytest: `starlette.testclient` meminta `httpx2` (deprecation `httpx`). Jadi `httpx2` di `requirements-dev.txt` punya alasan; paketnya ada di PyPI (v2.18.1, repo mengaku `pydantic/httpx2`). Keaslian belum diverifikasi independen, jangan dihapus tanpa keputusan G1.

## 2. Titik integrasi dan modul wajib WP0

### Jalur entry (`main.py::trading_engine_loop`, baris ~875)

`scanner.evaluate` (~1234) → cek `state.is_running` / `has_creds` (`reason = "paused"` baris 1250) → `executor.risk_manager.can_open_position` (baris 1261/1267) → `evaluate_portfolio_correlation` (baris 1314) → `executor.open_position` (readiness gate + preflight di dalamnya).

Titik paling aman untuk WP4 (shadow): tepat setelah `scanner.evaluate`, hanya **mencatat** prediksi/keputusan, dibungkus try/except. Modul `ml/` tidak perlu mengimpor `core/executor.py`: data masuk lewat argumen (closes/candles) dan keluaran hanya berupa record untuk DB. Syarat: `core/database.py` dipakai lewat antarmuka yang sudah ada, bukan lewat executor.

### Modul wajib yang diperiksa

- **`core/history_store.py` (502 baris):** `HistoricalKlineStore` (baris 213, SQLite terpisah default `data/market_history.db`), dengan metode `upsert_klines` (253), `load_klines` (288), `get_coverage` (343), `sync_from_binance` (361), plus `fetch_public_klines` (143, retry/backoff via `_parse_retry_after` baris 69), `interval_to_ms` (36), dan `cli_download_main` (442). Siap dipakai langsung oleh WP2 untuk dataset ML tanpa menulis downloader baru.
- **`server/routers/risk.py` (101 baris):** template router FastAPI modular (`create_risk_router`, prefix `/api/v1/risk`, `Depends(require_auth)`, `invalidate_ws_cache`), melayani `GET/POST/DELETE /locks` dan `POST /cusum/reset`, didaftarkan di `server/app.py:2211`. Diuji di `tests/test_fastapi_risk_routes.py` (5 tests). Menjadi pola untuk `server/routers/ml.py` di WP5.
- **`webui/js/modules/config-drawer.js` (baris 366, 760):** hanya merender dan mengirim diff untuk 7 section lama (`exchange`, `strategy`, `risk`, `server`, `database`, `notifications`, `screener`). Section `ml` baru tidak merusak Save round-trip; tampilan UI `ml` sengaja ditunda ke WP5 (panel read-only).

## 3. Migrasi skema SQLite

`core/database.py` memakai `CREATE TABLE IF NOT EXISTS` dan **12 statement `ALTER TABLE ... ADD COLUMN`** (10 statement tunggal + 2 statement di dalam loop), total **27 kolom** migrasi, tanpa `schema_version`/`user_version`:
- `trade_audit`: 13 kolom (L135 `composite_key`, L146 `cummulative_quote_qty`, loop L149–159 berisi 11 kolom).
- `positions`: 14 kolom (8 statement tunggal L201/205/209/213/217/221/225/229, loop L232–237 berisi 6 kolom).

WP4 cukup menambah tabel baru dengan `CREATE TABLE IF NOT EXISTS` (backward compatible, `trade_audit`/`positions` tidak disentuh). Mekanisme versi skema tidak ada; tidak diperlukan untuk MVP, tapi tercatat sebagai risiko.

## 4. Gap matrix final (pemetaan penuh Roadmap §19)

Status: EXISTS / PARTIAL / MISSING / NOT VERIFIED. "Bukti" = kode atau test yang diverifikasi di WP0.

| # | Area (§19) | Status | Bukti / alasan |
|---|---|---|---|
| 1 | Guard risiko portofolio (daily loss MTM, max posisi, korelasi, pair lock, loss streak, drawdown, CUSUM) | EXISTS / PARTIAL | `core/risk_manager.py` (`is_running` L357, `max_open_positions` L393), `strategy/correlation.py`, `strategy/drift_monitor.py`; `tests/test_risk_manager_enhancements.py` (5 tests), `tests/test_correlation_and_locks.py` (6 tests), `tests/test_cusum_drift_and_kelly.py` (6 tests). Batas **eksposur notional agregat**: `risk.max_total_exposure_usdt` (`tests/test_total_exposure_cap.py`), default nonaktif. Batas *open risk* agregat belum ada → **PARTIAL** |
| 2 | State machine posisi/order eksplisit (termasuk `unknown/reconciliation_required`) | PARTIAL | Status order Binance ditangani di `core/executor.py` (~330 KB); `core/error_taxonomy.py` (L7, L13, L59) memodelkan fase `ambiguous`, tetapi tidak ditemukan enum/status `unknown/reconciliation_required` lewat grep |
| 3 | Konflik sinyal serentak/duplikat | PARTIAL | `pending_entry_count()` diteruskan ke `can_open_position`; korelasi pending di `evaluate_portfolio_correlation` (`main.py:1314`). Belum diuji sebagai skenario konflik sinyal (target WP4) |
| 4 | Sinkronisasi waktu, `recvWindow` | EXISTS | `core/rest_client.py:535` (`check_clock_offset`), deteksi `-1021` (L34, L175) |
| 5 | Rate limit dan backoff | PARTIAL | `core/rate_limiter.py`, `core/rest_client.py` (`_extract_retry_after` L52, `_call_with_backoff` L130, 418 fail-fast L180). `_TRANSIENT_BACKOFF_SECONDS = (0.3, 0.8)` (L27) tanpa jitter |
| 6 | WS reconnect/stale, fallback REST | EXISTS | `core/depth_manager.py` (`resubscribe_symbol` L448, `should_rotate` L583, `force_restart` L600); `tests/test_rest_retry_and_ws_stale.py` (6 tests) |
| 7 | Filter simbol | EXISTS | `core/filters.py` (`SymbolFilters` L45, `SymbolFilterCache` L66) |
| 8 | Order idempoten, error ambigu | EXISTS | `core/error_taxonomy.py` (`ErrorPhase` L7, `_AMBIGUOUS_CODES` L13, `classify_binance_error` L59), `core/ws_client.py:376` (`_probe_or_rest`); `tests/test_error_taxonomy.py` (5 tests) |
| 9 | Partial fill, cancel race, rekonsiliasi, protective stop | EXISTS | `tests/test_reconciliation.py` (6 tests), `tests/test_protective_stop.py` (9 tests), `tests/test_wave1_executor_regressions.py` (7 tests). Fault-injection menyeluruh tetap gate WP7 |
| 10 | Entry diblokir sampai rekonsiliasi startup selesai | PARTIAL | `reconcile_positions_with_exchange` (`main.py:1901`) dipanggil sebelum `engine_task` (L2033), tapi dibungkus try/except yang hanya `warning` bila gagal → entry tetap jalan jika reconcile gagal. Tanpa kredensial, `system_state.is_running = False` (`main.py:1972`) |
| 11 | Secret redaction, bind safety, auth limiter, SSRF guard | EXISTS | `main.py:95` (`_SecretRedactingFilter`), `server/auth.py` (`verify_token_value` L71, `extract_bearer_token` L83, `make_auth_dependency` L95), `require_auth`; `tests/test_server_security.py` (12 tests) |
| 12 | API key least privilege, withdrawal off | MISSING | grep `withdraw`/restrictions di `core`, `main.py`, `scripts` nihil; `doctor` hanya cek permission file |
| 13 | Pemisahan key Testnet/Mainnet | NOT VERIFIED | Tidak terlihat validasi eksplisit terhadap tipe key; isolasi runtime lewat `ModeScopedInstanceLock` dan DB per mode |
| 14 | CORS/CSRF/TLS | NOT VERIFIED | Tidak ada `CORSMiddleware` di `server/app.py`; ada header `X-Frame-Options: DENY` (L315), CSP (L318), dan cek `origin` WebSocket (L2044). TLS di luar scope aplikasi |
| 15 | Threat model dan ADR | MISSING | Pada baseline WP0, `docs/` hanya berisi `ARCHITECTURE.md`, `OPERATIONS.md`, dokumen ML (draft ADR ditambahkan di WP1; threat model belum ada) |
| 16 | Backup SQLite, retensi, readiness check backup | EXISTS | `core/database.py:1166` (`create_backup`, `max_keep=7` L1169, `PRAGMA quick_check` L1197/1210); `core/readiness.py:289` (check `sqlite_backup`) |
| 17 | Restore drill | NOT VERIFIED | Tidak ada skrip/dokumen restore ditemukan di `core/`, `scripts/`, grep `restore` |
| 18 | Health, telemetry, soak watchdog | EXISTS | `core/telemetry.py:14` (`ProcessTelemetry`), `scripts/soak_watchdog.py` (`_redact_token` L25, `run_watchdog` L80); metrik ML ditambahkan di WP4–WP5 |
| 19 | Runbook operator | PARTIAL | `docs/OPERATIONS.md` §10 Troubleshooting ada; runbook per skenario (exchange outage, DB corrupt, key revoked, dst.) belum ditelusuri penuh |
| 20 | Kill switch yang hanya menghentikan entry | EXISTS (efek) | `state.is_running=False` memblokir entry (`main.py:1250`, `core/risk_manager.py:357`, `server/app.py:661`) tanpa membatalkan proteksi. `panic_exit_all()` (`core/executor.py:5321`) adalah jalur terpisah yang menutup posisi. Belum ada flag khusus ML (WP7) |
| 21 | Pemisahan environment | EXISTS | `core/instance_lock.py:11` (`ModeScopedInstanceLock`), DB per mode (validasi key Mainnet vs Testnet tetap NOT VERIFIED di baris 13) |
| 22 | Validasi kuantitatif (WFO, embargo, DSR, MC, gate) | EXISTS | `strategy/validation.py::evaluate_validation_gate` dipakai di `server/app.py:1698,1756` |
| 23 | Migrasi skema SQLite | PARTIAL | Lihat §3 (12 statement `ALTER TABLE`, 27 kolom, tanpa `schema_version`) |
| 24 | Lint (Ruff) di CI | MISSING | Tidak ada di `.github/workflows/ci.yml` maupun `requirements-dev.txt` (lihat §1) |
| 25 | Pipeline ML, registry, governance model | MISSING | Pada baseline WP0 belum ada `ml/`, `models/`, atau `requirements-ml.txt` |

## 5. Risiko dan hal yang tidak diverifikasi

1. Python lokal default 3.14, CI 3.11; test dijalankan di 3.11 saja.
2. E2E Playwright tidak dijalankan.
3. `requirements-dev.txt` tidak dipasang persis (dipasang `pytest`, `httpx` tanpa pin).
4. Kegagalan reconcile saat startup tidak menghentikan entry (lihat matrix baris 10).
5. Tidak ada batas eksposur agregat total; relevan bila ML menambah frekuensi sinyal.
6. Pembacaan `executor.py` (~330 KB) hanya lewat grep terarah, bukan baca penuh; status "state machine" bisa berubah setelah audit mendalam.
7. Audit security/deployment hanya sebatas grep; bukan audit penuh.
8. Fault-injection menyeluruh untuk WS reconnect, partial fill, cancel race, dan protective stop tetap menjadi gate WP7.

## 6. Usulan untuk G1 (gap non-ML, PR terpisah)

Menunggu keputusan eksplisit manusia:
- Jitter pada backoff REST.
- Blok entry bila reconcile startup gagal.
- Cek izin API key (withdrawal off) di `doctor`.
- Flag kill switch khusus entry ML (bagian WP7).
- Skrip/prosedur restore SQLite + drill.
- Batas eksposur agregat di `RiskManager` (sebelum WP7).
- Keputusan `httpx2` (dipertahankan; dibutuhkan starlette TestClient).
- Opsional: Ruff, hanya bila disetujui (di luar scope ML).
