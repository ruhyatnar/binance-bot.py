# ADR-0002: Timeframe, horizon prediksi, universe, frekuensi inferensi

- Status: **DRAFT — menunggu keputusan manusia (gerbang G2)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
Repo: kline primer 1m, MTF 15m, screener 15m, simbol default BTC/SOL/XRP. Strategi bawaan belum lulus gate out-of-sample.

## Opsi / pertanyaan terbuka
- Timeframe model: 1m / 15m / lainnya?
- Horizon H (jumlah candle)?
- Universe: simbol tetap atau dari screener?
- Inferensi per candle close atau lebih jarang?
- Nilai default `ml.timeframe` di config saat ini hanyalah placeholder.

## Keputusan
_Belum diputuskan. Angka dan pilihan diisi oleh manusia; agent tidak memutuskan._

## Konsekuensi
_Diisi setelah keputusan._
