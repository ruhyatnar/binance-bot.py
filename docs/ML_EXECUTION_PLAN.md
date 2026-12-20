# Plan Eksekusi: ML Decision Engine ("EA") untuk `binance-bot.py`

Draft untuk dikerjakan oleh Claude Code, Codex, atau agy. Turunan dari `docs/ML_ROADMAP.md` (revisi 2026-12-20). Jika ada konflik, roadmap menang.

Tracking issue: #2. Work package: #3 (WP0), #4 (WP1), #5 (WP2), #6 (WP3), #7 (WP4), #8 (WP5), #9 (WP6), #10 (WP7). WP8 bukan issue agent.

## 0. Definisi "EA" di proyek ini

EA di sini adalah **ML Decision Engine**: model menghasilkan probabilitas, decision engine mengubahnya menjadi kandidat `BUY/HOLD/NO_ENTRY`, lalu kandidat tetap lewat filter strategi, `RiskManager`, readiness gate, dan `OrderLifecycleManager` yang sudah ada. Exit tetap dikelola TP/SL/trailing/protective stop existing. Scope: Spot saja. Tahap awal: riset, shadow, paper, testnet. Mainnet bukan deliverable.

## 1. Aturan untuk semua agent

- Baca `CLAUDE.md` (`AGENTS.md` adalah symlink ke file yang sama) dan `docs/ML_ROADMAP.md` sebelum mulai.
- Satu WP = satu branch `ml/wp-N-<nama>` = satu PR. Jangan mengerjakan WP berikutnya.
- Jangan sentuh tanpa instruksi eksplisit di WP: `core/executor.py`, `core/risk_manager.py`, `core/readiness.py`, `core/ws_client.py`, `core/rest_client.py`, default `risk.*` dan `exchange.*` di config.
- `ml/` dilarang mengimpor `core.executor`, `core.ws_client`, `core.rest_client`, atau `binance_sdk_spot`. Ada test statis untuk ini (WP1).
- Default fitur baru: `enabled: false`, `shadow_only: true`, `allow_entry_signals: false`, `fail_closed: true`.
- Reuse sebelum menulis baru (indikator, `HistoricalKlineStore`, `strategy/validation.py`). Setiap logika non-trivial punya test singkat.
- Stop dan tanya manusia jika: perlu mengubah file terlarang, test existing gagal sebelum perubahan, hasil evaluasi ambigu, atau ada keinginan mengubah default risiko.
- Laporan PR wajib: ringkasan, file berubah, perintah test + output, risiko tersisa, bukti tidak ada jalur ML → order.
- Jangan klaim test lulus atau tool tersedia tanpa menjalankannya.

Perintah test: gunakan yang dipakai `.github/workflows/ci.yml` (belum diverifikasi isinya) dan `pytest` sesuai `pytest.ini`.

## 2. Peta WP dan gerbang manusia

```
WP0 Verifikasi baseline ──► [G1 review gap matrix]
WP1 ADR + kontrak + flag ──► [G2 setujui ADR: timeframe, horizon, label, biaya]
WP2 Dataset + fitur + label
WP3 Training + evaluasi temporal ──► [G3 hasil model: negatif = berhenti]
WP4 Registry + predictor + decision (shadow)
WP5 API + WebUI read-only
WP6 Shadow soak + governance ──► [G4 approval model]
WP7 Paper/testnet terkontrol (opsional) ──► [G5 persetujuan eksplisit operator]
WP8 Review kesiapan Mainnet (manusia, bukan agent)
```

Ukuran: S (kecil), M, L. Paralel (maks 2 agent): setelah G2, WP2→WP3 berjalan di jalur A; skeleton API/UI dengan data stub (bagian dari WP5) boleh jalan di jalur B. Gabungkan jalur B hanya setelah WP4 selesai.

---

## WP0 — Verifikasi baseline (S–M)

**Tujuan:** ubah status `NOT VERIFIED`/`PARTIAL` di gap matrix (roadmap §19) menjadi bukti.
**File dibaca:** `CLAUDE.md`, `pytest.ini`, `ci.yml`, `docs/OPERATIONS.md`, `main.py`, `core/config.py`, `core/risk_manager.py`, `core/executor.py`, `core/database.py`, `server/app.py`, `server/routers/risk.py`.
**Output:** `docs/ML_IMPLEMENTATION_NOTES.md` (gap matrix final dengan referensi file/test, baseline test, titik integrasi di `trading_engine_loop`, risiko).
**Acceptance:** tidak ada perubahan perilaku; semua baris matrix berstatus berbukti atau tetap `NOT VERIFIED` dengan alasan.

**Prompt agent:**
> Baca `CLAUDE.md` dan `docs/ML_ROADMAP.md` (§16–§19). Kerjakan WP0 saja. Jangan ubah kode runtime. Jalankan test/lint seperti di CI, verifikasi tiap baris `NOT VERIFIED`/`PARTIAL` di §19 dengan menunjuk test atau jalur runtime, konfirmasi titik injeksi di `trading_engine_loop`, cek mekanisme migrasi SQLite dan apakah Ruff dipakai CI. Tulis `docs/ML_IMPLEMENTATION_NOTES.md`. Laporkan file dibaca, perintah, hasil, dan yang tidak bisa diverifikasi.

**G1 (manusia):** review notes; tentukan gap non-ML mana yang dijadikan PR terpisah (mis. jitter backoff, kill switch entry-only).

## WP1 — ADR, kontrak, feature flag (M)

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

## WP2 — Dataset, fitur, label (L)

**Tujuan:** dataset reproducible tanpa leakage dari `HistoricalKlineStore`.
**Tugas:** `requirements-ml.txt` (pin eksak, `pip-audit`, job CI terpisah); `ml/features.py` (fitur MVP roadmap §4, indikator existing berbasis `Decimal` dikonversi di batas); label forward-return net biaya (§5); `ml/dataset.py` + `scripts/ml_train.py build-dataset` (Parquet, fallback CSV); laporan kualitas data.
**Test wajib:** perubahan data setelah `t` tidak mengubah fitur di `t`; candle belum close tidak masuk; label memakai bar masa depan yang tepat; parity terhadap indikator lama; dataset sintetis; NaN/Inf/duplikat/gap.
**Acceptance:** dataset sama dari input+config+versi kode yang sama; definisi dan unit fitur terdokumentasi di `docs/ML_STRATEGY.md`.

**Prompt agent:**
> Kerjakan WP2 saja. Tambah `requirements-ml.txt` dengan pin eksak (jalankan pip-audit, laporkan hasilnya), implementasi fitur/label/dataset sesuai roadmap §4–§5 dan ADR yang disetujui. Reuse `strategy/indicators.py` dan `core/history_store.py`; buat parity test jika memakai NumPy/pandas. Aplikasi harus tetap start tanpa paket ML. Jangan ubah runtime trading.

## WP3 — Training dan evaluasi temporal (L)

**Tugas:** baseline (Logistic Regression atau `HistGradientBoostingClassifier`) dan kandidat LightGBM; split kronologis + walk-forward dengan purge/embargo; preprocessing dan kalibrasi hanya di training fold; metrik klasifikasi + simulasi trading net-of-cost per fold; sensitivitas fee/slippage/threshold; hubungkan ke `strategy/validation.py` (WFO, DSR, MC, `evaluate_validation_gate`); catat jumlah eksperimen (multiple testing); artifact + metadata + checksum; status `REJECTED | RESEARCH_ONLY | APPROVED_FOR_SHADOW`.
**Acceptance:** tanpa random split; laporan per fold/symbol/regime; holdout final tidak dipakai tuning; model tidak otomatis aktif.

**Prompt agent:**
> Kerjakan WP3 saja sesuai roadmap §5–§6 dan §16.4. Bekukan kriteria penerimaan sebelum menyentuh holdout, tulis ke `docs/ML_STRATEGY.md`. Jalankan training pada data cache lokal, simpan laporan reproducible. Laporkan hasil apa adanya, termasuk jika model tidak mengalahkan baseline atau no-trade. Jangan menyetel threshold berdasarkan holdout.

**G3 (manusia):** jika tidak ada kandidat yang lolos gate, **berhenti**. Hasil negatif adalah hasil sah; jangan lanjut WP4 hanya demi menyelesaikan roadmap.

## WP4 — Registry, predictor, decision engine (shadow) (L)

**Tugas:** `ml/registry.py` (allowlist direktori, validasi metadata/schema/checksum, tolak path traversal); `ml/predictor.py` (validasi input/output, finite probabilities, timeout, fail-closed, stale check); `strategy/ai_decision.py` (HOLD default, alasan terstruktur, idempotency key `symbol/timeframe/candle_close/model_version`); tabel SQLite baru untuk prediksi/keputusan (tidak mengubah `trade_audit`/`positions`); integrasi di `trading_engine_loop` hanya untuk **mencatat**, dibungkus agar error ML tidak menghentikan loop.
**Acceptance:** shadow tercatat; tidak ada order dari ML; model error tidak mengganggu loop; `RiskManager`/`executor` tidak berubah.

**Prompt agent:**
> Kerjakan WP4 saja. Integrasi hanya mencatat prediksi/keputusan (shadow), bukan membuka posisi. Perubahan di `main.py` harus minimal, di belakang flag `ml.enabled`, dan dibungkus try/except yang fail-closed. Sertakan test: artifact corrupt, schema mismatch, model stale, NaN output, duplikat sinyal, dan bukti statis tidak ada import order API dari `ml/`.

## WP5 — API dan WebUI read-only (M)

**Tugas:** `server/routers/ml.py` (`status`, `predictions`, `metrics`, `models`; pola `risk.py`; auth existing; tanpa path/secret/trace); `webui/js/modules/ml.js` (panel di tab System/Backtest, banner `SHADOW / NOT EXECUTING`, state disabled/stale/invalid, `textContent`, tanpa tombol live).
**Test:** auth, input tidak valid, kebocoran secret/path, state kosong/stale; E2E Playwright terisolasi (`tests/e2e/isolated_server.py`) untuk panel.
**Acceptance:** UI normal saat ML mati; tidak ada kontrol eksekusi.

**Prompt agent:**
> Kerjakan WP5 saja. Ikuti pola `server/routers/risk.py`, `tests/test_fastapi_risk_routes.py`, dan konvensi WebUI (ES module, CSP `script-src 'self'`, `textContent`). Hanya endpoint GET. Tidak ada training atau eksekusi dari API.

## WP6 — Shadow soak dan governance (M, sebagian operasional)

**Tugas:** `shadow-report` (net-of-cost vs baseline non-ML, no-trade, buy-and-hold); laporan per symbol/regime/periode; kalibrasi dan drift sederhana (PSI atau mean/std) yang hanya memicu alert/fail-closed; checklist approval + rollback; champion/challenger; drill outage/restart; `docs/ML_OPERATIONS.md`.
**Catatan:** soak ini terpisah dari soak readiness Mainnet (`min_shadow_soak_trades`); tidak mengubah kriteria readiness.
**Acceptance:** laporan reproducible; hasil negatif = model tetap nonaktif.

**G4 (manusia):** approval model dan lamanya soak (angka ditetapkan manusia, bukan agent).

## WP7 — Paper/testnet terkontrol (opsional, L)

Hanya setelah G4 dan gap non-ML terkait (partial fill, rekonsiliasi, kill switch entry-only, risiko portofolio) lolos fault-injection test.
**Tugas:** kandidat sinyal masuk jalur strategi existing di belakang flag; `allow_entry_signals` hanya diaktifkan operator; Shadow Broker dulu, testnet setelah soak paper memadai; kill switch ML menghentikan entry tanpa menyentuh proteksi posisi terbuka; dokumentasi rollback.
**Acceptance:** ML tidak bisa mengubah sizing/stop/izin risiko; tidak ada aktivasi Mainnet.

**G5 (manusia):** persetujuan eksplisit per environment.

## WP8 — Kesiapan Mainnet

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
