# Fase 4 — Integrated Replay Sebelum Shadow

**Status (2026-12-10):** persiapan harness offline sudah diimplementasikan dan memiliki test engineering; replay empiris belum dijalankan. Fase 3 belum lulus dan partisi microstructure lokal terakhir gagal pemeriksaan integritas gzip. Fase 4 bergantung pada kelulusan gate Fase 3 serta rentang evaluasi terpisah yang belum dipakai untuk memilih/meluluskan fitur Fase 3. Replay empiris dan keputusan shadow tetap terkunci sampai prasyarat data dan baseline parity terpenuhi.

## 1. Tujuan

Uji apakah fitur microstructure yang lolos evaluasi Fase 3 meningkatkan hasil strategi secara OOS ketika diterapkan pada aturan entry/exit yang sama dengan baseline. Replay harus deterministik, dapat diulang dari manifest data, tidak menggunakan kredensial, dan tidak mengubah bot aktif atau jalur order.

**Pertanyaan yang dijawab:** apakah filter OBI, microprice, CVD, atau kombinasi yang sudah ditetapkan meningkatkan kinerja strategi setelah biaya, tanpa memperburuk risiko relatif terhadap baseline?

**Bukan tujuan:** mengubah sinyal/risk policy live, memilih threshold baru dari holdout, menjalankan shadow, atau mengirim order.

## 2. Batas keselamatan dan keputusan yang dipakukan

- Replay berjalan offline sebagai CLI terpisah. Tidak ada import atau panggilan ke executor, order REST, risk manager live, atau kredensial.
- Jangan mengubah `main.py`, mode Testnet, konfigurasi observer bot, atau proses bot aktif sebagai bagian dari Fase 4.
- Baseline dan setiap varian memakai candle, konfigurasi strategi, aturan sizing, exit, cooldown, fee, slippage, serta rentang waktu yang sama.
- Gunakan hanya telemetry L2/aggTrade yang benar-benar direkam atau arsip valid. Jangan menyintesis L2 dari candle/trade dan jangan mengklaim hasil untuk periode sebelum data tersedia.
- Threshold hipotesis dibekukan sebelum holdout dibuka; jangan memilih ulang varian berdasarkan hasil holdout.
- Hasil gagal atau tidak cukup data berarti **tidak ada integrasi shadow**. Gate Fase 6 tetap memerlukan persetujuan eksplisit terpisah.

## 3. Prasyarat dan gerbang mulai

### Gate A — Fase 3 lulus

Sebelum replay empiris, lampirkan laporan Fase 3 yang memenuhi seluruh kriteria:

1. Minimal 30 hari data valid serta minimal 300 sampel kandidat non-overlap sesuai definisi Fase 3. Sampel independen berjarak sekurangnya 15 menit per simbol.
2. Evaluasi menggunakan split kronologis 60/20/20 dan purge/embargo 15 menit; holdout belum pernah dipakai untuk pemilihan parameter.
3. Gate Fase 3 terpenuhi pada slippage 5 bps per sisi: mean net return holdout positif, batas bawah CI 95% di atas nol, peningkatan minimal 10% terhadap baseline, dan positif pada minimal 2 dari 3 simbol inti.
4. Manifest membuktikan kelengkapan data, coverage/freshness, versi skema, timezone, rentang waktu, simbol, dan jumlah kandidat valid/invalid.
5. Untuk Fase 4, tersedia sekurangnya 30 hari data L2/aggTrade dan candle dengan minimal 300 kandidat independen, **tidak tumpang tindih dengan data/holdout Fase 3**. Rentang ini dibagi kronologis: 80% development dan 20% holdout Fase 4. Holdout tidak boleh digunakan untuk memilih fitur atau parameter; bila kandidat independen pada holdout belum cukup untuk evaluasi yang stabil, lanjutkan pengumpulan tanpa menurunkan batas. Jika tidak ada data terpisah, Fase 4 hanya boleh menghasilkan uji engineering, bukan bukti OOS independen.

Jika salah satu belum terpenuhi, hanya pekerjaan persiapan yang boleh dilakukan: validasi skema, adapter offline, parity test, dan unit test dengan fixture buatan. Fixture hanya untuk menguji kode; bukan sebagai bukti performa atau pengganti data pasar.

### Gate B — Baseline dapat direproduksi

- `scripts/backtest.py` tetap menjadi referensi simulasi candle dan trade policy.
- Gunakan `strategy.validation.run_walk_forward_optimization` dan `deflated_sharpe_ratio` sebagai implementasi awal WFO/DSR; jangan menulis ulang metrik tanpa alasan dan tes.
- Jalankan baseline pada rentang yang sama dua kali; hasil trade, equity curve, fee, slippage, dan metrik harus identik.
- Catat konfigurasi, versi kode, versi skema telemetry, hash input, serta parameter CLI. Rahasia dan kredensial tidak boleh masuk manifest.
- Laporan merekam hash SHA-256 untuk kode replay, backtest, WFO, trade policy, config loader, dan telemetry adapter agar perubahan implementasi dapat dibedakan.
- Bila baseline parity gagal atau input tidak dapat direproduksi, hentikan sebelum membandingkan varian.

## 4. Data dan kontrak waktu

### Input wajib

- Candle historis dan konfigurasi strategi yang dipakai baseline.
- Bila baseline memakai multi-timeframe atau detail fills, sertakan candle HTF/detail yang sama untuk setiap simbol; jangan mengganti feed tersebut dengan candle alternatif.
- Snapshot observer dari `data/microstructure/` yang skema dan coverage-nya telah diverifikasi.
- Laporan Fase 3, daftar kandidat strategi, serta manifest sumber data.

### Aturan alignment

- Evaluasi fitur hanya pada timestamp kandidat entry yang sama dengan baseline.
- Pilih snapshot terbaru dengan `event_time <= decision_time`; dilarang memakai snapshot sesudah waktu keputusan.
- Depth harus fresh pada batas Fase 3 (maksimum umur 1.000 ms); aggTrade/CVD harus fresh (maksimum umur 5.000 ms) dan memiliki coverage rolling yang valid.
- Jika fitur stale, malformed, gap, atau coverage belum cukup, tandai invalid dan lewati entry hanya pada varian yang mensyaratkan fitur itu. Jangan mengubah nilai invalid menjadi nol. Baseline tetap menjalankan kandidatnya.
- Tolak timestamp periodic duplikat atau out-of-order per simbol; urutkan partisi telemetry secara kronologis di manifest.
- Simpan alasan skip dan jumlah kandidat valid/invalid per simbol dan varian.
- Pastikan satu kandidat hanya dievaluasi sekali; deduplikasi berdasarkan simbol dan candle/decision timestamp sesuai kontrak Fase 3.

### Varian yang diuji

Bandingkan hanya hipotesis yang telah ditetapkan pada Fase 3:

| ID | Varian | Syarat pada waktu keputusan |
|---|---|---|
| B0 | Baseline | Tidak ada filter microstructure |
| M1 | OBI | `OBI > 0` |
| M2 | Microprice | `microprice_delta_bps > 0` |
| M3 | CVD | `cvd_imbalance_60s > 0` dan coverage valid |
| M4 | Gabungan | M1, M2, dan M3 semuanya lolos |

Tidak ada pencarian threshold, kombinasi tambahan, atau pemilihan fitur berdasarkan holdout dalam draft ini.

## 5. Protokol replay dan metrik

### Split dan pencegahan leakage

- Pertahankan split kronologis 60% train / 20% validation / 20% holdout dan purge/embargo 15 menit untuk laporan Fase 3; jangan gunakan ulang holdout tersebut sebagai bukti Fase 4.
- Pada rentang Fase 4 yang terpisah, gunakan 80% awal sebagai development dan jalankan rolling WFO di rentang tersebut dengan `strategy.validation.run_walk_forward_optimization`; 20% akhir menjadi holdout final yang tidak disentuh selama development.
- Bekukan konfigurasi strategi dan parameter (tidak ada optimasi parameter baru untuk varian microstructure). Gunakan objective `calmar` (default WFO saat ini) pada seluruh varian. Jalankan satu konfigurasi tetap, bukan default parameter grid; jika perlu, sediakan mode no-optimization yang kompatibel.
- Terapkan purge/embargo 15 menit pada batas IS/OOS setiap fold dan batas development/holdout. Bila WFO saat ini tidak menyediakan ini, tambahkan pada adapter sebelum hasil empiris dijalankan; jangan mengurangi batas demi memperoleh lebih banyak trades.
- Development boleh dipakai untuk pemeriksaan implementasi dan pemilihan di antara lima varian tetap. Holdout final hanya dibuka sekali setelah kode, konfigurasi, biaya, dan varian dibekukan.
- Tidak boleh ada candle, snapshot, atau trade dari masa depan yang dipakai untuk sinyal, fill, indikator, atau alignment.
- Laporkan hasil tiap simbol (BTCUSDT, SOLUSDT, XRPUSDT) dan agregat; jangan menyembunyikan hasil per simbol yang merugi.

### Simulasi

- Gunakan logika entry/exit, stop/target/trailing, time stop, sizing, dan fill yang sama dengan `scripts/backtest.py` serta `strategy/trade_policy.py`.
- Fee: 0,1% per sisi sesuai baseline yang ditetapkan di Fase 3.
- Slippage: skenario 5 bps dan stress 10 bps per sisi; hitung entry dan exit secara konsisten untuk semua varian.
- Jangan memberi varian microstructure fill yang lebih baik atau latensi yang lebih rendah daripada baseline.
- Bila strategi membuka posisi yang tumpang tindih atau membatasi jumlah posisi, terapkan batas yang sama pada seluruh varian.

### Metrik dan definisi

Laporkan sekurangnya jumlah kandidat/entry valid, trades, win rate, gross/net PnL, expectancy net per trade, profit factor, Sharpe, max drawdown dan persentase drawdown, exposure, fee, slippage, serta interval keyakinan.

- **WFE:** gunakan definisi `run_walk_forward_optimization`: rata-rata skor OOS dibagi rata-rata skor IS, dengan objective yang sama dan dibekukan untuk semua varian. Fungsi menghasilkan WFE 0 bila skor IS tidak positif; perlakukan keadaan itu sebagai gagal, bukan sebagai hasil yang lolos.
- **DSR:** untuk OOS WFO development, gunakan `deflated_sharpe_ratio` yang ada pada return OOS per trade yang dinormalisasi terhadap quote awal. Fungsi mengeluarkan observed Sharpe, expected max Sharpe, z-score, probability, skewness, kurtosis, jumlah percobaan, dan jumlah return. Koreksi jumlah percobaan harus mencakup semua varian yang dibandingkan dan seluruh fold; jika WFO saat ini tidak dapat menerima jumlah lintas-varian, tambahkan parameter opsional dengan default kompatibel. Hitung juga DSR sekali pada holdout final dengan seluruh varian yang diuji sebagai trial count. Catat return count dan trial count; kurang dari tiga return atau status WFO bukan `ok` berarti tidak lulus.
- **Drawdown parity:** bandingkan max drawdown pada equity curve dengan modal awal dan metode valuasi yang sama; varian tidak boleh lebih buruk dari baseline pada set data yang sama.
- Bootstrap/CI menggunakan blok waktu kalender, termasuk hari tanpa trade sebagai return nol; jangan menganggap setiap trade berurutan independen. Gunakan metode dan seed deterministik yang dicatat.

WFE dihitung dari rolling folds pada development. DSR, net expectancy, dan drawdown holdout dihitung pada 20% final yang terpisah. Definisi tersebut mengikuti implementasi repository dan harus dibekukan sebelum holdout. Bila implementasi WFO perlu diperluas untuk memasukkan filter/event microstructure, perubahan harus opsional dan menjaga perilaku default backtest/WFO tetap identik; jangan mengganti definisi setelah melihat hasil.

### Gate Fase 4

Satu varian hanya **lulus untuk diajukan ke review shadow** jika seluruh syarat berikut tercapai pada holdout:

1. WFE >= 0,5.
2. DSR > 0.
3. Net expectancy OOS positif setelah biaya pada skenario 5 bps per sisi.
4. Max drawdown tidak lebih buruk daripada baseline pada periode dan modal awal yang sama.
5. Hasil dan coverage dapat direproduksi dari manifest; tidak ada pelanggaran alignment atau leakage.

Skenario 10 bps wajib dilaporkan sebagai stress. Hasil stress tidak boleh disamarkan; bila expectancy negatif, rekomendasi harus menyatakan sensitivitas terhadap biaya secara eksplisit. Gate ini hanya mengizinkan **review** untuk shadow, bukan mengaktifkan shadow atau trading.

## 6. Implementasi jalur riset

Perubahan dibatasi pada jalur riset:

1. Tambahkan CLI/module replay offline, misalnya `scripts/microstructure_replay.py`, untuk memuat candle, telemetry, config, dan manifest.
2. Tambahkan validasi skema dan alignment timestamp yang menolak data tak valid, duplikat yang tidak dapat diselesaikan, urutan waktu rusak, atau coverage yang tidak cukup.
3. Integrasikan filter pada batas kandidat entry dengan default tanpa filter. Pertahankan `run_backtest` baseline; jika hook perlu ditambahkan ke `scripts/backtest.py`, default `None` harus mempertahankan daftar trade, equity curve, dan metrik baseline (dibuktikan dengan parity test).
4. Tambahkan adapter opsional untuk WFO di `strategy/validation.py` agar filter microstructure yang sama diterapkan pada IS dan OOS tanpa mengubah baseline, mengoptimasi threshold fitur, atau memasukkan data masa depan. Pertahankan WFE/DSR yang ada dan koreksi trial count lintas-varian seperti di Bagian 5.
5. Keluarkan artefak versi JSON/CSV berisi manifest, konfigurasi non-rahasia, hasil per varian/simbol/fold, jumlah invalid/skip, biaya, metrik, dan keputusan gate.
6. Jangan mengubah konfigurasi bot, `main.py`, observer lifecycle, keputusan strategi live, atau executor.

### Manifest dan pemanggilan CLI

Semua path di manifest relatif terhadap direktori file manifest. Laporan Fase 3 harus berupa JSON yang memuat `gate_passed: true` dan `data_end_ms` (UTC epoch milliseconds). `phase4_end_ms` bersifat eksklusif.

```json
{
  "schema_version": 1,
  "phase3_report": "./phase3-report.json",
  "phase4_start_ms": 1800000000000,
  "phase4_end_ms": 1802592000000,
  "config_file": "../../config/config.yaml",
  "candle_files": {
    "BTCUSDT": "./candles/BTCUSDT.json",
    "SOLUSDT": "./candles/SOLUSDT.json",
    "XRPUSDT": "./candles/XRPUSDT.json"
  },
  "htf_candle_files": {
    "BTCUSDT": "./candles/htf/BTCUSDT.json",
    "SOLUSDT": "./candles/htf/SOLUSDT.json",
    "XRPUSDT": "./candles/htf/XRPUSDT.json"
  },
  "detail_candle_files": {
    "BTCUSDT": "./candles/detail/BTCUSDT.json",
    "SOLUSDT": "./candles/detail/SOLUSDT.json",
    "XRPUSDT": "./candles/detail/XRPUSDT.json"
  },
  "microstructure_files": [
    "./microstructure/2027-01-15.jsonl.gz"
  ],
  "simulate_grid_tp": false,
  "simulate_limit_entry": false,
  "output_dir": "./reports/run-001"
}
```

`htf_candle_files` dan `detail_candle_files` opsional, tetapi bila diberikan harus memuat ketiga simbol. Setel opsi simulasi sama dengan baseline; keduanya default `false`.

Setelah gate data siap, jalankan development terlebih dahulu. Perintah ini **tidak** membuka holdout:

```bash
./venv/bin/python -m scripts.microstructure_replay --manifest /path/to/phase4-manifest.json
```

Tinjau dan bekukan kode, konfigurasi, varian, serta input development. Hanya setelah itu buka holdout secara eksplisit dengan manifest dan input yang sama:

```bash
./venv/bin/python -m scripts.microstructure_replay --manifest /path/to/phase4-manifest.json --open-holdout
```

CLI menolak gate Fase 3 yang belum lulus, rentang yang tumpang tindih/terlalu pendek, partisi gzip yang belum lengkap, schema yang tidak didukung, data kurang untuk tiga simbol, serta output directory yang sudah membuka holdout. Mode development menulis `development.json` dan berhenti. `--open-holdout` mensyaratkan laporan development siap dan hash input/kode yang sama, lalu membuat `holdout-opened.json` sebelum evaluasi satu kali dan menghasilkan `phase4-replay.json`. Jika jumlah kandidat tidak cukup setelah holdout dibuka, hasil tetap gagal dan rentang itu tidak boleh dipakai ulang untuk tuning.

## 7. Tes wajib sebelum menjalankan data empiris

- **Baseline parity:** tanpa filter menghasilkan hasil identik dengan backtest yang ada pada fixture dan dataset referensi kecil.
- **No look-ahead:** snapshot setelah decision time tidak pernah dipilih; sampel yang sama/lebih awal dipilih secara deterministik.
- **Invalid/stale:** data stale, malformed, gap, kosong, atau coverage belum cukup menolak hanya varian yang bergantung padanya dan tercatat jelas.
- **No zero fallback:** nilai invalid tidak diubah menjadi nol atau lolos filter secara tidak sengaja.
- **Costs/fills:** fee dan slippage dihitung sama pada entry/exit semua varian; uji kedua sisi.
- **Split integrity:** purge/embargo, timestamp batas, dan larangan akses holdout dari fase tuning diuji.
- **Metric fixtures:** WFE, DSR, expectancy, dan drawdown diverifikasi pada seri kecil dengan hasil yang diketahui; input tak cukup membuat metrik gagal/tidak terdefinisi secara eksplisit.
- **WFO compatibility:** baseline rolling WFO tanpa filter tetap sama; filter diterapkan pada semua fold; DSR `num_trials` mencakup seluruh varian/fold, bukan hanya satu pemanggilan varian.
- **Isolation:** uji replay tidak membuat koneksi WebSocket/REST, tidak membaca API key, dan tidak memanggil executor.
- **Reproducibility:** input, seed bootstrap, serta konfigurasi yang sama menghasilkan output yang identik.

## 8. Urutan eksekusi

| Langkah | Pekerjaan | Syarat lanjut |
|---|---|---|
| 0 | Tinjau dan bekukan protokol ini: definisi WFE/DSR, biaya, split, varian, gate | Tidak ada ambiguitas protokol |
| 1 | Implementasikan loader, manifest, validator, dan temporal join offline | Tes skema/alignment lulus |
| 2 | Tambahkan adapter filter kandidat dan output artefak | Baseline parity lulus |
| 3 | Jalankan seluruh tes wajib dan review diff | Tidak ada perubahan jalur live |
| 4 | Penuhi Gate A dan Gate B; bekukan hash input/kode/config | Semua syarat prareplay terpenuhi |
| 5 | Jalankan rolling WFO hanya pada 80% development; bekukan varian dan parameter; simpan `development.json` | WFE dan diagnostik development tersedia |
| 6 | Tinjau hash dan bekukan kode/input; jalankan ulang dengan `--open-holdout` untuk membuka 20% holdout sekali | Hash cocok; hitung DSR, net expectancy, drawdown, dan gate |
| 7 | Review hasil untuk keputusan terpisah tentang shadow | Persetujuan eksplisit baru diperlukan |

Langkah 1–3 dapat dimulai sebelum data 30 hari lengkap sebagai persiapan engineering. Langkah 4–6 tidak boleh dilewati atau disamarkan dengan data fixture, data sintetis, atau arsip yang tidak memenuhi kontrak.

## 9. Hentikan/rollback

Hentikan replay dan jangan lanjut ke shadow jika baseline parity gagal, data tidak memenuhi coverage, alignment/leakage tidak dapat dibuktikan, kandidat kurang dari batas, hasil tidak reproducible, gate statistik gagal, atau drawdown memburuk. Simpan laporan kegagalan dan manifest agar keputusan dapat diaudit. Menghapus perubahan harness riset tidak boleh memerlukan perubahan atau restart bot aktif.

## 10. Checklist kesiapan eksekusi

- [ ] Gate A Fase 3 lulus dan laporan ditautkan.
- [ ] Definisi metrik dibekukan sebelum holdout.
- [ ] Dataset, manifest, skema, serta hash input tersedia dan tervalidasi.
- [ ] Baseline parity lulus.
- [ ] Varian, biaya, split, embargo, seed, dan konfigurasi telah dibekukan.
- [ ] Seluruh tes pada Bagian 7 lulus.
- [ ] Tidak ada perubahan pada bot Testnet, observer live, kredensial, atau executor.
- [ ] Pemilik keputusan menyetujui pembukaan holdout satu kali.
- [ ] Hasil hanya digunakan untuk review; shadow memerlukan persetujuan terpisah.
