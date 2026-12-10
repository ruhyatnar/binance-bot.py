"""Single-instance OS file lock scoped per trading mode (testnet vs live)."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import Any, Optional


class ModeScopedInstanceLock:
    """Non-blocking exclusive flock scoped to data/.bot_{scope|testnet|live}.lock (+ optional db guard)."""

    def __init__(
        self,
        lock_dir: str | Path = "data",
        *,
        testnet: bool = True,
        db_path: str | Path | None = None,
        scope: str | None = None,
    ) -> None:
        self.lock_dir = Path(lock_dir)
        mode_tag = (
            scope.strip().lower()
            if isinstance(scope, str) and scope.strip()
            else ("testnet" if testnet else "live")
        )
        self.lock_path = self.lock_dir / f".bot_{mode_tag}.lock"
        self._db_lock_path: Optional[Path] = None
        if db_path is not None and str(db_path).strip() and str(db_path).strip() != ":memory:":
            import hashlib
            db_resolved = Path(str(db_path)).expanduser().resolve()
            digest = hashlib.sha256(str(db_resolved).encode("utf-8")).hexdigest()[:12]
            self._db_lock_path = self.lock_dir / f".bot_db_{digest}.lock"
        self._fh: Optional[Any] = None
        self._db_fh: Optional[Any] = None

    def acquire(self) -> None:
        if self._fh is not None:
            return
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            self._fh = fh
        except BlockingIOError as exc:
            fh.close()
            raise RuntimeError(
                f"Another bot instance is already holding lock {self.lock_path}"
            ) from exc
        except Exception:
            fh.close()
            raise
        if self._db_lock_path is not None:
            dfh = self._db_lock_path.open("a+", encoding="utf-8")
            try:
                fcntl.flock(dfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                dfh.seek(0)
                dfh.truncate()
                dfh.write(f"{os.getpid()}\n")
                dfh.flush()
                self._db_fh = dfh
            except BlockingIOError as exc:
                dfh.close()
                self.release()
                raise RuntimeError(
                    f"Another bot instance is already sharing SQLite DB lock {self._db_lock_path}"
                ) from exc
            except Exception:
                dfh.close()
                self.release()
                raise

    def release(self) -> None:
        for attr in ("_db_fh", "_fh"):
            fh = getattr(self, attr)
            setattr(self, attr, None)
            if fh is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                finally:
                    fh.close()

    def __enter__(self) -> ModeScopedInstanceLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()
