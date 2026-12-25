# Arsitektur dan Desain Sistem

Dokumen ini menjadi referensi tunggal (*single source of truth*) untuk arsitektur internal, kepemilikan modul, alur runtime, mesin eksekusi, matriks mode trading, gerbang kesiapan (*Hard Readiness Arming Gate*), strategi/risiko, serta lapisan persistensi pada **Binance Spot Trading Bot** (`binance-bot.py`).

Untuk panduan instalasi, konfigurasi, endpoint REST/WebSocket, WebUI, Telegram RPC, `systemd`, CLI, dan *troubleshooting*, lihat [Panduan Operasional](OPERATIONS.md).

---

## 1. Gambaran Umum dan Peringatan Eksperimental

`binance-bot.py` adalah bot trading kripto *bare-metal* berbasis Python 3.11+ untuk **Binance Spot** (Mainnet, Spot Testnet, serta Shadow/Paper Broker lokal) yang dibangun di atas SDK resmi `binance-sdk-spot`, `asyncio`, `FastAPI`/`uvicorn`, SQLite WAL, dan WebUI SPA statis tanpa langkah *build*.

> **Peringatan Eksperimental & Status Strategi Bawaan:**
> - **Strategi momentum bawaan (`strategy/scanner.py` — `VolatilityDetector`) berstatus placeholder infrastruktur**, bukan strategi siap-modal dengan *alpha* terbukti.
> - Evaluasi riset historis (`scripts/backtest.py` dan `scripts/strategy_research.py`) menunjukkan konfigurasi strategi bawaan dan baseline *screen* harian/4h **belum lulus gerbang *out-of-sample* (WFO / DSR / holdout)** pada BTC/SOL/XRP dengan friksi fee 0,1%/sisi + slippage.
> - Jangan mengaktifkan eksekusi Mainnet berdana nyata sebelum strategi pengganti atau konfigurasi tervalidasi lulus seluruh gate kuantitatif (`--wfo`, `evaluate_validation_gate`, `deflated_sharpe_ratio`) dan soak shadow positif.

---

## 2. Peta Direktori dan Kepemilikan Modul

### Root Orchestrator

| File | Tanggung Jawab |
|---|---|
| `main.py` | Entrypoint CLI terpadu (`cli_main`: `run`, `setup`, `doctor`, `preflight`, `keygen`, `download-data`), `run_bot()`, orkestrasi task paralel (`uvicorn_server`, `kline_refresh_loop`, `trading_engine_loop`, `reconcile_loop`, `screener_loop`, `telegram_rpc`), `validate_bind_safety()`, `_SecretRedactingFilter`, `StateLogHandler`, serta mekanisme restart (`RESTART_EXIT_CODE = 42`). |

### Lapisan Inti (`core/`)

`core/` berisi `core/__init__.py` dan **20 modul runtime/infrastruktur**:

| Modul | Tanggung Jawab |
|---|---|
| `core/async_bridge.py` | `LoopThread`: menjalankan coroutine SDK asinkron pada event loop daemon privat dari kode sinkron secara aman (mencegah deadlock dan membatalkan task saat shutdown). |
| `core/config.py` | Dataclass konfigurasi (`AppConfig`, `ExchangeConfig`, `StrategyConfig`, `RiskConfig`, `ServerConfig`, `DatabaseConfig`, `NotificationConfig`, `ScreenerConfig`), `load_config()`, validasi ketat & batas lintas-field, `validate_and_apply_runtime_patch()`, `editable_config_payload()`, dan `save_config_atomic()`. |
| `core/database.py` | `DatabaseManager`: persistensi SQLite mode WAL (`trade_audit`, `positions`, `risk_state`, `pair_locks`), metrik performa, ringkasan TCA (`get_tca_summary`), pemantauan kesehatan storage, dan backup online atomik via `sqlite3.backup()` + `PRAGMA quick_check`. |
| `core/depth_manager.py` | `DepthCacheEngine`: stream WebSocket publik Binance untuk L2 partial book depth (`LEVELS_10` @ `100ms`), WS klines termultipleks (primer + HTF), dan callback opsional `agg_trade`, lengkap dengan pemulihan stale per simbol (`resubscribe_symbol`) maupun `force_restart`. |
| `core/error_taxonomy.py` | `classify_binance_error()` dan `ClassifiedError`: mengklasifikasikan error SDK/transport ke 4 fase (`pre_call`, `rejected`, `ambiguous`, `accepted`) untuk keputusan failover yang aman dari duplikasi order. |
| `core/executor.py` | `OrderLifecycleManager`: mesin lifecycle order/posisi end-to-end — pra-cek slippage L2 & step-dust, `test_new_order` preflight, eksekusi `MARKET`/`LIMIT`/`LIMIT_MAKER`, reprice & smart-cancel pending order, Grid TP parsial, breakeven & trailing stop (dengan pengetatan RSI), protective `STOP_LOSS_LIMIT` di exchange, adopsi orphan, rekonsiliasi order/saldo, dan `panic_exit_all()`. |
| `core/filters.py` | `SymbolFilterCache` & `SymbolFilters`: cache metadata `exchangeInfo` (`PRICE_FILTER`, `LOT_SIZE`, `MARKET_LOT_SIZE`, `NOTIONAL`/`MIN_NOTIONAL`, `PERCENT_PRICE_BY_SIDE`) dengan pembulatan `Decimal` presisi dan clamp harga `STOP_LOSS_LIMIT`. |
| `core/history_store.py` | `HistoricalKlineStore`, `fetch_public_klines()`, dan `cli_download_main()` (`main.py download-data`): cache SQLite WAL (`data/market_history.db`) dan pengunduh inkremental klines publik Binance. |
| `core/instance_lock.py` | `ModeScopedInstanceLock`: kunci eksklusif OS (`fcntl.flock` non-blocking) berbasis mode (`.bot_testnet.lock`, `.bot_live.lock`, `.bot_shadow.lock`) ditambah hash path DB (`.bot_db_<sha256[:12]>.lock`) agar dua proses tidak pernah merusak state/SQLite yang sama. |
| `core/json_fast.py` | Serialisasi JSON deterministik (`dumps_str`, `dumps_bytes`, `loads`) dengan sanitasi `NaN`/`Inf` ke `null`, dukungan `Decimal`, dan penolakan JSON non-standar. |
| `core/notifier.py` | `NotifierManager`, `TelegramProvider`, `DiscordProvider`, `WebhookProvider`, serta `validate_webhook_url()`: pengiriman notifikasi sinkron/asinkron dengan cooldown per event, redaksi token, dan proteksi SSRF ketat (HTTPS publik saja, tanpa redirect). |
| `core/paper_broker.py` | `PaperExecutionBroker` & `PaperRestProxy`: simulator broker lokal polimorfik (mengimplementasikan kontrak `SpeedExecutionEngine` + proxy REST) memakai orderbook L2 live, simulasi latency & maker/taker fee, lock saldo, fill `LIMIT`/`STOP_LOSS_LIMIT` berbasis depth tick, serta persistensi dompet di `risk_state` (`paper_wallet_v1`). |
| `core/rate_limiter.py` | `WeightGovernor` (kuota 1 menit dengan *priority lane* `high` vs `normal` dan sinkronisasi header `X-MBX-USED-WEIGHT-1M`) serta `OrderCountTracker` (kuota rolling 10 detik dan 1 menit pada soft limit 80%). |
| `core/readiness.py` | `evaluate_production_readiness()`: evaluator skor kesiapan operasional 9 check (0–100, status `READY`/`CAUTION`/`BLOCKED`) beserta verifikasi statistik soak shadow untuk Hard Readiness Arming Gate. |
| `core/rest_client.py` | `BinanceRestClient`: pembungkus `binance-sdk-spot` REST API dengan konversi model Pydantic ke plain dict/list, rate governor, fail-fast HTTP 418, backoff HTTP 429 (`Retry-After`), deteksi clock drift `-1021`, dan retry terbatas khusus operasi baca transient (`5xx`/network). |
| `core/risk_manager.py` | `RiskManager`: seluruh guard pra-entry (daily max loss MTM, daily profit lock, max open positions, max trades/day, pair lock, pair daily quarantine, UTC session window, BTC crash guard fail-closed, loss streak pause, rolling drawdown, CUSUM pause, symbol cooldown), position sizing (`fixed`, `fixed_fractional`/`risk_based`, `volatility_targeted`, `fractional_kelly`), serta kalkulasi proteksi TP/SL. |
| `core/state.py` | `SystemState`: store runtime thread-safe berbasis `RLock` dengan copy-on-write, pelacakan versi per section (`meta`, `balances`, `symbols`, `positions`, `open_orders`, `diagnostics`, `screener`, `depth`, `candles`, `config`), `snapshot_readonly()`, `build_delta()`, dan listener wakeup WebSocket. |
| `core/telegram_rpc.py` | `TelegramRpcHandler` & `TelegramRpcRunner`: kontroler slash command dua arah via Telegram long-polling dengan allowlist `chat_id` dan `TELEGRAM_ALLOWED_USER_IDS`, validasi usia pesan (`<= 120s`), dan tantangan `/panic confirm`. |
| `core/telemetry.py` | `ProcessTelemetry`: sampler `/proc/self` ringan tanpa dependensi eksternal (RSS MB, CPU %, jumlah thread, backend event loop `uvloop`/`asyncio`, klien WS aktif) dengan cache TTL 5 detik. |
| `core/ws_client.py` | `SpeedExecutionEngine`: eksekusi order Binance WS API (HMAC maupun Ed25519) + stream User Data (`executionReport`, `outboundAccountPosition`) dengan dispatch worker queue, failover idempotent ke REST via `orig_client_order_id`, serta rotasi koneksi berkala. |

### Lapisan Strategi dan Validasi (`strategy/`)

`strategy/` berisi `strategy/__init__.py` dan **8 modul strategi/kuantitatif**:

| Modul | Tanggung Jawab |
|---|---|
| `strategy/scanner.py` | `VolatilityDetector` dan `get_effective_strategy()`: evaluasi kandidat entry (spread, rasio volume, cakupan jendela waktu, gain momentum, serta orkestrasi filter + `symbol_overrides` per simbol). |
| `strategy/filters.py` | Fungsi filter murni: `check_mtf_regime()`, `check_chase_guard()`, `check_knife_guard()`, `check_anti_chase_ema_atr()`, `check_candle_quality()`, `check_atr_expansion()`, `check_bar_gap()`, `check_fee_to_target()`. |
| `strategy/indicators.py` | Indikator teknikal berbasis `Decimal` murni: `ema()`, `sma()`, `wilder_rsi()`, `atr()`, dan `adx()` (ADX + `+DI`/`-DI`). |
| `strategy/trade_policy.py` | Kebijakan exit & bracket berbasis `Decimal`: `compute_bracket()`, `compute_atr_bracket()`, `ratchet_stop_loss()` (breakeven), `evaluate_exit()` (TP, SL, trailing + aktivasi + pengetatan RSI exhaustion + `trailing_amend_step_pct`, time stop), dan `evaluate_grid_take_profit()`. |
| `strategy/pair_screener.py` | `TrendPairScreener`: seleksi pair USDT Spot 2 tahap (24h ticker + likuiditas/spread Testnet/Mainnet + filter leveraged token/denylist, lalu skoring multi-indikator EMA/ADX/RSI/ATR + hysteresis `retain_score_bonus`). |
| `strategy/correlation.py` | `evaluate_portfolio_correlation()`: guard korelasi Pearson berbasis *log-return* yang disejajarkan timestamp-nya terhadap posisi/pending terbuka. |
| `strategy/drift_monitor.py` | `CusumDriftMonitor`: detektor *alpha-decay* satu arah (CUSUM negatif) atas return trade tertutup dengan status `NORMAL`, `THROTTLED` (sizing `0.5x`), `PAUSED` (`0.0x`), atau `ALERT`. |
| `strategy/validation.py` | Validasi kuantitatif murni Python: `deflated_sharpe_ratio()` (Bailey & Lopez de Prado), `monte_carlo_bootstrap()`, `run_walk_forward_optimization()` (WFO rolling dengan *embargo/purge* + *parameter plateau*), dan `evaluate_validation_gate()`. |

### Lapisan Server API (`server/`)

`server/` berisi **4 file**:

| File | Tanggung Jawab |
|---|---|
| `server/__init__.py` | Mengekspor `create_app`. |
| `server/app.py` | Factory FastAPI (`create_app`), header keamanan & GZip, cache idempotensi TTL 120s, seluruh endpoint REST `/api/v1/*`, layanan UI statis `/ui`, serta hub WebSocket `/ws/stream` (`full` dan `delta`, heartbeat `ping`/`pong`). |
| `server/auth.py` | `AuthFailureLimiter` (pembatasan gagal auth per IP berbasis sliding window), `verify_token_value()` (constant-time `hmac.compare_digest`), `extract_bearer_token()`, dan `make_auth_dependency()`. |
| `server/ai_analyst.py` | Analis AI read-only (`agy_available()`, `build_prompt()`, `run_agy()`): merakit ringkasan metrik/20 trade terakhir tanpa kredensial dan memanggil CLI `agy --print ... --mode plan` di direktori sementara kosong. |

### Lapisan Antarmuka (`webui/`)

UI SPA statis tanpa langkah kompilasi/build:

- `webui/index.html` — Struktur SPA 4 tab (`Terminal`, `Trades`, `Backtest`, `System`) dan 3 modal/drawer (`config-modal`, `stops-modal`, `setup-modal`).
- `webui/css/style.css` — Styling tema gelap/terang, responsif terminal, chart, dan tabel.
- `webui/favicon.svg` — Ikon tab browser.
- `webui/vendor/lightweight-charts.standalone.production.js` — Library grafik candlestick & equity curve *vendored* (lokal, sesuai CSP `script-src 'self'`).
- `webui/js/theme-init.js` — Inisialisasi awal tema sebelum render pertama (menghindari *flash of unstyled theme*).
- `webui/js/main.js` — Entrypoint SPA ES module: inisialisasi tab, kontrol chrome, shortcut `Ctrl/Cmd+K`, manajemen fokus modal, dan bootstrap sesi.
- `webui/js/modules/` — **Tepat 15 modul ES**:
  1. `api.js` — Wrapper `apiFetch` dengan Bearer token & penyimpanan token sesi.
  2. `backtest.js` — Form backtest, eksekusi preset comparison (`/backtest/compare`), validasi WFO/MC (`/backtest/validate`), grafik equity, dan tabel simulasi.
  3. `chart.js` — Render candlestick Lightweight Charts, overlay `Vol`/`EMA`/`Brackets`/`Markers`, dan strip indikator (`ADX`, `RSI`, `ATR%`, `Vol Ratio`, `Spread`).
  4. `config-drawer.js` — Drawer editor konfigurasi live (`#config-modal`), grup filter kategori, validasi lintas-field, konfirmasi 2 klik untuk perubahan live/guard, dan indikator `restart_required`.
  5. `format.js` — Utilitas pemformatan angka/harga/qty/waktu/USD, normalisasi candle, dan escape CSV.
  6. `modals.js` — Banner status, stack toast, dan modal edit SL/TP posisi (`#stops-modal`).
  7. `orderbook.js` — Render L2 bids/asks dan spread real-time pada panel orderbook.
  8. `render-scheduler.js` — Koordinator dirty-flag per section berbasis `requestAnimationFrame` & pemulihan saat tab browser kembali aktif.
  9. `setup.js` — Modal Setup Wizard (`#setup-modal`), pembuatan keypair Ed25519, uji koneksi, dan polling `boot_id` pasca-restart.
  10. `state.js` — State client SPA, registry referensi DOM, dan penggabungan frame WebSocket `full`/`delta` (`applyWsFrame`).
  11. `system.js` — Panel AI Analyst, Resource & Stream, Production Readiness Scorecard, Hardening/API Weight/Filters, SQLite Online Backups, Manual Reconcile & Pair Locks, serta Doctor/Preflight/Test Notification.
  12. `tables.js` — Render saldo aset, posisi aktif (PnL live, edit SL/TP, close manual), order terbuka, diagnostik sinyal (Cards/Table), screener, execution tape/log filter, analitik performa/TCA, riwayat trade & ekspor CSV, serta audit order.
  13. `theme.js` — Pengelola tema gelap/terang (`localStorage` key `bb_theme`) dan palet chart.
  14. `widgets.js` — Kartu bento situasional: *Win/Loss & Equity*, *Wallet Allocation*, dan *Momentum Heatmap*.
  15. `ws.js` — Koneksi `/ws/stream` (auth frame, mode delta, heartbeat `ping`/`pong`, pengukur RTT & throughput), serta sinkronisasi badge status.

### Skrip Operasional, Instalasi & Deployment (`scripts/`, `install.sh`, `deploy/`)

**8 skrip Python** di `scripts/`:
- `scripts/setup_wizard.py` — Wizard terminal/non-interaktif, generator `BOT_ADMIN_TOKEN`, penulis atomik `.env` (`0600`) & `config/config.yaml`, serta `--install-service`.
- `scripts/doctor.py` — Diagnostik lokal & exchange (validasi config, env drift, izin file `0600`, SQLite WAL, bind safety, placeholder secret, port TCP, REST ping & offset jam).
- `scripts/preflight_probe.py` — Probe Binance *read-only* (offset jam, `get_account`, `exchangeInfo`, pembulatan filter simbol).
- `scripts/check_env_drift.py` — Validasi sinkronisasi kunci `.env` terhadap `.env.example` dan deteksi potensi bocoran secret di `.env.example`.
- `scripts/keygen.py` — Generator pasangan kunci Ed25519 (`PKCS#8` private `0600` + `SPKI` public + SHA-256 fingerprint).
- `scripts/backtest.py` — Mesin replay candle & CLI (dukungan detail timeframe intra-bar, HTF MTF, `LIMIT`/`LIMIT_MAKER` entry, Grid TP, WFO, Monte Carlo, DSR).
- `scripts/strategy_research.py` — Skrip riset ter-preregistrasi (*donchian_55_20*, *ema100_trend*, *rsi2_pullback*, holdout 30%, regime classification, fold WFO ber-embargo, stress slippage, DSR, MC).
- `scripts/soak_watchdog.py` — Watchdog pemantau soak paper/shadow jangka panjang via `/api/v1/health`, `/api/v1/status`, dan `/api/v1/system/readiness`.

Artefak instalasi & deployment:
- `install.sh` — Installer satu perintah (Linux/macOS, Python 3.11+, pembuatan `venv`, inisialisasi YAML aman, wizard, doctor, dan penawaran systemd).
- `deploy/binance-bot.service` — Template unit `systemd` bare-metal dengan hardening filesystem/resource.

### Pengujian (`tests/` & `tests/e2e/`)

- `tests/` — Suite unit & integrasi Python (`pytest`), mencakup engine eksekusi, risk manager, CUSUM, readiness, paper broker, database WAL, REST/WS failover, server security, API control/setup, Telegram RPC, backtest/validation, dan skrip operasional.
- `tests/e2e/` — Pengujian browser end-to-end Playwright terisolasi:
  - `tests/e2e/isolated_server.py` — Server E2E *offline* mandiri dalam `TemporaryDirectory` dengan stub REST/executor/klines sintetis; **tidak pernah** menyentuh `.env`, `config/config.yaml`, `data/bot_audit.db`, `keys/`, atau API Binance.
  - `tests/e2e/webui.e2e.spec.ts` — Cakupan fungsional penuh UI, autentikasi, toggle/panic, konfigurasi, backtest, dan setup.
  - `tests/e2e/webui_performance.e2e.spec.ts` — Verifikasi SPA ES module, zero console/CSP errors, WS delta, RTT telemetry, tema, dan responsivitas UI.
  - `tests/e2e/webui_wave1_regressions.e2e.spec.ts` — Uji regresi komponen WebUI wave-1 (state edge-cases, circuit breaker banner, diagnostic rendering, dll.).

---

## 3. Alur Runtime, Task Paralel, Bind Safety & Redaksi Log

### Urutan Startup (`run_bot` di `main.py`)

1. `configure_logging(system_state)` memasang stream console + `StateLogHandler` (meneruskan log `INFO+` ke `SystemState`) dan membungkus seluruh handler root dengan `_SecretRedactingFilter`. Level `httpx` & `httpcore` diturunkan ke `WARNING` agar URL bot Telegram tidak tercatat di level `INFO`.
2. `load_config()` membaca `.env` (tanpa menimpa env proses yang sudah ada) dan `config/config.yaml` beserta seluruh validasi tipe/rentang.
3. Jika `BOT_ADMIN_TOKEN` kosong, `ensure_admin_token(Path(".env"))` membuat token acak 64 hex (`secrets.token_hex(32)`) dan menyimpannya ke `.env` (`0600`).
4. `_register_config_secrets(config)` mendaftarkan seluruh secret literal ke `_SecretRedactingFilter`.
5. `validate_bind_safety(config.server.host, config.bot_admin_token)`:
   - Host selain loopback (`127.0.0.1`, `localhost`, `::1`) **ditolak** jika `len(BOT_ADMIN_TOKEN) < 32` atau mengandung marker placeholder (`your_`, `placeholder`, `changeme`, `xxx`).
   - Jika host non-loopback lolos validasi panjang/placeholder, server mencatat peringatan HTTP plain-text dan menyarankan SSH tunnel/VPN/TLS reverse proxy.
6. Menentukan mode & mengunci instance (`ModeScopedInstanceLock`) lalu membuka `DatabaseManager(db_path_raw)`.
7. Menginisialisasi `BinanceRestClient`, `SymbolFilterCache`, lalu:
   - Jika `use_paper_broker=True`: membuat `PaperExecutionBroker` + `PaperRestProxy`.
   - Jika `use_paper_broker=False`: membuat `SpeedExecutionEngine` (menggunakan `rest_client` langsung).
8. Membuat `VolatilityDetector`, `RiskManager`, `NotifierManager`, `OrderLifecycleManager`, `TrendPairScreener`, dan aplikasi FastAPI (`create_app`).
9. Menjalankan langkah pra-loop:
   - `executor.restore_state()` memulihkan posisi `OPEN`, pending entry `LIMIT`/`LIMIT_MAKER` dari `trade_audit`, dan realisasi PnL harian.
   - Inisialisasi himpunan simbol (`entry`, `pinned`, `monitored`), dan `filters.load()`.
   - Jika berjalan di **Live Mainnet** dengan `enforce_readiness_arming_gate=true`, menjalankan `evaluate_production_readiness()`; bila `BLOCKED`, `armed_for_live_orders` otomatis diubah menjadi `False` dan alert `CRITICAL` dikirim.
   - Sinkronisasi saldo awal (`_load_initial_balances`) & `reconcile_positions_with_exchange()`, preload klines primer & HTF, pengecekan offset jam (`check_clock_offset()`), lalu menyalakan `depth_engine.start()` dan `ws_client.start()` (bila tidak ada kredensial & bukan shadow broker, `system_state.is_running` diset `False`).

### Task Paralel & Mekanisme Shutdown / Restart

`run_bot()` menjalankan 5 task inti dalam `asyncio.wait(..., return_when=asyncio.FIRST_COMPLETED)` ditambah 1 task opsional:

1. `uvicorn_server` — Server HTTP/WebSocket FastAPI.
2. `kline_refresh_loop` — Refresh klines primer & HTF di background (`asyncio.to_thread`), melewati simbol yang stream WS kline-nya sehat tanpa gap bar.
3. `trading_engine_loop` — Poll L2 depth per `engine_poll_interval_seconds` (default `0.5s`), update feed `BTCUSDT` untuk crash guard, evaluasi exit posisi (`executor.on_price_tick`) menggunakan `best_bid`, evaluasi sinyal entry (`scanner.evaluate`), guard `risk_manager.can_open_position`, guard korelasi (`evaluate_portfolio_correlation`), eksekusi `open_position`, update `signal_diagnostics`, serta `executor.check_pending_orders()`.
4. `reconcile_loop` — Setiap `reconcile_interval_seconds` (default `30s`), probe heartbeat WS, jalankan `reconcile_open_orders()` dan `reconcile_positions_with_exchange()`, serta rotasi `ws_client`/`depth_engine` bila sudah tua (`should_rotate()`) dan tidak ada order in-flight.
5. `screener_loop` — Menjalankan `TrendPairScreener` secara berkala sesuai `screener.scan_interval_minutes` atau saat dibangunkan oleh pembaruan config.
6. `telegram_rpc` (opsional, hanya jika `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID` terisi) — Task tambahan yang dipantau terpisah dengan done-callback agar error jaringan Telegram tidak menjatuhkan engine trading.

Pada saat `SIGINT`, `SIGTERM`, atau `on_restart_requested`:
- `shutdown_event.set()` dan `server.should_exit = True`.
- Task background dibatalkan secara tertib, server diberi waktu drain 3 detik.
- `executor.cancel_all_pending_entries()` membatalkan pending limit entry, lalu `executor.wait_in_flight_drain(10.0)` menunggu operasi in-flight selesai.
- `depth_engine.stop()`, `ws_client.stop()`, `rest_client.close()`, `db.close()`, dan `instance_lock.release()` dieksekusi berurutan.
- **Restart (`RESTART_EXIT_CODE = 42`)**: bila setup/kontrol meminta restart, `run_bot()` mengembalikan kode `42`. Di `cli_main()`:
  - Jika variabel lingkungan `INVOCATION_ID` ada (menandakan proses dikelola oleh `systemd`), `main.py` mengembalikan exit code `42` agar `systemd` (`Restart=on-failure`) me-restart proses bersih.
  - Jika tidak ada `INVOCATION_ID` (eksekusi foreground/shell), proses mengganti dirinya sendiri in-place lewat `os.execv(sys.executable, [sys.executable, *sys.argv])`.

---

## 4. Data Pasar dan Siklus Order

### Market Data & Rate Limit

- **`DepthCacheEngine`** berlangganan partial book depth (`LEVELS_10` setiap `100ms`) lewat Spot WebSocket Streams. Saat `exchange.enable_ws_klines=true`, ia juga berlangganan klines termultipleks (interval primer + HTF MTF bila aktif) dan mendukung callback `agg_trade`. Jika depth atau kline suatu simbol stale (`> ws_stale_seconds`), `trading_engine_loop` melakukan `resubscribe_symbol(sym)` dengan cooldown 30 detik, atau `force_restart()` dengan cooldown 60 detik bila perlu.
- **`BinanceRestClient`** memakai `ConfigurationRestAPI(..., retries=0)` dan mengelola retry sendiri:
  - Hanya call baca (`retry_transient=True` dan `is_order=False`) yang di-retry pada error jaringan/5xx (`_TRANSIENT_BACKOFF_SECONDS = (0.3, 0.8)`).
  - HTTP `429` pada non-order di-backoff sesuai header `Retry-After` (atau eksponensial hingga 60s). HTTP `418` (IP ban) langsung fail-fast (`raise`). Kode `-1021` memicu peringatan sinkronisasi jam NTP/chrony.
  - Header respons (`X-MBX-USED-WEIGHT-1M`, `X-MBX-ORDER-COUNT-10S`, `X-MBX-ORDER-COUNT-1M`) serta metadata `rate_limits` WS/REST disinkronkan ke `WeightGovernor` dan `OrderCountTracker`.
- **`SymbolFilterCache`** melakukan pembulatan kuantitas (`stepSize` / `marketStepSize`), harga (`tickSize`), validasi `minNotional`/`maxNotional`, dan `PERCENT_PRICE_BY_SIDE` sebelum order dikirim.

### Siklus Eksekusi Order (`SpeedExecutionEngine` & `OrderLifecycleManager`)

1. **Failover WS -> REST yang Aman**:
   - `SpeedExecutionEngine` mengirim order melalui Spot WebSocket API (`order_place`, `order_cancel_replace`, `order_cancel`) pada `LoopThread` privat dan menyimak stream User Data (`executionReport`, `outboundAccountPosition`) lewat queue worker.
   - `core/error_taxonomy.py` memetakan error ke `pre_call`, `rejected`, `ambiguous`, atau `accepted`.
   - Jika WS belum siap atau terjadi error non-ambiguous vs ambiguous: pada fase `ambiguous` (`TimeoutError`, `ConnectionError`, `-1001`, `-1006`, `-1007`, atau duplikat `-2010`), mesin **terlebih dahulu melakukan probe REST** berdasarkan `orig_client_order_id` (`_probe_or_rest`). Order baru via REST hanya dikirim bila probe mengembalikan `-2013` (order tidak ditemukan), mencegah eksekusi ganda.
2. **Validasi Pra-Entry (`open_position`)**:
   - Mengecek guard mode & Hard Readiness Gate, panic lock, in-flight/pending symbol, backoff saldo tidak cukup, `risk_manager.can_open_position`, `max_open_positions`, sizing (`RiskManager.calculate_order_quote_usdt`), batas eksposur dan open risk agregat (`max_total_exposure_usdt`, `max_total_open_risk_usdt`), filter simbol, step-size dust guard (`max_step_dust_pct`), estimasi VWAP slippage dari L2 asks (`_check_pre_trade_slippage <= max_slippage_pct`), dan opsional `test_new_order` preflight (`enable_order_test_preflight`).
3. **Jalur Entry `MARKET` vs `LIMIT` / `LIMIT_MAKER`**:
   - **`MARKET`**: menggunakan `quoteOrderQty`, langsung mencatat `trade_audit` (beserta metrik TCA: `signal_price`, `arrival_mid_price`, `realized_slippage_bps`, `spread_bps`, `decision_ts_ms`, `submit_ts_ms`, `fill_ts_ms`) dan memfinalisasi posisi (`_finalize_opened_position`).
   - **`LIMIT` / `LIMIT_MAKER`**: menghitung harga limit berbasis L2 bid & `limit_entry_offset_bps` (post-only di-clamp di bawah `best_ask`), mendaftarkan order di `_pending_entries`. `check_pending_orders()` memantau timeout (`limit_order_timeout_seconds`), melakukan *cancel-replace* hingga `limit_order_max_reprices` (dibatasi `limit_order_max_chase_pct`), mendukung timeout action `cancel` atau `market_fallback`, serta **Smart Cancel** (`pending_smart_cancel_enabled`): membatalkan pending jika melewati `pending_max_bars_ttl`, harga lari melampaui `pending_max_runaway_atr * ATR`, sinyal berbalik di bawah EMA(9), atau kelelahan RSI (`prev_rsi >= 75` dan menurun).
4. **Manajemen Posisi Terbuka & Exit (`on_price_tick`)**:
   - Memperbarui High-Water Mark (`high_water_mark`) dan menyimpannya ke DB secara adaptif.
   - Mengevaluasi **Grid Take Profit** (`grid_tp_enabled`, 1–5 level `grid_tp_steps` dengan jumlah `sell_share_pct = 100%`) untuk jual parsial teraudit (`is_partial_leg`, `trade_group_id`) sebelum promosi ke exit penuh bila sisa posisi menjadi dust.
   - Mengevaluasi `evaluate_exit()`: Take Profit, Stop Loss, Breakeven Ratchet (`breakeven_trigger_pct` + `breakeven_fee_buffer_pct`), Trailing Stop (`trailing_activation_pct`, `trailing_stop_pct`, pengetatan oleh RSI exhaustion via `trailing_rsi_exhaustion_threshold` & `trailing_rsi_tighten_factor`), dan Time Stop (`time_stop_seconds`).
   - **Exchange Protective Stop (`enable_exchange_stop_loss`)**: menempatkan `STOP_LOSS_LIMIT` jual di Binance dengan offset limit `exchange_stop_limit_offset_pct`, melakukan cancel-replace stop saat SL naik melampaui ambang `trailing_amend_step_pct` (`_amend_protective_stop`), dan membatalkan/menyelaraskan protective stop secara atomik sebelum exit manual, Grid TP, atau `panic_exit_all()`.
   - Jika sisa kuantitas di bawah batas valid bursa, `_close_dust_position()` menutup catatan posisi secara aman.
5. **Rekonsiliasi & Adopsi Orphan**:
   - `reconcile_open_orders()`: menyinkronkan `get_open_orders()`, memprobe order pending yang hilang dari daftar terbuka, serta memeriksa/memasang ulang atau memfinalisasi `protective_order_id` yang tereksekusi di bursa.
   - `reconcile_positions_with_exchange()`: mencocokkan saldo aset dasar dengan posisi `OPEN` di DB. Jika saldo exchange kosong (setelah verifikasi ulang `get_account()`), posisi stale ditutup (dan PnL dihitung jika protective stop tereksekusi). Jika `enable_orphan_adoption=true`, saldo aset termonitor tanpa posisi terbuka hanya diadopsi apabila terdapat bukti order `BUY` milik bot yang belum terkonsumsi di `trade_audit` dalam jendela `orphan_adopt_window_hours` — saldo manual pengguna tanpa bukti order bot diabaikan (`ignored_manual`).

---

## 5. Mode Eksekusi dan Isolasi State

Perilaku runtime dikendalikan oleh kombinasi 4 flag: `exchange.testnet`, `risk.paper_trading`, `risk.local_paper_broker_on_testnet`, dan `risk.armed_for_live_orders`. Di `main.py`:

```python
use_paper_broker = (not ex_testnet and rk_paper) or (ex_testnet and rk_paper and rk_local_testnet)
```

| `exchange.testnet` | `risk.paper_trading` | `risk.local_paper_broker_on_testnet` | `risk.armed_for_live_orders` | Backend (`execution_backend`) | `trading_mode` (`/api/v1/health`) | Database & Lock Scope | Kredensial Exchange | Perilaku Eksekusi |
|---|---|---|---|---|---|---|---|---|
| `true` | `true` | `false` *(default template)* | `false` / `true` | `binance_testnet` | `PAPER` | `data/bot_audit.db` · `.bot_testnet.lock` | Wajib key Testnet | **Mengirim order ke Binance Spot Testnet** via `SpeedExecutionEngine` (bukan simulator lokal). Tanpa key Testnet, engine berstatus paused (`is_running=false`). |
| `true` | `true` | `true` | `false` / `true` | `shadow_local` | `PAPER` | `data/bot_shadow_testnet.db` *(atau path custom `shadow_db_path`)* · `.bot_shadow.lock` | Tidak wajib | **Paper Broker Lokal di Testnet**: simulasi L2 depth Testnet di `PaperExecutionBroker`, DB & backup (`data/backups/shadow/`) terpisah dari DB live. |
| `true` | `false` | *(diabaikan)* | `false` | `binance_testnet` | `LIVE_DISARMED` | `data/bot_audit.db` · `.bot_testnet.lock` | Wajib key Testnet | Terhubung ke Testnet, **order baru diblokir** karena `armed_for_live_orders=false`. |
| `true` | `false` | *(diabaikan)* | `true` | `binance_testnet` | `LIVE_ARMED` | `data/bot_audit.db` · `.bot_testnet.lock` | Wajib key Testnet | Mengirim order ke Binance Spot Testnet (Readiness Gate hanya memblokir Mainnet). |
| `false` | `true` | *(diabaikan)* | `false` / `true` | `shadow_local` | `PAPER` | `risk.shadow_db_path` (default `data/bot_shadow_mainnet.db`) · `.bot_shadow.lock` | Tidak wajib | **Mainnet Shadow Mode**: simulasi lokal terhadap L2 depth Mainnet real-time; trade tertutup dipakai sebagai bukti soak sebelum Live Mainnet. |
| `false` | `false` | *(diabaikan)* | `false` | `binance_live` | `LIVE_DISARMED` | `data/bot_audit.db` · `.bot_live.lock` | Wajib key Mainnet | Terhubung ke Mainnet (saldo & rekonsiliasi aktif), namun **semua entry baru diblokir**. |
| `false` | `false` | *(diabaikan)* | `true` | `binance_live` | `LIVE_ARMED` | `data/bot_audit.db` · `.bot_live.lock` | Wajib key Mainnet | **Live Mainnet** (dana nyata): wajib lolos **Hard Readiness Arming Gate** baik saat startup maupun saat `open_position()`. |

### Aturan Penting Isolasi Shadow & Restart

- **Routing DB Shadow Testnet vs Mainnet**: di `main.py`, bila `use_paper_broker=True`, `exchange.testnet=true`, dan `risk.shadow_db_path` masih bernilai default `"data/bot_shadow_mainnet.db"`, path otomatis dialihkan ke `"data/bot_shadow_testnet.db"` agar simulasi Testnet tidak mencemari statistik soak shadow Mainnet.
- **Lock Berbasis Mode & DB (`ModeScopedInstanceLock`)**: selain lock scope (`testnet`, `live`, `shadow`), setiap proses juga memegang lock `.bot_db_<sha256[:12]>.lock` atas path SQLite yang di-resolve, sehingga dua proses tidak pernah dapat menulis ke berkas database yang sama sekaligus.
- **Proteksi Mismatch Runtime**: jika `risk.paper_trading` diubah via `PATCH /api/v1/config` saat berjalan, `OrderLifecycleManager.open_position()` menolak eksekusi sampai bot di-restart (karena objek broker lokal vs `SpeedExecutionEngine` diikat saat startup).

---

## 6. Hard Readiness Arming Gate

`core/readiness.py` (`evaluate_production_readiness`) menghitung skor 0–100 dari **9 pemeriksaan** (8 berbobot + 1 gerbang wajib berbobot 0):

| ID Check | Nama | Bobot | Kriteria `PASS` / `WARN` / `FAIL` |
|---|---|---|---|
| `db_health` | SQLite WAL Storage | 15 | Berdasarkan `db.get_storage_health()` (`ok` -> `PASS`, `warn` -> `WARN`, `critical`/tidak ada handle -> `FAIL`). |
| `admin_token` | Admin Token Strength | 15 | `PASS` jika panjang `>= 32` dan tanpa marker placeholder; `WARN` jika `16..31`; `FAIL` jika `< 16` atau kosong. |
| `risk_guards` | Risk Circuit Guards | 15 | Wajib `daily_max_loss_usdt > 0` dan `stop_loss_pct > 0`. Jika `grid_tp_enabled=true` dengan sizing `fixed`/`fixed_usdt` dan `order_quote_usdt < 11.0`, menjadi **`FAIL` pada Live Mainnet** (`WARN` di mode lain). Pada **Live Mainnet**, `risk.enable_exchange_stop_loss=false` juga menghasilkan **`FAIL`**. |
| `api_weight` | Binance Weight Headroom | 10 | Penggunaan weight 1 menit dari `WeightGovernor`: `< 75%` -> `PASS`, `75–89.9%` -> `WARN`, `>= 90%` -> `FAIL`. |
| `exchange_filters` | Exchange Symbol Filters | 15 | `PASS` bila semua simbol termonitor memiliki filter termuat; `WARN` jika sebagian/belum diinisialisasi; `FAIL` jika 0 termuat saat simbol ada. |
| `credentials` | Exchange Credentials | 10 | Pada mode exchange non-shadow: wajib API key valid + HMAC secret atau file Ed25519 (`FAIL` jika tidak ada). Pada **Live Mainnet**: `min_shadow_soak_trades` wajib `>= 1`; membaca `shadow_db_path` (read-only), mewajibkan jumlah trade tertutup dengan hash strategi saat ini `>= min_shadow_soak_trades` **dan** total realized net PnL-nya **`> 0.0` USDT** (selain itu `FAIL`). |
| `sqlite_backup` | SQLite Backup Freshness | 10 | Memeriksa `data/backups/shadow` (untuk DB shadow) atau `data/backups` (untuk DB reguler): `PASS` jika snapshot terbaru `<= 24 jam`, `WARN` jika `> 24 jam` atau belum ada backup. |
| `notifications` | Outbound Alerting | 10 | `PASS` jika Telegram (`bot_token` + `chat_id`), Discord webhook, atau Alert webhook terkonfigurasi; `WARN` jika belum ada. |
| `strategy_validation` | Out-of-Sample Validation | 0 | Gerbang wajib, hanya di **Live Mainnet**: `FAIL` kecuali `data/reports/strategy_validation.json` menyatakan lulus untuk semua simbol, cocok dengan konfigurasi saat ini, berumur `<= 90 hari`, dan mencakup `>= 180 hari` data. `FAIL` juga bila `screener.enabled=true`. Di mode lain selalu `PASS`. |

Laporan validasi dibuat dengan `python -m scripts.validate_strategy` (klines publik, tanpa order). Konfigurasi diuji apa adanya (tanpa pencarian parameter) lewat walk-forward 4 lipatan, fee minimal 0,1%/sisi, slippage minimal 5 bps, dan setiap simbol wajib lolos `evaluate_validation_gate()`. Laporan terikat pada hash `strategy`, setting `risk` yang menentukan entry/exit (bukan ukuran order), daftar simbol, serta kode `scanner.py`/`filters.py`/`indicators.py`/`trade_policy.py`; perubahan salah satunya membatalkan laporan. Ini pagar pengaman, bukan perlindungan terhadap file yang diedit manual. Replay memakai close bar, sehingga hanya mendekati scanner live berbasis tick. Trade soak shadow hanya dihitung bila `positions.strategy_hash` sama dengan hash ini; trade lama tanpa hash tidak dihitung, jadi soak diulang setelah strategi berubah.

Aturan status keseluruhan:
- **`BLOCKED`**: ada minimal 1 check berstatus `FAIL` **atau** total skor `< 50` (`live_arming_allowed = false`).
- **`CAUTION`**: tidak ada `FAIL` dan skor `>= 50`, namun ada minimal 1 `WARN` **atau** skor `< 85`.
- **`READY`**: tidak ada `FAIL` maupun `WARN` dan skor `>= 85`.

Penegakan oleh `risk.enforce_readiness_arming_gate=true`:
1. **Saat Startup (`main.py`)**: jika `testnet=false`, `paper_trading=false`, `armed_for_live_orders=true`, dan readiness berstatus `BLOCKED`, bot otomatis menyetel `config.risk.armed_for_live_orders = False` di memori, mencatat log `CRITICAL`, dan mengirim notifikasi darurat.
2. **Saat Runtime (`OrderLifecycleManager.open_position`)**: mengevaluasi readiness (cache 30 detik); jika berstatus `BLOCKED`, setiap percobaan membuka posisi Live Mainnet diblokir.

---

## 7. Strategi, Filter, Manajemen Risiko, Drift & Validasi

### Scanner Sinyal & Screener Pair

- **`VolatilityDetector` (`strategy/scanner.py`)**: mengevaluasi spread `<= max_spread_pct`, rasio volume candle tertutup terbaru terhadap rata-rata historis (`>= min_volume_multiplier`), cakupan jendela waktu (`min_window_coverage_ratio`), serta kenaikan harga dalam `window_seconds` (`>= gain_threshold_pct`). Kemudian menjalankan filter opsional berurutan: `mtf_regime` (harga > EMA & slope EMA HTF positif), `chase_guard`, `knife_guard`, `fee_to_target`, `bar_gap`, `candle_quality` (close strength & body ratio), `anti_chase_ema_atr`, `atr_expansion`, dan `max_rsi`. Seluruh parameter (kecuali daftar global seperti `kline_interval`, `kline_limit`, dan correlation guard) dapat di-override per simbol melalui `strategy.symbol_overrides`.
- **Guard Korelasi (`strategy/correlation.py`)**: sebelum eksekusi entry, `trading_engine_loop` memeriksa korelasi Pearson *log-return* (berdasarkan timestamp candle tertutup yang sejajar) antara kandidat dengan seluruh simbol yang sedang memiliki posisi terbuka atau pending entry; jika melebihi `max_portfolio_correlation`, entry diblokir.
- **`TrendPairScreener` (`strategy/pair_screener.py`)**: bila `screener.enabled=true`, menapis pasar Spot USDT dalam dua tahap — tahap 1 filter ticker 24 jam, likuiditas (`min_quote_volume_usdt` / `testnet_min_quote_volume_usdt`), spread, denylist, dan token leveraged; tahap 2 mengunduh klines tren dan menghitung skor komposit ADX, `+DI`/`-DI`, EMA fast/slow, RSI, ATR%, serta bonus retensi (`retain_score_bonus`) bagi simbol aktif agar tidak sering berpindah-pindah. Simbol posisi terbuka/pending selalu dipertahankan dalam daftar `pinned` & `monitored`.

### Manajemen Risiko & CUSUM Drift Monitor

- **Mode Sizing (`RiskManager.calculate_order_quote_usdt`)**:
  - `fixed` / `fixed_usdt`: memakai nominal tetap `order_quote_usdt`.
  - `risk_based` / `fixed_fractional`: menghitung ukuran dari `NAV * risk_per_trade_pct / stop_dist_pct`, dibatasi `max_symbol_allocation_pct` dan `99%` saldo bebas USDT.
  - `volatility_targeted`: `NAV * target_volatility_pct / ATR%` (fallback ke `stop_dist_pct`), dibatasi alokasi maksimal.
  - `fractional_kelly`: memakai Kelly fraksional (`kelly_fraction <= 0.25`) berdasarkan metrik trade historis setelah memenuhi `kelly_min_trades` (sebelum itu fallback ke `fixed_fractional`).
- **Circuit Breakers & Guards**:
  - `daily_max_loss_usdt` (dengan opsi `include_unrealized_in_daily_loss=true` agar MTM equity terjaga), `daily_profit_lock_usdt`, `pair_daily_max_loss_usdt` (mengkarantina pair sampai pergantian hari UTC), `max_trades_per_day`, `max_loss_streak` (`loss_streak_pause_seconds`), `rolling_drawdown_limit_usdt` (jendela N trade terakhir, reset harian opsional via `rolling_drawdown_reset_daily`), `btc_crash_drop_pct` (**fail-closed** bila data `BTCUSDT` tidak tersedia atau stale `> btc_crash_stale_seconds`), `utc_session_windows`, `symbol_cooldown_seconds`, dan `pair_locks` manual/otomatis (`*` atau per pair).
- **CUSUM Alpha-Decay Monitor (`strategy/drift_monitor.py`)**:
  - Mengamati return ternormalisasi per trade group setelah `cusum_min_trades` tercapai.
  - Apabila statistik CUSUM satu-sisi $S_t \ge h$ (`cusum_threshold_h`), ukuran posisi otomatis di-throttle menjadi `0.5x` (`THROTTLED`, atau `PAUSED`/`ALERT` sesuai `cusum_action`). Apabila $S_t \ge h_{\text{hard}}$ (`cusum_hard_threshold_h`) pada mode `throttle`/`pause`, engine otomatis ter-pause (`PAUSED`, multiplier `0.0x`) sampai di-reset via API atau Telegram `/cusum_reset`.

### Backtest & Validasi Kuantitatif

- **`scripts/backtest.py`** menyimulasikan eksekusi dengan fee dua sisi, slippage, pengurutan intrabar konsisten (`low -> grid_tp -> high -> close`), dukungan `detail_candles` (mis. candle 1m di dalam bar 5m), `htf_candles`, dan simulasi `LIMIT`/`LIMIT_MAKER` entry.
- **`strategy/validation.py`** menyediakan:
  - Rolling **Walk-Forward Optimization (WFO)** dengan *embargo/purge* antar lipatan (`embargo_ms`) serta metrik kestabilan parameter (*parameter plateau*).
  - **Monte Carlo block-bootstrap** untuk estimasi risiko drawdown & distribusi return.
  - **Deflated Sharpe Ratio (DSR)** yang mengoreksi bias *multiple testing* (`num_trials`), skewness, dan kurtosis.
  - **`evaluate_validation_gate()`**: mengaudit hasil WFO terhadap ambang default `min_pf=1.20`, `min_dsr=0.90`, `min_folds=4`, `min_trades=30`, `require_embargo=True`, dan `min_net_pnl > 0.0`.
- **`scripts/strategy_research.py`** menyediakan skrip eksperimen ter-preregistrasi pada klines publik/cache lokal dengan split holdout 30% terakhir, klasifikasi regime kausal (`bull`/`bear`/`chop`), lipatan WFO ber-embargo, dan *stress test* grid slippage `(5, 10, 15)` bps.

---

## 8. Persistensi Data dan Backup

- **Audit & Posisi Trading (`core/database.py`)**:
  - Path default: `data/bot_audit.db` (mode reguler/Testnet/Live) atau `data/bot_shadow_mainnet.db` / `data/bot_shadow_testnet.db` (mode shadow lokal).
  - Mengaktifkan SQLite `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `mmap_size=0`, `journal_size_limit=16MB`.
  - Tabel utama: `trade_audit` (riwayat order + metrik TCA lengkap dengan `composite_key` unik `SYMBOL:order_id`), `positions` (posisi terbuka/tertutup, HWM, SL/TP, `trade_group_id`, `executed_grid_steps_json`, `protective_order_id`, slippage & latency), `risk_state` (`risk_runtime`, `cusum_drift_v1`, `paper_wallet_v1`), dan `pair_locks`.
  - Backup online atomik menggunakan SQLite Online Backup API (`src_ro.backup(dst_conn)`) + verifikasi `PRAGMA quick_check`, disimpan dengan izin `0600` dan retensi `max_keep=7`:
    - DB reguler -> `data/backups/bot_audit_<timestamp>.db`
    - DB shadow (nama file mengandung `"shadow"`) -> `data/backups/shadow/bot_audit_<timestamp>.db`
- **Cache Data Historis (`core/history_store.py`)**:
  - Path default: `data/market_history.db` (SQLite WAL, tabel `klines` dengan primary key `(symbol, interval, open_time)`), diisi melalui `main.py download-data` dan dibaca oleh backtest/validasi lokal (`--use-cache` / `use_cache=true`).
