# ADR-0003: Definisi label, biaya, slippage, harga fill simulasi

- Status: **PROVISIONAL — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8, §5

## Konteks
Label MVP: forward return net biaya setelah `H` candle (`docs/ML_ROADMAP.md` §5). Repo memiliki default `risk.estimated_fee_rate_pct = 0.1` (`10 bps` per sisi).

## Opsi yang dievaluasi
- Tiga kelas (`UP`/`NEUTRAL`/`DOWN`) vs biner (`UP`/`NOT_UP`).
- Asumsi harga fill: `close[t]` → `close[t+H]` (MVP sederhana, dengan friksi konservatif) vs `open[t+1]` / bid-ask L2 (fase lanjut).
- Biaya konservatif: fee Spot dua sisi + estimasi slippage dua sisi + spread opsional.

## Keputusan (MVP riset/shadow)
- **Mode label default:** tiga kelas (`DOWN=0`, `NEUTRAL=1`, `UP=2`), dengan opsi `binary` (`NOT_UP=0`, `UP=1`) yang didukung skema tanpa mengarang `probability_neutral`.
- **Harga referensi/outcome:** `close[t]` → `close[t + H]` (hanya valid jika rentang `[t, t + H]` kontinu tanpa gap candle; label di akhir seri atau melintasi gap bernilai null/dibuang).
- **Friksi default riset:** `fee_bps_per_side = 10.0` (0.1% per sisi, sama dengan `risk.estimated_fee_rate_pct`), `slippage_bps_per_side = 5.0`, `spread_bps = 0.0` → **total biaya round-trip = 30.0 bps**.
- **Ambang kelas default:** `neutral_threshold_bps = 20.0` (`net_ret_bps > 20` → `UP`, `< -20` → `DOWN`, selainnya `NEUTRAL`).

## Konsekuensi
- Semua angka biaya dan ambang wajib dikonfigurasi eksplisit, dicatat dalam `report.json`/metadata model, dan diuji sensitivitasnya pada WP3.
- Hasil simulasi close-to-close tidak menjamin kualitas fill Mainnet.
