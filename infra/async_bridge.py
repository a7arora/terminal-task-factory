"""Run an async operation from synchronous code, including inside an event loop."""
from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

from .agent_timer import AgentTimer

T = TypeVar("T")


def run_async_sync(factory: Callable[[], Coroutine[Any, Any, T]], timeout_seconds: float | None,
                   *, agent_timer: AgentTimer | None = None) -> T:
    """Run a coroutine synchronously, using a worker thread if this thread has a loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())

    result: list[T] = []
    error: list[BaseException] = []

    def target() -> None:
        try:
            result.append(asyncio.run(factory()))
        except BaseException as exc:
            error.append(exc)

    worker = threading.Thread(target=target, name="taskforge-async-bridge")
    active_start = agent_timer.elapsed_seconds() if agent_timer is not None else None
    worker.start()
    if agent_timer is None:
        worker.join(timeout_seconds)
    else:
        while worker.is_alive():
            if timeout_seconds is None:
                worker.join(0.1)
                continue
            elapsed = agent_timer.elapsed_seconds() - (active_start or 0.0)
            remaining = timeout_seconds - elapsed
            if remaining <= 0:
                break
            worker.join(min(0.1, remaining))
    if worker.is_alive():
        if timeout_seconds is None:
            raise TimeoutError("async operation did not stop after an unbounded wait")
        raise TimeoutError(f"async operation did not stop within {timeout_seconds:g} seconds")
    if error:
        raise error[0]
    return result[0]
