"""Selection actions for the editor."""

from fastapi import FastAPI, HTTPException

from ..services.files import Refused
from ..services.quick import (
    QuickActionRequest, QuickActionResponse, QuickFailed, QuickUnavailable, SelectionChanged,
)
from .deps import Deps


def register(app: FastAPI, d: Deps) -> None:
    @app.post("/api/quick/action", response_model=QuickActionResponse)
    async def quick_action(body: QuickActionRequest) -> QuickActionResponse:
        try:
            return await d.quick.action(body)
        except (QuickUnavailable, SelectionChanged, Refused) as exc:
            raise HTTPException(409, str(exc)) from exc
        except QuickFailed as exc:
            raise HTTPException(502, str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(404, "no such file") from exc
        except ValueError as exc:
            raise HTTPException(400, "path escapes the project") from exc
