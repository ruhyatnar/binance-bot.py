"""Safe SQLite restore CLI with PRAGMA quick_check and atomic replace."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import urllib.parse


def _quick_check_ro(db_path: Path) -> None:
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        row = conn.execute("PRAGMA quick_check;").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise RuntimeError(f"SQLite quick_check failed for {db_path}: {row}")
    finally:
        conn.close()


def _table_names_ro(db_path: Path) -> list[str]:
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;"
        ).fetchall()
        return [str(r[0]) for r in rows]
    finally:
        conn.close()


def restore_database(
    backup_path: str | Path,
    target_path: str | Path,
    *,
    dry_run: bool = False,
    safety_backup: bool = True,
) -> dict[str, object]:
    """Verify backup integrity and atomically restore it to target_path."""
    src = Path(backup_path).expanduser().resolve()
    dst = Path(target_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Backup file not found: {src}")
    if src == dst:
        raise ValueError("Backup path and target path must be different")

    _quick_check_ro(src)
    tables = _table_names_ro(src)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "backup": str(src),
            "target": str(dst),
            "tables": tables,
        }

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.{secrets.token_hex(6)}.restore.tmp"
    safety_path: Path | None = None
    fd = -1
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        fd = -1

        uri = f"file:{urllib.parse.quote(str(src))}?mode=ro"
        src_conn = sqlite3.connect(uri, uri=True, timeout=30.0)
        try:
            dst_conn = sqlite3.connect(str(tmp), timeout=30.0)
            try:
                src_conn.backup(dst_conn, pages=100, sleep=0.01)
                chk = dst_conn.execute("PRAGMA quick_check;").fetchone()
                if not chk or str(chk[0]).lower() != "ok":
                    raise RuntimeError(f"Restored temp DB failed quick_check: {chk}")
            finally:
                dst_conn.close()
        finally:
            src_conn.close()

        os.chmod(tmp, 0o600)

        if safety_backup and dst.is_file():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            safety_path = dst.parent / f"{dst.name}.pre_restore.{stamp}.bak"
            shutil.copy2(dst, safety_path)
            os.chmod(safety_path, 0o600)

        os.replace(tmp, dst)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{dst}{suffix}")
            sidecar.unlink(missing_ok=True)
    except Exception:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise

    return {
        "ok": True,
        "dry_run": False,
        "backup": str(src),
        "target": str(dst),
        "safety_backup": str(safety_path) if safety_path else None,
        "tables": tables,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify and atomically restore a SQLite backup.")
    parser.add_argument("--backup", required=True, help="Path to source backup .db file")
    parser.add_argument("--target", required=True, help="Path to destination SQLite .db file")
    parser.add_argument("--dry-run", action="store_true", help="Verify backup only; do not modify target")
    parser.add_argument(
        "--no-safety-backup",
        action="store_true",
        help="Skip creating a .pre_restore.<ts>.bak copy of the existing target",
    )
    args = parser.parse_args(argv)

    try:
        res = restore_database(
            args.backup,
            args.target,
            dry_run=args.dry_run,
            safety_backup=not args.no_safety_backup,
        )
    except Exception as exc:
        print(f"RESTORE_FAILED: {exc}", file=sys.stderr)
        return 1

    action = "RESTORE_DRY_RUN_OK" if res["dry_run"] else "RESTORE_OK"
    print(f"{action}: target={res['target']} tables={','.join(res['tables'])}")
    if res.get("safety_backup"):
        print(f"SAFETY_BACKUP: {res['safety_backup']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
