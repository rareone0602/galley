"""Run compilation jobs outside the HTTP request."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from .latex import BuildAttempt

WorkState = Literal["idle", "running", "done", "failed"]


@dataclass
class Slot:
    state: WorkState = "idle"
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def elapsed_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        return round((self.finished_at or time.monotonic()) - self.started_at, 1)


class WorkTable:
    """One slot per key. Asking again while it runs joins the run in progress."""

    def __init__(self) -> None:
        self._slots: dict[str, Slot] = {}

    def state(self, key: str) -> Slot:
        return self._slots.get(key, Slot())

    def start(self, key: str, fn: Callable[[], BuildAttempt]) -> None:
        if self.state(key).state == "running":
            return
        slot = Slot(state="running", started_at=time.monotonic())
        self._slots[key] = slot

        async def run() -> None:
            try:
                result = await asyncio.to_thread(fn)
                slot.error = result.error
                slot.state = "failed" if result.error is not None else "done"
            except Exception as exc:
                slot.error = str(exc)
                slot.state = "failed"
            finally:
                slot.finished_at = time.monotonic()

        slot.task = asyncio.create_task(run(), name=f"galley-work-{key}")

    async def shutdown(self) -> None:
        tasks = [slot.task for slot in self._slots.values() if slot.task]
        if tasks:
            await asyncio.gather(*tasks)
