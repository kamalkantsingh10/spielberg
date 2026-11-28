"""Scheduler port on the asyncio loop: the timers behind start_recording(duration_s)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger("spielberg.scheduler")


class AsyncioScheduler:
    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()

    def call_later(self, delay_s: float, fn: Callable[[], Awaitable[None]]) -> asyncio.TimerHandle:
        loop = asyncio.get_running_loop()
        return loop.call_later(delay_s, self._spawn, fn)

    def _spawn(self, fn: Callable[[], Awaitable[None]]) -> None:
        task = asyncio.ensure_future(fn())
        self._tasks.add(task)  # keep a reference until it finishes
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("scheduled task failed", exc_info=task.exception())
