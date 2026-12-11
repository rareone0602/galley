"""Store and report local workbench usage."""

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from ..services import usage
from .deps import Deps


class UsageEventRequest(BaseModel):
    kind: str
    at: float | None = None
    detail: dict[str, object] | None = None


class UsageBatchRequest(BaseModel):
    entries: list[UsageEventRequest] = Field(default_factory=lambda: [])


class UsageBatchResponse(BaseModel):
    recorded: int
    enabled: bool
    unknown: list[str]


class UsageReportResponse(BaseModel):
    days: float
    since: float
    events: int
    kept_since: float | None
    kept_total: int
    counts: dict[str, int]
    never_used: list[str]
    attention: usage.UsageAttention
    loop: usage.UsageLoop
    waiting: usage.UsageWaiting
    friction: usage.UsageFriction


def register(app: FastAPI, d: Deps) -> None:
    @app.post("/api/usage", response_model=UsageBatchResponse)
    def write_usage(body: UsageBatchRequest = UsageBatchRequest()) -> UsageBatchResponse:
        if not d.cfg.usage.enabled or d.db is None:
            return UsageBatchResponse(recorded=0, enabled=False, unknown=[])
        written, unknown = usage.record_batch(d.db, [event.model_dump() for event in body.entries])
        return UsageBatchResponse(recorded=written, enabled=True, unknown=sorted(set(unknown)))

    @app.get("/api/usage/report", response_model=UsageReportResponse)
    def read_usage(days: float = Query(30, gt=0, le=3650)) -> UsageReportResponse:
        if d.db is None:
            raise HTTPException(503, "usage store is not running")
        return UsageReportResponse(**usage.report(d.db, days))
