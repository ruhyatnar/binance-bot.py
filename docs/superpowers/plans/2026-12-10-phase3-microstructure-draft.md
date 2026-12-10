# Fase 3 Microstructure — Plan dan Draft

**Status (2026-12-10 18:52 WIB):** observer read-only dan recorder sudah diimplementasikan; smoke test publik sebelumnya berhasil. Collector tidak berjalan saat pemeriksaan terakhir. Partisi lokal `data/microstructure/2026-12-10.jsonl.gz` gagal `gzip -t` (`unexpected end of file`), sehingga tidak boleh dipakai untuk replay dan harus dianggap belum lengkap/rusak; file tersebut tidak diunggah. Belum ada laporan Fase 3. Observer tetap nonaktif pada config template; gate empiris tetap terkunci sampai tersedia partisi tertutup yang valid, data minimum, dan evaluasi OOS.
**Draft lanjutan:** [Fase 4 — Integrated Replay Sebelum Shadow](2026-12-10-phase4-integrated-replay-draft.md) mendefinisikan persiapan harness, WFO, gate OOS, dan batas sebelum shadow.
**Sudah diimplementasikan:** kalkulator OBI/microprice, rolling CVD bounded, snapshot depth dengan freshness/timestamp, subscription aggTrade pada stream terpisah Mainnet, sampling berkala plus satu sampel kandidat per simbol/candle, writer gzip JSONL bounded, dan retensi 45 hari.
**Smoke/collector:** smoke test sebelumnya memverifikasi feed BTCUSDT Mainnet menghasilkan depth dan aggTrade segar serta gzip JSONL. Collector mandiri untuk BTCUSDT/SOLUSDT/XRPUSDT pernah dijalankan dengan durasi target 35 hari, namun tidak aktif saat pembaruan status ini. Observer/collector terpisah dari jalur order dan tidak memerlukan API key.
**Replay empiris belum dapat dimulai:** belum ada laporan Fase 3 maupun rentang data Fase 4 independen yang memenuhi gate. Partisi lokal yang terakhir diperiksa gagal validasi gzip; recorder menutup partisi saat berganti hari atau shutdown, sehingga berkas hari yang sedang ditulis atau rusak tidak boleh dipakai sebagai input replay. Akses arsip historis L2 belum terverifikasi. Jangan klaim OOS atau mengganti L2 dengan data sintetis.
**Kompatibilitas:** wheel SDK 14.0.0 diperiksa memiliki metode aggTrade dan partial-depth; tes penuh dijalankan pada SDK lokal 15.1.0.

## Konteks dan batas tujuan

Roadmap mengusulkan OBI, microprice, CVD, data derivatif publik, klasifikasi regime, dan routing multi-strategi. Repository sudah memiliki `DepthCacheEngine` untuk L2 top-10, historis OHLCV, backtest, dan WFO, tetapi belum memiliki arsip L2/aggTrade untuk replay. Hasil OOS yang tersedia sebelumnya belum stabil.

Tahap pertama hanya mengumpulkan dan mengevaluasi fitur. Karena order bot saat ini tetap di Testnet, observasi riset harus memakai **public Spot market-data stream Mainnet yang terpisah dan read-only**; jangan mengubah `exchange.testnet` atau memakai fitur ini dalam keputusan order. Testnet stream bukan sumber representatif untuk riset alpha.

## Keputusan desain yang dipakukan

### Feed dan batas keselamatan

- Gunakan Binance Spot WebSocket public market-data endpoint `wss://stream.binance.com/ws` untuk partial depth top-10 @100ms dan `<symbol>@aggTrade`; simbol lowercase. Feed tidak memerlukan API key.
- Implementasi memakai stream API dari `binance-sdk-spot`; versi lokal 15.1.0 memiliki `websocket_streams.agg_trade` dan model `AggTradeResponse`. Sebelum merge, tes kompatibilitas pada versi minimum manifest; naikkan batas minimum hanya jika diperlukan.
- Feed observasi adalah komponen terpisah tanpa referensi ke executor, risk manager, order REST, atau kredensial. Bot tetap Testnet; tidak ada toggle Mainnet trading.
- Ambil simbol aktif dengan batas maksimum 10. Stream mengikuti lifecycle simbol, recovery, dan rotasi koneksi yang ada; rotasi sebelum batas koneksi 24 jam.
- Konfigurasi observer `enabled=false` secara default. Saat dinyalakan nanti, hanya telemetry yang aktif; tidak boleh memengaruhi sinyal atau order.

### Kontrak fitur

Lokasi kalkulasi: `strategy/microstructure.py`; fungsi harus murni, deterministik, tanpa I/O dan tanpa waktu global tersembunyi.

- **Weighted OBI:** gunakan maksimal 10 level dan notional quote `price * quantity`; bobot level ke-`i` (indeks mulai 0) adalah `2**(-i)`. `OBI = (weighted_bid_notional - weighted_ask_notional) / (weighted_bid_notional + weighted_ask_notional)`, hasil valid dalam `[-1, 1]`.
- **Microprice:** dari best bid/ask, `microprice = (ask_price * bid_qty + bid_price * ask_qty) / (bid_qty + ask_qty)`. Catat `microprice_delta_bps = 10_000 * (microprice - mid) / mid`.
- **CVD:** dari payload `aggTrade`, `m=true` berarti buyer maker sehingga arah agresor jual (`-1`); `m=false` berarti agresor beli (`+1`). Signed notional = `sign * price * quantity`. Hitung `cvd_quote` dan `cvd_imbalance = signed_notional_sum / total_notional` untuk rolling 60s dan 300s berdasarkan trade time `T`.
- **Batas data:** depth dianggap stale setelah 1.000 ms; aggTrade dianggap stale setelah 5.000 ms. Gunakan monotonic clock untuk freshness saat runtime dan simpan exchange timestamp serta UTC receipt time untuk replay.
- **Invalid tidak sama dengan nol:** fitur bernilai `null`/invalid untuk book kosong atau crossed, angka non-finite, denominator nol, event malformed, atau feed stale. Deduplicate aggTrade berdasarkan `a`; jika ID terlewat/out-of-order, tandai coverage tidak lengkap sampai 300s data berurutan terkumpul kembali.
- Buffer CVD memakai bucket 1 detik per simbol, maksimal 300 bucket; memori tidak bertambah mengikuti umur proses.

### Sampling, pencatatan, dan replay

- Hitung fitur saat menerima update; persist snapshot berkala setiap 5 detik per simbol dan snapshot tambahan ketika strategi menghasilkan kandidat sinyal (maksimal satu kandidat per simbol per candle keputusan).
- Simpan hanya telemetry yang diperlukan: versi skema, simbol, event/receipt timestamp, best bid/ask/mid, freshness, fitur, validity/coverage flags, dan penanda tipe sampel. Jangan simpan API key, data akun, atau seluruh tick.
- Tulis secara asynchronous ke file harian gzip JSONL di `data/microstructure/`, melalui queue bounded 5.000 record. Jika queue penuh atau disk gagal, hitung dan log drop secara eksplisit; jangan pernah menahan loop trading.
- Retensi 45 hari; hapus partisi kedaluwarsa secara terkontrol. Data recorder terpisah dari `bot_audit.db` dan `bot_shadow_mainnet.db`.
- Replay hanya memakai data yang benar-benar terkumpul. Tidak mengklaim histori OBI untuk periode sebelum recorder aktif.

## Rencana eksekusi

1. **Tahap 1 — observer dan kalkulasi**
   - Tambahkan kalkulator murni, rolling CVD, dan accessor snapshot depth yang menyertakan umur update (accessor saat ini mengembalikan versi/bids/asks; freshness tersedia terpisah lewat `is_stale`).
   - Tambahkan subscription aggTrade pada feed observer, termasuk update/remove simbol, resubscribe, rotasi, shutdown, serta validasi payload.
   - Tambahkan konfigurasi opt-in dengan default observer nonaktif; sambungkan hanya ke recorder/telemetry, bukan jalur strategi/eksekusi.

2. **Tahap 2 — recorder dan uji operasional terisolasi**
   - Implementasikan writer bounded dan rotasi/retensi; gunakan mock feed untuk menguji disconnect, gap, stale, queue overflow, dan disk error.
   - Smoke test tidak menggunakan credential atau menempatkan order; jangan restart bot aktif sebagai bagian dari persiapan ini.

3. **Tahap 3 — kumpulkan data dan evaluasi fitur**
   - Kumpulkan minimal 30 hari dan minimal 300 kandidat non-overlap; bila kurang, lanjutkan pengumpulan tanpa menurunkan batas. Deduplikasi per simbol/candle dan, untuk hitungan sampel independen, jarakkan event minimal 15 menit per simbol.
   - Outcome utama adalah forward long return 5 menit dari harga mid; 1 dan 15 menit sekunder. Split kronologis 60/20/20 dengan purge/embargo 15 menit. Holdout hanya dibuka sekali.
   - Hipotesis directional ditetapkan sebelum capture: bandingkan baseline tanpa filter dengan OBI > 0, microprice delta > 0, CVD 60s imbalance > 0, dan ketiganya sekaligus. Jangan tune threshold setelah melihat holdout.
   - Hitung net outcome dengan fee 0,1% per sisi sesuai baseline konfigurasi saat ini serta slippage stress 5 dan 10 bps per sisi. Laporkan jumlah event valid/invalid, coverage, return net, selisih terhadap baseline, dan 95% block-bootstrap CI per simbol serta agregat.
   - Gate untuk melanjutkan ke **integrated replay**: holdout mean net return positif pada slippage 5 bps, batas bawah CI 95% di atas nol, minimal 10% peningkatan terhadap baseline, dan hasil positif pada sedikitnya 2 dari 3 simbol inti. Jika tidak lulus, fitur tidak diintegrasikan.

4. **Tahap 4 — integrated replay sebelum shadow**
   - Tambahkan fitur terekam ke replay strategi dengan aturan entry/exit, fees, slippage, cooldown, dan risk limits yang sama dengan baseline; lakukan WFO/ablation. Hasil event-level saja tidak cukup untuk mengubah strategi.
   - Gate sebelum shadow: WFE >= 0.5, DSR > 0, OOS net expectancy positif, dan max drawdown tidak lebih buruk dari baseline pada set data yang sama. Bila tidak terpenuhi, tidak ada integrasi operasional.

5. **Tahap 5 — regime observasional, opsional**
   - Hanya setelah tahap 4 lulus, uji classifier deterministik dari indikator yang ada sebagai label observasi. HMM, registry multi-strategi, Futures metrics, dan routing strategi memerlukan rencana serta persetujuan lanjutan.

6. **Tahap 6 — gerbang eksekusi terpisah**
   - Integrasi ke shadow/paper atau pengaruh pada order membutuhkan review hasil dan persetujuan eksplisit baru. Satu fitur per perubahan; risk manager tetap otoritas tertinggi.

## File dan pengujian yang diantisipasi

- Perubahan implementasi tahap awal: `core/depth_manager.py`, `core/config.py`, `main.py`; modul baru `strategy/microstructure.py` dan recorder terisolasi di `core/`.
- Tes: formula OBI/microprice; arah CVD dari `m`; rolling window; duplicate/gap/out-of-order; stale dan malformed; determinisme; bound memori/queue; rotasi dan retensi; tidak ada panggilan executor atau perubahan sinyal; kompatibilitas SDK.
- Verifikasi akhir tahap awal: seluruh tes relevan lulus, observer default tetap mati, mock-feed E2E lulus, dan konfigurasi/process aktif tetap tidak berubah.

## Di luar cakupan

- Order, entry/exit, sizing, veto strategi, atau perubahan risk policy dari fitur baru.
- Futures, leverage, API key Futures, funding/OI poller, ML/meta-labeling, HMM, multi-strategy registry, dan pair-screener changes.
- Perubahan mode trading, kredensial, instalasi dependency, atau restart bot saat persiapan.

## Referensi verifikasi

- [Binance Spot WebSocket Streams — aggTrade dan payload](https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md)
- [Binance Spot Testnet — endpoint dan lifecycle stream](https://github.com/binance/binance-spot-api-docs/blob/master/testnet/web-socket-streams.md)
- Implementasi SDK yang tersedia lokal: `binance-sdk-spot` 15.1.0; manifest saat ini menyatakan `>=14.0.0`.
