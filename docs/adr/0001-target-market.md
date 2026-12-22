# ADR-0001: Target market dan instrumen

- Status: **ACCEPTED (G2 sign-off, 2026-12-22) — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
Repo adalah bot Binance Spot. Roadmap melarang mencampur Futures/leverage/shorting dalam MVP.

## Opsi yang dievaluasi
- Binance Spot saja (usulan roadmap).
- Futures/leverage: di luar scope, butuh desain risiko terpisah.

## Keputusan (MVP riset/shadow)
- **Binance Spot saja** (`long-only` entry candidate `BUY`/`HOLD`/`NO_ENTRY`).
- Tidak ada Futures, leverage, shorting, margin, atau multi-exchange pada MVP.

## Konsekuensi
- Pipeline fitur, label, evaluasi biaya, dan integrasi keputusan dirancang khusus untuk Spot long-only.
- Ekspansi ke Futures atau shorting wajib lewat ADR baru dan desain risiko terpisah.
