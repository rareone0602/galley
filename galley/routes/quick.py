"""A small ask about a selection, answered in the editor. See `services.quick`."""

from __future__ import annotations

import json

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from ..services.agent import provider_problem
from ..services.quick import Passage
from .deps import Deps

#: Larger than this and it is not a small ask: a chat reads the file itself.
LARGEST_PASSAGE = 12000


def register(app: FastAPI, d: Deps) -> None:
    def refuse_if_unavailable() -> None:
        problem = provider_problem(d.cfg, "claude")
        if problem:
            raise HTTPException(409, problem)

    @app.post("/api/quick/warm")
    async def warm() -> dict:
        """The ask box has opened: have a CLI started by the time it is sent."""
        refuse_if_unavailable()
        d.quick.warm()
        return {"ok": True}

    @app.post("/api/quick")
    async def ask(body: dict = Body(...)) -> StreamingResponse:
        """The answer as an event stream: `{"text"}` pieces, then `{"done"}`
        or `{"error"}`. An event stream, so nothing between here and the
        editor holds a piece back to compress it."""
        refuse_if_unavailable()
        instruction = str(body.get("instruction") or "").strip()
        if not instruction:
            raise HTTPException(400, "say what to do with the passage")
        thread = str(body.get("thread") or "") or None
        raw = body.get("passage")
        passage = None
        if isinstance(raw, dict) and str(raw.get("text") or "").strip():
            text = str(raw["text"])
            if len(text) > LARGEST_PASSAGE:
                raise HTTPException(413, "that is too much for a suggestion; start a chat about it")
            passage = Passage(
                path=str(raw.get("path") or "the file"),
                text=text,
                before=str(raw.get("before") or ""),
                after=str(raw.get("after") or ""),
            )
        if passage is None and thread is None:
            raise HTTPException(400, "select a passage to ask about")

        async def events():
            took = None
            async for piece in d.quick.ask(instruction, passage, thread):
                took = piece.get("seconds", took)
                yield f"data: {json.dumps(piece)}\n\n"
            d.note("quick.ask", {"seconds": took, "follow_up": thread is not None, "chars": len(passage.text) if passage else 0})

        return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.post("/api/quick/{thread}/close")
    async def close(thread: str) -> dict:
        d.quick.close(thread)
        return {"ok": True}
