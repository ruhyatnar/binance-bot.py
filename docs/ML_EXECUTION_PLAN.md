# Plan Eksekusi & Live Milestone Tracker — `binance-bot.py`

> **Single Live Milestone Tracker:** Dokumen ini adalah satu-satunya pelacak status milestone aktif untuk pengembangan operasional dan ML Decision Engine ("EA") di `binance-bot.py`. Referensi arsitektur & invariants tetap di [ML_ROADMAP.md](ML_ROADMAP.md) (revisi 2026-12-20; jika ada konflik arsitektur/invariants, roadmap menang). Snapshot baseline WP0 tersimpan di [ML_IMPLEMENTATION_NOTES.md](ML_IMPLEMENTATION_NOTES.md); spesifikasi fitur/label & hasil G3-v1/G3-v2 tersimpan di [ML_STRATEGY.md](ML_STRATEGY.md).

Tracking issue: #2. Work package: #3 (WP0), #4 (WP1), #5 (WP2), #6 (WP3), #7 (WP4), #8 (WP5), #9 (WP6), #10 (WP7). WP8 bukan issue agent.

## Live Milestone Tracker (Tracks & Gates)

| Track | Status | Fokus & Kondisi Saat Ini |
|---|---|---|
| **Track A — Operational Stability** | **ACTIVE** | Batch hardening G1 sudah masuk `main` (`4c6b0f3`), tetapi cek izin API key belum berfungsi (gap #12 masih terbuka). Fokus: menutup gap #12 dan sisa gap non-ML prioritas tinggi dari [ML_IMPLEMENTATION_NOTES.md](ML_IMPLEMENTATION_NOTES.md). |
| **Track B — ML Research Decision Gate** | **PAUSED (`G3 STOP`)** | WP0–WP3 **DONE**; G2 ADR **ACCEPTED (2026-12-22)**. Evaluasi pasar riil **G3-v1 & G3-v2 berakhir `STOP`** (holdout `2026-11-14T17:59:59.999Z -> 2026-12-20T14:14:59.999Z` **SPENT**, `prior_trials = 6` kumulatif). WP4–WP8 **BLOCKED / DEFERRED** sampai ada hipotesis sinyal lebih kuat + fresh holdout + model lolos `APPROVED_FOR_SHADOW`. **Dilarang menghubungkan `ml/` ke runtime sebelum `APPROVED_FOR_SHADOW`.** |
| **Track C — Live / Paper Readiness** | **FUTURE (BLOCKED)** | Menunggu penyelesaian Track A + strategi tervalidasi out-of-sample (strategi non-ML atau kandidat ML yang lolos G3/G4) + persetujuan eksplisit operator (G5) dan review keamanan independen (WP8). |

### Track A — Operational Stability (Active)

1. **Batch hardening G1 (sudah di `main` via `4c6b0f3`; diverifikasi ulang terhadap `ea2e714`):**
   - **`DONE` (gap #5):** upward jitter pada REST retry/backoff di `core/rest_client.py`, diuji di `tests/test_rest_retry_and_ws_stale.py`. Jika server mengirim `Retry-After`, nilai itu dipakai tanpa jitter.
   - **`DONE` dengan batasan (gap #10):** `main.py` set `system_state.is_running = False` bila startup balance sync / position reconciliation melempar exception. Belum ada test langsung untuk jalur ini; `/resume` Telegram dapat mengaktifkan entry lagi tanpa reconcile ulang; kegagalan recheck/probe per simbol di dalam reconcile hanya dicatat sebagai warning.
   - **`OPEN` (gap #12):** `check_api_key_restrictions` di `scripts/doctor.py` mencari `rest_api.get_api_key_permission`, yang tidak ada di `binance-sdk-spot==15.1.0`. Pada Mainnet hasilnya selalu `PASS` dengan pesan `skipped (SDK does not expose apiRestrictions)`, sehingga izin withdrawal **tidak pernah diperiksa**. Belum ada test. Sampai diperbaiki, operator harus memeriksa izin key secara manual di Binance.
   - **`DONE` (gap #17, sebagian):** `scripts/restore_db.py` (`PRAGMA quick_check`, atomic replace) + `tests/test_restore_db.py`. Prosedur dan drill restore belum didokumentasikan.
2. **Sisa gap non-ML prioritas tinggi dari [ML_IMPLEMENTATION_NOTES.md](ML_IMPLEMENTATION_NOTES.md) (PR terpisah sebelum WP7 / Live):**
   - **Cek izin API key Mainnet (gap #12):** panggil endpoint `apiRestrictions` dengan cara yang benar-benar tersedia, gagalkan `doctor` bila tidak bisa diverifikasi atau withdrawal aktif, dan tambahkan test.
   - **Eksposur agregat portofolio (gap #1, prasyarat WP7):** batas eksposur (notional) agregat total tersedia via `risk.max_total_exposure_usdt` (default `0.0` = nonaktif, perlu ditinjau operator). Batas *open risk* (jarak ke stop) agregat belum ada.
   - **State machine posisi/order eksplisit (gap #2):** audit dan eksplisitkan status `unknown/reconciliation_required` di `core/executor.py`.
   - **Pemisahan key Testnet vs Mainnet (gap #13):** validasi eksplisit tipe key terhadap mode `exchange.testnet`.
   - **Fault-injection suite menyeluruh (gap #9, prasyarat WP7):** uji WS reconnect, partial fill, cancel race, dan protective stop secara terpadu.
   - **Runbook operator & restore drill (gap #17, #19):** dokumentasikan prosedur restore drill dan runbook per skenario (exchange outage, DB corrupt, key revoked) di [OPERATIONS.md](OPERATIONS.md).
   - **CI & hygiene backlog (gap #15, #23, #24, ADR-0006):** tambahkan langkah `pip-audit` ke [.github/workflows/ci.yml](../.github/workflows/ci.yml), evaluasi `schema_version` untuk migrasi SQLite, susun threat model, tinjau CVE-2026-92786 pada `lightgbm==4.7.0` (`pip-audit --strict` 2026-12-24; out-of-bounds write lewat file model buatan penyerang; header `requirements-ml.txt` masih menyatakan bersih per 2026-12-20), dan (opsional jika disetujui manusia) aktifkan Ruff lint.

### Track B — ML Research Decision Gate (Paused at G3 `STOP`)

- **WP0 (`DONE`):** verifikasi baseline & gap matrix selesai (`9d157cb`, `3cd916c`) → [ML_IMPLEMENTATION_NOTES.md](ML_IMPLEMENTATION_NOTES.md).
- **WP1 (`DONE`):** kontrak `ml/schemas.py`, section config `ml` off-by-default/fail-closed, test statis larangan import, dan 7 draft ADR (`9832115`, `04e7417`).
- **WP2 (`DONE`):** fitur kausal `ml/features.py`, dataset builder `ml/dataset.py`, `requirements-ml.txt`, CI job `test-ml`, dan spesifikasi [ML_STRATEGY.md](ML_STRATEGY.md) (`1b1cef1`).
- **WP3 (`DONE`):** training walk-forward dengan purge/embargo, kalibrasi kronologis, DSR/B&H/regime evaluation, mirror Mainnet `data-api.binance.vision`, dan artefak G3-v1 (`5b71faf`, `cb45fdb`, `18e6a64`, `c1ffa85`).
  - **Belum diimplementasikan dari spesifikasi WP3 (#6):** metrik ROC-AUC dan PR-AUC, serta pembanding strategi non-ML existing (gate hanya membandingkan no-trade, buy-and-hold, dan `logreg`). Lengkapi sebelum membuka kembali Track B. `metrics.json` dan `feature_schema.json` tidak ditulis terpisah; isinya ada di `metadata.json` / `report.json`.
  - Artefak model dan data pasar tidak ada di git, sehingga angka G3 di bawah hanya tercatat di dokumen dan tidak dapat diverifikasi ulang dari repo.
- **G3-v1 (`STOP` — holdout SPENT):** 180 hari Spot Mainnet `15m` (`BTCUSDT,SOLUSDT,XRPUSDT`, `v1_btc`, `models/spot_15m_h4_v1btc/g3-real-v1/`, SHA `5b71faf`) menghasilkan 0 kandidat `APPROVED_FOR_SHADOW` (`logreg` `RESEARCH_ONLY`, `hist_gb` & `lightgbm` `REJECTED`; 3 trial DSR terpakai). Holdout `2026-11-14T17:59:59.999Z -> 2026-12-20T14:14:59.999Z` berstatus **SPENT** untuk promosi WP4.
- **G3-v2 (`STOP` — audit eksplorasi di holdout SPENT):** `models/spot_15m_h4_v1btc/g3-real-v2/` (SHA `5b71faf`, `class_weight=None` seragam, deadband simetris, `prior_trials=3`, `num_trials=6`) juga menghasilkan 0 kandidat `APPROVED_FOR_SHADOW` (`hist_gb` tersimpan dengan status `REJECTED`: val `1 trade`, `net_pnl=-0.2228`, `PF=0.0`, `DSR=0.0`; `lightgbm` & `logreg` `REJECTED`; seluruh kandidat `0 trades` di holdout). Total trial DSR kumulatif menjadi **`6`**.
- **Syarat membuka kembali Track B (sebelum WP4):**
  1. Hipotesis sinyal / fitur baru yang terjustifikasi secara ekonomi (bukan sekadar tuning ulang di holdout lama).
  2. Jendela **fresh holdout** baru di luar periode yang sudah terpakai, dengan `--prior-trials >= 6` untuk akuntansi DSR kumulatif.
  3. ~~Konfirmasi sign-off manusia untuk ADR G2~~ — **DONE (`ACCEPTED`, 2026-12-22)**.
  4. Kandidat model lulus seluruh gate menjadi `APPROVED_FOR_SHADOW`.
- **WP4–WP8 (`BLOCKED / DEFERRED`):** tidak ada wiring runtime `ml/` ke `main.py`, `server/`, atau `webui/` sebelum status `APPROVED_FOR_SHADOW` tercapai.

### Track C — Live / Paper Readiness (Future)

- Terblokir sampai **Track A** selesai (termasuk fault-injection, batas eksposur agregat, dan restore drill teruji) **dan** tersedia strategi dengan alpha tervalidasi out-of-sample (catatan: strategi bawaan repo saat ini juga belum lulus gate OOS).
- Aktivasi paper/testnet terkontrol (WP7) dan review kesiapan Mainnet (WP8) tetap memerlukan persetujuan eksplisit manusia (G4/G5) dan review keamanan independen.

### Status G2 ADR (`ACCEPTED` — G2 Sign-off Manusia, 2026-12-22)

Seluruh 7 ADR di `docs/adr/` telah memperoleh **G2 sign-off manusia pada 2026-12-22** (caveat baseline riset/shadow sebelum paper/testnet/Mainnet tetap berlaku sesuai teks masing-masing ADR):

| ADR | Topik | Status Saat Ini |
|---|---|---|
| [ADR-0001](adr/0001-target-market.md) | Target market & instrumen (Spot long-only) | `ACCEPTED (G2 sign-off, 2026-12-22)` — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet) |
| [ADR-0002](adr/0002-timeframe-horizon-universe.md) | Timeframe (`15m` riset vs `1m` placeholder), horizon `H=4`, universe | `ACCEPTED (G2 sign-off, 2026-12-22)` |
| [ADR-0003](adr/0003-label-and-costs.md) | Label simetris, friksi `30 bps`, `close->close` vs `open[t+1]`, multiple-testing DSR (kumulatif `>= 6` pasca G3-v2) | `ACCEPTED (G2 sign-off, 2026-12-22)` |
| [ADR-0004](adr/0004-ml-vs-strategy-responsibility.md) | Pembagian tanggung jawab ML vs strategi/position manager | `ACCEPTED (G2 sign-off, 2026-12-22)` — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet) |
| [ADR-0005](adr/0005-portfolio-risk-limits.md) | Batas risiko portofolio & deduplikasi konflik sinyal | `ACCEPTED (G2 sign-off, 2026-12-22)` — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet) |
| [ADR-0006](adr/0006-deployment-secrets-backup.md) | Deployment, secret, backup, `requirements-ml.txt`, mirror `data-api.binance.vision` | `ACCEPTED (G2 sign-off, 2026-12-22)` |
| [ADR-0007](adr/0007-promotion-rollback.md) | Kriteria promosi (`APPROVED_FOR_SHADOW`), True Spot B&H, `beats_baseline`, rollback | `ACCEPTED (G2 sign-off, 2026-12-22)` |

---

## 0. Definisi "EA" di proyek ini

EA di sini adalah **ML Decision Engine**: model menghasilkan probabilitas, decision engine mengubahnya menjadi kandidat `BUY/HOLD/NO_ENTRY`, lalu kandidat tetap lewat filter strategi, `RiskManager`, readiness gate, dan `OrderLifecycleManager` yang sudah ada. Exit tetap dikelola TP/SL/trailing/protective stop existing. Scope: Spot saja. Tahap awal: riset, shadow, paper, testnet. Mainnet bukan deliverable.

## 1. Aturan untuk semua agent

- Baca `CLAUDE.md` (`AGENTS.md` adalah symlink ke file yang sama) dan [ML_ROADMAP.md](ML_ROADMAP.md) sebelum mulai.
- Satu WP = satu branch `ml/wp-N-<nama>` = satu PR. Jangan mengerjakan WP berikutnya. (Perbaikan non-ML Track A dikerjakan sebagai PR operasional terpisah di luar WP ML.)
- Jangan sentuh tanpa instruksi eksplisit di WP: `core/executor.py`, `core/risk_manager.py`, `core/readiness.py`, `core/ws_client.py`, `core/rest_client.py`, default `risk.*` dan `exchange.*` di config.
- `ml/` dilarang mengimpor `core.executor`, `core.ws_client`, `core.rest_client`, atau `binance_sdk_spot`. Test statis aktif di `tests/test_ml_contracts.py` (WP1).
- Default fitur baru: `enabled: false`, `shadow_only: true`, `allow_entry_signals: false`, `fail_closed: true`.
- Reuse sebelum menulis baru (indikator, `HistoricalKlineStore`, `strategy/validation.py`). Setiap logika non-trivial punya test singkat.
- Stop dan tanya manusia jika: perlu mengubah file terlarang, test existing gagal sebelum perubahan, hasil evaluasi ambigu, atau ada keinginan mengubah default risiko.
- Laporan PR wajib: ringkasan, file berubah, perintah test + output, risiko tersisa, bukti tidak ada jalur ML → order.
- Jangan klaim test lulus atau tool tersedia tanpa menjalankannya.

Perintah test & verifikasi sesuai [.github/workflows/ci.yml](../.github/workflows/ci.yml) (terverifikasi, 2 job aktif: `test` dan `test-ml` pada Python 3.11 + Node 20):
- Job `test`: `python -m compileall -q config core ml scripts server strategy tests main.py`, `pytest -q`, `python scripts/check_env_drift.py` (memakai template `.env.example`), dan `npm run check:js`.
- Job `test-ml`: `python -m compileall -q ml scripts tests` dan `pytest -q tests/test_ml_*.py` (dengan `requirements-ml.txt`).
- Catatan CI: Ruff lint dan `pip-audit` belum dikonfigurasi di `ci.yml` (tercatat sebagai backlog Track A / ADR-0006).

## 2. Peta WP dan gerbang manusia

```
WP0 Verifikasi baseline          [DONE] ──► [G1 review gap matrix → Track A ACTIVE]
WP1 ADR + kontrak + flag         [DONE] ──► [G2 sign-off 7 ADR: ACCEPTED 2026-12-22]
WP2 Dataset + fitur + label      [DONE]
WP3 Training + evaluasi temporal [DONE] ──► [G3-v1/v2 STOP — holdout SPENT; 0 kandidat lulus]
─────────────────────────────────────────── GATE BARRIER (no runtime ml/ wiring) ───────────
WP4 Registry + predictor + decision (shadow) [BLOCKED / DEFERRED]
WP5 API + WebUI read-only                    [BLOCKED / DEFERRED]
WP6 Shadow soak + governance                 [BLOCKED / DEFERRED] ──► [G4 approval model]
WP7 Paper/testnet terkontrol (opsional)      [BLOCKED / DEFERRED] ──► [G5 persetujuan operator]
WP8 Review kesiapan Mainnet (manusia)        [BLOCKED / DEFERRED]
```

Ukuran: S (kecil), M, L. Paralel (maks 2 agent): hanya berlaku kembali setelah G3 dibuka ulang dan kandidat lolos `APPROVED_FOR_SHADOW` (skeleton API/UI WP5 tetap tidak digabung sebelum WP4 selesai).

---

## WP0 — Verifikasi baseline (S–M) `[DONE]`

**Tujuan:** ubah status `NOT VERIFIED`/`PARTIAL` di gap matrix (roadmap §19) menjadi bukti.
**File dibaca:** `CLAUDE.md`, `pytest.ini`, `ci.yml`, `docs/OPERATIONS.md`, `main.py`, `core/config.py`, `core/risk_manager.py`, `core/executor.py`, `core/database.py`, `server/app.py`, `server/routers/risk.py`.
**Output:** `docs/ML_IMPLEMENTATION_NOTES.md` (gap matrix final dengan referensi file/test, baseline test, titik integrasi di `trading_engine_loop`, risiko).
**Acceptance:** tidak ada perubahan perilaku; semua baris matrix berstatus berbukti atau tetap `NOT VERIFIED` dengan alasan.

**Prompt agent:**
> Baca `CLAUDE.md` dan `docs/ML_ROADMAP.md` (§16–§19). Kerjakan WP0 saja. Jangan ubah kode runtime. Jalankan test/lint seperti di CI, verifikasi tiap baris `NOT VERIFIED`/`PARTIAL` di §19 dengan menunjuk test atau jalur runtime, konfirmasi titik injeksi di `trading_engine_loop`, cek mekanisme migrasi SQLite dan apakah Ruff dipakai CI. Tulis `docs/ML_IMPLEMENTATION_NOTES.md`. Laporkan file dibaca, perintah, hasil, dan yang tidak bisa diverifikasi.

**G1 (manusia):** review notes; tentukan gap non-ML mana yang dijadikan PR terpisah (mis. jitter backoff, kill switch entry-only).

## WP1 — ADR, kontrak, feature flag (M) `[DONE — G2 ADR ACCEPTED 2026-12-22]`

**Tujuan:** keputusan tertulis + kerangka tipe + config off-by-default.
**Tugas:**
- `docs/adr/` untuk 7 keputusan di roadmap §16.8 (Spot saja; timeframe/horizon/universe; label+biaya; pembagian ML vs strategi; limit risiko portofolio; deployment/secret/backup; kriteria promosi/rollback). Agent menyusun draft, **manusia memutuskan**.
- `ml/schemas.py`: `FeatureRow`, `Prediction`, `ModelMetadata`, `Decision` (validasi finite, [0,1], jumlah ≈ 1).
- Section `ml` di `core/config.py` (dataclass, `load_config`, validasi lintas-field, `validate_and_apply_runtime_patch`, `editable_config_payload`), `config/config.example.yaml`.
- `.gitignore`: `models/*` kecuali `.gitkeep`.
- Test: default, nilai invalid ditolak, config lama tetap terbaca, serialisasi, test statis larangan import di `ml/`.
**Acceptance:** startup tanpa model normal; semua fitur ML nonaktif; tidak ada order path baru.

**Prompt agent:**
> Kerjakan WP1 dari `docs/ML_ROADMAP.md` saja. Buat draft ADR (tanpa memutuskan angka), schema `ml/schemas.py`, section config `ml` default off/fail-closed mengikuti pola `core/config.py`, update `config.example.yaml` dan `.gitignore`. Tambah test termasuk test statis bahwa `ml/` tidak mengimpor executor/WS/REST/SDK. Jangan ubah scanner, executor, risk manager, atau default risiko.

**G2 (manusia):** setujui ADR, terutama timeframe (repo: 1m primer, 15m MTF), horizon, universe, dan asumsi biaya.

## WP2 — Dataset, fitur, label (L) `[DONE]`

**Tujuan:** dataset reproducible tanpa leakage dari `HistoricalKlineStore`.
**Tugas:** `requirements-ml.txt` (pin eksak, `pip-audit`, job CI terpisah); `ml/features.py` (fitur MVP roadmap §4, indikator existing berbasis `Decimal` dikonversi di batas); label forward-return net biaya (§5); `ml/dataset.py` + `scripts/ml_train.py build-dataset` (Parquet, fallback CSV); laporan kualitas data.
**Test wajib:** perubahan data setelah `t` tidak mengubah fitur di `t`; candle belum close tidak masuk; label memakai bar masa depan yang tepat; parity terhadap indikator lama; dataset sintetis; NaN/Inf/duplikat/gap.
**Acceptance:** dataset sama dari input+config+versi kode yang sama; definisi dan unit fitur terdokumentasi di `docs/ML_STRATEGY.md`.

**Prompt agent:**
> Kerjakan WP2 saja. Tambah `requirements-ml.txt` dengan pin eksak (jalankan pip-audit, laporkan hasilnya), implementasi fitur/label/dataset sesuai roadmap §4–§5 dan ADR yang disetujui. Reuse `strategy/indicators.py` dan `core/history_store.py`; buat parity test jika memakai NumPy/pandas. Aplikasi harus tetap start tanpa paket ML. Jangan ubah runtime trading.

## WP3 — Training dan evaluasi temporal (L) `[DONE — G3-v1/v2 STOP]`

**Tugas:** baseline (Logistic Regression atau `HistGradientBoostingClassifier`) dan kandidat LightGBM; split kronologis + walk-forward dengan purge/embargo; preprocessing dan kalibrasi hanya di training fold; metrik klasifikasi + simulasi trading net-of-cost per fold; sensitivitas fee/slippage/threshold; hubungkan ke `strategy/validation.py` (WFO, DSR, MC, `evaluate_validation_gate`); catat jumlah eksperimen (multiple testing); artifact + metadata + checksum; status `REJECTED | RESEARCH_ONLY | APPROVED_FOR_SHADOW`.
**Acceptance:** tanpa random split; laporan per fold/symbol/regime; holdout final tidak dipakai tuning; model tidak otomatis aktif.

**Prompt agent:**
> Kerjakan WP3 saja sesuai roadmap §5–§6 dan §16.4. Bekukan kriteria penerimaan sebelum menyentuh holdout, tulis ke `docs/ML_STRATEGY.md`. Jalankan training pada data cache lokal, simpan laporan reproducible. Laporkan hasil apa adanya, termasuk jika model tidak mengalahkan baseline atau no-trade. Jangan menyetel threshold berdasarkan holdout.

**G3 (manusia) — STATUS: `STOP` (G3-v1 & G3-v2, SHA `5b71faf` / `c1ffa85`):** Tidak ada kandidat yang lolos `APPROVED_FOR_SHADOW` pada 180 hari Spot Mainnet `15m` (`BTCUSDT,SOLUSDT,XRPUSDT`); holdout `2026-11-14T17:59:59.999Z -> 2026-12-20T14:14:59.999Z` berstatus **SPENT** dan `6` trial DSR kumulatif sudah terpakai (`3` di G3-v1 + `3` di G3-v2; rincian di [ML_STRATEGY.md](ML_STRATEGY.md)). Hasil negatif adalah hasil sah — pengembangan ML berhenti di sini sampai ada hipotesis sinyal baru + fresh holdout (`--prior-trials >= 6`).

## WP4 — Registry, predictor, decision engine (shadow) (L) `[BLOCKED / DEFERRED]`

**Status blocker:** Ditunda karena G3-v1 & G3-v2 `STOP`. Dilarang menambahkan wiring `ml/` ke `main.py` sebelum ada kandidat `APPROVED_FOR_SHADOW` pada fresh holdout (G2 ADR sudah `ACCEPTED`, 2026-12-22).

**Tugas:** `ml/registry.py` (allowlist direktori, validasi metadata/schema/checksum, tolak path traversal); `ml/predictor.py` (validasi input/output, finite probabilities, timeout, fail-closed, stale check); `strategy/ai_decision.py` (HOLD default, alasan terstruktur, idempotency key `symbol/timeframe/candle_close/model_version`); tabel SQLite baru untuk prediksi/keputusan (tidak mengubah `trade_audit`/`positions`); integrasi di `trading_engine_loop` hanya untuk **mencatat**, dibungkus agar error ML tidak menghentikan loop.
**Acceptance:** shadow tercatat; tidak ada order dari ML; model error tidak mengganggu loop; `RiskManager`/`executor` tidak berubah.

**Prompt agent:**
> Kerjakan WP4 saja. Integrasi hanya mencatat prediksi/keputusan (shadow), bukan membuka posisi. Perubahan di `main.py` harus minimal, di belakang flag `ml.enabled`, dan dibungkus try/except yang fail-closed. Sertakan test: artifact corrupt, schema mismatch, model stale, NaN output, duplikat sinyal, dan bukti statis tidak ada import order API dari `ml/`.

## WP5 — API dan WebUI read-only (M) `[BLOCKED / DEFERRED]`

**Status blocker:** Ditunda bersama WP4 sampai G3 lolos (`APPROVED_FOR_SHADOW`).

**Tugas:** `server/routers/ml.py` (`status`, `predictions`, `metrics`, `models`; pola `risk.py`; auth existing; tanpa path/secret/trace); `webui/js/modules/ml.js` (panel di tab System/Backtest, banner `SHADOW / NOT EXECUTING`, state disabled/stale/invalid, `textContent`, tanpa tombol live).
**Test:** auth, input tidak valid, kebocoran secret/path, state kosong/stale; E2E Playwright terisolasi (`tests/e2e/isolated_server.py`) untuk panel.
**Acceptance:** UI normal saat ML mati; tidak ada kontrol eksekusi.

**Prompt agent:**
> Kerjakan WP5 saja. Ikuti pola `server/routers/risk.py`, `tests/test_fastapi_risk_routes.py`, dan konvensi WebUI (ES module, CSP `script-src 'self'`, `textContent`). Hanya endpoint GET. Tidak ada training atau eksekusi dari API.

## WP6 — Shadow soak dan governance (M, sebagian operasional) `[BLOCKED / DEFERRED]`

**Status blocker:** Ditunda; bergantung pada WP4–WP5 dan kandidat `APPROVED_FOR_SHADOW`.

**Tugas:** `shadow-report` (net-of-cost vs baseline non-ML, no-trade, buy-and-hold); laporan per symbol/regime/periode; kalibrasi dan drift sederhana (PSI atau mean/std) yang hanya memicu alert/fail-closed; checklist approval + rollback; champion/challenger; drill outage/restart; `docs/ML_OPERATIONS.md`.
**Catatan:** soak ini terpisah dari soak readiness Mainnet (`min_shadow_soak_trades`); tidak mengubah kriteria readiness.
**Acceptance:** laporan reproducible; hasil negatif = model tetap nonaktif.

**G4 (manusia):** approval model dan lamanya soak (angka ditetapkan manusia, bukan agent).

## WP7 — Paper/testnet terkontrol (opsional, L) `[BLOCKED / DEFERRED]`

**Status blocker:** Ditunda; bergantung pada Track A (termasuk batas eksposur agregat & fault-injection), G4, dan kandidat `APPROVED_FOR_SHADOW`.

Hanya setelah G4 dan gap non-ML terkait (partial fill, rekonsiliasi, kill switch entry-only, risiko portofolio) lolos fault-injection test.
**Tugas:** kandidat sinyal masuk jalur strategi existing di belakang flag; `allow_entry_signals` hanya diaktifkan operator; Shadow Broker dulu, testnet setelah soak paper memadai; kill switch ML menghentikan entry tanpa menyentuh proteksi posisi terbuka; dokumentasi rollback.
**Acceptance:** ML tidak bisa mengubah sizing/stop/izin risiko; tidak ada aktivasi Mainnet.

**G5 (manusia):** persetujuan eksplisit per environment.

## WP8 — Kesiapan Mainnet `[BLOCKED / DEFERRED — Manusia]`

Bukan tugas agent. Perlu keputusan manusia, review keamanan independen, restore drill, dan periode shadow/paper yang disetujui. `armed_for_live_orders`, `paper_trading`, `exchange.testnet`, dan readiness gate tidak diubah otomatis. Catatan: strategi bawaan repo belum lulus gate out-of-sample; itu harus diselesaikan sebelum dana nyata dipertimbangkan.

---

## 3. Template PR (laporan agent)

```
WP: N — nama
Ringkasan:
File berubah:
Perintah test + output ringkas:
Regression suite: lulus / gagal (rinci)
Bukti tidak ada jalur ML → order: (hasil test statis / grep)
Default aman dipertahankan: enabled=false, shadow_only=true, allow_entry_signals=false
Risiko tersisa / tidak dapat diverifikasi:
Butuh keputusan manusia:
```

## 4. Catatan penggunaan per tool

- **Claude Code / Codex:** keduanya membaca `CLAUDE.md`/`AGENTS.md` otomatis. Berikan prompt WP di atas satu per sesi.
- **agy:** di repo ini `agy` dipakai untuk AI Analyst read-only (`--mode plan`). Gunakan untuk review/perencanaan, bukan untuk menjalankan perubahan tanpa pengawasan. Cek opsi CLI-nya sendiri; plan ini tidak mengasumsikan flag tertentu.
- Instruksi `CLAUDE.md` mewajibkan Codegraph dan Context7 bila tersedia; gunakan Context7 hanya untuk API pihak ketiga yang belum dikenal (LightGBM, scikit-learn versi terpin).
