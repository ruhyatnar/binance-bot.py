# ML Strategy & Dataset Specification (WP2)

Dokumen ini membekukan definisi fitur, label, asumsi biaya, kualitas data, dan kriteria evaluasi awal **sebelum** holdout final disentuh (lihat ADR-0001 s.d. ADR-0007).

Status saat ini: **PROVISIONAL baseline riset/shadow** (`enabled=false`, `shadow_only=true`, `allow_entry_signals=false`, `fail_closed=true`). Belum ada model terlatih atau hasil evaluasi pasar riil.

## 1. Kontrak Data & Reproduksibilitas

- **Sumber data:** `core/history_store.py::HistoricalKlineStore` (`data/market_history.db`, tabel `klines`).
- **Timeframe default riset:** `15m` (parameter CLI eksplisit; dapat diganti ke `1m`/`5m`/dst.).
- **Universe awal:** `BTCUSDT, SOLUSDT, XRPUSDT`.
- **Candle belum close:** dibuang bila `close_time > as_of_ms`.
- **Baris tidak valid:** dibuang bila ada nilai non-finite, OHLC `<= 0`, `volume < 0`, `close_time < open_time`, `high < low`, `high < max(open, close)`, atau `low > min(open, close)`.
- **Duplikasi `open_time`:** dipertahankan satu baris terakhir secara deterministik (`duplicates_removed` dicatat).
- **Gap waktu:** dideteksi saat `open_time[i] - open_time[i-1] > interval_ms` (`gap_count` dan `missing_bars_estimate` dicatat). Label yang melintasi gap dibatalkan (`gap_invalidated_labels`).
- **Output:** Parquet bila `pyarrow` terpasang; fallback CSV + file sidecar `.report.json` berisi `dataset_sha256`, `git_sha`, `as_of_utc`, konfigurasi label/biaya, dan statistik kualitas per simbol.
- **Pemisahan metadata vs fitur:** Kolom `symbol`, `timeframe`, `open_time`, `close_time`, `candle_close_time`, `feature_schema_version`, `gross_forward_return_bps`, `net_forward_return_bps`, `label`, `label_id`, `label_end_time`, dan `round_trip_cost_bps` **bukan** fitur dan dilarang masuk matriks `X`.

## 2. Daftar Fitur MVP (`v1` / `v1_btc`)

Semua indikator EMA/RSI/ATR dihitung langsung dengan `strategy/indicators.py` berbasis `Decimal`, lalu dikonversi ke `float64` hanya pada batas output. Semua fitur murni **kausal** (hanya memakai candle `<= t`).

| Fitur | Rumus | Unit / Rentang | Warmup |
|---|---|---|---|
| `ret_1`, `ret_3`, `ret_6`, `ret_12` | `close[t] / close[t-k] - 1` | rasio | `k` |
| `log_ret_1`, `log_ret_3`, `log_ret_6`, `log_ret_12` | `ln(close[t] / close[t-k])` | log-rasio | `k` |
| `close_to_ema20`, `close_to_ema50` | `(close[t] - EMA_p[t]) / EMA_p[t]` | rasio | 19 / 49 |
| `ema20_slope_3`, `ema50_slope_3` | `EMA_p[t] / EMA_p[t-3] - 1` | rasio | 22 / 52 |
| `ema20_minus_ema50` | `(EMA20[t] - EMA50[t]) / close[t]` | rasio | 49 |
| `rsi_14` | `strategy.indicators.wilder_rsi(close, 14)` | `[0, 100]` | 14 |
| `macd_line_pct` | `(EMA12 - EMA26) / close[t]` | rasio | 25 |
| `macd_signal_pct` | `EMA9(EMA12 - EMA26) / close[t]` | rasio | 33 |
| `macd_hist_pct` | `macd_line_pct - macd_signal_pct` | rasio | 33 |
| `atr_14_pct` | `strategy.indicators.atr(H,L,C,14) / close[t]` | rasio `>= 0` | 14 |
| `ret_std_12` | std sampel (`ddof=1`) dari `ret_1` 12 bar | rasio `>= 0` | 12 |
| `rel_volume_20` | `vol[t] / mean(vol[t-19..t])` (1.0 bila 0/0) | rasio `>= 0` | 19 |
| `rel_volume_median_20` | `vol[t] / median(vol[t-19..t])` (1.0 bila 0/0) | rasio `>= 0` | 19 |
| `volume_log_change_1` | `ln(1 + vol[t]) - ln(1 + vol[t-1])` | log-rasio | 1 |
| `notional_vol_log_change_1` | `ln(1 + C[t]*V[t]) - ln(1 + C[t-1]*V[t-1])` (proksi quote volume; tabel `klines` tidak menyimpan `quote_volume`) | log-rasio | 1 |
| `body_to_range` | `(C - O) / (H - L)` (0.0 bila `H == L`) | `[-1, 1]` | 0 |
| `close_location` | `(C - L) / (H - L)` (0.5 bila `H == L`) | `[0, 1]` | 0 |
| `upper_wick_ratio` | `(H - max(O,C)) / (H - L)` (0.0 bila `H == L`) | `[0, 1]` | 0 |
| `lower_wick_ratio` | `(min(O,C) - L) / (H - L)` (0.0 bila `H == L`) | `[0, 1]` | 0 |
| `regime_trend` | `+1` jika `EMA20>EMA50` & slope>0; `-1` jika `<` & slope<0; selainnya `0` | `{-1, 0, +1}` | 49 |
| `regime_vol_ratio` | `atr_14_pct[t] / mean(atr_14_pct[t-49..t])` (1.0 bila 0/0) | rasio `>= 0` | 63 |

Tambahan opsional (`v1_btc`, `--include-btc-context`):
- `btc_ret_1`, `btc_ret_6`, `btc_regime_trend`: disejajarkan dengan `merge_asof(..., on="close_time", direction="backward", tolerance=2*interval_ms)` sehingga tidak mungkin memakai candle BTC masa depan.

Warmup minimum penuh sebelum baris pertama valid: **64 candle** (`index >= 63`).

Catatan biaya: estimasi biaya konstan (`round_trip_cost_bps`) tidak dimasukkan sebagai fitur konstan karena tidak menambah varians model lintas bar; biaya masuk ke definisi label dan simulasi evaluasi net-of-cost.

## 3. Definisi Label & Biaya (ADR-0003)

- `horizon_bars = H` (default `4` candle).
- `round_trip_cost_bps = 2 * fee_bps_per_side + 2 * slippage_bps_per_side + spread_bps`
  - Default riset: `2 * 10.0 + 2 * 5.0 + 0.0 = 30.0 bps`.
- `gross_forward_return_bps[t] = (close[t + H] / close[t] - 1.0) * 10_000`
- `net_forward_return_bps[t] = gross_forward_return_bps[t] - round_trip_cost_bps`
- Mode `three_class` (default, ambang default `20.0 bps`):
  - `UP` (`id=2`): `net_forward_return_bps > +neutral_threshold_bps`
  - `DOWN` (`id=0`): `net_forward_return_bps < -neutral_threshold_bps`
  - `NEUTRAL` (`id=1`): di antara keduanya
- Mode `binary`:
  - `UP` (`id=1`): `net_forward_return_bps > +neutral_threshold_bps`
  - `NOT_UP` (`id=0`): selainnya
- Validasi kontinuitas: bila `close_time[t + H] - close_time[t] != H * interval_ms`, label dibatalkan (null). `H` baris terakhir selalu null.
- `label_end_time` disimpan untuk memastikan purge/embargo bebas overlap pada WP3.

## 4. Kriteria Penerimaan Model (DIBEKUKAN SEBELUM HOLDOUT — WP3)

Mengikuti default `strategy/validation.py::evaluate_validation_gate` dan roadmap §16.4:
1. Split murni kronologis (train / walk-forward validation / holdout final), **tanpa random split**, dengan purge/embargo `>= horizon_bars` candle.
2. Preprocessing dan kalibrasi probabilitas hanya di-fit pada training fold.
3. Ambang dan hyperparameter tidak pernah disetel memakai holdout final.
4. Jumlah eksperimen/trial dicatat dan masuk perhitungan DSR (`num_trials`).
5. Gate awal promosi ke `APPROVED_FOR_SHADOW`:
   - `status == "ok"`
   - `folds >= 4`
   - `total_trades >= 30`
   - `net_pnl > 0` (net-of-cost setelah fee + slippage + spread)
   - `profit_factor >= 1.20`
   - `dsr_probability >= 0.90`
   - `embargo_ms > 0`
   - Mengalahkan **no-trade**, **buy-and-hold**, dan baseline sederhana (`LogisticRegression` / `HistGradientBoostingClassifier`) secara net-of-cost out-of-sample.
6. Bila tidak ada kandidat lolos pada data pasar riil (G3), **berhenti** dan catat status `REJECTED` atau `RESEARCH_ONLY`. Model tidak diaktifkan.
