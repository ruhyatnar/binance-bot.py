"""Bounded asynchronous gzip JSONL recorder for research telemetry."""

from __future__ import annotations

import gzip
import json
import logging
import queue
import re
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

_RECORD_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl\.gz$")


class MicrostructureRecorder:
    """Write telemetry off-thread without back-pressuring market-data callbacks."""

    def __init__(self, directory: str | Path = "data/microstructure") -> None:
        self.directory = Path(directory)
        self._queue: queue.Queue[str | object] = queue.Queue(maxsize=5000)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._dropped_records = 0

    @property
    def dropped_records(self) -> int:
        with self._lock:
            return self._dropped_records

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = None
            self.directory.mkdir(parents=True, exist_ok=True)
            self._remove_expired_files()
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._write_loop,
                name="microstructure-recorder",
                daemon=True,
            )
            self._thread.start()

    def record(self, sample: dict[str, object]) -> bool:
        try:
            line = json.dumps(sample, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            self._drop(f"invalid telemetry record: {exc}")
            return False
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            if running:
                try:
                    self._queue.put_nowait(line)
                    return True
                except queue.Full:
                    pass
        self._drop("bounded queue is full" if running else "recorder is not running")
        return False

    def _drop(self, reason: str) -> None:
        with self._lock:
            self._dropped_records += 1
            dropped = self._dropped_records
        if dropped == 1 or dropped % 100 == 0:
            logger.warning("Microstructure recorder dropped %d records (%s)", dropped, reason)

    def _remove_expired_files(self) -> None:
        cutoff = datetime.now(timezone.utc).date() - timedelta(days=45)
        for path in self.directory.iterdir():
            if not _RECORD_NAME.fullmatch(path.name):
                continue
            try:
                file_date = date.fromisoformat(path.name[:10])
            except ValueError:
                continue
            if file_date >= cutoff or not path.is_file():
                continue
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("Could not remove expired microstructure partition %s: %s", path, exc)

    def _write_loop(self) -> None:
        current_date: str | None = None
        output = None
        try:
            while not self._stop_event.is_set() or not self._queue.empty():
                try:
                    line = self._queue.get(timeout=0.25)
                except queue.Empty:
                    continue
                try:
                    try:
                        sample = json.loads(line)
                        stamp = datetime.fromisoformat(sample["receipt_time_utc"])
                        partition = stamp.astimezone(timezone.utc).date().isoformat()
                    except (KeyError, TypeError, ValueError) as exc:
                        self._drop(f"invalid receipt timestamp: {exc}")
                        continue
                    if partition != current_date:
                        if output is not None:
                            output.close()
                        output = gzip.open(
                            self.directory / f"{partition}.jsonl.gz",
                            mode="at",
                            encoding="utf-8",
                        )
                        current_date = partition
                    output.write(f"{line}\n")
                    output.flush()
                except OSError as exc:
                    self._drop(f"disk write failed: {exc}")
                    if output is not None:
                        try:
                            output.close()
                        except OSError:
                            pass
                        output = None
                        current_date = None
                finally:
                    self._queue.task_done()
        finally:
            if output is not None:
                try:
                    output.close()
                except OSError as exc:
                    logger.error("Could not close microstructure data file: %s", exc)

    def stop(self, timeout: float = 10.0) -> None:
        with self._lock:
            thread = self._thread
            if thread is None:
                return
            self._stop_event.set()
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.error("Microstructure recorder did not stop within %.1f seconds", timeout)
        else:
            with self._lock:
                if self._thread is thread:
                    self._thread = None
