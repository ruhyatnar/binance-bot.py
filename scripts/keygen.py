from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519


def generate_ed25519_keypair(
    out_dir: str | Path = "keys",
    name: str = "binance_ed25519",
    force: bool = False,
) -> tuple[Path, Path, str]:
    """Generate an Ed25519 PKCS#8 private key and SPKI public key PEM pair.

    Returns (private_key_path, public_key_path, sha256_fingerprint).
    """
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError(f"Invalid key name: {name!r}")
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    priv_path = target_dir / f"{name}.pem"
    pub_path = target_dir / f"{name}.pub.pem"

    if not force and (priv_path.exists() or pub_path.exists()):
        raise FileExistsError(
            f"Key file already exists ({priv_path} or {pub_path}). Use --force to overwrite."
        )

    private_key = ed25519.Ed25519PrivateKey.generate()
    public_key = private_key.public_key()

    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    pub_der = public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    fingerprint = hashlib.sha256(pub_der).hexdigest()

    def _write_atomic(dest: Path, data: bytes, mode: int) -> None:
        tmp_path = dest.with_name(f".{dest.name}.{secrets.token_hex(6)}.tmp")
        fd = -1
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            with os.fdopen(fd, "wb") as f:
                fd = -1
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, mode)
            os.replace(tmp_path, dest)
        except Exception:
            if fd >= 0:
                os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise

    _write_atomic(priv_path, priv_pem, 0o600)
    _write_atomic(pub_path, pub_pem, 0o644)

    return priv_path, pub_path, fingerprint


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Ed25519 API keypair for Binance.")
    parser.add_argument("--out-dir", default="keys", help="Output directory for PEM files (default: keys)")
    parser.add_argument("--name", default="binance_ed25519", help="Base filename for keys (default: binance_ed25519)")
    parser.add_argument("--force", action="store_true", help="Overwrite existing key files")
    args = parser.parse_args(argv)

    try:
        priv_path, pub_path, fingerprint = generate_ed25519_keypair(
            out_dir=args.out_dir,
            name=args.name,
            force=args.force,
        )
    except FileExistsError as exc:
        print(f"KEYGEN_FAIL: {exc}", file=sys.stderr)
        return 1

    print(f"PRIVATE_KEY={priv_path} (mode 0600)")
    print(f"PUBLIC_KEY={pub_path}")
    print(f"SHA256_FINGERPRINT={fingerprint}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
