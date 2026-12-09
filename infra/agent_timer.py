"""Active-time clock for agent deadlines that can pause during proxy recovery."""
from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


class AgentTimer:
    """Measure active agent time, excluding intervals explicitly paused by infrastructure."""

    def __init__(self, *, started_at: float | None = None) -> None:
        self.started_at = time.monotonic() if started_at is None else started_at
        self._lock = threading.RLock()
        self._paused_at: float | None = None
        self._paused_seconds = 0.0

    def pause(self) -> None:
        with self._lock:
            if self._paused_at is None:
                self._paused_at = time.monotonic()

    def resume(self) -> None:
        with self._lock:
            if self._paused_at is not None:
                self._paused_seconds += time.monotonic() - self._paused_at
                self._paused_at = None

    @contextlib.contextmanager
    def paused(self):
        self.pause()
        try:
            yield
        finally:
            self.resume()

    def is_paused(self) -> bool:
        with self._lock:
            return self._paused_at is not None

    def elapsed_seconds(self) -> float:
        now = time.monotonic()
        with self._lock:
            paused = self._paused_seconds
            if self._paused_at is not None:
                paused += now - self._paused_at
        return max(0.0, now - self.started_at - paused)

    def remaining_seconds(self, limit_seconds: float | None) -> float | None:
        if limit_seconds is None:
            return None
        return max(0.0, float(limit_seconds) - self.elapsed_seconds())

    async def wait_for(self, awaitable: Awaitable[T], timeout_seconds: float | None) -> T:
        """Await work with a timeout measured in active time, pausing while infrastructure waits."""
        task = asyncio.ensure_future(awaitable)
        try:
            while True:
                if task.done():
                    return task.result()
                remaining = self.remaining_seconds(timeout_seconds)
                if remaining is not None and remaining <= 0 and not self.is_paused():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    raise TimeoutError
                poll_seconds = 0.1 if remaining is None or self.is_paused() else max(0.001, min(0.1, remaining))
                await asyncio.wait({task}, timeout=poll_seconds)
        except BaseException:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            raise
