# ML Strategy & Dataset Specification (WP2)

Dokumen ini membekukan definisi fitur, label, asumsi biaya, kualitas data, dan kriteria evaluasi awal **sebelum** holdout final disentuh (lihat ADR-0001 s.d. ADR-0007).

Status saat ini: **Baseline riset/shadow — G2 ADR `ACCEPTED` (2026-12-22)** (`enabled=false`, `shadow_only=true`, `allow_entry_signals=false`, `fail_closed=true`). Evaluasi pasar riil **G3-v1 dan G3-v2 berakhir `STOP`** (`models/spot_15m_h4_v1btc/g3-real-v1/` & `g3-real-v2/`, git SHA `5b71faf`; tidak ada kandidat lolos `APPROVED_FOR_SHADOW`, `num_trials = 6` kumulatif, dan holdout `2026-11-14T17:59:59.999Z -> 2026-12-20T14:14:59.999Z` berstatus **SPENT** untuk promosi WP4).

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
- `gross_forward_return_bps[t] = (close[t + H] / close[t] - 1.0) * 10_000` (proksi riset `close[t] -> close[t + H]`; risiko gap eksekusi `open[t + 1]` wajib diuji sebelum WP4/live).
- `net_forward_return_bps[t] = gross_forward_return_bps[t] - round_trip_cost_bps` (tetap dipakai tanpa perubahan untuk simulasi P&L trade long Spot).
- Mode `three_class` (default, deadband gross-return simetris dengan `neutral_threshold_bps = 20.0`):
  - `UP` (`id=2`): `gross_forward_return_bps > +(round_trip_cost_bps + neutral_threshold_bps)` (ekuivalen `gross_forward_return_bps - round_trip_cost_bps > +neutral_threshold_bps`, mis. `> +50.0 bps` pada `30.0 + 20.0`)
  - `DOWN` (`id=0`): `gross_forward_return_bps < -(round_trip_cost_bps + neutral_threshold_bps)` (ekuivalen `gross_forward_return_bps + round_trip_cost_bps < -neutral_threshold_bps`, mis. `< -50.0 bps` pada `30.0 + 20.0`)
  - `NEUTRAL` (`id=1`): `-(round_trip_cost_bps + neutral_threshold_bps) <= gross_forward_return_bps <= +(round_trip_cost_bps + neutral_threshold_bps)` (sehingga `gross == 0.0` dan `gross in [0, 10)` berlabel `NEUTRAL`, bukan `DOWN`)
- Mode `binary`:
  - `UP` (`id=1`): `gross_forward_return_bps - round_trip_cost_bps > +neutral_threshold_bps` (`net_forward_return_bps > +neutral_threshold_bps`)
  - `NOT_UP` (`id=0`): selainnya
- Validasi kontinuitas: bila `close_time[t + H] - close_time[t] != H * interval_ms`, label dibatalkan (null). `H` baris terakhir selalu null.
- `label_end_time` disimpan untuk memastikan purge/embargo bebas overlap pada WP3.

## 4. Kriteria Penerimaan Model (DIBEKUKAN SEBELUM HOLDOUT — WP3)

Mengikuti default `strategy/validation.py::evaluate_validation_gate` dan roadmap §16.4:
1. Split murni kronologis (train / walk-forward validation / holdout final), **tanpa random split**, dengan purge/embargo `>= horizon_bars` candle.
2. Preprocessing dan kalibrasi probabilitas hanya di-fit pada training fold. Default `class_weight=None` diterapkan seragam pada semua kandidat (`logreg`, `hist_gb`, `lightgbm`), dengan `--class-weight balanced` sebagai opt-in eksplisit.
3. Ambang dan hyperparameter tidak pernah disetel memakai holdout final.
4. Jumlah eksperimen/trial kumulatif dicatat sebagai `num_trials = prior_trials + len(models)` melalui `--prior-trials` dan masuk perhitungan DSR (G3-v1 memakai `3` trial dan G3-v2 menambah `3` trial → `num_trials = 6` kumulatif; eksperimen berikutnya wajib memakai `--prior-trials >= 6`).
5. Gate awal promosi ke `APPROVED_FOR_SHADOW`:
   - `status == "ok"`
   - `folds >= 4`
   - `total_trades >= 30`
   - `net_pnl > 0` (net-of-cost setelah fee + slippage + spread)
   - `profit_factor >= 1.20`
   - `dsr_probability >= 0.90`
   - `embargo_ms > 0`
   - Mengalahkan **no-trade**, **True Spot Buy-and-Hold** (satu entry-to-exit per simbol dikurangi `round_trip_cost_bps` satu kali secara equal-weight), dan baseline `logreg` secara net-of-cost out-of-sample pada validation dan holdout (`beats_baseline` bernilai `None` — tidak auto-pass `True` — untuk `logreg` sendiri atau bila `logreg` tidak disertakan).
   - Breakdown per regime dihitung sesudah satu simulasi trade global (dikelompokkan berdasarkan regime pada bar entry, tanpa double-counting).
6. Bila tidak ada kandidat lolos pada data pasar riil (G3), **berhenti** dan catat status `REJECTED` atau `RESEARCH_ONLY`. Model tidak diaktifkan.
   - **Catatan G3-v1 (`STOP`, git SHA `5b71faf`, `models/spot_15m_h4_v1btc/g3-real-v1/`):** Pada 180 hari Spot Mainnet `15m` (`2026-06-23T15:30:00Z -> 2026-12-20T15:15:00Z`, `BTCUSDT,SOLUSDT,XRPUSDT`, `51,636` baris, `v1_btc`, 32 fitur, 0 gap/NaN/Inf via `https://data-api.binance.vision/api/v3/klines`), `logreg` (`class_weight="balanced"`) berstatus `RESEARCH_ONLY` (val `13 trades`, `net_pnl=+6.3035`, `PF=1.7239`, `DSR=0.4177`, holdout `0 trades`), `hist_gb` (unweighted) `REJECTED` (val `81 trades` fold 1, `net_pnl=-14.1802`, `PF=0.6118`, `DSR=0.0163`, holdout `0 trades`), dan `lightgbm` (unweighted) `REJECTED` (val `43 trades` fold 1, `net_pnl=-13.9138`, `PF=0.3075`, `DSR=0.0001`, holdout `0 trades`), dibanding True Spot B&H `$100` EW (val `-8.26` / `-825.92 bps`, holdout `-21.90` / `-2190.42 bps`). Holdout `2026-11-14T17:59:59.999Z -> 2026-12-20T14:14:59.999Z` berstatus **SPENT** untuk promosi WP4.
   - **Catatan G3-v2 (`STOP`, git SHA `5b71faf`, `trained_at=2026-12-20T16:03:19Z`, `models/spot_15m_h4_v1btc/g3-real-v2/`):** Run audit pasca-perbaikan paritas `class_weight=None` (seragam unweighted pada semua kandidat) dan label deadband simetris (`dataset_sha256=b1e96a27...`, `v1_btc`, 32 fitur, `BTCUSDT,SOLUSDT,XRPUSDT`, `15m`, `H=4`, `round_trip_cost_bps=30.0`, `thresholds: min_prob_up=0.6, min_prob_margin=0.1`, `prior_trials=3`, `num_trials=6`) pada jendela dev `2026-06-24T07:29:59.999Z -> 2026-11-14T16:44:59.999Z` dan jendela holdout **SPENT** yang sama (`2026-11-14T17:59:59.999Z -> 2026-12-20T14:14:59.999Z`, `holdout_purged_rows=12`, `embargo_ms=3600000`). Model terpilih/tersimpan adalah `hist_gb` (`status=REJECTED`, terkalibrasi, `artifact_sha256=3782ea37...`), dan seluruh 3 kandidat gagal `validation_gate` (`passed=false`, status `REJECTED`, `0 trades` di holdout):
     - `hist_gb` (saved/selected, `REJECTED`): val `1 trade` (fold 4), `net_pnl=-0.2228`, `mean_return_bps=-22.28`, `PF=0.0000`, `win_rate=0.0`, `max_dd=0.22%`, `DSR=0.0000`, `val_log_loss=0.6221`, `ece_up=0.0057`; holdout `0 trades`, `net_pnl=0.0`, `log_loss=0.9068`. Gate FAIL: `OOS trades 1 < 30`, `net_pnl <= 0`, `PF < 1.20`, `DSR < 0.90` (`beats_checks`: `baseline_logreg=true`, `baseline_logreg_holdout=false`, `buy_and_hold=true`, `no_trade=false`).
     - `lightgbm` (`REJECTED`): val `9 trades` (fold 2), `net_pnl=-3.5256`, `mean_return_bps=-39.17`, `PF=0.2868`, `win_rate=0.5556`, `max_dd=4.52%`, `DSR=0.0020`, `val_log_loss=0.6199`, `ece_up=0.0072`; holdout `0 trades`, `net_pnl=0.0`, `log_loss=0.9046`. Gate FAIL: `OOS trades 9 < 30`, `net_pnl <= 0`, `PF < 1.20`, `DSR < 0.90` (`beats_checks`: `baseline_logreg=true`, `baseline_logreg_holdout=false`, `buy_and_hold=true`, `no_trade=false`).
     - `logreg` (`REJECTED`): val `112 trades` (fold 2), `net_pnl=-28.6644`, `mean_return_bps=-25.59`, `PF=0.6578`, `win_rate=0.4286`, `max_dd=36.13%`, `DSR=0.0017`, `val_log_loss=0.6217`, `ece_up=0.0207`; holdout `0 trades`, `net_pnl=0.0`, `log_loss=0.9089`. Gate FAIL: `net_pnl <= 0`, `PF < 1.20`, `DSR < 0.90` (`trades=true`; `beats_checks`: `baseline_logreg=null`, `baseline_logreg_holdout=null`, `buy_and_hold=false`, `no_trade=false`).
     - Benchmark True Spot B&H (`$100` EW): val `-8.26` (`-825.92 bps`), holdout `-21.90` (`-2190.42 bps`). Keputusan gate: **`STOP`** (0 kandidat `APPROVED_FOR_SHADOW`; total trial DSR kumulatif menjadi `6`).
