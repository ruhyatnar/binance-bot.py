# ADR-0004: Pembagian tanggung jawab ML vs strategi/position manager

- Status: **ACCEPTED (G2 sign-off, 2026-12-22) — baseline riset/shadow MVP (perlu konfirmasi akhir manusia sebelum paper/testnet/Mainnet)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
ML hanya menghasilkan probabilitas dan kandidat `BUY`/`HOLD`/`NO_ENTRY`. Exit tetap TP/SL/trailing/protective stop existing; `RiskManager` tetap satu-satunya otoritas risiko.

## Keputusan (MVP riset/shadow)
- ML berperan sebagai **penghasil probabilitas dan kandidat filter** di atas jalur strategi existing (default `HOLD`/`NO_ENTRY` fail-closed saat data/model invalid atau stale).
- ML **tidak** boleh memodifikasi sizing posisi, stop loss, take profit, readiness gate, atau melewati `RiskManager`/`OrderLifecycleManager`.
- Paket `ml/` dilarang mengimpor `core.executor`, `core.ws_client`, `core.rest_client`, atau `binance_sdk_spot` (diverifikasi AST test di `tests/test_ml_contracts.py`).

## Konsekuensi
- Exit dan proteksi posisi terbuka tetap 100% ditangani komponen non-ML existing.
- Pengaktifan kandidat sinyal ke jalur paper/testnet baru boleh terjadi pada WP7 setelah G3, G4, dan G5.
