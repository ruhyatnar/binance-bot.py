"""Run official SDK coroutines from sync code on a private daemon event loop."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading


class LoopThread:
    def __init__(self, name: str) -> None:
        self.loop = asyncio.new_event_loop()
        self._stopped = False
        self._t = threading.Thread(target=self.loop.run_forever, name=name, daemon=True)
        self._t.start()

    def run(self, coro, timeout: float):
        if threading.current_thread() is self._t:
            if asyncio.iscoroutine(coro):
                coro.close()
            raise RuntimeError(
                f"Deadlock prevented: LoopThread({self._t.name}).run() called from its own event loop thread"
            )
        if self._stopped or self.loop.is_closed():
            if asyncio.iscoroutine(coro):
                coro.close()
            raise RuntimeError(f"LoopThread({self._t.name}) is already stopped")
        try:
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
        if self._stopped:
            return
        self._stopped = True
        if not self.loop.is_closed():
            def _cancel_all_and_stop() -> None:
                for task in asyncio.all_tasks(self.loop):
                    task.cancel()
                self.loop.stop()

            try:
                self.loop.call_soon_threadsafe(_cancel_all_and_stop)
            except RuntimeError:
                pass
        self._t.join(timeout=5)
        if not self._t.is_alive() and not self.loop.is_closed():
            try:
                self.loop.close()
            except Exception:
                pass
