<!-- setup-claude:mulai (blok ini ditulis ulang oleh scripts/setup_claude.py) -->
# binance-bot.py

Bot trading Binance Spot: Python 3.11+, asyncio, FastAPI, SQLite WAL, WebUI JavaScript tanpa build step. Jawab dalam bahasa Indonesia. Peta modul lengkap ada di `docs/ARCHITECTURE.md`; baca bagian yang relevan saja.

## Aturan yang tidak boleh dilanggar

- Jangan membaca, mencetak, atau meng-commit `.env`, `keys/`, `config/config.yaml`, `data/`, maupun token.
- `exchange.testnet` dan `risk.paper_trading` adalah dua flag terpisah. Jangan menyimpulkan yang satu dari yang lain.
- `armed_for_live_orders` tetap `false` di template, wizard, dan tes. Jangan melonggarkan guard risiko agar entry lolos.
- Harga dan kuantitas memakai `Decimal`, bukan `float`.
- Backtest: split kronologis, tanpa look-ahead.
- Jangan menjalankan bot (`main.py` atau `main.py run`) kecuali diminta.
- WebUI offline-first: tanpa CDN atau font eksternal. Ikuti `design-system/binance-bot/MASTER.md`.

## Ukur tugas dulu

Tentukan ukurannya sendiri sebelum mulai, tanpa subagent dan tanpa bertanya:

| Ukuran | Ciri | Cara kerja |
| --- | --- | --- |
| Kecil | 1-2 file, perilaku jelas, bukan jalur order/risiko | Langsung kerjakan, jalankan tes terkait |
| Sedang | Bug yang belum jelas sebabnya, atau 3-5 file | `superpowers:systematic-debugging` untuk bug, `superpowers:test-driven-development` untuk perilaku baru |
| Besar | Fitur lintas modul atau desain belum pasti | `superpowers:brainstorming`, lalu `superpowers:writing-plans`, lalu `superpowers:executing-plans` di sesi ini |
| Berisiko | Menyentuh `core/executor.py`, `core/risk_manager.py`, `core/ws_client.py`, `core/paper_broker.py`, `core/readiness.py`, `strategy/trade_policy.py`, `server/auth.py` | Tes yang gagal lebih dulu, suite penuh, lalu `risk-judge` sekali |

Tabel ini didahulukan atas ajakan skill Superpowers untuk selalu brainstorming. Jangan memakai `superpowers:subagent-driven-development` atau `superpowers:dispatching-parallel-agents` kecuali saya minta, karena boros limit.

## Alat yang dipakai otomatis

- **Mencari kode:** `codegraph_explore` sebelum Grep atau Read. Alternatif di shell: `codegraph explore "<simbol atau pertanyaan>"`. Jangan membaca `core/executor.py` utuh (330 KB).
- **API library:** Context7 sebelum menulis pemanggilan API baru dari `binance-sdk-spot` (`/binance/binance-connector-python`), FastAPI, websockets, atau library lain. Versi terpasang ada di `requirements.txt`. Tidak perlu untuk API yang sudah dipakai di file yang sama.
- **Setelah edit Python:** perbaiki diagnostik LSP yang baru muncul. Jika LSP tidak aktif, jalankan `pyright <file>`. Abaikan error lama di luar perubahan.
- **Delegasi:** `Explore` bila pencarian butuh lebih dari 3 file, `test-runner` untuk suite penuh, `risk-judge` untuk baris Berisiko. Selain itu kerjakan sendiri. Jangan menjalankan lebih dari 2 subagent sekaligus.
- **Hasil `risk-judge`:** perbaiki temuan yang valid, uji lagi, lalu minta penilaian ulang paling banyak sekali. Jika masih `PERBAIKI`, berhenti dan laporkan.
- **Ponytail** aktif dalam mode lite. Aturan keselamatan dan tes di file ini selalu didahulukan atas kode yang lebih pendek.
- **Melihat WebUI:** skill `playwright-cli`, hanya terhadap server uji `tests/e2e/isolated_server.py`, tidak pernah ke bot yang sedang berjalan.
- **anti-slop:** hanya untuk perubahan tampilan yang besar di `webui/` atau bila saya minta. Pakai `antislop` dan `antislop-ui`; arah desainnya `MASTER.md`. Jangan dimuat untuk Python, tes, atau sekadar merapikan komentar.
- **security-guidance** meninjau commit otomatis. Tangani temuannya sebelum push.

## Verifikasi

```bash
./venv/bin/python -m pytest -q tests/test_<modul>.py     # yang terkait dulu
./venv/bin/python -m pytest -q --tb=short                # suite penuh
./venv/bin/python scripts/check_env_drift.py             # bila .env.example/config berubah
node --input-type=module --check < webui/js/modules/<file>.js
./venv/bin/ruff check .
npx playwright test                                      # server uji offline, tanpa BOT_E2E_URL
```

Jangan menyatakan selesai sebelum menjalankan pemeriksaan yang sesuai dan melihat hasilnya.

## Gaya kerja

- Kode paling sederhana yang benar. Pakai ulang fungsi yang ada; tanpa abstraksi atau dependensi baru yang tidak diminta.
- Komentar hanya untuk alasan atau batasan yang tidak terlihat dari kode, satu baris. Tanpa banner, emoji, atau narasi langkah.
- Ubah hanya yang perlu. Perbarui `docs/` bila perilaku atau konfigurasi berubah.
- Laporan akhir singkat: apa yang berubah, hasil tes, dan risiko yang tersisa.
<!-- setup-claude:selesai -->
