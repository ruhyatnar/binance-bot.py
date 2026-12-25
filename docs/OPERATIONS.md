# Panduan Operasional, Konfigurasi, API, dan Troubleshooting

Dokumen ini menjadi referensi tunggal (*single source of truth*) untuk instalasi, konfigurasi lingkungan dan YAML, REST API & WebSocket, WebUI, Telegram RPC, deployment `systemd`, perintah CLI, verifikasi pengujian, serta *troubleshooting*.

Untuk penjelasan arsitektur internal, alur runtime, matriks mode eksekusi, gerbang kesiapan, dan skema persistensi, lihat [Arsitektur dan Desain Sistem](ARCHITECTURE.md).

---

## 1. Instalasi dan Onboarding

### Instalasi Satu Perintah (`install.sh`)

```bash
./install.sh
```

`install.sh` mendeteksi Python >= 3.11 (`python3.13`, `python3.12`, `python3.11`, `python3`), membuat/menggunakan ulang `./venv`, memasang `requirements.txt`, membuat direktori `config/`, `data/`, `keys/`, dan `logs/`, menyalin `config/config.example.yaml` ke `config/config.yaml` (`0600`) **hanya bila belum ada**, menjalankan `scripts/setup_wizard.py`, menjalankan `main.py doctor --skip-rest --skip-port`, dan (di Linux non-CI) menawarkan instalasi unit `systemd`.

Opsi yang didukung `install.sh`:
- `--non-interactive`: melewati prompt interaktif (`setup_wizard.py --non-interactive` dan tanpa prompt `systemd`).
- `--no-systemd`: melewati tawaran instalasi service `systemd` pada Linux.
- `--dir <path>`: target direktori clone saat dijalankan dari luar repository (default `$HOME/binance-bot`, env `INSTALL_DIR`).
- `--help` / `-h`: menampilkan bantuan.

Variabel lingkungan installer: `INSTALL_DIR` (default `$HOME/binance-bot`) dan `REPO_URL` (default `https://github.com/ruhyatnar/binance-bot.py.git`).

### Instalasi Manual (`venv`)

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env
cp config/config.example.yaml config/config.yaml
chmod 600 .env config/config.yaml
./venv/bin/python main.py setup
./venv/bin/python main.py doctor --skip-rest --skip-port
./venv/bin/python main.py
```

### Wizard Setup & Keypair Ed25519

- **Terminal / CLI Wizard (`scripts/setup_wizard.py` / `main.py setup`)**:
  - Flag: `--non-interactive`, `--webui-only`, `--install-service`, `--env <path>` (default `.env`), `--config <path>` (default `config/config.yaml`).
  - Memilih mode: `Testnet Paper` (default), `Mainnet Paper`, atau `Live Disarmed`.
  - Mendukung autentikasi HMAC (`BINANCE_API_KEY` + `BINANCE_API_SECRET`) atau Ed25519 (`BINANCE_PRIVATE_KEY_PATH` + auto-generate keypair di `keys/`).
  - Menulis `.env` secara atomik dengan izin `0600` (termasuk fallback tulis langsung ketika berjalan di bawah `systemd` `ProtectSystem=strict` dengan `ReadWritePaths` per file).
- **WebUI Setup Modal (`#setup-modal`)**:
  - Dapat dibuka lewat banner *Setup Required* atau tab `System` -> `Setup Wizard`.
  - Mendukung 4 mode (`testnet_paper`, `testnet_live`, `mainnet_paper`, `live_disarmed`), generate keypair Ed25519, uji koneksi (`POST /api/v1/setup/test-connection`), konfigurasi notifikasi opsional, lalu menyimpan & me-restart bot otomatis.
- **Generator Ed25519 Mandiri (`scripts/keygen.py` / `main.py keygen`)**:
  - Flag: `--out-dir` (default `keys`), `--name` (default `binance_ed25519`), `--force` (timpa file lama).
  - Menghasilkan `<name>.pem` (PKCS#8, izin `0600`) dan `<name>.pub.pem` (SPKI public key + SHA-256 fingerprint) untuk didaftarkan pada Binance API Management.

> **Batas Keamanan Wizard:** Baik wizard CLI maupun API `/api/v1/setup/complete` **selalu** menulis `risk.armed_for_live_orders: false`. Pengaktifan live order hanya dapat dilakukan secara sadar oleh operator melalui konfigurasi eksplisit dan lolos Hard Readiness Arming Gate.

---

## 2. Variabel Lingkungan (`.env` dan Env Runtime)

### Variabel di `.env.example`

| Variabel | Wajib | Keterangan |
|---|---|---|
| `BINANCE_API_KEY` | Untuk exchange non-shadow | API Key Binance Spot (Testnet atau Mainnet sesuai `exchange.testnet`). Gunakan API key tanpa izin *withdraw* dan dengan IP allowlist. |
| `BINANCE_API_SECRET` | Untuk HMAC | API Secret HMAC. Kosongkan (`BINANCE_API_SECRET=`) bila memakai Ed25519. |
| `BINANCE_PRIVATE_KEY_PATH` | Opsional (Ed25519) | Path private key Ed25519 lokal (contoh `keys/binance_ed25519.pem`). Pada endpoint WebUI setup, path divalidasi ketat berada di dalam `keys/`. |
| `BOT_ADMIN_TOKEN` | Ya | Secret Bearer token untuk REST API & WebSocket (`/ws/stream`). Jika kosong saat startup, `main.py` otomatis membuat token 64 hex dan menyimpannya ke `.env`. |
| `TELEGRAM_BOT_TOKEN` | Opsional | Token bot Telegram untuk notifikasi outbound dan Telegram RPC. |
| `TELEGRAM_CHAT_ID` | Opsional | Chat ID Telegram tujuan notifikasi dan allowlist RPC. |
| `DISCORD_WEBHOOK_URL` | Opsional | Webhook Discord HTTPS publik (tervalidasi anti-SSRF). |
| `ALERT_WEBHOOK_URL` | Opsional | Webhook HTTPS generik untuk payload JSON event notifikasi (tervalidasi anti-SSRF). |

> **Aturan Drift `.env.example` (`scripts/check_env_drift.py`):**
`BINANCE_KEY_ENVIRONMENT` (`testnet`/`mainnet`, opsional tetapi disarankan) menyatakan lingkungan penerbit API key. Bila tidak cocok dengan `exchange.testnet`, kredensial diabaikan dan bot tetap pause. Wizard setup mengisinya otomatis; mengganti lingkungan lewat WebUI mewajibkan API key baru.

> Jangan menambahkan key aktif (tanpa tanda `#`) secara sembarangan ke `.env.example` atau memodifikasi key aktif tanpa menyinkronkan `.env` lokal/CI. `scripts/check_env_drift.py` (dijalankan di CI dan `doctor`) gagal jika ada key aktif pada `.env.example` yang hilang di `.env` atau jika terdapat nilai non-placeholder yang tampak seperti secret di `.env.example`.

### Variabel Lingkungan Tambahan (Opsional / Runtime)

Variabel berikut dibaca langsung dari environment proses dan sengaja **tidak** diletakkan sebagai key aktif di `.env.example`:

- `TELEGRAM_ALLOWED_USER_IDS`: daftar `user_id` Telegram dipisahkan koma (mis. `123456789,987654321`). **Wajib** diisi jika `TELEGRAM_CHAT_ID` adalah grup/channel (`<= 0`) atau non-numerik.
- `BOT_ENABLE_OPENAPI=1`: mengaktifkan endpoint dokumentasi FastAPI (`/openapi.json`, `/docs`, `/redoc`); secara default nonaktif (`None`).
- `BOT_E2E_URL` / `BOT_E2E_PORT`: digunakan oleh `playwright.config.ts` dan `tests/e2e/isolated_server.py` (default port `18765` dengan server terisolasi offline jika `BOT_E2E_URL` tidak diset).
- `INSTALL_DIR` / `REPO_URL`: override lokasi & URL repositori untuk `install.sh`.

---

## 3. Referensi Konfigurasi (`config/config.yaml`)

File `config/config.yaml` memiliki 7 section yang dikenali dan divalidasi oleh `core/config.py`:

| Section | Parameter Utama |
|---|---|
| `exchange` | `testnet`, `symbols`, `recv_window_ms`, `ws_stale_seconds`, `request_timeout_sec`, `engine_poll_interval_seconds`, `kline_refresh_interval_seconds`, `htf_refresh_interval_seconds`, `reconcile_interval_seconds`, `enable_ws_klines`. |
| `strategy` | `gain_threshold_pct`, `window_seconds`, `min_volume_multiplier`, `max_spread_pct`, `kline_interval`, `kline_limit`, `enable_mtf_regime`, `mtf_ema_period`, `mtf_kline_interval`, `mtf_slope_bars`, `chase_guard_pct`, `chase_guard_allow_breakout`, `knife_guard_pct`, `knife_guard_lookback_bars`, `anti_chase_max_atr_dist`, `anti_chase_ema_period`, `candle_min_close_strength`, `candle_min_body_ratio`, `atr_expansion_min_ratio`, `atr_expansion_sma_period`, `max_bar_gap_multiplier`, `max_fee_to_target_pct`, `max_rsi`, `rsi_period`, `atr_period`, `volume_lookback_bars`, `correlation_guard_enabled`, `max_portfolio_correlation`, `correlation_lookback_bars`, `min_window_coverage_ratio`, `symbol_overrides`. |
| `risk` | `order_quote_usdt`, `max_open_positions`, `take_profit_pct`, `stop_loss_pct`, `trailing_stop_pct`, `trailing_activation_pct`, `trailing_rsi_exhaustion_threshold`, `trailing_rsi_tighten_factor`, `trailing_amend_step_pct`, `sl_mode` (`fixed_pct`/`atr`), `atr_sl_multiplier`, `atr_tp_multiplier`, `target_volatility_pct`, `kelly_fraction` (`<=0.25`), `kelly_min_trades`, `include_unrealized_in_daily_loss`, `rolling_drawdown_reset_daily`, `enforce_readiness_arming_gate`, `min_shadow_soak_trades`, `cusum_enabled`, `cusum_min_trades`, `cusum_slack_k`, `cusum_threshold_h`, `cusum_hard_threshold_h`, `cusum_action` (`throttle`/`pause`/`alert_only`), `max_step_dust_pct`, `order_timeout_seconds`, `symbol_cooldown_seconds`, `daily_max_loss_usdt`, `daily_profit_lock_usdt`, `breakeven_trigger_pct`, `breakeven_fee_buffer_pct`, `estimated_fee_rate_pct`, `time_stop_seconds`, `enable_exchange_stop_loss`, `exchange_stop_limit_offset_pct`, `enable_orphan_adoption`, `orphan_adopt_window_hours`, `max_slippage_pct`, `sizing_mode` (`fixed`/`fixed_usdt`/`risk_based`/`fixed_fractional`/`volatility_targeted`/`fractional_kelly`), `risk_per_trade_pct`, `max_symbol_allocation_pct`, `max_trades_per_day`, `max_loss_streak`, `loss_streak_pause_seconds`, `rolling_drawdown_limit_usdt`, `rolling_drawdown_window_trades`, `paper_trading`, `armed_for_live_orders`, `max_order_notional_usdt`, `max_total_exposure_usdt`, `max_total_open_risk_usdt`, `enable_order_test_preflight`, `btc_crash_drop_pct`, `btc_crash_window_seconds`, `btc_crash_stale_seconds`, `pair_daily_max_loss_usdt`, `utc_session_windows`, `entry_order_type` (`MARKET`/`LIMIT`/`LIMIT_MAKER`), `limit_entry_offset_bps`, `limit_order_timeout_seconds`, `limit_order_max_reprices`, `limit_order_max_chase_pct`, `limit_order_timeout_action` (`cancel`/`market_fallback`), `grid_tp_enabled`, `grid_tp_steps`, `pending_smart_cancel_enabled`, `pending_max_runaway_atr`, `pending_max_bars_ttl`, `shadow_initial_usdt`, `shadow_latency_ms`, `shadow_maker_fee_pct`, `shadow_taker_fee_pct`, `shadow_db_path`, `local_paper_broker_on_testnet`. |
| `server` | `host`, `port`, `ws_push_interval_seconds`, `max_ws_clients`. |
| `database` | `path` (default `data/bot_audit.db`). |

`risk.max_total_exposure_usdt` (default `0.0` = nonaktif) membatasi total nilai posisi terbuka (dinilai pada mid price, fallback ke harga entry) ditambah seluruh order beli yang pending/in-flight. Order beli baru yang membuat total **melebihi** batas dilewati (tepat di batas masih diizinkan), termasuk market fallback dan reprice limit order. Exit (TP/SL/trailing/manual/panic) tidak pernah diblokir, dan posisi yang sudah melampaui batas tidak ditutup paksa.

`risk.max_total_open_risk_usdt` (default `0.0` = nonaktif) membatasi modal yang hilang bila semua stop terisi: `(entry - stop) x qty` untuk tiap posisi, ditambah jarak stop order beli baru dan pending. Posisi tanpa stop dihitung penuh. Gap dan slippage melewati stop tidak dimodelkan. Exit tidak pernah diblokir.
| `notifications` | `cooldown_seconds` (kredensial channel tetap hanya di `.env`). |
| `screener` | `enabled`, `scan_interval_minutes`, `top_n_symbols`, `candidate_pool_size`, `trend_kline_interval`, `trend_kline_limit`, `min_quote_volume_usdt`, `testnet_min_quote_volume_usdt`, `max_spread_pct`, `testnet_max_spread_pct`, `min_adx`, `min_rsi`, `max_rsi`, `ema_fast_period`, `ema_slow_period`, `adx_period`, `rsi_period`, `atr_period`, `atr_score_min_pct`, `atr_score_max_pct`, `retain_score_bonus`, `denylist_symbols`. |

### Perbedaan Default `config/config.example.yaml` vs Dataclass `core/config.py`

Template `config/config.example.yaml` mengaktifkan beberapa filter/guard konservatif lebih ketat dibandingkan nilai fallback dataclass di `core/config.py` (yang berlaku apabila field dihapus dari YAML):

| Field | Nilai di `config/config.example.yaml` | Nilai Fallback Dataclass `core/config.py` |
|---|---|---|
| `exchange.symbols` | `["BTCUSDT", "SOLUSDT", "XRPUSDT"]` | `["BTCUSDT"]` *(harus diisi pada YAML saat `load_config`)* |
| `strategy.enable_mtf_regime` | `true` | `false` |
| `strategy.anti_chase_max_atr_dist` | `2.5` | `0.0` |
| `strategy.candle_min_close_strength` | `0.55` | `0.0` |
| `strategy.candle_min_body_ratio` | `0.35` | `0.0` |
| `strategy.max_bar_gap_multiplier` | `1.5` | `0.0` |
| `strategy.max_fee_to_target_pct` | `20.0` | `0.0` |
| `strategy.min_window_coverage_ratio` | `0.5` | `0.0` |
| `risk.enable_exchange_stop_loss` | `true` | `false` |
| `risk.btc_crash_drop_pct` | `3.0` | `0.0` |

### Pembaruan Live via `PATCH /api/v1/config`

- **Konfirmasi Live / Guard (`confirm_live_trading: true`)**: Backend (`server/app.py`) mengembalikan HTTP `400` (`Explicit confirmation is required to enable live orders`) bila `confirm_live_trading` tidak diset `true` saat patch:
  1. Mengubah switch live sehingga `paper_trading=false` dan `armed_for_live_orders=true` aktif bersamaan, **atau**
  2. Melonggarkan guard produksi: menyetel `exchange.testnet: false`, `risk.enforce_readiness_arming_gate: false`, menurunkan `risk.min_shadow_soak_trades` di bawah nilai saat ini, atau mematikan `risk.enable_exchange_stop_loss: false` ketika mode efektif adalah Mainnet (`testnet=false`).
- **Kunci Kanonik `restart_required`** (dikembalikan pada payload respons `PATCH /api/v1/config`):
  - Semua key di section `exchange.*`, `server.*`, `database.*`, dan `notifications.*`.
  - Key spesifik di section `risk`: `risk.paper_trading`, `risk.shadow_db_path`, `risk.local_paper_broker_on_testnet`, `risk.shadow_initial_usdt`, `risk.shadow_maker_fee_pct`, `risk.shadow_taker_fee_pct`, `risk.shadow_latency_ms`.
- *Catatan UI*: `webui/js/modules/config-drawer.js` menyimpan daftar petunjuk `RESTART_REQUIRED_KEYS` lokal untuk label UI (yang masih memuat beberapa alias lama seperti `risk.paper_*`/`server.enable_webui` dan tidak mencantumkan seluruh subkey `exchange.*`), namun setelah menyimpan, drawer selalu menampilkan daftar `restart_required` resmi dari respons server.

---

## 4. Referensi REST API, Keamanan, WebSocket, dan AI Analyst

### Keamanan, Auth, dan Idempotensi

- **Autentikasi**: Semua endpoint di bawah `/api/v1/*` kecuali `/api/v1/health` mewajibkan header `Authorization: Bearer <BOT_ADMIN_TOKEN>`.
- **Rate Limiter Gagal Auth (`AuthFailureLimiter`)**: 10 kali gagal autentikasi per IP dalam jendela 300 detik memicu HTTP `429 Too Many Requests` (REST) atau penutupan WS kode `1013` beserta header `Retry-After`.
- **Idempotensi**: Header `Idempotency-Key` atau `X-Request-Id` (cache TTL 120 detik, maks 1024 entri) didukung pada `POST /api/v1/control/toggle`, `POST /api/v1/control/panic-exit`, `PATCH /api/v1/config`, `POST /api/v1/positions/{position_id}/close`, `PATCH /api/v1/positions/{position_id}/stops`, dan `DELETE /api/v1/orders/{symbol}/{order_id}`.
- **Security Headers**: Setiap respons menyertakan `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, dan `Content-Security-Policy` ketat (`script-src 'self'`, `connect-src 'self'`, `frame-ancestors 'none'`).
- **OpenAPI Docs**: `/openapi.json`, `/docs`, dan `/redoc` nonaktif secara default; aktifkan hanya saat debugging lokal dengan `BOT_ENABLE_OPENAPI=1`.

### Daftar Endpoint REST API

| Grup | Metode & Path | Auth | Keterangan |
|---|---|---|---|
| **Publik & UI** | `GET /` | Tidak | Redirect ke `/ui`. |
| | `GET /ui`, `/ui/`, `/ui/index.html` | Tidak | Menyajikan WebUI SPA (`Cache-Control: no-cache`) + asset statis di `/ui/*`. |
| | `GET /favicon.ico` | Tidak | Ikon SVG (`204` bila tidak ada). |
| | `GET /api/v1/health` | Tidak | Status kesehatan minimal (`status`, `boot_id`, `running`, `is_running`, `setup_required`, `testnet`, `paper_trading`, `trading_mode`, `execution_backend`). |
| **Observasi** | `GET /api/v1/status` | Bearer | Snapshot lengkap runtime, saldo, posisi, order, diagnostics, screener, resource sistem, WS execution, dan `risk_guards`. |
| | `GET /api/v1/logs?limit=200&level=` | Bearer | Log runtime dalam memori (`limit` 1..500, filter opsional `level`). |
| | `GET /api/v1/candles/{symbol}?interval=` | Bearer | Data candle (state lokal untuk interval strategi, atau REST fallback). |
| | `GET /api/v1/trades?limit=100` | Bearer | Riwayat posisi tertutup (`limit` 1..500). |
| | `GET /api/v1/metrics` | Bearer | Metrik performa agregat (`win_rate_pct`, `net_pnl`, `profit_factor`, `sharpe_ratio`, `sortino_ratio`, `expectancy_usdt`, `equity_curve`). |
| | `GET /api/v1/tca?limit=500` | Bearer | Ringkasan *Transaction Cost Analysis* (`mean_slippage_bps`, `p95_slippage_bps`, `maker_fill_rate_pct`, latency p50/p95, fee drag, breakdown per symbol & order type; `limit` 1..5000). |
| | `GET /api/v1/audit-orders?limit=100` | Bearer | Rekaman tabel `trade_audit` terbaru (`limit` 1..1000). |
| **Kontrol & Order** | `POST /api/v1/control/toggle` | Bearer | Menjeda atau melanjutkan loop trading (`is_running`). Menolak start (`400`) jika kredensial belum siap dan bukan mode shadow. |
| | `POST /api/v1/control/panic-exit` | Bearer | Menghentikan entry baru, membatalkan semua order terbuka, dan melakukan market-sell seluruh posisi aktif. |
| | `POST /api/v1/positions/{position_id}/close` | Bearer | Menutup posisi tertentu secara manual via market sell. |
| | `PATCH /api/v1/positions/{position_id}/stops` | Bearer | Mengubah `stop_loss_price` dan/atau `take_profit_price` posisi terbuka (menyinkronkan exchange protective stop jika aktif). |
| | `DELETE /api/v1/orders/{symbol}/{order_id}` | Bearer | Membatalkan order terbuka pada simbol yang diizinkan. |
| **Config & Risk** | `GET /api/v1/config` | Bearer | Mengembalikan 7 section konfigurasi tanpa kredensial sensitif. |
| | `PATCH /api/v1/config` | Bearer | Memvalidasi & menyimpan patch config ke `config/config.yaml` secara atomik; mengembalikan `config_version` dan `restart_required`. |
| | `GET /api/v1/risk/locks` | Bearer | Daftar pair lock aktif. |
| | `POST /api/v1/risk/locks` | Bearer | Mengunci pair atau `*` (`symbol`, `minutes` `0 < m <= 10080`, `reason`). |
| | `DELETE /api/v1/risk/locks/{symbol}` | Bearer | Membuka pair lock (`*`, `_all`, `ALL`, atau simbol spesifik). |
| | `POST /api/v1/risk/cusum/reset` | Bearer | Mereset state `CusumDriftMonitor` ke `NORMAL` dan menyimpannya ke DB. |
| | `POST /api/v1/reconcile` | Bearer | Memicu `reconcile_open_orders()` dan `reconcile_positions_with_exchange()` secara manual. |
| | `POST /api/v1/screener/refresh` | Bearer | Memicu scan ulang `TrendPairScreener` (cooldown 15 detik -> HTTP `429`). |
| **Backtest & Riset** | `POST /api/v1/backtest/run` | Bearer | Menjalankan replay backtest (`symbol`, `interval`, `timeframe_detail`, `limit`, `days`, `use_cache`, `fee_rate`/`fee_rate_pct`, `slippage_bps`, `simulate_limit_entry`). Diserialisasi dengan lock (`409` jika sibuk). |
| | `POST /api/v1/backtest/validate` | Bearer | Menjalankan rolling WFO + Monte Carlo + DSR + `evaluate_validation_gate()` (`n_windows` 2..12, `monte_carlo_runs` 50..5000, `embargo_bars` 0..500, `dsr_num_trials`, `objective`: `calmar`/`sharpe`/`net_pnl`). |
| | `POST /api/v1/backtest/compare` | Bearer | Membandingkan 3 preset (`Volatility Breakout`, `EMA Trend Rider`, `Low-RSI Breakout`) pada simbol & rentang yang diminta. |
| **System & Setup** | `GET /api/v1/system/readiness` | Bearer | Mengevaluasi scorecard 9 check Hard Readiness Arming Gate. |
| | `GET /api/v1/system/backups` | Bearer | Daftar snapshot backup SQLite di direktori aktif (`data/backups` atau `data/backups/shadow`). |
| | `POST /api/v1/system/backups` | Bearer | Membuat backup online WAL-safe atomik saat itu juga. |
| | `GET /api/v1/system/hardening` | Bearer | Snapshot API weight, order counts 10s/1m, ringkasan filter simbol yang tercache, dan `storage_health`. |
| | `POST /api/v1/system/doctor` | Bearer | Menjalankan `python -m scripts.doctor --skip-port` dengan redaksi secret (lock `system_lock`, timeout 120s). |
| | `POST /api/v1/system/preflight` | Bearer | Menjalankan `python -m scripts.preflight_probe` dengan redaksi secret. |
| | `POST /api/v1/system/test-notification` | Bearer | Mengirim pesan uji ke provider notifikasi terkonfigurasi. |
| | `GET /api/v1/setup/status` | Bearer | Status setup saat ini (mode, `auth_method`, API key termasking, `public_key_pem`, channel notifikasi). |
| | `POST /api/v1/setup/test-connection` | Bearer | Menguji konektivitas REST, clock offset, `canTrade`, dan saldo USDT dengan kredensial uji. |
| | `POST /api/v1/setup/keygen` | Bearer | Membuat keypair Ed25519 di `keys/` (`force` opsional). |
| | `POST /api/v1/setup/complete` | Bearer | Menyimpan `.env` (`0600`) & `config/config.yaml` (`armed_for_live_orders=false`) serta memicu restart graceful. |
| **AI Analyst** | `POST /api/v1/ai/analyze` | Bearer | Analisis *read-only* via CLI `agy` (`{"focus": "<maks 300 karakter>"}`). |

### Protokol WebSocket `/ws/stream`

1. **Validasi Pra-Accept**:
   - Bila header `Origin` dikirim, host `Origin` (`netloc`) **harus sama persis** dengan header `Host` (case-insensitive); jika tidak cocok, koneksi ditutup dengan kode **`1008`**.
   - Jika IP terkena rate-limit auth (`AuthFailureLimiter`) atau jumlah klien mencapai `server.max_ws_clients` (default `10`), koneksi ditutup dengan kode **`1013`**.
2. **Auth Frame Pertama (Timeout 3 Detik)**:
   - Klien wajib mengirim JSON dalam 3 detik:
     `{"type": "auth", "token": "<BOT_ADMIN_TOKEN>", "mode": "delta"}` (`mode` opsional: `"delta"` atau `"full"`).
   - Kegagalan timeout atau token salah mencatat kegagalan di `AuthFailureLimiter` dan menutup WS dengan kode **`1008`**.
3. **Alur Frame**:
   - Dalam mode `delta`: server mengirim frame awal bertipe `"frame": "full"`, lalu mengirim `"frame": "delta"` hanya ketika section pada `SystemState` atau metadata server berubah (dibatasi `ws_push_interval_seconds`), atau frame heartbeat delta kosong tiap `max(2.0, push_interval * 4.0)` detik.
   - Klien dapat mengirim `{"type": "ping", "client_sent_at": <ts>}` (maks ~5Hz, ukuran pesan `<= 8192` byte; lebih besar ditutup `1009`); server membalas `{"type": "pong", "client_sent_at": ..., "server_time": ..., "stream_metrics": ...}`.

### AI Analyst (`POST /api/v1/ai/analyze`)

- Tab **System** menyediakan kartu **AI Analyst (agy, read-only)**.
- Endpoint mengecek ketersediaan binary `agy` di `PATH`; **jika `agy` tidak tersedia, server mengembalikan HTTP `503`** (`agy CLI is not installed or not on PATH`).
- Server menjalankan `agy --print <prompt> --mode plan --output-format text` di direktori sementara kosong (`tempfile.TemporaryDirectory`) dengan `stdin=DEVNULL` dan timeout `120` detik (`504` jika timeout, `502` jika exit non-zero, `409` jika analisis lain sedang berjalan).
- Konteks yang dikirim hanya berisi mode, backend, daftar simbol, status risk guards, metrik performa (tanpa `equity_curve`), serta maksimal 20 trade tertutup terakhir — **tanpa** kredensial/token/key. Output juga disaring dengan `_redact_secrets()`.

---

## 5. WebUI Control Center dan SSH Tunnel

WebUI tersedia di `http://127.0.0.1:8000/ui` (default `server.host=127.0.0.1`, `server.port=8000`).

### 4 Tab Utama (`webui/index.html`)

1. **Terminal (`#tab-terminal`)**: Ringkasan MTM Equity & Drawdown rail, tombol `Start/Pause Bot` & `Panic Exit` (dengan bar konfirmasi inline), Risk Guards strip, Bento widgets (Win/Loss & Equity, Wallet Allocation, Momentum Heatmap), Candlestick Chart (`lightweight-charts` dengan toggle `Vol`/`EMA`/`Brackets`/`Markers` dan strip `ADX`/`RSI`/`ATR%`/`Vol Ratio`/`Spread`), tabel Active Positions (termasuk edit SL/TP & close manual), Dynamic Pair Screener, Signal Diagnostics (Cards/Table), Open Orders, Orderbook L2, dan Execution Tape.
2. **Trades (`#tab-trades`)**: Analytics & Equity Curve (Sharpe, Sortino, Expectancy, Avg Win/Loss, breakdown exit reason), panel Execution Quality & Post-Trade TCA (mean/p95 slippage, maker fill rate, signal-to-fill latency, fee drag, breakdown per symbol & order type), Trade History + ekspor CSV, dan Order Audit Trail.
3. **Backtest (`#tab-backtest`)**: Form backtest (Symbol, Interval, Detail TF, Candles Limit, Fee %, Slippage bps, WFO Embargo bars, opsi `Simulate LIMIT` & `Local Cache`), tombol `Run Backtest`, `Validate (WFO + MC)`, dan `Compare 3 Presets`, lengkap dengan panel validation gate, equity curve, dan tabel trade simulasi.
4. **System (`#tab-system`)**: Kartu AI Analyst, Backend Resources & Stream (RSS, CPU, thread/client, event loop, WS telemetry), Production Readiness Scorecard (9 check + go-live checklist), Hardening / API Weight / Exchange Filters, SQLite WAL & Online Backups, Manual Reconcile & Pair Locks, panel Doctor / Preflight / Test Notification / Setup Wizard, dan Execution Logs penuh dengan filter kategori/level/pencarian.

### 3 Modal / Drawer

1. **Live Config Editor (`#config-modal`)**: Drawer konfigurasi live (shortcut `Ctrl+K` / `Cmd+K`), pencarian setting, filter tab (`All`, `Scanner`, `Guards`, `Sizing & Orders`, `Circuit`, `Exchange`, `Screener`, `Server & Storage`), dan tombol konfirmasi 2-tahap (`Confirm Live Save?`) ketika perubahan menyentuh switch live/guard.
2. **Edit SL / TP (`#stops-modal`)**: Modal untuk memperbarui `stop_loss_price` dan/atau `take_profit_price` posisi aktif (`PATCH /api/v1/positions/{id}/stops`).
3. **Setup Wizard (`#setup-modal`)**: Modal onboarding 3 langkah (Trading Mode, Binance Credentials HMAC/Ed25519 + Test Connection, Notifications opsional) yang menyimpan konfigurasi dan menunggu restart server (`boot_id` polling).

### Akses VPS Aman via SSH Tunnel

Jangan membuka port admin WebUI (`8000`) langsung ke publik di atas HTTP polos. Ikat `server.host: 127.0.0.1` dan akses dari laptop operator melalui SSH port forwarding:

```bash
ssh -N -L 8000:127.0.0.1:8000 <USER>@<VPS_IP>
```

Lalu buka `http://127.0.0.1:8000/ui` di browser lokal (`Origin` dan `Host` keduanya `127.0.0.1:8000`, sehingga `/ws/stream` langsung diterima).

---

## 6. Telegram RPC Controller

Telegram RPC (`core/telegram_rpc.py`) aktif otomatis saat `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID` terisi di `.env`. Polling dilakukan secara asinkron via `TelegramRpcRunner` (flush backlog saat startup, `getUpdates` long-polling 25 detik, backoff 2s–30s).

### Aturan Keamanan & Allowlist

- Hanya pesan dari chat yang cocok persis dengan `TELEGRAM_CHAT_ID` yang diproses.
- Pesan yang lebih tua dari **120 detik** (`msg_date`) diabaikan.
- **Aturan `TELEGRAM_ALLOWED_USER_IDS`**:
  - Jika `TELEGRAM_CHAT_ID` adalah grup/channel (angka `<= 0`) atau non-numerik (`@channel`), dan `TELEGRAM_ALLOWED_USER_IDS` kosong, **semua perintah ditolak** (*fail-closed*).
  - Untuk chat privat DM (`chat_id > 0`), bila `TELEGRAM_ALLOWED_USER_IDS` kosong maka `from.id` harus sama persis dengan `chat_id`. Jika `TELEGRAM_ALLOWED_USER_IDS` diisi (daftar `user_id` dipisahkan koma), hanya pengirim dalam daftar tersebut yang diizinkan.

### Daftar Lengkap Slash Commands

| Perintah | Fungsi |
|---|---|
| `/help` | Menampilkan ringkasan semua perintah RPC yang tersedia. |
| `/status` | Status engine (`RUNNING`/`PAUSED`), jaringan (`TESTNET`/`MAINNET`), mode (`PAPER`/`LIVE_ARMED`/`LIVE_DISARMED`), dan jumlah posisi terbuka. |
| `/balance` | Saldo bebas USDT dan Net Equity (MTM) saat ini. |
| `/positions` | Daftar posisi terbuka beserta qty, harga entry, SL, dan TP. |
| `/profit` | Daily PnL, Total Net PnL, Win Rate, Profit Factor, dan jumlah trade. |
| `/tca` | Ringkasan TCA (mean/p95 slippage bps, spread, maker fill rate %, latency p50 ms, total fees, fee drag %). |
| `/cusum` | Status monitor alpha-decay CUSUM (`S_t`, `h`, `hard_h`, multiplier sizing, jumlah trade). |
| `/cusum_reset` | Mereset state `CusumDriftMonitor` ke `NORMAL`. |
| `/locks` | Menampilkan pair lock aktif dan sisa durasinya. |
| `/lock <PAIR\|*> <MINUTES> [reason]` | Mengunci simbol tertentu atau seluruh entry (`*`) selama `MINUTES` (`0 < m <= 43200`). |
| `/unlock <PAIR\|*>` | Menghapus pair lock aktif. |
| `/pause` | Menjeda pembukaan entry baru (`is_running = False`). |
| `/resume` | Melanjutkan trading (ditolak bila kredensial hilang/placeholder pada mode non-shadow). |
| `/reconcile` | Menjalankan rekonsiliasi open orders dan posisi terhadap exchange. |
| `/readiness` | Mengevaluasi skor kesiapan 0–100 dan status (`READY`/`CAUTION`/`BLOCKED`). |
| `/panic` -> `/panic confirm` | Tantangan 2 langkah (berlaku 30 detik): `/panic` memberi kode konfirmasi, `/panic confirm` mengeksekusi `panic_exit_all()`. |

---

## 7. Deployment Linux (`systemd`) dan Soak Watchdog

### Unit `systemd` (`deploy/binance-bot.service`)

`deploy/binance-bot.service` adalah template untuk host Linux (jangan langsung dipakai tanpa penyesuaian, atau pasang otomatis dengan `sudo PYTHONPATH=. venv/bin/python -m scripts.setup_wizard --install-service`):

- Sesuaikan `User=<LINUX_USER>`, `Group=<LINUX_USER>`, `WorkingDirectory`, `EnvironmentFile`, `ExecStart`, dan `ReadWritePaths`.
- Template mengaktifkan hardening: `NoNewPrivileges=true`, `PrivateTmp=true`, `PrivateDevices=true`, `ProtectSystem=strict`, `ProtectKernelTunables=true`, `ProtectKernelModules=true`, `ProtectControlGroups=true`, `RestrictNamespaces=true`, `CapabilityBoundingSet=`, `UMask=0077`, `MemoryHigh=640M`, `MemoryMax=896M`, `CPUQuota=150%`.
- `Restart=on-failure` + `RestartSec=5`: ketika API setup atau kontrol memicu restart, `main.py` mendeteksi variabel `INVOCATION_ID` dari `systemd` dan keluar dengan `RESTART_EXIT_CODE = 42` agar `systemd` me-restart proses bersih tanpa `os.execv`.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now binance-bot
sudo systemctl status binance-bot --no-pager
sudo journalctl -u binance-bot -f --no-pager
```

### Soak Watchdog (`scripts/soak_watchdog.py`)

Digunakan untuk mengawasi soak jangka panjang (Testnet Paper atau Mainnet Shadow) lewat HTTP API dengan validasi `boot_id`, stall diagnostik/uptime, dan kepatuhan mode:

```bash
# Pantau Mainnet Shadow selama 24 jam (memastikan execution_backend=shadow_local, forbid_live_armed, & readiness)
./venv/bin/python -m scripts.soak_watchdog \
  --url http://127.0.0.1:8000 \
  --mode mainnet_shadow \
  --duration-hours 24 \
  --interval-seconds 30 \
  --min-readiness-score 75 \
  --fail-on-restart
```

Opsi CLI `soak_watchdog.py`:
- `--url` (default `http://127.0.0.1:8000`)
- `--duration-hours` (default `24.0`)
- `--interval-seconds` (default `30.0`)
- `--mode {any,mainnet_shadow,testnet_paper}` (default `any`)
- `--check-readiness`: poll `/api/v1/system/readiness` tiap siklus
- `--min-readiness-score <0-100>`: gagal bila skor di bawah ambang
- `--fail-on-restart`: anggap tidak sehat bila `boot_id` berubah di tengah soak

---

## 8. Operasi CLI dan Riset Kuantitatif

Selalu jalankan dari root repository menggunakan `./venv/bin/python`:

### Subcommand `main.py`

```bash
./venv/bin/python main.py [run]         # Menjalankan bot (default)
./venv/bin/python main.py setup         # Menjalankan scripts/setup_wizard.py
./venv/bin/python main.py doctor        # Menjalankan scripts/doctor.py
./venv/bin/python main.py preflight     # Menjalankan scripts/preflight_probe.py
./venv/bin/python main.py keygen        # Menjalankan scripts/keygen.py
./venv/bin/python main.py download-data # Mengunduh klines historis ke data/market_history.db
```

Opsi `main.py download-data` (`core/history_store.py`):
- `--symbols BTCUSDT,SOLUSDT` (default dari `config/config.yaml` `exchange.symbols`)
- `--interval 5m` (default `5m`), `--htf-interval 15m`, `--detail-interval 1m`
- `--days 30` (default `30`), `--testnet`, `--db-path data/market_history.db`, `--config config/config.yaml`

### Skrip Diagnostik & Drift

- `scripts/doctor.py`: `--config`, `--env`, `--env-example`, `--max-clock-offset-ms` (default `1000`), `--skip-rest`, `--skip-port`. Pada Mainnet dengan API key terisi, `doctor` memanggil `GET /sapi/v1/account/apiRestrictions` dan **gagal** bila izin withdrawal aktif atau tidak dapat diverifikasi (dilewati di Testnet, tanpa API key, atau dengan `--skip-rest`).
- `scripts/preflight_probe.py`: `--config`, `--env`, `--max-clock-offset-ms` (default `1000`).
- `scripts/check_env_drift.py`: `--env` (default `.env`), `--example` (default `.env.example`).

### Backtest & Riset Strategi

- **`scripts/backtest.py`** (`./venv/bin/python -m scripts.backtest ...`):
  - Input: `--input <file.json|csv>` (opsional `--detail-input`, `--htf-input`), `--fetch-days <N>`, atau `--use-cache` (dari `--cache-db data/market_history.db`, `--days 30`).
  - Parameter: `--symbol BTCUSDT`, `--interval 5m`, `--timeframe-detail 1m`, `--slippage-bps 0.0`, `--fee-rate <desimal>`, `--simulate-limit`, `--config <path>`, `--output <path.json>`.
  - Validasi lanjutan: `--wfo <N>` (rolling WFO + `evaluate_validation_gate`), `--embargo-bars <N>`, `--objective {calmar,sharpe,net_pnl}`, `--dsr-trials <N>`, `--monte-carlo <N>`, `--walk-forward <N>` (fixed-config split).
- **`scripts/strategy_research.py`** (`./venv/bin/python -m scripts.strategy_research ...`):
  - Opsi: `--days` (default `2500`), `--interval` (default `1d`), `--slippage-bps` (default `5.0`), `--use-cache`, `--cache-db` (default `data/market_history.db`), `--folds` (default `4`), `--embargo-bars` (default `5`), `--output` (default `data/reports/strategy_research.json`).

---

## 8a. Runbook Insiden

Ancaman dan kontrolnya: [THREAT_MODEL.md](THREAT_MODEL.md). Untuk semua skenario, pause dulu (`/pause` Telegram atau `POST /api/v1/control/toggle`) dan verifikasi posisi serta order di aplikasi Binance; itu sumber kebenaran.

### Binance tidak bisa dijangkau

1. Jangan restart berulang. Posisi dengan exchange stop tetap terlindungi di Binance.
2. Posisi tanpa exchange stop tidak terlindungi selama gangguan: tutup manual di Binance bila perlu.
3. Setelah pulih, tunggu log reconcile sukses sebelum `/resume`. Bila sinkronisasi startup gagal, entry ditolak (`reconciliation_required`) sampai satu siklus reconcile berhasil, meskipun sudah di-resume.

### Hasil order tidak diketahui

Log `CRITICAL` "Buy outcome for <SYMBOL> is unknown" berarti respons order hilang. Symbol itu diblokir dan dihitung dalam batas eksposur sampai bursa menjawab; reconcile memeriksanya otomatis (order terisi diadopsi sebagai posisi, sisa order dibatalkan, order yang tidak pernah sampai dilepas setelah 60 detik). Untuk limit entry, fill parsial yang sudah ada digabung dengan order susulan (market fallback atau reprice) menjadi satu posisi, sehingga fill itu belum punya stop sampai hasilnya diketahui; periksa saldo di Binance bila bursa lama tidak bisa dijangkau. Jangan menghapus state ini secara manual. Cari `clientOrderId` dari log di riwayat order Binance bila blokir tidak hilang.

### API key dicabut atau bocor

1. Hapus key di Binance, lalu periksa riwayat order dan withdrawal.
2. Buat key baru tanpa izin withdrawal dan dengan IP allowlist; isi lewat wizard atau WebUI setup beserta environment-nya.
3. Jalankan `./venv/bin/python main.py doctor`. Bila `BOT_ADMIN_TOKEN` ikut bocor, ganti juga.

### Database rusak

Backup dibuat lewat `POST /api/v1/system/backups` di `data/backups/` (`data/backups/shadow/` untuk shadow).

1. Hentikan bot. `restore_db` tidak memeriksa apakah bot masih berjalan.
2. Verifikasi: `./venv/bin/python -m scripts.restore_db --backup <backup.db> --target <database> --dry-run`
3. Restore dengan perintah yang sama tanpa `--dry-run`. File lama disimpan sebagai `.pre_restore.<waktu>.bak`.
4. Start, lalu cocokkan posisi terbuka dengan saldo Binance: transaksi setelah waktu backup tidak ada di database.

Latihan restore: ulangi langkah 2 dan 3 dengan `--target` ke file sementara, minimal setiap bulan. Drill 2026-12-25 pada database uji yang sengaja dirusak pulih dengan `quick_check ok` dan posisi terbukanya utuh.

### Database lebih baru dari aplikasi

Startup menolak database dengan `user_version` lebih tinggi. Jalankan versi bot yang membuatnya, atau restore backup dari versi lama.

---

## 9. CI dan Verifikasi Pengujian

Langkah yang dijalankan pada pipeline CI (`.github/workflows/ci.yml`) dan verifikasi lokal (`package.json`):

```bash
# 1. Byte-compile dan lint
./venv/bin/python -m compileall -q config core ml scripts server strategy tests main.py
./venv/bin/ruff check .

# 2. Seluruh unit & integration test backend
./venv/bin/python -m pytest -q

# 3. Validasi drift .env vs .env.example
./venv/bin/python scripts/check_env_drift.py

# 4. Validasi sintaks JS WebUI (classic init script + seluruh ES modules)
npm run check:js

# 5. Browser E2E Playwright pada server offline terisolasi (tests/e2e/isolated_server.py)
npx playwright test
```

> **Catatan Keamanan E2E:** Tanpa `BOT_E2E_URL`, `playwright.config.ts` otomatis menyalakan `tests/e2e/isolated_server.py` pada port `18765` (atau `BOT_E2E_PORT`) dengan `TemporaryDirectory` dan token acak sekali pakai. **Jangan pernah** mengarahkan `BOT_E2E_URL` ke bot yang sedang mengelola akun/order sungguhan karena test melakukan toggle, edit config, dan panic-exit.

---

## 10. Troubleshooting

Selalu mulai diagnosis dengan pemeriksaan lokal tanpa menghubungi Binance atau memblokir port bot aktif:

```bash
./venv/bin/python main.py doctor --skip-rest --skip-port
```

Setelah pemeriksaan lokal lulus, uji koneksi REST dan offset waktu dengan `./venv/bin/python main.py doctor --skip-port` dan `./venv/bin/python main.py preflight`. Jangan menjalankan instance kedua di atas DB/mode yang sama untuk mengatasi kegagalan startup.

| Gejala | Pemeriksaan dan Tindakan |
|---|---|
| `venv/bin/python` atau dependensi tidak ditemukan | Jalankan perintah dari root repository. Perbaiki environment via `./install.sh`, atau buat ulang `venv` dan pasang `requirements.txt`. Selalu gunakan `./venv/bin/python`, bukan Python global. |
| `Configuration file not found` atau error YAML saat startup | Pastikan `config/config.yaml` ada dan valid (`cp config/config.example.yaml config/config.yaml` jika belum ada; jangan timpa file operator). Jalankan `doctor --skip-rest --skip-port` untuk melihat validasi `core/config.py` mana yang gagal. |
| `ModuleNotFoundError` saat menjalankan skrip | Jalankan sebagai modul dari root project, misalnya `./venv/bin/python -m scripts.backtest --help`, bukan mengeksekusi file path secara langsung. |
| Port WebUI sudah digunakan (`port 8000 unavailable`) | Cek pemilik port dengan `ss -ltnp 'sport = :8000'`. Jika itu bot yang memang sedang berjalan, jangan start instance baru dan gunakan `--skip-port` saat menjalankan `doctor`. |
| `Another bot instance is already holding lock ...` | `ModeScopedInstanceLock` mencegah dua proses mengakses scope (`testnet`/`live`/`shadow`) atau file SQLite yang sama. Verifikasi proses aktif dengan `ps`/`systemctl status` sebelum melakukan apa pun; jangan menghapus lock file saat proses masih hidup. |
| Health endpoint tidak merespons | Uji `curl -fsS http://127.0.0.1:8000/api/v1/health`, lalu cek log startup / `journalctl`. Jika server terikat ke `127.0.0.1`, akses dari luar VPS wajib memakai SSH tunnel (`ssh -N -L 8000:127.0.0.1:8000 ...`). |
| API/WebUI mengembalikan `401 Unauthorized` atau `429` | Pastikan token Bearer cocok dengan `BOT_ADMIN_TOKEN` di `.env` yang sedang dibaca proses. Setelah 10 kegagalan per IP dalam 300 detik, `AuthFailureLimiter` memblokir sementara dengan `429` dan header `Retry-After`. Jangan pernah menempelkan token ke URL atau log publik. |
| Live Mainnet otomatis ter-disarm atau `open_position` ditolak Hard Readiness Gate | Periksa `GET /api/v1/system/readiness` atau tab `System` -> `Production Readiness Scorecard`. Untuk Live Mainnet (`enforce_readiness_arming_gate=true`): (1) `risk.enable_exchange_stop_loss` wajib `true`; (2) jika `grid_tp_enabled=true` dan sizing `fixed`, `order_quote_usdt` wajib `>= 11.0`; (3) kredensial & filter simbol valid; (4) `min_shadow_soak_trades >= 1` dan shadow DB (`shadow_db_path`) harus memiliki minimal sejumlah itu trade tertutup dari konfigurasi strategi saat ini **dan** total net PnL-nya positif (`> 0`); (5) `python -m scripts.validate_strategy` harus lulus untuk konfigurasi saat ini (ulangi setelah mengubah strategi, exit, atau simbol, dan paling lambat tiap 90 hari). |
| `/ws/stream` langsung putus (kode `1008`) saat dibuka di browser | Periksa kecocokan header `Origin` dan `Host`: `server/app.py` menolak koneksi WebSocket bila `Origin` (mis. `http://vps-ip:8000` atau domain reverse proxy) berbeda dari `Host` yang diterima FastAPI. Gunakan SSH tunnel ke `127.0.0.1:8000` atau pastikan reverse proxy meneruskan header `Host` dengan benar. |
| `PATCH /api/v1/config` ditolak `400 Explicit confirmation is required to enable live orders` | Payload yang mengaktifkan live orders (`paper_trading=false` & `armed_for_live_orders=true`) atau melonggarkan guard Mainnet (`testnet=false`, `enforce_readiness_arming_gate=false`, menurunkan `min_shadow_soak_trades`, atau mematikan `enable_exchange_stop_loss` di Mainnet) wajib menyertakan `"confirm_live_trading": true`. Periksa juga array `restart_required` pada respons bila mengubah `exchange.*`, `server.*`, `database.*`, `notifications.*`, atau `risk.paper_trading`/`risk.shadow_*`. |
| Telegram RPC tidak merespons di grup/channel atau mengabaikan perintah | Untuk `TELEGRAM_CHAT_ID <= 0` (grup/supergroup) atau non-numerik, `TELEGRAM_ALLOWED_USER_IDS` di `.env`/environment service **wajib** diisi `user_id` Telegram pengirim (dipisahkan koma), jika tidak semua perintah ditolak. Pastikan juga jam sistem sinkron karena pesan lebih tua dari 120 detik diabaikan. Untuk `/panic`, kirim `/panic confirm` dalam 30 detik. |
| AI Analyst mengembalikan `503` (`agy CLI is not installed or not on PATH`) | Tab System -> AI Analyst memanggil CLI eksternal `agy`. Pastikan `agy` terpasang di mesin host, sudah login, dan berada pada `PATH` user/service `systemd` yang menjalankan bot. |
| Binance REST/auth gagal atau order ditolak | Pastikan kesesuaian jaringan vs kredensial (Testnet key untuk `exchange.testnet=true`), izin Spot aktif, dan format HMAC/Ed25519 benar. Untuk Ed25519, cek path `.pem` (`0600`) dan bahwa public key sudah didaftarkan di Binance. |
| Doctor atau REST melaporkan clock drift / `-1021` | Periksa `timedatectl status` dan sinkronisasi NTP/`chrony`. Perbaiki jam OS sebelum mengulang probe; jangan memperbesar `recv_window_ms` untuk menutupi drift jam. |
| Bot `RUNNING` tetapi tidak membuka trade | Status `RUNNING` bukan berarti sinyal harus muncul. Cek panel `Signal Diagnostics` & `risk_guards` untuk alasan skip (spread, volume, MTF, warmup coverage, cooldown, max open positions, daily max loss, BTC crash guard bila feed `BTCUSDT` stale, UTC session window, pair lock, atau CUSUM pause). Jangan mematikan hard risk guard untuk memaksa entry. |
| WebSocket / data pasar stale (`ws_stale`) atau putus-sambung | Cek konektivitas keluar, log `resubscribe_symbol`/`force_restart`, dan jam sistem. Biarkan pemulihan otomatis berjalan tanpa menyalakan instance ganda. |
| Binance rate-limit (`429`) atau IP ban (`418`) | Hentikan probe manual dan restart loop. Biarkan `WeightGovernor` dan backoff `429` meredakan beban; untuk `418`, hentikan request dan tunggu masa ban berakhir sebelum menyalakan kembali. |
| SQLite `database is locked` / WAL bermasalah | Pastikan hanya 1 proses berjalan per DB. Jangan pernah menghapus `data/bot_audit.db`, `-wal`, atau `-shm` saat proses masih hidup. Hentikan service dengan tertib lalu buat salinan backup sebelum inspeksi. |
| Service `systemd` gagal start/restart | Cek `systemctl status binance-bot --no-pager` dan `journalctl -u binance-bot -n 100 --no-pager`. Verifikasi `User`, `WorkingDirectory`, `EnvironmentFile`, serta `ReadWritePaths` pada `/etc/systemd/system/binance-bot.service` memiliki izin baca `.env`/`keys/` dan tulis ke `data/`, `logs/`, `config/`. |
| Tes Playwright E2E gagal atau mengganggu bot | Pastikan menjalankan `npx playwright test` tanpa `BOT_E2E_URL` agar memakai `tests/e2e/isolated_server.py`. Jika memakai `BOT_E2E_URL`, pastikan target adalah instance uji kosong. |

### Pemeriksaan Log & Pengumpulan Bukti Debugging

- Foreground: baca stdout terminal langsung atau `GET /api/v1/logs` (dengan Bearer token).
- `systemd`: `systemctl status binance-bot --no-pager` dan `journalctl -u binance-bot -n 100 --no-pager`.
- Sebelum membagikan laporan masalah, **selalu samarkan** token/API key/secret/webhook dan **jangan pernah** melampirkan `.env`, `config/config.yaml`, direktori `keys/`, atau file SQLite `.db`. Sertakan OS, mode eksekusi, output `doctor --skip-rest --skip-port`, respons `/api/v1/health`, dan potongan log tersamarkan beserta timestamp.
