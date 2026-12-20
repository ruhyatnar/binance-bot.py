# ADR-0002: Timeframe, horizon prediksi, universe, frekuensi inferensi

- Status: **PROVISIONAL — awaiting human G2 sign-off**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
Repo menjalankan kline primer `1m`, filter MTF `strategy.mtf_kline_interval: 15m`, dan screener `screener.trend_kline_interval: 15m` pada simbol default `BTCUSDT`, `SOLUSDT`, `XRPUSDT`. Strategi bawaan belum lulus gate out-of-sample.

Terdapat perbedaan eksplisit antara placeholder konfigurasi runtime `ml.timeframe = "1m"` (`core/config.py:309`, `config/config.example.yaml:180`) dan baseline riset offline `15m / H=4` (`docs/ML_STRATEGY.md`, `scripts/ml_train.py`, `ml/features.py`). Placeholder `1m` dipertahankan tidak aktif (`ml.enabled: false`) sampai ada kandidat yang lulus G3/G4 dan diselaraskan pada promosi WP4.

## Opsi yang dievaluasi
- Timeframe `1m` (lebih banyak sampel, noise mikrostruktur dan rasio biaya terhadap return jauh lebih tinggi) vs `15m` (selaras dengan MTF/screener repo, rasio biaya lebih realistis).
- Horizon `H` (jumlah candle) tetap configurable untuk eksperimen multiple-testing yang tercatat.
- Universe simbol tetap vs dinamis dari screener (universe tetap menghindari survivorship/selection leakage pada MVP).

## Keputusan (MVP riset/shadow)
- **Timeframe riset default:** `15m` (tetap parameter CLI/config; `ml.timeframe` di `config/config.example.yaml` tetap placeholder `1m` sampai model lulus G3/G4).
- **Horizon default:** `H = 4` candle (`60m` pada `15m`), configurable di `LabelConfig`.
- **Universe awal:** `BTCUSDT`, `SOLUSDT`, `XRPUSDT` (default repo; tetap eksplisit tanpa seleksi masa depan).
- **Frekuensi inferensi:** sekali per candle close (`close_time <= as_of_ms`). Candle berjalan tidak pernah masuk dataset/inferensi default.

## Konsekuensi
- Semua modul WP2/WP3 menerima timeframe, horizon, dan simbol sebagai parameter eksplisit sehingga pengujian sensitivitas tetap reproducible.
- Penyetelan timeframe/horizon di luar default wajib dicatat sebagai eksperimen terpisah untuk kontrol multiple testing (DSR via `--prior-trials`).

## Hasil Evaluasi Pasar Riil G3-v1 (`STOP`)
- **Run & Artifact:** `models/spot_15m_h4_v1btc/g3-real-v1/` (git SHA `5b71faf`) pada baseline `15m / H=4` (`60m`), `BTCUSDT,SOLUSDT,XRPUSDT`, skema `v1_btc` (32 fitur).
- **Dataset:** 180 hari Binance Spot Mainnet `15m` (`2026-06-23T15:30:00Z -> 2026-12-20T15:15:00Z`, `51,636` baris final, 0 gap/NaN/Inf, diambil melalui mirror resmi `https://data-api.binance.vision/api/v3/klines` karena pembajakan ISP terhadap `api.binance.com`).
- **Hasil Kandidat:**
  - `logreg` (`RESEARCH_ONLY`, `class_weight="balanced"`): val `13 trades` (`< 30` FAIL), `net_pnl=+6.3035`, `PF=1.7239`, `DSR=0.4177` (`< 0.90` FAIL), holdout `0 trades`.
  - `hist_gb` (`REJECTED`, unweighted): val `81 trades` (seluruhnya pada fold 1), `net_pnl=-14.1802`, `PF=0.6118`, `DSR=0.0163`, holdout `0 trades`.
  - `lightgbm` (`REJECTED`, unweighted): val `43 trades` (seluruhnya pada fold 1), `net_pnl=-13.9138`, `PF=0.3075`, `DSR=0.0001`, holdout `0 trades`.
  - **True Spot Buy-and-Hold** (`$100` equal-weight): val `-8.26` (`-825.92 bps`), holdout `-21.90` (`-2190.42 bps`).
- **Keputusan Gate & Implikasi Horizon:** G3-v1 berakhir **`STOP`**. Tingginya friksi round-trip `30.0 bps` relatif terhadap standar deviasi return 1 jam (`15m / H=4`) sebesar `~63.8 bps` mendorong pengujian eksplorasi horizon yang lebih panjang (seperti `1h / H=4`). Jendela holdout `2026-11-14T17:59:59.999Z -> 2026-12-20T14:14:59.999Z` berstatus **SPENT** untuk promosi WP4; setiap re-run pada data yang berakhir `2026-12-20` hanya bersifat eksplorasi.
