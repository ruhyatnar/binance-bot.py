# ADR-0007: Kriteria promosi dan rollback model

- Status: **PROVISIONAL — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8, §16.4, §16.5

## Konteks
Gate awal: default `strategy/validation.py::evaluate_validation_gate` (`min_pf=1.20`, `min_dsr=0.90`, `min_folds=4`, `min_trades=30`, embargo wajib, `net_pnl > 0`). Kriteria wajib dibekukan sebelum menyentuh holdout.

## Keputusan (MVP riset/shadow)
- Kriteria kuantitatif awal dibekukan mengikuti default `evaluate_validation_gate` ditambah syarat perbandingan out-of-sample net-of-cost terhadap **no-trade**, **buy-and-hold**, dan baseline sederhana (LogReg/HistGB). Lihat `docs/ML_STRATEGY.md`.
- Status evaluasi terbatas pada `REJECTED`, `RESEARCH_ONLY`, atau `APPROVED_FOR_SHADOW`. Training tidak pernah mengaktifkan model secara otomatis.
- Bila tidak ada kandidat lolos gate pada WP3 (**G3**), proses berhenti dan model tetap nonaktif.
- Lama shadow soak dan persetujuan promosi ditetapkan manusia pada **G4**; rollback dilakukan dengan mengganti `ml.model_id` ke versi sebelumnya atau menyetel `ml.enabled: false` di YAML (tanpa menghentikan proteksi posisi terbuka).

## Konsekuensi
- Holdout final tidak boleh dipakai untuk tuning threshold atau hyperparameter.
- Jumlah eksperimen (multiple testing) wajib dicatat dan masuk perhitungan DSR.
