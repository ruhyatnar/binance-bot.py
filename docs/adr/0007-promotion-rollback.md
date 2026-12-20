# ADR-0007: Kriteria promosi dan rollback model

- Status: **DRAFT — menunggu keputusan manusia (gerbang G2)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
Gate awal: default `evaluate_validation_gate` (min_pf=1.20, min_dsr=0.90, min_folds=4, min_trades=30, embargo wajib, net PnL > 0). Kriteria harus dibekukan sebelum menyentuh holdout.

## Opsi / pertanyaan terbuka
- Pakai default gate apa adanya atau lebih ketat?
- Lama shadow soak (ditetapkan di G4)?
- Prosedur rollback ke model sebelumnya dan mematikan ML tanpa menyentuh proteksi posisi.

## Keputusan
_Belum diputuskan. Angka dan pilihan diisi oleh manusia; agent tidak memutuskan._

## Konsekuensi
_Diisi setelah keputusan._
