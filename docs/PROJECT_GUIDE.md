# Panduan Project dan Status Pengembangan

Dokumen ini adalah panduan teknis utama. Tanggal status operasional yang dicatat: **10 Desember 2026 (WIB)**. Konfigurasi runtime dan dataset lokal sengaja tidak disertakan di repository; status runtime hanya gambaran saat pengecekan, bukan jaminan proses tetap berjalan.

## 1. Tujuan, cakupan, dan batas keselamatan

Project ini menjalankan bot Binance Spot, mengumpulkan data pasar, mengevaluasi sinyal, mengelola order dan risiko, serta menyediakan API/WebUI lokal untuk pemantauan dan kontrol. Mode yang tersedia mencakup Testnet, paper trading, dan konfigurasi live yang harus diaktifkan secara sadar. Template repository menggunakan **Testnet + paper trading + live disarmed**.

WebUI/API adalah control plane administratif. Simpan `BOT_ADMIN_TOKEN` secara privat, ikat server ke loopback kecuali ada deployment terproteksi, dan akses VPS melalui SSH tunnel/VPN. Gunakan API key tanpa izin withdraw, IP allowlist, dan kredensial khusus Testnet untuk pengujian. `config/config.yaml`, `.env`, private keys, audit DB, logs, serta data collector adalah state lokal dan tidak boleh dikomit.

Dokumentasi ini tidak menjanjikan hasil trading. Backtest, Testnet, paper broker, serta telemetry riset tidak membuktikan profitabilitas atau kesiapan Mainnet.

## 2. Peta direktori dan kepemilikan

| Direktori/file | Tanggung jawab |
|---|---|
| `main.py` | Entrypoint, startup/shutdown, wiring komponen, loop engine, candle refresh, reconciliation, screener, dan server. |
| `core/` | Runtime dan infrastruktur trading: `config.py` memuat YAML/env; `rest_client.py` akses REST; `ws_client.py` eksekusi WebSocket API; `depth_manager.py` stream/cache market data; `executor.py` lifecycle order/posisi; `risk_manager.py` guard dan sizing; `paper_broker.py` simulasi lokal; `state.py` state/snapshot; `database.py` dan `history_store.py` persistence; `microstructure_observer.py` dan `microstructure_recorder.py` telemetry; `readiness.py`, `telemetry.py`, `rate_limiter.py`, `notifier.py`, `telegram_rpc.py`, `error_taxonomy.py`, `instance_lock.py`, `async_bridge.py`, `filters.py`, `json_fast.py` mendukung operasi. |
| `strategy/` | Sinyal dan riset: `scanner.py`, `indicators.py`, `filters.py`, `trade_policy.py`, `pair_screener.py`, `correlation.py`, `drift_monitor.py`, `validation.py`, `microstructure.py`, dan `microstructure_replay.py`. |
| `server/` | API FastAPI, autentikasi dan rate limit (`auth.py`), status/diagnostics/control/config/backtest endpoints, setup API, serta WebSocket stream. |
| `webui/` | UI statis tanpa build step: `index.html`, `css/`, `js/main.js`, `js/modules/` (API, state, WS, chart, orderbook, config drawer, setup, controls, tables, theme, system, rendering), `favicon.svg`, dan library chart vendored di `vendor/`. |
| `scripts/` | Operator dan riset: `setup_wizard.py`, `doctor.py`, `preflight_probe.py`, `check_env_drift.py`, `keygen.py`, `backtest.py`, `soak_watchdog.py`, `run_microstructure_collector.py`, dan `microstructure_replay.py`. |
| `config/` | `config.example.yaml` adalah template aman yang dilacak Git; `config.yaml` adalah konfigurasi operator lokal dan di-ignore. |
| `deploy/` | Unit contoh `systemd` untuk menjalankan service. Sesuaikan user/path dan hak tulis lokal sebelum memasang. |
| `tests/` | Tes unit/integrasi backend; `tests/e2e/` berisi spesifikasi Playwright WebUI dan performa. |
| `docs/superpowers/plans/` | Rencana riset Fase 3 dan Fase 4 yang masih relevan; bukan bukti bahwa gate empiris sudah lulus. |
| `.github/workflows/ci.yml` | Pipeline CI untuk compile, environment drift, dan pytest. |
| `install.sh`, `.env.example`, `requirements*.txt`, `package*.json`, `playwright.config.ts` | Instalasi, contoh env, dependency Python, tooling E2E, dan konfigurasi test browser. |
| `data/`, `logs/`, `keys/`, `.codegraph/`, `venv/`, `node_modules/` | Artefak runtime/development lokal; tidak dikirim ke GitHub. |

## 3. Arsitektur dan alur runtime

1. `main.py` memuat `config/config.yaml` dan environment (`.env`), membuat state/database serta klien exchange, lalu menyalakan layanan/loop yang dibutuhkan.
2. `DepthCacheEngine` memperoleh order-book/depth dan candle stream; klien REST melengkapi metadata, candle, ticker, dan operasi fallback. User-data stream mengirim update akun/order saat kredensial tersedia.
3. Screener opsional memperbarui himpunan simbol yang dipantau. Loop trading membaca cache depth/candle dan mengevaluasi kandidat melalui `VolatilityDetector`/scanner. Observer microstructure, bila diaktifkan, mengumpulkan telemetry secara terpisah dan bukan default filter live.
4. Kandidat melewati pemeriksaan kualitas data/pasar dan strategi: spread, volume, coverage, gain/regime MTF, serta guard/filter yang dikonfigurasi. Signal diagnostics mencatat alasan kandidat dilewati.
5. Risk manager memvalidasi batas order, saldo/sizing, posisi terbuka, loss/drawdown/cooldown dan guard lain. Execution engine menjalankan order memakai WebSocket API dengan fallback REST sesuai klasifikasi hasil; state dan database mencatat lifecycle/audit.
6. Executor memantau posisi, stop/target/trailing, pending order dan rekonsiliasi terhadap exchange. Reconciliation memperbaiki perbedaan state tanpa mengandalkan snapshot UI.
7. FastAPI menyajikan endpoint health, status, kontrol, konfigurasi, riwayat/metrics, setup, diagnostics dan backtest. `/ws/stream` mendukung auth pada frame pertama, snapshot awal, lalu delta untuk UI. WebUI menampilkan status dan menyediakan kontrol yang diautentikasi.
8. Shutdown menutup loop, koneksi, dan storage secara teratur. Single-instance locks mencegah instance yang bersaing memakai state runtime yang sama.

`core/paper_broker.py` menyediakan simulasi paper lokal; ia berbeda dari akun Binance Testnet. `exchange.testnet=true` memilih lingkungan exchange, sedangkan `risk.paper_trading` memilih jalur eksekusi/simulasi. Jangan menyimpulkan satu flag otomatis mengaktifkan atau menonaktifkan yang lain.

## 4. Strategi, risiko, dan evaluasi

### Strategi live

- `strategy/scanner.py` menyusun/evaluasi kandidat berdasar candle, movement/gain, volume, coverage dan spread; regime MTF dan override per simbol tersedia.
- `strategy/indicators.py` menyediakan indikator; `strategy/filters.py` dan guard di scanner menolak candle/entry yang tidak memenuhi kondisi. Pengaturan meliputi RSI/ATR, anti-chase/knife, candle shape, fee-to-target, gap, serta regime.
- `strategy/pair_screener.py` melakukan seleksi dua tahap terhadap pool simbol pasar dan metrik trend/liquidity; fitur ini diaktifkan lewat config.
- `strategy/correlation.py` membatasi eksposur pada aset yang bergerak berkorelasi. `strategy/trade_policy.py` menyediakan aturan/policy trading bersama komponen evaluasi.

### Risiko dan eksekusi

Risk controls berada terutama di `core/risk_manager.py`, `core/executor.py`, dan `core/config.py`. Parameter penting mencakup paper/live arming, notional per order, jumlah posisi, stop loss/take profit/trailing, slippage, order test preflight, batas rugi harian/pair, rolling drawdown, loss streak, cooldown, sizing, dan session window. `armed_for_live_orders` merupakan safety gate tersendiri; jangan mengendurkan hard risk limits untuk memaksa sinyal. Stop order exchange, rekonsiliasi, pending order handling, dust, serta pair locks harus tetap konsisten dengan policy.

### Backtest dan validasi

`scripts/backtest.py` menjalankan replay candle dengan fee, slippage, exit/policy dan opsi detail timeframe. `strategy/validation.py` menyediakan validasi/walk-forward dan metrik seperti Deflated Sharpe Ratio. Gunakan split kronologis dan hindari look-ahead; hasil fixture/unit test hanya memvalidasi implementasi, bukan edge pasar.

### Microstructure research

`strategy/microstructure.py` menghitung fitur dari depth/trade flow; observer/recorder di `core/` merekam feed publik melalui collector terpisah. `scripts/microstructure_replay.py` dan `strategy/microstructure_replay.py` menyediakan loader, validasi skema/alignment, filter entry offline, dan replay eksperimen. Observer default nonaktif dan fitur tidak boleh memengaruhi order live sebelum seluruh gate riset serta review terpisah selesai.

## 5. Konfigurasi dan kredensial

- `config/config.example.yaml`: template safe defaults; `install.sh` menyalinnya hanya bila `config/config.yaml` belum ada dan tidak menimpa file operator.
- `config/config.yaml`: konfigurasi runtime lokal, diabaikan Git. `PATCH /api/v1/config` dapat menyimpan sebagian perubahan ke file ini.
- `.env.example`: daftar env placeholder; salin ke `.env`, kemudian isi nilai privat. `.env` diabaikan Git.
- `BINANCE_API_KEY` dan `BINANCE_API_SECRET` dipakai untuk HMAC; `BINANCE_PRIVATE_KEY_PATH` memilih private key Ed25519 lokal. `BOT_ADMIN_TOKEN` melindungi API/WebSocket. Telegram/Discord/webhook opsional.
- Validasi env dapat dijalankan dengan `./venv/bin/python scripts/check_env_drift.py`. Jangan menaruh credential di YAML, manifest riset, issue, screenshot, atau log.
- Default API server adalah loopback (`127.0.0.1`). Jangan expose port admin ke Internet tanpa kontrol jaringan/auth tambahan.

## 6. Workflow operasi

### Instalasi dan setup

`./install.sh` mendeteksi Python 3.11+, membuat/menggunakan `venv`, memasang `requirements.txt`, membuat folder runtime, menginisialisasi YAML aman jika belum ada, lalu menjalankan `scripts/setup_wizard.py` dan doctor. Flag: `--non-interactive`, `--no-systemd`, `--dir <path>`, `--help`.

Setup terminal/WebUI memilih Testnet/paper/Mainnet-paper/live-disarmed; wizard tidak boleh mengaktifkan live arming. Simpan token admin secara aman. Jalankan:

```bash
./venv/bin/python main.py doctor
./venv/bin/python main.py preflight
./venv/bin/python main.py
```

WebUI tersedia di `/ui`; health check publik di `/api/v1/health`. Semua endpoint administratif harus memakai token. Endpoint panic/close/config dan test E2E yang memutasi state hanya dicoba pada instance uji.

### Operasi Linux

`deploy/binance-bot.service` adalah contoh unit systemd, bukan konfigurasi siap pakai universal. Verifikasi working directory, user/group, environment file, izin tulis ke YAML/data/logs/keys, restart policy, dan systemd hardening sebelum menginstal. Doctor, preflight, health endpoint, logs, dan watchdog di `scripts/soak_watchdog.py` adalah alat diagnosis; jangan membuat dua instance untuk database/runtime yang sama.

### Perintah umum

```bash
./venv/bin/python -m pytest -q
./venv/bin/python -m compileall -q config core scripts server strategy tests main.py
./venv/bin/python scripts/check_env_drift.py
./venv/bin/python -m scripts.backtest --help
./venv/bin/python -m scripts.microstructure_replay --help
npx playwright test
```

Playwright E2E memerlukan dependency npm/browser dan target WebUI terpisah yang aman. Konfigurasi target dapat diberikan melalui `BOT_E2E_URL`; jangan arahkan tes mutatif ke bot yang sedang trading. CI yang ada menjalankan compileall, env drift dan pytest; browser E2E bukan bagian dari workflow CI saat ini.

## 7. API/WebUI, storage, dan observabilitas

API groups meliputi health/status, candles, control toggle/panic-exit, positions/orders, trades/metrics/audit, config, screener, system doctor/preflight/test-notification, setup wizard, dan backtest. WebSocket `/ws/stream` memerlukan auth frame pertama; delta mode mengurangi payload dan membangunkan UI ketika state berubah. Auth failure limiter, idempotency, security headers, batas WebSocket clients dan input validation berada di server/API.

SQLite audit/history memakai `data/bot_audit.db`; konfigurasi dapat menunjuk DB lain. File data microstructure berada di `data/microstructure/` sebagai gzip JSONL per partisi. Logs, database, lock files, research partitions, report runs, dan keypair bersifat lokal. `.gitignore` sengaja mengecualikan semuanya.

## 8. Troubleshooting

Mulai dari pemeriksaan lokal yang tidak menghubungi Binance atau mengubah konfigurasi:

```bash
./venv/bin/python main.py doctor --skip-rest --skip-port
```

Doctor memeriksa pemuatan konfigurasi, kelengkapan `.env`, izin file sensitif, SQLite WAL, bind safety, dan placeholder kredensial. Opsi `--skip-port` penting bila bot sedang berjalan: port yang sudah dipakai oleh bot adalah normal, tetapi akan dianggap tidak tersedia untuk proses baru. Setelah pemeriksaan lokal lulus, pemeriksaan REST dan offset waktu dapat dijalankan dengan `./venv/bin/python main.py doctor --skip-port`; ini menghubungi Binance sesuai mode Testnet/Mainnet pada konfigurasi. `./venv/bin/python main.py preflight` adalah probe read-only tambahan. Jangan jalankan dua instance bot untuk mengatasi masalah startup.

| Gejala | Pemeriksaan dan tindakan |
|---|---|
| `venv/bin/python` atau dependency tidak ditemukan | Jalankan dari direktori project dan pastikan virtualenv ada. Buat/perbaiki environment melalui `./install.sh`; bila instalasi manual, buat venv dan pasang `requirements.txt` sesuai bagian instalasi. Jalankan command Python dengan `./venv/bin/python`, bukan Python global. |
| `Configuration file not found`, YAML tidak valid, atau startup berhenti saat memuat config | Pastikan `config/config.yaml` tersedia dan valid. Bila file belum ada, salin template dengan `cp config/config.example.yaml config/config.yaml`; jangan menimpa konfigurasi operator yang sudah ada. Jalankan doctor untuk melihat kesalahan pemuatan. Periksa indentation YAML serta nilai mode Testnet/paper yang memang dimaksud. |
| `ModuleNotFoundError` saat menjalankan script | Gunakan entrypoint package, misalnya `./venv/bin/python -m scripts.run_microstructure_collector --help` atau `./venv/bin/python -m scripts.microstructure_replay --help`, dari root project. Pemanggilan file script secara langsung dapat membuat root project tidak masuk ke import path. |
| Port WebUI sudah digunakan | Periksa pemilik port, misalnya `ss -ltnp 'sport = :8000'`. Jika itu instance bot yang memang diinginkan, jangan start instance kedua dan jalankan doctor dengan `--skip-port`. Jika prosesnya tidak dikenal, identifikasi dan hentikan hanya setelah dipastikan aman; jangan membunuh proses berdasarkan nomor port tanpa verifikasi. |
| Health endpoint tidak merespons | Coba `curl -fsS http://127.0.0.1:8000/api/v1/health`, lalu periksa status proses/service dan log startup. Pastikan host/port pada config cocok dengan URL yang diuji; jika bind hanya loopback, akses dari mesin lain tidak akan berhasil tanpa SSH tunnel/VPN atau konfigurasi jaringan yang disengaja. |
| API/WebUI memberi 401/unauthorized | Pastikan token admin yang digunakan cocok dengan `BOT_ADMIN_TOKEN` pada `.env` runtime dan konfigurasi yang sedang dibaca service. Saat token kosong, startup dapat membuat token dan menyimpannya ke `.env`. Jangan menaruh token di URL, issue, screenshot, atau output terminal yang dibagikan. |
| Binance REST/auth gagal atau order ditolak | Pastikan jaringan dan mode exchange pada config sesuai dengan kredensial (Testnet key untuk Testnet), kredensial tidak berupa placeholder, permission Spot tepat, dan konfigurasi HMAC/Ed25519 konsisten. Untuk Ed25519, periksa path private key dan bahwa public key terkait sudah didaftarkan pada akun. Jangan kirim secret/key saat meminta bantuan. Baca pesan error yang sudah disamarkan di doctor/log. |
| Doctor melaporkan offset jam besar atau timestamp error | Periksa sinkronisasi waktu sistem (`timedatectl status`) dan layanan NTP/chrony. Sinkronkan jam sebelum mengulang probe; jangan memperbesar `recv_window` sebagai pengganti memperbaiki clock drift. |
| Bot hidup tetapi tidak membuka trade | Status `running` hanya berarti proses berjalan, bukan bahwa sinyal atau order pasti terjadi. Periksa status WebUI/log dan diagnostik kandidat untuk alasan skip; pastikan market data tidak stale, symbol aktif/valid, saldo dan minimum notional terpenuhi, serta tidak ada cooldown, batas posisi/loss, session window, readiness, atau order guard yang menolak entry. Jangan menonaktifkan hard risk limits atau memaksa order untuk membuat aktivitas terlihat. |
| WebSocket/data pasar stale atau putus-sambung | Periksa konektivitas keluar, log reconnect, jam sistem, serta apakah simbol dan interval candle valid. Biarkan mekanisme reconnect bekerja; jangan membuat instance tambahan. Jika status tidak pulih, simpan waktu/gejala dan log yang sudah disamarkan sebelum restart terencana. |
| Binance rate-limit (429) atau IP ban (418) | Kurangi atau hentikan permintaan manual dan biarkan backoff aplikasi bekerja. Hindari loop restart atau menjalankan banyak probe/instance sekaligus. Untuk 418, tunggu sampai ban berakhir dan tinjau pola request sebelum mencoba lagi. |
| SQLite busy/WAL atau state tidak konsisten | Pastikan hanya satu instance memakai file database/runtime yang sama. Jangan hapus `data/bot_audit.db`, file `-wal`/`-shm`, atau lock file ketika proses masih hidup. Ambil backup yang konsisten dan periksa database hanya setelah menghentikan service dengan tertib; eskalasi bila pemeriksaan WAL tetap gagal. |
| systemd service gagal start/restart | Periksa `systemctl status binance-bot --no-pager` dan `journalctl -u binance-bot -n 100 --no-pager`. Unit di `deploy/binance-bot.service` adalah template: sesuaikan `<LINUX_USER>`, `WorkingDirectory`, `EnvironmentFile`, `ExecStart`, serta `ReadWritePaths` dengan instalasi sebelum dipasang. Pastikan user service dapat membaca `.env`/key dan menulis ke direktori runtime. |
| Tes Playwright gagal atau mengubah bot | Jalankan E2E hanya terhadap instance disposable yang terisolasi, dengan akun/data uji, dan set `BOT_E2E_URL` ke target itu. Tes dapat mengubah config, toggle, atau memicu panic-exit; jangan arahkan ke bot aktif. Untuk backend, `npm test` menjalankan pytest. |
| Arsip collector gagal `gzip -t` atau replay menolak dataset | Jangan gunakan partisi yang masih ditulis atau arsip yang gagal integritas. Pertahankan file asli untuk diagnosis; hanya gunakan partisi yang sudah ditutup dan lolos validasi integritas/schema sesuai rencana fase. Jangan menganggap file parsial sebagai dataset valid. |

### Pemeriksaan proses dan log

Untuk eksekusi foreground, jalankan `./venv/bin/python main.py` dari root project dan baca output terminal. Untuk service systemd:

```bash
systemctl status binance-bot --no-pager
journalctl -u binance-bot -n 100 --no-pager
```

Nama unit bisa berbeda jika operator mengubah nama saat instalasi. Health endpoint di atas tidak memerlukan token; endpoint administratif dan log API memerlukannya. Sebelum membagikan log/diagnostik, hapus API key, secret, token, private key, alamat IP sensitif, dan informasi akun. Jangan menyalin `.env`, `config/config.yaml`, atau key ke laporan.

### Kumpulkan bukti untuk debugging

Sertakan sistem operasi, cara menjalankan (foreground/systemd), langkah reproduksi, waktu kejadian beserta zona waktu, output `doctor --skip-rest --skip-port`, health/status ringkas, dan potongan log yang telah disamarkan. Jangan sertakan file database, kredensial, screenshot yang mengandung token, atau dump konfigurasi runtime.

## 9. Status pengembangan dan hasil terbaru

### Yang sudah ada di codebase

- Runtime Testnet/paper/live-disarmed controls, exchange REST/WS clients (official `binance-sdk-spot`), order lifecycle, reconciliation, protective exits, risk manager, local paper broker, SQLite audit, diagnostics, FastAPI control plane, serta WebUI.
- Setup wizard, doctor, preflight, one-click installer, deployment unit contoh, backtest, WFO/validasi, screener, telemetry/microstructure observer dan recorder sudah memiliki implementasi dan test.
- Jalur replay microstructure offline sudah memiliki loader/validator/filter serta test engineering; keberadaan harness bukan kelulusan empiris.
- Verifikasi pada pembaruan ini: full pytest **406 passed** (satu peringatan deprecation Starlette/httpx); compileall, Bash syntax, dan env drift juga lulus. WebUI browser E2E tidak dijalankan ulang pada perubahan dokumentasi/installer ini.

### Status runtime saat pembaruan dokumen

Health endpoint localhost pada **2026-12-10 18:52 WIB** merespons `running=true`, `testnet=true`, `paper_trading=false`, execution backend Binance Testnet dan `LIVE_ARMED`. Ini state lokal aktif, bukan default repository; `config/config.yaml` sengaja dikecualikan dan tidak dipublikasikan. Verifikasi ulang dengan health/doctor sebelum operasi berikutnya.

### Riset tertunda

- Collector microstructure **tidak terlihat berjalan** saat pengecekan ini. Partisi lokal `2026-12-10.jsonl.gz` gagal `gzip -t` karena `unexpected end of file`, jadi belum layak dipakai untuk replay empiris. File ini lokal dan tidak diupload.
- **Fase 3 belum lulus** dan perlu pengumpulan ulang/lanjutan ke partisi yang sudah ditutup dan lolos integritas. Kriteria pokok pada rencana: minimal 30 hari, 300 kandidat independen sesuai definisi, split kronologis 60/20/20 dengan embargo, validitas/coverage memadai, dan gate holdout net return/CI/peningkatan per simbol.
- **Fase 4 belum menjalankan replay empiris**. Ia bergantung pada Fase 3 lulus plus set data Fase 4 yang independen (rentang minimal 30 hari, 300 kandidat dan holdout tersendiri). Gate mencakup WFE >= 0.5, DSR > 0, expectancy OOS positif setelah biaya pada slippage 5 bps/sisi, drawdown tidak lebih buruk dari baseline, dan reproducibility/no leakage.
- Fase 5 (regime observasional) bersifat opsional setelah gate Fase 4. Fase 6 (shadow/paper/live influence) memerlukan review dan persetujuan eksplisit terpisah. Tidak ada perubahan pada sinyal/order live yang dibenarkan hanya oleh draft atau fixture.

Rincian protokol, input, split, syarat, checklist, dan alur CLI terdapat di dua draft fase yang ditautkan pada README. Jangan memakai partisi aktif/tidak lengkap, data sintetis, atau data Testnet untuk menggantikan arsip riset Mainnet publik.

## 10. Peta dokumentasi dan riwayat rencana

`README.md` berisi start cepat dan pointer; panduan ini adalah sumber utama struktur/workflow/status. Dokumen lama 3 Desember (audit-fixes, migrasi SDK, dan rencana/desain installer) dihapus karena sudah usang terhadap source/test sekarang. Detail yang masih berguna dirangkum di sini. Hanya roadmap Fase 3 dan Fase 4 yang dipertahankan sebagai rencana aktif.

Update status riset ini harus dicatat setelah memeriksa proses collector, integritas partisi tertutup, coverage, dan laporan gate—jangan hanya mengandalkan keberadaan file.
