# ADR-0007: Kriteria promosi dan rollback model

- Status: **ACCEPTED (G2 sign-off, 2026-12-22)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8, §16.4, §16.5

## Konteks
Gate awal: default `strategy/validation.py::evaluate_validation_gate` (`min_pf=1.20`, `min_dsr=0.90`, `min_folds=4`, `min_trades=30`, embargo wajib, `net_pnl > 0`). Kriteria wajib dibekukan sebelum menyentuh holdout.

## Keputusan (MVP riset/shadow)
- Kriteria kuantitatif awal dibekukan mengikuti default `evaluate_validation_gate` ditambah syarat perbandingan out-of-sample net-of-cost terhadap **no-trade**, **True Spot Buy-and-Hold** (satu transaksi entry-to-exit per simbol pada jendela evaluasi dengan potongan `round_trip_cost_bps` satu kali, equal-weight lintas simbol — bukan rolling churn setiap `H` bar), dan baseline sederhana (`logreg`). Lihat `docs/ML_STRATEGY.md`.
- **Pembanding strategi non-ML (ditambahkan 2026-12-25, memperketat):** kandidat juga wajib mengalahkan net PnL scanner bawaan yang direplay pada rentang validation dan holdout yang sama, dengan fee/slippage label yang sama. Tanpa replay, `existing_strategy` bernilai `None` dan kandidat tidak disetujui.
- **Semantik `beats_baseline`:** Dievaluasi baik pada **validation** maupun **holdout** terhadap baseline `logreg`. Field `beats_baseline` **tidak boleh** auto-pass (`True`) bila baseline `logreg` tidak disertakan dalam run atau untuk kandidat `logreg` itu sendiri (bernilai `None` pada kedua kasus tersebut).
- **Paritas `class_weight`:** Seluruh kandidat (`logreg`, `hist_gb`, `lightgbm`) memakai default seragam `class_weight=None` (unweighted), dengan `--class-weight balanced` sebagai opsi eksplisit (opt-in) agar perbandingan baseline vs kandidat setara.
- **Invarian breakdown regime:** Trade disimulasikan **satu kali secara global** (mematuhi cooldown non-overlapping per simbol) sebelum dikelompokkan berdasarkan regime pada bar entry, sehingga tidak terjadi double-counting trade lintas irisan regime.
- Status evaluasi terbatas pada `REJECTED`, `RESEARCH_ONLY`, atau `APPROVED_FOR_SHADOW`. Training tidak pernah mengaktifkan model secara otomatis.
- Bila tidak ada kandidat lolos gate pada WP3 (**G3**), proses berhenti dan model tetap nonaktif.
- Lama shadow soak dan persetujuan promosi ditetapkan manusia pada **G4**; rollback dilakukan dengan mengganti `ml.model_id` ke versi sebelumnya atau menyetel `ml.enabled: false` di YAML (tanpa menghentikan proteksi posisi terbuka).

## Konsekuensi
- Holdout final tidak boleh dipakai untuk tuning threshold atau hyperparameter.
- Jumlah eksperimen kumulatif (multiple testing) wajib dicatat melalui `num_trials = prior_trials + len(models)` (`--prior-trials`) dan masuk perhitungan DSR.

## Catatan Keputusan G3-v1 (`STOP`) & Status Holdout
- **Run:** `models/spot_15m_h4_v1btc/g3-real-v1/` (git SHA `5b71faf`) pada 180 hari Binance Spot Mainnet `15m` (`2026-06-23T15:30:00Z -> 2026-12-20T15:15:00Z`, `BTCUSDT,SOLUSDT,XRPUSDT`, `51,636` baris final, skema `v1_btc`, 32 fitur, 0 gap/NaN/Inf, via `https://data-api.binance.vision/api/v3/klines`).
- **Hasil Kandidat (3 trial terpakai):**
  - `logreg` (`RESEARCH_ONLY`, dievaluasi pada G3-v1 dengan `class_weight="balanced"`): val `13 trades` (`< 30` FAIL), `net_pnl=+6.3035`, `PF=1.7239`, `DSR=0.4177` (`< 0.90` FAIL), holdout `0 trades`.
  - `hist_gb` (`REJECTED`, unweighted): val `81 trades` (seluruhnya fold 1), `net_pnl=-14.1802`, `PF=0.6118`, `DSR=0.0163`, holdout `0 trades`.
  - `lightgbm` (`REJECTED`, unweighted): val `43 trades` (seluruhnya fold 1), `net_pnl=-13.9138`, `PF=0.3075`, `DSR=0.0001`, holdout `0 trades`.
  - **True Spot Buy-and-Hold** (`$100` EW): val `-8.26` (`-825.92 bps`), holdout `-21.90` (`-2190.42 bps`).
- **Keputusan & Holdout:** **G3-v1 = `STOP`** (tidak ada model yang mencapai `APPROVED_FOR_SHADOW`). Jendela holdout `2026-11-14T17:59:59.999Z -> 2026-12-20T14:14:59.999Z` dinyatakan **SPENT** untuk promosi WP4; setiap re-run pada dataset yang berakhir `2026-12-20` hanya bersifat eksplorasi riset.
