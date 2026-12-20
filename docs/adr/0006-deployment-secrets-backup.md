# ADR-0006: Deployment, secret, backup, alert operator

- Status: **DRAFT — menunggu keputusan manusia (gerbang G2)**
- Rujukan: `docs/ML_ROADMAP.md` §16.8

## Konteks
Pemisahan env: DB per mode dan `ModeScopedInstanceLock` sudah ada. Restore drill dan cek izin API key belum ada.

## Opsi / pertanyaan terbuka
- Lokasi dan backup `models/` (di-gitignore)?
- Prosedur restore SQLite dan drill?
- Cek izin API key (withdrawal off) di `doctor`?
- Kanal alert operator untuk ML?

## Keputusan
_Belum diputuskan. Angka dan pilihan diisi oleh manusia; agent tidak memutuskan._

## Konsekuensi
_Diisi setelah keputusan._
