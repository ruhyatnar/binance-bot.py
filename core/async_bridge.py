"""Run official SDK coroutines from sync code on a private daemon event loop."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading


class LoopThread:
    def __init__(self, name: str) -> None:
        self.loop = asyncio.new_event_loop()
        self._stopped = False
        self._lifecycle_lock = threading.Lock()
        self._t = threading.Thread(target=self.loop.run_forever, name=name, daemon=True)
        self._t.start()

    def run(self, coro, timeout: float):
        if threading.current_thread() is self._t:
            if asyncio.iscoroutine(coro):
                coro.close()
            raise RuntimeError(
                f"Deadlock prevented: LoopThread({self._t.name}).run() called from its own event loop thread"
            )
        try:
            with self._lifecycle_lock:
                if self._stopped or self.loop.is_closed():
                    if asyncio.iscoroutine(coro):
                        coro.close()
                    raise RuntimeError(f"LoopThread({self._t.name}) is already stopped")
                fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        except Exception:
            if asyncio.iscoroutine(coro):
                coro.close()
            raise
        try:
            return fut.result(timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise

    def stop(self) -> None:
        if threading.current_thread() is self._t:
            raise RuntimeError(f"LoopThread({self._t.name}).stop() cannot run on its own event loop thread")
        with self._lifecycle_lock:
            if self._stopped:
                self._t.join(timeout=5)
                if self._t.is_alive():
                    raise RuntimeError(f"LoopThread({self._t.name}) did not stop within 5 seconds")
                if not self.loop.is_closed():
                    self.loop.close()
                return
            self._stopped = True
            if self.loop.is_closed():
                return

            async def _cancel_all_tasks() -> None:
                current = asyncio.current_task()
                tasks = [task for task in asyncio.all_tasks(self.loop) if task is not current]
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)

            shutdown = _cancel_all_tasks()
            future = None
            failure: BaseException | None = None
            try:
                try:
                    future = asyncio.run_coroutine_threadsafe(shutdown, self.loop)
                except Exception:
                    shutdown.close()
                    raise
                future.result(timeout=5)
            except concurrent.futures.TimeoutError as exc:
                if future is not None:
                    future.cancel()
                failure = RuntimeError(f"Timed out cancelling tasks on LoopThread({self._t.name})")
                failure.__cause__ = exc
            except BaseException as exc:
                failure = exc
            finally:
                if not self.loop.is_closed():
                    self.loop.call_soon_threadsafe(self.loop.stop)
                self._t.join(timeout=5)

            if self._t.is_alive():
                raise RuntimeError(f"LoopThread({self._t.name}) did not stop within 5 seconds") from failure
            if not self.loop.is_closed():
                self.loop.close()
            if failure is not None:
                raise failure
