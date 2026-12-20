# ADR-0002: Timeframe, horizon prediksi, universe, frekuensi inferensi

- Status: **PROVISIONAL — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
Repo: kline primer `1m`, MTF `15m`, screener `15m`, simbol default `BTCUSDT`, `SOLUSDT`, `XRPUSDT`. Strategi bawaan belum lulus gate out-of-sample.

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
- Penyetelan timeframe/horizon di luar default wajib dicatat sebagai eksperimen terpisah untuk kontrol multiple testing (DSR).
