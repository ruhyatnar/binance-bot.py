# Roadmap Pengembangan AI Crypto Trading — `binance-bot.py`

> **Status Tracker:** Untuk status milestone aktif, gate manusia, dan prioritas kerja saat ini (**Track A** Operational Stability aktif; **Track B** ML paused di G3 `STOP` dengan WP4–WP8 dibekukan; **Track C** Live/Paper Readiness future), lihat single live milestone tracker di [ML_EXECUTION_PLAN.md](ML_EXECUTION_PLAN.md). Dokumen ini tetap menjadi referensi arsitektur, invariants, dan desain target.

Dokumen eksekusi untuk Codex. Tujuan: melanjutkan repository yang sudah ada, bukan membangun ulang. Simpan sebagai `docs/ML_ROADMAP.md` (nama yang dirujuk prompt §14).

- Repository: https://github.com/ruhyatnar/binance-bot.py
- Revisi: 2026-12-20, disesuaikan dengan `main` @ `0350b85` (2026-12-16). Tujuan, invariants, dan urutan fase tidak berubah. Yang diubah: baseline, titik integrasi, struktur MVP, dependency, dan gap matrix (§19).
- Baseline yang ditinjau: `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md` (belum dibaca penuh), `config/config.example.yaml`, `requirements.txt`, `requirements-dev.txt`, `CLAUDE.md`/`AGENTS.md`, `main.py` (via dokumentasi), `core/`, `strategy/`, `server/` (termasuk `server/routers/`), daftar `tests/`, dan `.github/workflows/`.
- Cakupan review: inspeksi statis file/dokumentasi; bukan hasil menjalankan bot, audit keamanan penuh, atau verifikasi seluruh jalur runtime. Status `EXISTS` pada §19 bersumber dari dokumentasi dan keberadaan file test, bukan bukti runtime.

---

## 1. Ringkasan dan keputusan framework

### Sasaran

Menambahkan pipeline machine learning (ML) untuk menghasilkan probabilitas sinyal, decision engine yang menggabungkan hasil ML dengan indikator/filter yang sudah ada, evaluasi out-of-sample yang bebas data leakage, serta panel monitoring. Model/LLM tidak boleh melewati `RiskManager`, `Hard Readiness Arming Gate`, atau `OrderLifecycleManager`.

| Area | Framework/komponen | Keputusan |
|---|---|---|
| Runtime | Python 3.11+ | Ikuti runtime repository. |
| Exchange | `binance-sdk-spot` | Pertahankan SDK resmi yang sudah dipakai; jangan migrasi ke CCXT. |
| Async/API | `asyncio`, FastAPI, Uvicorn | Sudah menjadi fondasi aplikasi. |
| Data tabular | NumPy + pandas | Untuk dataset, feature engineering, dan evaluasi; jangan pindahkan seluruh runtime ke pandas. |
| ML baseline | scikit-learn | Pipeline, baseline, preprocessing, metrik, kalibrasi. |
| Kandidat ML | LightGBM | Gradient-boosted trees untuk data tabular; harus dibandingkan dengan baseline, bukan diasumsikan unggul. |
| Model pembanding | `HistGradientBoostingClassifier` / Logistic Regression | Baseline yang mudah direproduksi. |
| Artifact | joblib + metadata JSON | Hanya load artifact lokal tepercaya, bukan model dari URL/pengguna. |
| Persistensi | SQLite existing + direktori model berversi | Jangan menambah database baru untuk MVP. |
| Testing | pytest existing | Unit, integration, temporal/leakage, regression, safety tests. |
| Lint | Ruff; mypy bertahap bila cocok | Jangan lakukan migrasi tooling besar dalam PR fitur ML pertama. |
| UI | WebUI SPA existing | Tambah panel; jangan ganti frontend. |
| LLM | `server/ai_analyst.py` | Opsional, read-only untuk penjelasan; bukan sumber order/otoritas risiko. |

Jangan menambahkan PyTorch, TensorFlow, LangChain, vector database, MLflow server, Redis, Kafka, microservices, atau Kubernetes pada tahap awal. Tambahkan hanya jika ada kebutuhan terukur dan ADR disetujui.

### Kondisi baseline yang wajib dipahami

1. Repository sudah memiliki Binance Spot execution, Testnet, Shadow/Paper Broker, risk manager, indikator, screener, backtest/research, validasi kuantitatif, API, WebUI, SQLite, notifikasi, dan AI Analyst read-only.
2. `strategy/scanner.py` (`VolatilityDetector`) secara eksplisit didokumentasikan sebagai placeholder infrastruktur, bukan strategi dengan alpha terbukti.
3. `docs/ARCHITECTURE.md` menyatakan strategi bawaan/baseline yang dievaluasi **belum lulus** gerbang out-of-sample WFO / DSR / holdout pada BTC/SOL/XRP dengan asumsi fee dan slippage yang digunakan riset repository.
4. `server/ai_analyst.py` menjalankan CLI `agy` dalam mode plan dan bersifat read-only. Itu bukan model prediksi trading atau mesin BUY/SELL.
5. `requirements.txt` saat ditinjau belum berisi NumPy, pandas, scikit-learn, LightGBM, atau joblib. Dependency runtime dipin eksak (`==`) dengan catatan `pip-audit`; `requirements-dev.txt` memakai `>=` dan memuat `httpx2` (verifikasi keaslian paket ini). Ruff belum ada di dev requirements.
6. `config/config.example.yaml` saat ditinjau default ke `exchange.testnet: true`, `risk.paper_trading: true`, `risk.armed_for_live_orders: false`, server `127.0.0.1`.
7. Repo berkembang cepat (Wave 1–4, 14–16 Des 2026): hardening eksekusi, shadow broker, validation gate, soak watchdog. Banyak item §16 kemungkinan sudah ada; lihat §19 dan jangan dibangun ulang.
8. Jalur entry ada di `trading_engine_loop` (`main.py`): `scanner.evaluate` → `risk_manager.can_open_position` → `evaluate_portfolio_correlation` → `executor.open_position` (readiness gate dan preflight berada di dalamnya).
9. `strategy/validation.py::evaluate_validation_gate` punya default `min_pf=1.20`, `min_dsr=0.90`, `min_folds=4`, `min_trades=30`, `require_embargo=True`, `min_net_pnl > 0`. Pakai sebagai titik awal gate model ML, bukan membuat angka baru.
10. Kline primer `1m` (MTF `15m`). Indikator existing berbasis `Decimal`. `AGENTS.md` (symlink ke `CLAUDE.md`) mewajibkan reuse komponen dan kode minimal (YAGNI).
11. Readiness check #6 membaca trade tertutup dari shadow broker. Shadow prediksi ML tidak menghasilkan trade, sehingga tidak menggantikan soak tersebut.

**Kesimpulan:** target tahap awal adalah riset, shadow, paper, dan testnet. Bukan mengaktifkan mainnet.

---

## 2. Arsitektur target dan invariants

```text
Binance market data / HistoricalKlineStore
                 |
                 v
       Dataset + Feature Builder
                 |
                 v
       Trained ML Probability Model
                 |
                 v
     AI/ML Signal & Decision Engine
                 |
        Existing strategy filters
                 |
                 v
       Existing RiskManager (gate)
                 |
                 v
  Existing OrderLifecycleManager (execution)
                 |
                 v
       Existing DB / audit / WebUI
```

### Invariants yang tidak boleh dilanggar

- Model hanya menghasilkan probabilitas/score dan metadata. Model **tidak** mengirim order.
- Decision Engine hanya menghasilkan kandidat `BUY`, `HOLD`, atau `NO_ENTRY`. Eksekusi tetap melalui jalur yang ada.
- Semua entry harus melewati filter strategi, `RiskManager`, pemeriksaan saldo/ukuran order, preflight, dan readiness gate existing.
- Tidak boleh ada jalur baru yang memanggil Binance order API langsung dari modul ML, endpoint, dashboard, atau LLM.
- Default fitur baru: `enabled: false`, `shadow_only: true`, `fail_closed: true`; tidak mengubah perilaku strategi lama.
- Model tidak tersedia, stale, gagal load, schema mismatch, atau output NaN/Inf => **fail closed**, tidak ada sinyal entry ML.
- Candle belum selesai tidak boleh digunakan sebagai candle keputusan default.
- Gunakan UTC; pisahkan `feature_time`, `decision_time`, dan `label_end_time`.
- Jangan mengubah default konfigurasi risiko existing demi ML.

### Kontrak prediksi minimum

```json
{
  "symbol": "BTCUSDT",
  "timeframe": "1m",
  "feature_time": "2026-01-01T12:00:00Z",
  "model_id": "lgbm-btcusdt-1m-v1",
  "model_version": "1",
  "probability_up": 0.61,
  "probability_down": 0.24,
  "probability_neutral": 0.15,
  "expected_return_bps": 8.2,
  "status": "ok"
}
```

Ini contoh struktur, bukan nilai hasil atau threshold trading. Validasi probabilitas finite, dalam [0,1], dan jumlah kelas mendekati 1. Jika model binary, dokumentasikan kelas yang tersedia; jangan mengarang probabilitas neutral.

---

## 3. Struktur modul yang disarankan (MVP ramping)

`AGENTS.md` repo mewajibkan reuse dan kode minimal. Mulai dari struktur di bawah; pecah file hanya saat ukuran atau kompleksitas menuntut. Sesuaikan dengan struktur aktual dan jangan memindahkan modul existing.

```text
ml/
  __init__.py
  schemas.py        # FeatureRow, Prediction, ModelMetadata, Decision
  features.py       # fitur + label (pisah ke feature_builder.py/labels.py bila membesar)
  dataset.py        # dataset builder dari HistoricalKlineStore
  train.py          # training + evaluasi temporal (kalibrasi, metrik, simulasi biaya)
  registry.py       # simpan/muat model + metadata + checksum
  predictor.py      # inference runtime
strategy/
  ai_decision.py    # prediksi ML + filter/regime existing -> kandidat BUY/HOLD/NO_ENTRY
server/routers/
  ml.py             # endpoint read-only (pola server/routers/risk.py)
webui/js/modules/
  ml.js             # panel ML (modul ES, tanpa build step)
scripts/
  ml_train.py       # subcommand: build-dataset, train, evaluate, shadow-report
tests/
  test_ml_*.py      # ikuti pola tests/ yang datar; cek pytest.ini
docs/
  ML_ROADMAP.md, ML_IMPLEMENTATION_NOTES.md, ML_STRATEGY.md, ML_OPERATIONS.md, adr/
models/             # artifact lokal, di-.gitignore (kecuali .gitkeep)
requirements-ml.txt # dependency ML, pin eksak
```

Struktur penuh versi sebelumnya (`feature_builder.py`, `labels.py`, `evaluate.py`, `drift.py`, `strategy/ml_signal.py`, empat skrip terpisah) tetap boleh dipakai pada fase lanjut bila terbukti perlu.

Jangan commit model artifact besar atau rahasia ke Git. `.gitignore` saat ini hanya mengabaikan `data/`, `keys/`, `*.db`, dll., jadi tambahkan aturan `models/*` dengan pengecualian `.gitkeep`.

---

## 4. Data dan feature engineering

### Sumber data

Prioritaskan `core/history_store.py` / `HistoricalKlineStore` dan downloader yang sudah ada. Cek interval dan rentang yang tersedia di `data/market_history.db` (via `main.py download-data`) sebelum menetapkan timeframe. Data live hanya untuk inference/shadow setelah kualitas feed diverifikasi. L2/orderbook adalah fitur fase lanjutan, bukan syarat MVP.

Dataset minimum: symbol, timeframe, open time, close time, OHLCV, quote volume jika tersedia, sumber data. Validasi duplikasi, urutan timestamp, candle hilang, nilai tidak valid, dan candle belum selesai.

Jangan menganggap data Testnet mewakili likuiditas/fill Mainnet. Backtest/paper harus memakai biaya dan slippage konservatif serta mencatat asumsi friksi.

### Fitur MVP

- Return 1/3/6/12 candle; log return bila sesuai.
- Trend: jarak close terhadap EMA20/EMA50 dan slope EMA.
- Momentum: RSI(14), MACD line/signal/histogram bila definisinya konsisten.
- Volatilitas: ATR(14), ATR%, rolling standard deviation return.
- Volume: volume relatif terhadap rolling mean/median, quote-volume change.
- Candle: body/range, close location, upper/lower wick ratio.
- Regime: trend/sideways/volatile dari data historis saja.
- Market context: BTC return/regime untuk altcoin hanya dengan timestamp alignment benar.
- Biaya: spread/fee/slippage estimate jika tersedia dan relevan terhadap expected net return.

Gunakan ulang indikator existing bila definisi dan hasilnya cocok. Jika perlu NumPy/pandas, buat parity tests terhadap indikator lama. Jangan membuat dua definisi RSI/ATR/EMA yang berbeda tanpa dokumentasi. Indikator existing (`ema`, `sma`, `wilder_rsi`, `atr`, `adx` di `strategy/indicators.py`) berbasis `Decimal`; konversi ke float hanya di batas feature builder dan didokumentasikan.

### Data contract

- Satu baris per `(symbol, timeframe, candle_close_time)`.
- Kolom metadata tidak boleh ikut menjadi fitur secara tidak sengaja.
- Urutkan kronologis sebelum feature engineering.
- Rolling features hanya melihat candle sampai candle keputusan.
- Catat `feature_schema_version` dan urutan nama fitur.
- Dataset dapat direproduksi dari rentang data, config, versi kode, dan versi schema.

---

## 5. Label dan pencegahan data leakage

Buat dokumen keputusan label sebelum training.

### Label MVP

Mulai dengan klasifikasi forward return setelah horizon tertentu, setelah biaya dua sisi dan estimasi slippage:

- Harga referensi: close candle yang selesai pada waktu `t`.
- Harga outcome: close pada `t + H` candle, `H` ditentukan config.
- `UP`: net forward return lebih besar dari positive threshold.
- `DOWN`: net forward return lebih kecil dari negative threshold.
- `NEUTRAL`: di antara keduanya.

Horizon dan threshold adalah parameter eksperimen, bukan nilai universal. Uji horizon terpisah dan perhitungkan multiple testing saat memilih hasil terbaik.

### Leakage checks wajib

- Jangan random train/test split untuk time series.
- Gunakan chronological split dan walk-forward, dengan purge/embargo sesuai overlap label.
- Preprocessing, scaler, feature selection, dan calibration hanya di-fit pada training fold.
- Tidak boleh memakai candle masa depan untuk fitur, regime, universe selection, atau normalisasi.
- Hindari target overlap antar fold tanpa purge/embargo.
- Uji label dengan dataset sintetis.
- Pastikan candle keputusan sudah close.
- Jangan tuning dengan holdout final. Holdout final hanya untuk evaluasi kandidat yang sudah dibekukan.

---

## 6. Training, evaluasi, dan model registry

### Model

1. Baseline wajib: Logistic Regression atau `HistGradientBoostingClassifier`.
2. Kandidat: LightGBM classifier.
3. Bandingkan dengan strategi non-ML existing.
4. Pilih model hanya jika meningkatkan metrik net-of-cost dan stabilitas out-of-sample, bukan sekadar accuracy.

Jangan pasang dependency ML ke jalur runtime sebelum pipeline training dan test lulus. Gunakan `requirements-ml.txt` terpisah dengan pin eksak (`==`) mengikuti pola `requirements.txt`; `requirements.txt` dan `install.sh` runtime tidak berubah sampai Phase 4. Jalankan `pip-audit` sebelum mem-pin. Aplikasi harus tetap start tanpa paket ML (import lazy/guarded).

### Evaluasi wajib

- ROC-AUC dan PR-AUC (sertakan prevalence baseline).
- Log loss dan Brier score.
- Reliability/calibration bins atau plot.
- Confusion matrix, precision, recall per kelas.
- Return strategi setelah fee, slippage, spread, dan asumsi latency.
- Profit factor, expectancy, max drawdown, turnover, jumlah trade.
- Performa per symbol, timeframe, regime, dan periode.
- Sensitivitas threshold dan biaya.
- WFO fold-by-fold, bukan hanya rata-rata.
- Gunakan DSR / holdout / Monte Carlo dari `strategy/validation.py` jika kompatibel. Mulai dari default `evaluate_validation_gate` (`min_pf=1.20`, `min_dsr=0.90`, `min_folds=4`, `min_trades=30`, embargo wajib, net PnL > 0), lalu bekukan kriteria sebelum menyentuh holdout.

Accuracy bukan metrik penerimaan strategi. Evaluasi model sebagai bagian dari simulasi kebijakan trading.

### Model registry

Struktur yang disarankan:

```text
models/<model_id>/
  model.joblib
  metadata.json
  metrics.json
  feature_schema.json
```

Metadata wajib: model ID/version, training time UTC, git SHA, symbols, timeframe, label/horizon/threshold, rentang data train/validation/holdout, nama dan urutan fitur, dependency versions, parameter training, metrik per fold/holdout, checksum artifact.

Model aktif dipilih eksplisit melalui config. Jangan otomatis mengganti model aktif setelah training. Tolak model dengan schema tidak cocok. Jangan menerima model artifact dari URL/path yang tidak di-allowlist.

---

## 7. ML Signal dan Decision Engine

`ml/predictor.py` menghasilkan prediksi terstruktur. `strategy/ml_signal.py` mengadaptasi prediksi menjadi kandidat sinyal. `strategy/ai_decision.py` menggabungkan:

- probabilitas ML;
- indikator/filter strategi existing;
- regime / MTF;
- spread, fee-to-target, candle quality, chase/knife guards;
- status data/model dan confidence calibration.

### Aturan

- Default `HOLD` jika data/model invalid, confidence tidak memadai, regime tidak sesuai, atau filter existing menolak.
- Threshold `p_up`, expected return minimum, dan margin antar kelas configurable dan dievaluasi WFO; jangan hardcode nilai yang seolah terbukti.
- `BUY` hanya kandidat entry, bukan perintah order.
- `SELL` pada MVP tidak mengambil alih exit posisi existing. TP/SL/trailing/exchange stop tetap otoritatif.
- Output menyertakan alasan terstruktur: `model_probability_below_threshold`, `spread_filter_rejected`, `regime_not_supported`, `model_stale`, dll.
- Sinyal idempotent berdasarkan symbol/timeframe/candle close/model version.
- LLM tidak pernah menjadi otoritas BUY/SELL.

### Integrasi

Titik integrasi kandidat adalah `trading_engine_loop` di `main.py`, setelah `scanner.evaluate` dan sebelum/bersama `risk_manager.can_open_position` serta `evaluate_portfolio_correlation`, tanpa menyentuh `executor.open_position`. Konfirmasi di Phase 0. Jika menambah config field, sinkronkan dataclass di `core/config.py` (`AppConfig` dan turunannya), `load_config()`, `validate_and_apply_runtime_patch()`, `editable_config_payload()`, `config/config.example.yaml`, `webui/js/modules/config-drawer.js`, dan tests mengikuti pola repository.

---

## 8. Konfigurasi usulan

Selaraskan nama final dengan konvensi `core/config.py`.

```yaml
ml:
  enabled: false
  shadow_only: true
  model_id: ""
  model_path: "models"
  timeframe: "1m"   # placeholder; final ditetapkan ADR (repo: kline 1m, MTF 15m)
  prediction_max_age_seconds: 600
  fail_closed: true
  log_predictions: true
  min_probability_up: 0.60   # placeholder eksperimen, bukan rekomendasi trading
  min_expected_return_bps: 0.0
  min_probability_margin: 0.10
  allow_entry_signals: false
  symbols: []
```

Nilai threshold di atas hanya placeholder untuk unit/config tests. Jangan aktifkan entry berdasarkan angka tersebut tanpa laporan WFO/holdout. `allow_entry_signals` tetap false pada seluruh environment awal. `shadow_only` hanya mencatat keputusan tanpa mengubah order. Config invalid harus ditolak, bukan fallback diam-diam ke nilai agresif.

---

## 9. API dan WebUI

### API read-only MVP

Tambahkan sebagai router baru `server/routers/ml.py` (ikuti `server/routers/risk.py` dan `tests/test_fastapi_risk_routes.py`; jangan menambah ke `server/app.py` yang sudah besar), memakai auth dan response existing:

- `GET /api/v1/ml/status`: enabled/shadow state, model aktif, schema version, last prediction, stale/error status.
- `GET /api/v1/ml/predictions`: prediksi terbaru per symbol/timeframe.
- `GET /api/v1/ml/metrics`: metrik model dan shadow performance.
- `GET /api/v1/ml/models`: daftar model lokal dan status validasi.
- Opsional `POST /api/v1/ml/evaluate`: memicu evaluasi offline terbatas. Jangan sediakan training arbitrer atau shell execution dari API.

Jangan mengekspos filesystem path sensitif, secrets, environment variables, atau exception trace penuh. Semua endpoint memakai auth existing dan validasi input.

### WebUI

Tambahkan panel pada tab System atau Backtest sebagai modul ES baru `webui/js/modules/ml.js` (tanpa build step, patuhi CSP `script-src 'self'`, render dengan `textContent`, ikuti pola cache-buster `?v=`):

- model aktif/schema version;
- status: loaded, disabled, stale, invalid;
- probabilitas kelas dan expected return;
- alasan HOLD/BUY candidate;
- shadow signal count, win rate/expectancy net-of-cost, drawdown;
- waktu update data/model;
- banner jelas `SHADOW / NOT EXECUTING`.

Tidak boleh ada tombol “Enable live AI” pada MVP. UI harus tetap berjalan ketika dependency ML/model tidak tersedia.

---

## 10. Shadow mode, observability, dan drift

Sebelum sinyal ML memengaruhi entry:

- Model menerima data live yang sudah close.
- Simpan prediksi, model version, feature schema, keputusan, dan alasan.
- Jangan kirim order dari sinyal ML.
- Evaluasi outcome setelah horizon label selesai.
- Bandingkan sinyal ML dengan strategi baseline.
- Hitung metrik net-of-cost.
- Pantau missing/stale feed, distribusi fitur, prediksi, kalibrasi, drift.
- Alert jika model unavailable, schema berubah, feed stale, fitur bergeser, atau performa memburuk.
- Shadow ML hanya mencatat prediksi. Soak readiness Mainnet (`min_shadow_soak_trades`, net PnL > 0) tetap berasal dari shadow broker dan tidak diganti laporan ini. Tidak ada kriteria readiness yang diubah.

Drift fase awal cukup statistik sederhana (misalnya PSI atau perubahan mean/std dibanding baseline training). Drift hanya memicu alert dan/atau mematikan sinyal ML fail-closed. Jangan auto retrain atau auto-switch model.

---

## 11. Tahapan implementasi untuk Codex

Kerjakan per fase dalam PR/commit kecil. Selesaikan dan uji satu fase sebelum lanjut. Jangan menggabungkan roadmap menjadi satu perubahan besar. Repo saat ini hanya punya branch `main` dengan commit langsung; gunakan branch `ml/phase-N` + PR dan tunggu CI hijau (`.github/workflows/ci.yml`) sebelum merge.

### Phase 0 — Verifikasi baseline (dipersempit)

Sebagian audit sudah terdokumentasi di `docs/ARCHITECTURE.md` dan gap matrix §19. Dokumentasi bukan bukti, jadi fase ini memverifikasi, bukan mengulang dari nol.

**Tugas**
- Baca `CLAUDE.md` (`AGENTS.md`), `pytest.ini`, `.github/workflows/ci.yml`, `docs/OPERATIONS.md`, `main.py`, `core/config.py`, `core/risk_manager.py`, `core/executor.py`, `core/history_store.py`, `core/database.py`, `server/app.py`, dan `server/routers/risk.py`.
- Jalankan test suite dan lint yang memang dikonfigurasi di CI. Catat baseline test, branch, commit SHA.
- Verifikasi setiap baris `NOT VERIFIED` dan `PARTIAL` di §19 dengan menunjuk test atau jalur runtime. Perbarui status.
- Konfirmasi titik injeksi di `trading_engine_loop` dan pastikan modul ML tidak perlu mengimpor `core/executor.py`.
- Jangan ubah perilaku trading.

**Acceptance**
- `docs/ML_IMPLEMENTATION_NOTES.md` berisi arsitektur aktual, baseline tests, gap matrix final dengan bukti, titik integrasi, dan risiko.
- Tidak ada perubahan perilaku trading.

### Phase 1 — Kontrak ML dan feature flag

**Tugas**
- Tambah typed schemas `Prediction`, `ModelMetadata`, `FeatureRow`, `Decision`.
- Tambah section `ml` default off/fail-closed ke dataclass/config loader dan YAML example.
- Sinkronkan validasi lintas-field dan editable config API sesuai pola repository.
- Tests: defaults, invalid values, unknown model, stale prediction, serialization.
- Jangan ubah scanner/executor behavior.
- Tulis ADR §16.8 di `docs/adr/` (termasuk timeframe; repo memakai 1m/15m).
- Tambah `models/*` (kecuali `.gitkeep`) ke `.gitignore`.

**Acceptance**
- Config lama tetap terbaca; startup tanpa model ML tetap normal.
- Semua fitur ML nonaktif default; tidak ada order path baru.

### Phase 2 — Dataset dan feature engineering

**Tugas**
- Tambah `requirements-ml.txt` (NumPy, pandas, scikit-learn, LightGBM, joblib) dengan pin eksak kompatibel Python 3.11+ setelah diuji dan `pip-audit`. Tambah job CI terpisah untuk test ML; runtime tanpa ML tetap harus lulus.
- Gunakan `HistoricalKlineStore`/downloader existing.
- Implementasi fitur MVP deterministik dan schema versioning.
- Implementasi label dengan horizon/biaya configurable.
- CLI membangun dataset Parquet jika dependency tersedia, CSV fallback.
- Report kualitas data: missing bars, duplicates, gaps, invalid rows, class balance.
- Tests leakage, time alignment, parity indikator.

**Acceptance**
- Dataset reproducible; fitur tidak melihat data setelah feature timestamp.
- Candle belum close tidak masuk dataset default.
- Definisi dan unit semua fitur terdokumentasi.

### Phase 3 — Training baseline dan evaluasi temporal

**Tugas**
- Implementasi baseline sklearn dan kandidat LightGBM.
- Chronological train/validation/holdout dan walk-forward split dengan purge/embargo untuk label overlap.
- Fit preprocessing/calibration hanya di training fold.
- Metrics/report dan cost-aware strategy simulation.
- Hubungkan WFO/DSR/holdout ke utilitas validasi existing bila kompatibel.
- Simpan artifact, metadata, metrics, schema, checksum.
- CLI `ml_train.py` dan `ml_evaluate.py`.
- Jangan otomatis menjadikan model terbaru aktif.

**Acceptance**
- Training reproducible, tidak ada random split.
- Report memuat metrik klasifikasi dan trading net-of-cost per fold.
- Model gagal validasi tidak eligible; order flow tidak berubah.

### Phase 4 — Predictor dan Decision Engine (shadow only)

**Tugas**
- Registry loader memvalidasi metadata/schema/checksum.
- Predictor memvalidasi input/output, timeout, finite probabilities.
- Decision engine menggabungkan ML dengan filter/regime existing.
- Default HOLD saat model/data invalid atau stale.
- Integrasi hanya untuk mencatat shadow predictions/decisions.
- Simpan prediksi/keputusan di SQLite melalui migration aman/backward-compatible. Verifikasi dulu mekanisme migrasi skema di `core/database.py`; tambah tabel baru dan jangan ubah `trade_audit`/`positions`.
- Idempotency key dan deduplication.

**Acceptance**
- Shadow predictions tercatat dan dapat dibaca.
- Tidak ada sinyal ML membuat order.
- Model error tidak menghentikan trading loop; RiskManager/Executor tidak dilewati atau diubah.

### Phase 5 — API dan dashboard

**Tugas**
- Endpoint status, predictions, metrics, models (read-only).
- Panel UI berlabel shadow-only dan model health.
- Ikuti auth, response, escaping, sanitization existing.
- Tests auth, invalid model path, secret leakage, empty/stale states.

**Acceptance**
- Endpoint protected, tidak membocorkan secret/path.
- UI benar saat ML disabled/unavailable; tidak ada kontrol live execution.

### Phase 6 — Shadow evaluation dan governance

**Tugas**
- Jalankan shadow soak pada candle close.
- Bandingkan baseline strategy dan benchmark sederhana.
- Hitung hasil setelah fee/slippage/spread/latency.
- Laporan per symbol/regime/periode, calibration, drift, failure rate.
- Model approval checklist dan rollback.
- Jangan auto retrain/deploy/switch.

**Acceptance**
- Laporan soak reproducible.
- Validation gates relevan lulus pada data out-of-sample yang tidak dipakai tuning.
- Hasil negatif berarti model tetap nonaktif.
- Model/data failure fail-closed.

### Phase 7 — Controlled paper/testnet integration (opsional, persetujuan eksplisit)

Hanya setelah Phase 0–6 direview.

**Tugas**
- Integrasikan kandidat sinyal melalui jalur strategi existing dengan feature flag.
- Pertahankan RiskManager, preflight, readiness gate, order lifecycle, stop protection, reconciliation, panic exit.
- Shadow Broker dulu; Spot Testnet setelah paper soak memadai.
- Kill switch ML menonaktifkan entry ML, tetapi tidak mematikan proteksi posisi terbuka.
- Dokumentasikan rollback model/config.

**Acceptance**
- Paper/testnet hanya aktif dengan persetujuan operator eksplisit.
- ML tidak dapat mengubah sizing melewati RiskManager.
- Kill switch menghentikan entry ML; proteksi exit existing tetap aktif.
- Tidak ada pengaktifan Mainnet otomatis.

### Phase 8 — Mainnet readiness review (bukan implementasi otomatis)

Mainnet bukan deliverable Codex default. Butuh keputusan manusia dan review independen. Jangan ubah `armed_for_live_orders`, `paper_trading`, `exchange.testnet`, atau readiness gate secara otomatis. Strategi bawaan repository didokumentasikan belum lolos out-of-sample; hal ini harus ditangani sebelum pertimbangan dana nyata.

---

## 12. Matriks pengujian wajib

### Unit
- Feature calculation dengan fixture OHLCV.
- Timestamp boundary dan candle close.
- Label horizon/threshold/fee.
- Missing values, NaN, Inf, zero volume, duplicate bars.
- Prediction schema dan probability bounds.
- Metadata/schema mismatch, stale prediction, model unavailable.
- Decision rules untuk setiap alasan HOLD.
- Idempotency key.

### Temporal / leakage
- Mengubah data setelah waktu `t` tidak boleh mengubah fitur pada `t`.
- Label memakai bar masa depan yang tepat.
- Train fold tidak overlap dengan validation/holdout setelah purge/embargo.
- Preprocessing tidak fit pada validation/test.
- Holdout tidak dipakai tuning.
- Training dengan seed/input sama konsisten dalam toleransi terdokumentasi.

### Integration
- Historical store → dataset → feature builder.
- Dataset → training → registry → predictor.
- Predictor → decision engine → shadow store.
- API status/predictions/metrics dengan auth.
- WebUI saat model enabled/disabled/stale.
- Model error tidak merusak scanner/trading loop.
- Tidak ada pemanggilan order API dari modul ML.

### Regression / safety
- Seluruh test suite repository lulus.
- Paper Broker dan Spot Testnet behavior existing tidak berubah.
- Readiness arming gate tetap aktif.
- RiskManager tetap satu-satunya otoritas risk sizing/entry permission.
- Static/code search memastikan `ml/` tidak mengimpor/memanggil executor atau Binance order endpoints.
- Secrets tidak masuk dataset, prompt, log, metrics, atau model metadata.

---

## 13. Definition of Done

- [ ] Existing test suite lulus.
- [ ] ML default off, shadow-only, fail-closed.
- [ ] Dataset dan label terdokumentasi serta reproducible.
- [ ] Leakage tests lulus.
- [ ] Baseline model dan kandidat LightGBM dibandingkan secara temporal.
- [ ] Report evaluasi menyertakan biaya dan metrik per fold.
- [ ] Registry memvalidasi metadata/schema/checksum.
- [ ] Predictor aman terhadap model/data error.
- [ ] Decision Engine hanya menghasilkan keputusan kandidat.
- [ ] Shadow predictions/decisions tersimpan dan tampil di API/UI.
- [ ] Tidak ada jalur ML → order bypass.
- [ ] Dokumen operasi, config, rollback, dan model approval diperbarui.
- [ ] Shadow soak dan validation gates dilaporkan; hasil negatif membuat fitur tetap nonaktif.

---

## 14. Prompt awal untuk Codex

Buka repository di Codex, lalu jalankan prompt ini:

> Baca `CLAUDE.md` (`AGENTS.md` adalah symlink), `docs/ML_ROADMAP.md` (termasuk §16–§19), `docs/ARCHITECTURE.md`, `docs/OPERATIONS.md`, `pytest.ini`, dan `.github/workflows/ci.yml`. Kerjakan **Phase 0 saja** terlebih dahulu. Jangan implementasikan ML, jangan ubah konfigurasi trading, order execution, risk manager, readiness gate, atau default live/testnet. Verifikasi setiap baris `NOT VERIFIED`/`PARTIAL` dan klaim `EXISTS` pada §19 dengan menunjuk test atau jalur runtime, mencakup position lifecycle, portfolio risk, exchange failure modes, security, deployment, observability, backup/restore, dan operator runbooks. Jalankan test/lint yang dikonfigurasi di CI, petakan jalur `trading_engine_loop` → risk manager → executor, lalu buat `docs/ML_IMPLEMENTATION_NOTES.md` berisi gap matrix final, baseline test, titik integrasi paling aman, dan risiko. Laporkan file yang dibaca, perintah yang dijalankan, hasil test, dan hal yang tidak dapat diverifikasi. Tunggu persetujuan sebelum Phase 1.

Untuk fase berikutnya:

> Implementasikan Phase N dari `docs/ML_ROADMAP.md` saja. Ikuti acceptance criteria fase tersebut. Pertahankan backward compatibility dan default aman. Jangan mengerjakan fase berikutnya. Jalankan test relevan dan regression suite yang memungkinkan. Tampilkan ringkasan perubahan, file yang berubah, test command/output, risiko tersisa, dan bukti bahwa tidak ada jalur ML yang melewati RiskManager/OrderLifecycleManager.

---

## 15. Referensi baseline

- [Repository](https://github.com/ruhyatnar/binance-bot.py)
- [Arsitektur](https://github.com/ruhyatnar/binance-bot.py/blob/main/docs/ARCHITECTURE.md)
- [Panduan operasional](https://github.com/ruhyatnar/binance-bot.py/blob/main/docs/OPERATIONS.md)
- [Contoh konfigurasi](https://github.com/ruhyatnar/binance-bot.py/blob/main/config/config.example.yaml)
- [Dependencies](https://github.com/ruhyatnar/binance-bot.py/blob/main/requirements.txt)
- [Scanner](https://github.com/ruhyatnar/binance-bot.py/blob/main/strategy/scanner.py)
- [Indikator](https://github.com/ruhyatnar/binance-bot.py/blob/main/strategy/indicators.py)
- [Validasi kuantitatif](https://github.com/ruhyatnar/binance-bot.py/blob/main/strategy/validation.py)
- [AI Analyst read-only](https://github.com/ruhyatnar/binance-bot.py/blob/main/server/ai_analyst.py)
- [Router risk (pola router baru)](https://github.com/ruhyatnar/binance-bot.py/blob/main/server/routers/risk.py)
- [Aturan agent repo](https://github.com/ruhyatnar/binance-bot.py/blob/main/CLAUDE.md)
- [CI](https://github.com/ruhyatnar/binance-bot.py/blob/main/.github/workflows/ci.yml)
- [Entrypoint](https://github.com/ruhyatnar/binance-bot.py/blob/main/main.py)

---

## 16. Addendum hasil pemeriksaan kelengkapan — wajib diintegrasikan

Bagian ini melengkapi fase dan acceptance criteria sebelumnya. Codex harus membaca bagian ini bersama seluruh roadmap; Phase 0–8 saja belum mencakup seluruh kesiapan operasional.

### 16.1 Portfolio-level risk dan position lifecycle

RiskManager tetap menjadi satu-satunya otoritas risiko. Pastikan pemeriksaan dilakukan pada level order dan keseluruhan portofolio:
- Batas risiko per trade, total open risk, total notional/exposure, jumlah posisi, dan konsentrasi per aset.
- Batas eksposur untuk aset berkorelasi; beberapa pair yang bergerak serupa tidak boleh dianggap risiko independen.
- Batas kerugian harian/mingguan, cooldown setelah loss beruntun, serta perilaku ketika equity/balance tidak dapat diverifikasi.
- Definisi konsisten untuk equity, available/reserved balance, realized/unrealized PnL, fee, dan open risk.
- Aturan konflik sinyal serentak, sinyal berlawanan pada simbol sama, dan sinyal ketika posisi sudah terbuka.
- Position state machine eksplisit: entry pending, partially filled, open, exit pending, partially exited, closed, cancel/reject, unknown/reconciliation required.
- Jangan membuka posisi baru jika status order/posisi sebelumnya belum dapat direkonsiliasi.
- ML tidak boleh mengubah sizing, stop, atau izin risiko. Semua usulan harus divalidasi RiskManager dan aturan posisi existing.

**Acceptance:** tests membuktikan batas risiko portofolio tidak bisa dilewati oleh banyak sinyal serentak, sinyal duplikat, restart, atau status order yang belum pasti.

### 16.2 Exchange connectivity dan order safety

Audit kemampuan yang sudah ada sebelum menambah implementasi. Pertahankan fitur existing dan tutup hanya gap yang terbukti:
- Sinkronisasi waktu server dan penanganan timestamp/`recvWindow`.
- Rate-limit handling, exponential backoff dengan jitter, dan pemisahan error sementara/permanen.
- WebSocket reconnect, heartbeat, resubscribe, sequence/gap detection bila relevan, dan fallback REST untuk rekonsiliasi.
- Validasi symbol filters: tick size, step size, min/max quantity, min notional, precision, status trading, dan saldo.
- Idempotent client order ID; jangan mengirim ulang order secara buta setelah timeout karena order pertama mungkin sudah diterima.
- Tangani partial fill, cancel race, reject, timeout, status eksekusi unknown, fee asset, dan event status terlambat.
- Setelah koneksi pulih/restart, rekonsiliasi open orders, fills, balances, posisi internal, dan protective orders sebelum entry baru.
- Verifikasi proteksi exit exchange-side tetap ada ketika proses lokal berhenti; dokumentasikan fallback jika proteksi gagal dibuat/dibatalkan.
- Uji kondisi REST tersedia tetapi WebSocket putus, dan sebaliknya.

**Acceptance:** fault-injection tests untuk timeout, duplicate event, reconnect, partial fill, cancel race, rate limit, dan restart. Tidak boleh ada duplicate order atau asumsi posisi yang tidak terverifikasi.

### 16.3 Security dan threat model

- API key Binance memakai izin minimum; withdrawal permission nonaktif. Pisahkan key Testnet dan Mainnet.
- Secret hanya melalui mekanisme aman existing; jangan taruh di YAML, Git, database, model metadata, prompt LLM, atau log.
- Redaksi secret pada exception, HTTP response, notifikasi, dan diagnostic report.
- Batasi dashboard/API ke jaringan tepercaya; evaluasi auth, session, CORS, CSRF, TLS/reverse proxy, dan rate limiting sesuai deployment.
- Jangan expose development server/dashboard tanpa auth ke internet publik.
- Validasi path model untuk mencegah path traversal; hanya load artifact lokal dari direktori allowlist.
- Perlakukan dataset, model file, pesan notifikasi, dan output LLM sebagai input tidak tepercaya.
- Pin dependency dan audit security advisory sebelum deployment; hindari upgrade massal tanpa regression tests.
- Dokumentasikan threat model, rotasi/revokasi API key, dan respons jika secret bocor.

**Acceptance:** security tests memastikan secret tidak bocor, path model dibatasi, endpoint terproteksi, dan live config tidak aktif karena default/fallback tak disengaja.

### 16.4 Model validation, robustness, dan promotion gates

- Bandingkan dengan no-trade, buy-and-hold yang relevan, dan strategi non-ML existing.
- Uji periode trend naik/turun, sideways, volatilitas tinggi/rendah, serta periode yang tidak digunakan saat development.
- Sensitivity analysis fee, spread, slippage, latency, threshold, dan parameter eksekusi.
- Laporkan distribusi hasil per fold/periode/symbol, bukan hanya angka agregat; tandai hasil yang bergantung pada sedikit trade atau satu periode.
- Gunakan confidence interval/bootstrapping atau metode robust yang sesuai; hindari klaim unggul dari sampel kecil.
- Catat jumlah eksperimen yang dicoba dan kendalikan multiple testing/data snooping.
- Tetapkan minimum sample/trade count dan data-quality gates berdasarkan data dan tujuan sistem, bukan angka asal.
- Evaluasi kalibrasi probabilitas per kelas/regime; probabilitas tidak terkalibrasi tidak boleh diperlakukan sebagai confidence.
- Pisahkan kelulusan statistik model dari kelayakan strategi setelah biaya dan batas risiko.
- Promotion gate membandingkan kandidat dengan model aktif dan baseline; holdout final tidak disentuh selama tuning.

**Acceptance:** setiap kandidat menghasilkan laporan reproducible dan status `REJECTED`, `RESEARCH_ONLY`, atau `APPROVED_FOR_SHADOW`. Kelulusan tidak otomatis memberi izin paper, testnet, atau live.

### 16.5 Model lifecycle dan governance

- Model aktif dipilih eksplisit; training tidak pernah mengganti model aktif otomatis.
- Setiap model memiliki immutable version, checksum, git SHA, data range, feature schema, dependency versions, parameter, dan laporan evaluasi.
- Pisahkan champion dan challenger; challenger hanya berjalan shadow sampai disetujui.
- Sediakan rollback ke model sebelumnya dan prosedur menonaktifkan ML tanpa menghentikan proteksi posisi.
- Retraining hanya dijalankan operator/terjadwal dengan persetujuan; tidak ada online learning atau auto-retraining pada MVP.
- Drift, perubahan calibration, error, data quality failure, atau penurunan net performance memicu investigasi/alert.
- Model dengan schema mismatch, stale/corrupt artifact, atau metadata tidak lengkap harus ditolak.
- Simpan audit siapa/kapan menyetujui perubahan model/config tanpa menyimpan secret.

**Acceptance:** uji upgrade, rollback, artifact corrupt, schema mismatch, dan restart dengan model aktif.

### 16.6 Operasional, monitoring, dan disaster recovery

Perluas `docs/ML_OPERATIONS.md` dan runbook existing:
- Health status proses, REST/WebSocket, freshness market data, database, model load, prediction latency, dan error rate.
- Pisahkan metrik operasional dari metrik strategi: reconnect count, API error/rate-limit, queue lag, stale feed, inference latency, missed candle, reconciliation mismatch.
- Alert actionable dengan deduplication/cooldown.
- Startup aman: validasi config/secrets → koneksi → sinkronisasi waktu → rekonsiliasi exchange state → verifikasi protective orders → warm data/model → readiness checks → baru izinkan entry.
- Shutdown aman; jangan membatalkan proteksi posisi hanya karena aplikasi berhenti.
- Backup SQLite konsisten, retensi, integrity check, dan uji restore. Backup model/config/audit secara terpisah.
- Pantau disk space, log rotation, database growth/WAL checkpoint, dan retensi.
- Runbook untuk exchange outage, WebSocket outage, DB unavailable/corrupt, model unavailable, clock skew, API key revoked, dan unexpected open order.
- Kill switch menghentikan entry baru; jangan otomatis menutup posisi atau membatalkan protective orders kecuali ada kebijakan darurat terpisah yang disetujui.
- Definisikan kapan operator harus mengambil alih manual.

**Acceptance:** simulasi restart dan restore membuktikan entry tidak diizinkan sebelum rekonsiliasi selesai. Alert dan runbook diuji.

### 16.7 Deployment dan pemisahan environment

- Pisahkan config, API keys, database, model registry, dan endpoint untuk local development, Shadow/Paper, Spot Testnet, dan Mainnet.
- Cegah penggunaan Mainnet key pada environment test atau sebaliknya tanpa validasi eksplisit.
- Gunakan deployment sederhana sesuai repo; jangan menambah Kubernetes/microservices tanpa kebutuhan terukur.
- Tambahkan health check, restart policy, log retention, resource limits, dan prosedur update/rollback.
- Uji kompatibilitas dependency pada environment deployment sebenarnya.
- Simpan snapshot config efektif tanpa secret bersama setiap sesi shadow/paper.
- Testnet/paper adalah pemeriksaan integrasi, bukan bukti kualitas fill Mainnet.

**Acceptance:** checklist deployment dan environment isolation lulus sebelum soak; Mainnet tetap memerlukan review terpisah.

### 16.8 Architecture Decision Records (ADR)

Sebelum Phase 1, dokumentasikan keputusan:
1. Target market/instrumen: Binance Spot saja atau Futures (jangan campur dalam MVP).
2. Timeframe, prediction horizon, universe/symbol selection, dan frekuensi inference (repo saat ini: kline primer 1m, MTF 15m, screener 15m, simbol default BTC/SOL/XRP).
3. Definisi label, biaya, spread/slippage, dan harga fill simulasi.
4. Kebijakan entry/exit dan pembagian tanggung jawab ML vs strategy/position manager.
5. Portfolio risk limits dan aturan konflik sinyal.
6. Deployment, secret management, backup, dan operator alert.
7. Kriteria promotion/rollback model.

Jangan memperluas MVP ke Futures, leverage, shorting, copy trading, reinforcement learning, LLM-generated orders, atau multi-exchange sebelum Spot MVP tervalidasi dan memiliki desain risiko terpisah.

---

## 17. Integrasi addendum ke fase dan acceptance gates

Fase 0–8 tetap berlaku. Integrasikan pekerjaan addendum sebagai berikut:
- **Phase 0:** audit position lifecycle, portfolio risk, exchange failure handling, security, deployment, observability, backup/restore, dan operator runbooks. Tandai setiap kemampuan `EXISTS / PARTIAL / MISSING / NOT VERIFIED`; dokumentasi saja bukan bukti implementasi.
- **Phase 1:** ADR dan kontrak data/keputusan menetapkan scope Spot, horizon, lifecycle status, portfolio-risk interface, error semantics, dan environment separation.
- **Phase 2–3:** tambahkan robustness, benchmark, confidence interval, multiple-testing awareness, data-quality gates, dan cost/latency sensitivity.
- **Phase 4–5:** simpan audit event dan alasan keputusan; ukur latency/freshness; uji konflik sinyal dan portfolio gate; pastikan tidak ada order path langsung.
- **Phase 6:** shadow soak mencakup outage/reconnect/restart drills, drift, operator alerts, dan champion-vs-challenger report.
- **Phase 7:** paper/testnet hanya setelah order lifecycle, partial fill, reconciliation, protective orders, portfolio risk, dan kill switch lolos fault-injection tests.
- **Phase 8:** sebelum keputusan Mainnet, wajib ada security review, operational readiness review, restore drill, manual approval, dan periode paper/shadow yang disetujui. Kriteria kuantitatif harus dibekukan sebelum final test; dokumen ini tidak mengarang angka kelulusan universal.

### Tambahan Definition of Done

- [ ] Portfolio-level exposure/risk dan konflik sinyal diuji.
- [ ] Position/order state machine dan recovery/reconciliation setelah restart diuji.
- [ ] Rate limit, timeout, duplicate event, partial fill, reconnect, dan cancel race diuji.
- [ ] Security review, secret redaction, API-key least privilege, dan environment separation terdokumentasi.
- [ ] Model promotion/rollback dan champion/challenger governance tersedia.
- [ ] Benchmark, robustness, cost sensitivity, dan keterbatasan sampel dilaporkan.
- [ ] Monitoring operasional, alert, backup/restore, dan runbook diuji.
- [ ] Startup tidak mengizinkan entry sebelum rekonsiliasi exchange dan readiness checks selesai.
- [ ] Kill switch menghentikan entry baru tanpa merusak proteksi posisi terbuka.
- [ ] Tidak ada klaim bahwa Testnet/backtest menjamin hasil Mainnet.
- [ ] Dependency ML terpisah (`requirements-ml.txt`), dipin eksak, lolos `pip-audit`; aplikasi tetap start tanpa paket ML.
- [ ] Semua baris `NOT VERIFIED`/`PARTIAL` di §19 sudah diverifikasi atau punya fase penutup.

---

## 18. Instruksi tambahan untuk Codex

Sebelum implementasi ML, Codex harus membuat matriks gap untuk seluruh area bagian 16 dengan status `EXISTS`, `PARTIAL`, `MISSING`, atau `NOT VERIFIED`, disertai referensi file/test sebagai bukti. Jangan membangun ulang fitur yang sudah ada. Untuk setiap `PARTIAL`/`MISSING`, usulkan fase dan perubahan terkecil yang diperlukan.

Jika dokumentasi mengklaim fitur ada tetapi tidak ditemukan test atau jalur runtime yang membuktikannya, tandai `NOT VERIFIED` sampai diverifikasi. Jangan menyimpulkan aman hanya dari nama modul atau konfigurasi.

Prompt Phase 0 pada bagian 14 harus diperluas agar audit mencakup position lifecycle, portfolio risk, exchange failure modes, security, deployment, observability, backup/restore, dan operator runbooks. Phase 0 tetap tidak boleh mengubah perilaku trading.

---

## 19. Gap matrix awal (hasil cek repo, 2026-12-20)

Status berdasarkan `docs/ARCHITECTURE.md`, struktur direktori, dan nama file test pada `main` @ `0350b85`. `EXISTS` di sini berarti terdokumentasi dan ada file test terkait, belum diverifikasi runtime. Phase 0 wajib memperbarui tabel ini.

| Area | Status | Bukti awal | Tindak lanjut |
|---|---|---|---|
| Guard risiko portofolio (daily loss MTM, max posisi, korelasi, pair lock, loss streak, drawdown, CUSUM) | EXISTS | `core/risk_manager.py`, `strategy/correlation.py`, `strategy/drift_monitor.py`; `tests/test_risk_manager_enhancements.py`, `tests/test_correlation_and_locks.py`, `tests/test_cusum_drift_and_kelly.py` | Phase 0: cek batas eksposur agregat dan konsentrasi per aset (`max_symbol_allocation_pct` hanya terlihat di sizing) |
| State machine posisi/order eksplisit (termasuk `unknown/reconciliation_required`) | NOT VERIFIED | Lifecycle ada di `core/executor.py` (±328 KB) | Phase 0: petakan status; usulkan perubahan terkecil bila ada gap |
| Konflik sinyal serentak/duplikat | PARTIAL | Guard in-flight/pending symbol dan korelasi pending | Phase 0; uji di Phase 4 |
| Sinkronisasi waktu, `recvWindow` | EXISTS | `exchange.recv_window_ms`, `check_clock_offset()`, deteksi `-1021` | Tidak ada |
| Rate limit dan backoff | PARTIAL | `core/rate_limiter.py`, `Retry-After`, 418 fail-fast; backoff baca tetap `(0.3, 0.8)` tanpa jitter | Usulan PR kecil terpisah, di luar scope ML |
| WS reconnect/stale, fallback REST | EXISTS | `resubscribe_symbol`, `force_restart`, rotasi koneksi; `tests/test_rest_retry_and_ws_stale.py` | Verifikasi di Phase 0 |
| Filter simbol | EXISTS | `core/filters.py` | Tidak ada |
| Order idempoten, error ambigu | EXISTS | `core/error_taxonomy.py`, `_probe_or_rest`; `tests/test_error_taxonomy.py` | Tidak ada |
| Partial fill, cancel race, rekonsiliasi, protective stop | EXISTS | `tests/test_reconciliation.py`, `tests/test_protective_stop.py`, `tests/test_wave1_executor_regressions.py` | Fault-injection menyeluruh jadi gate Phase 7 |
| Entry diblokir sampai rekonsiliasi startup selesai | NOT VERIFIED | Startup menjalankan reconcile sebelum loop (dokumentasi) | Phase 0; gate Phase 7 |
| Secret redaction, bind safety, auth limiter, SSRF guard | EXISTS | `_SecretRedactingFilter`, `server/auth.py`, `core/notifier.py`; `tests/test_server_security.py` | Tidak ada |
| API key least privilege, withdrawal off, pemisahan key Testnet/Mainnet | NOT VERIFIED | Tidak terlihat pemeriksaannya | Phase 0; tambah cek di `doctor` bila perlu |
| CORS/CSRF/TLS | NOT VERIFIED | Header keamanan ada (dokumentasi) | Phase 0 |
| Threat model dan ADR | MISSING | `docs/` hanya `ARCHITECTURE.md`, `OPERATIONS.md` | Phase 1 |
| Backup SQLite, retensi, readiness check backup | EXISTS | `core/database.py` (`backup()` + `quick_check`, `max_keep=7`), check `sqlite_backup` | Restore drill NOT VERIFIED, Phase 6 |
| Health, telemetry, soak watchdog | EXISTS | `core/telemetry.py`, `scripts/soak_watchdog.py` | Tambah metrik ML di Phase 4–5 |
| Runbook operator | NOT VERIFIED | `docs/OPERATIONS.md` belum dibaca penuh | Phase 0 |
| Kill switch yang hanya menghentikan entry | NOT VERIFIED | Toggle dan `panic_exit_all()` ada | Phase 0; gate Phase 7 |
| Pemisahan environment | EXISTS | `ModeScopedInstanceLock`, DB per mode | Validasi key Mainnet vs Testnet NOT VERIFIED |
| Validasi kuantitatif (WFO, embargo, DSR, MC, gate) | EXISTS | `strategy/validation.py`, `scripts/backtest.py`, `scripts/strategy_research.py` | Reuse di Phase 3 |
| Migrasi skema SQLite | NOT VERIFIED | Belum terlihat di `core/database.py` | Phase 0, sebelum Phase 4 |
| Lint (Ruff) di CI | NOT VERIFIED | Tidak ada di `requirements-dev.txt`; `ci.yml` belum dibaca | Phase 0; jangan migrasi tooling besar |
| Pipeline ML, registry, governance model | MISSING | Tidak ada `ml/`, dependency, atau dokumen ML | Phase 1–6 |
