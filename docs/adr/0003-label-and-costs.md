# ADR-0003: Definisi label, biaya, slippage, harga fill simulasi

- Status: **PROVISIONAL — awaiting human G2 sign-off**
- Rujukan: `docs/ML_ROADMAP.md` §16.8, §5

## Konteks
Label MVP: forward return net biaya setelah `H` candle (`docs/ML_ROADMAP.md` §5). Repo memiliki default `risk.estimated_fee_rate_pct = 0.1` (`10 bps` per sisi).

## Opsi yang dievaluasi
- Tiga kelas (`UP`/`NEUTRAL`/`DOWN`) vs biner (`UP`/`NOT_UP`).
- Asumsi harga fill: `close[t]` → `close[t+H]` (MVP sederhana, dengan friksi konservatif) vs `open[t+1]` / bid-ask L2 (fase lanjut).
- Biaya konservatif: fee Spot dua sisi + estimasi slippage dua sisi + spread opsional.

## Keputusan (MVP riset/shadow)
- **Mode label default:** tiga kelas (`DOWN=0`, `NEUTRAL=1`, `UP=2`) dengan deadband gross-return simetris, serta opsi `binary` (`NOT_UP=0`, `UP=1`) yang didukung skema tanpa mengarang `probability_neutral`.
- **Harga referensi/outcome (proksi riset):** `close[t]` → `close[t + H]` (hanya valid jika rentang `[t, t + H]` kontinu tanpa gap candle; label di akhir seri atau melintasi gap bernilai null/dibuang). Karena sinyal baru diketahui setelah `close[t]` selesai dan eksekusi riil terjadi paling cepat pada `open[t + 1]`, risiko gap eksekusi `close[t]` vs `open[t + 1]` wajib diperiksa sebelum shadow/paper/live (WP4).
- **Friksi default riset:** `fee_bps_per_side = 10.0` (0.1% per sisi, sama dengan `risk.estimated_fee_rate_pct`), `slippage_bps_per_side = 5.0`, `spread_bps = 0.0` → **`round_trip_cost_bps = 30.0 bps`**.
- **Definisi return & aturan kelas (`neutral_threshold_bps = 20.0` default):**
  - `gross = gross_forward_return_bps = (close[t + H] / close[t] - 1.0) * 10_000`
  - `net_forward_return_bps = gross - round_trip_cost_bps` (tetap tidak berubah untuk simulasi P&L trade long Spot).
  - Mode `three_class` (deadband simetris di sekitar `gross == 0.0`):
    - `UP` (`2`): `gross > +(round_trip_cost_bps + neutral_threshold_bps)` (ekuivalen `gross - round_trip_cost_bps > neutral_threshold_bps`, mis. `> +50.0 bps` pada `30.0 + 20.0`).
    - `DOWN` (`0`): `gross < -(round_trip_cost_bps + neutral_threshold_bps)` (ekuivalen `gross + round_trip_cost_bps < -neutral_threshold_bps`, mis. `< -50.0 bps` pada `30.0 + 20.0`).
    - `NEUTRAL` (`1`): `-(round_trip_cost_bps + neutral_threshold_bps) <= gross <= +(round_trip_cost_bps + neutral_threshold_bps)` (sehingga `gross == 0.0` dan `gross in [0, 10)` masuk `NEUTRAL`, **bukan** `DOWN`).
  - Mode `binary`: `UP` (`1`) jika `gross - round_trip_cost_bps > neutral_threshold_bps`, selainnya `NOT_UP` (`0`).
- **Akuntansi multiple testing kumulatif:** Perhitungan DSR wajib menghitung total trial lintas eksperimen sebagai `num_trials = prior_trials + len(models)` melalui argumen `--prior-trials`. Evaluasi G3-v1 (`models/spot_15m_h4_v1btc/g3-real-v1/`, git SHA `5b71faf`) telah memakai **3 trial** (`logreg`, `hist_gb`, `lightgbm`), sehingga eksperimen berikutnya wajib meneruskan `--prior-trials >= 3`.

## Konsekuensi
- Semua angka biaya, ambang, dan `num_trials` kumulatif wajib dikonfigurasi eksplisit, dicatat dalam `report.json`/metadata model, dan diuji sensitivitasnya pada WP3.
- Hasil simulasi close-to-close tidak menjamin kualitas fill Mainnet; verifikasi sensitivitas fill `open[t + 1]` wajib sebelum WP4/live.
