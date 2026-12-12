"""Run compilation jobs outside the HTTP request."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from ..config import child_cancel
from .latex import BuildAttempt

WorkState = Literal["idle", "running", "done", "failed"]


@dataclass
class Slot:
    state: WorkState = "idle"
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def elapsed_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        return round((self.finished_at or time.monotonic()) - self.started_at, 1)


class WorkTable:
    """One slot per key. Asking again while it runs joins the run in progress."""

    def __init__(self) -> None:
        self._slots: dict[str, Slot] = {}
        self._closing = False

    def state(self, key: str) -> Slot:
        return self._slots.get(key, Slot())

    def start(self, key: str, fn: Callable[[], BuildAttempt]) -> None:
        if self._closing:
            raise RuntimeError("build service is shutting down")
        if self.state(key).state == "running":
            return
        slot = Slot(state="running", started_at=time.monotonic())
        self._slots[key] = slot

        def worker() -> BuildAttempt:
            token = child_cancel.set(slot.cancel)
            try:
                return fn()
            finally:
                child_cancel.reset(token)

        async def run() -> None:
            # Cancelling to_thread would discard the only handle that tells us
            # when the worker has reaped its process group and finished cleanup.
            future = asyncio.get_running_loop().run_in_executor(None, worker)
            try:
                result = await asyncio.shield(future)
                slot.error = result.error
                slot.state = "failed" if result.error is not None else "done"
            except asyncio.CancelledError:
                slot.cancel.set()
                await asyncio.gather(future, return_exceptions=True)
                raise
            except Exception as exc:
                slot.error = str(exc)
                slot.state = "failed"
            finally:
                if slot.cancel.is_set():
                    slot.state, slot.error = "failed", "build cancelled"
                slot.finished_at = time.monotonic()

        slot.task = asyncio.create_task(run(), name=f"galley-work-{key}")

    async def shutdown(self) -> None:
        self._closing = True
        for slot in self._slots.values():
            if slot.state == "running":
                slot.cancel.set()
        tasks = [slot.task for slot in self._slots.values() if slot.task]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
