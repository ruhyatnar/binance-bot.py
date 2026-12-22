# ADR-0005: Batas risiko portofolio dan konflik sinyal

- Status: **ACCEPTED (G2 sign-off, 2026-12-22) — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
WP0 menemukan guard portofolio ada, tetapi batas eksposur agregat total tidak ditemukan (`docs/ML_IMPLEMENTATION_NOTES.md` §4).

## Keputusan (MVP riset/shadow)
- Seluruh limit `RiskManager` existing (`max_open_positions`, daily loss MTM, correlation guard, pair lock, loss streak, drawdown, CUSUM) tetap berlaku tanpa perubahan.
- Untuk shadow mode (WP4–WP6), konflik sinyal dicatat dan dideduplikasi per `idempotency_key = symbol/timeframe/candle_close_time/model_id/model_version`.
- Penambahan batas eksposur/open risk agregat di `RiskManager` dicatat sebagai prasyarat non-ML (G1) sebelum WP7 (paper/testnet), bukan diubah pada WP ML riset.

## Konsekuensi
- Tidak ada perubahan pada `core/risk_manager.py` selama WP2–WP6.
- Sinyal duplikat atau berkonflik diuji pada level decision engine (WP4) sebelum dipertimbangkan untuk eksekusi.
