"""The terminals: your shells, in the paper repository."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ValidationError

from ..config import child_env
from ..services.terminal import TerminalInfo, TooManyShells
from .deps import Deps

#: The close code for a handshake that is refused: a policy violation.
REFUSED = 1008


class TerminalsResponse(BaseModel):
    terminals: list[TerminalInfo]


class TerminalCommand(BaseModel):
    end: bool = False
    resize: tuple[int, int] | None = None


def register(app: FastAPI, deps: Deps) -> None:
    @app.get("/api/terminals", response_model=TerminalsResponse)
    def terminals() -> TerminalsResponse:
        """The shells that are running, so a page that has just loaded can
        show the ones you left."""
        return TerminalsResponse(terminals=deps.terminals.listing())

    @app.websocket("/api/terminal")
    async def terminal(
        ws: WebSocket, id: str = "", cols: int = 80, rows: int = 24
    ) -> None:
        """Attach to the shell called `id`, starting it if there is none.

        Keystrokes arrive as binary frames and output leaves as binary
        frames. A text frame is a message about the terminal itself:
        `{"resize": [cols, rows]}` or `{"end": true}` from the page, and
        `{"ended": true}` to it when the shell has gone. Closing the socket
        only stops watching: the shell runs on.
        """
        protocol = getattr(ws.state, "terminal_protocol", None)
        if not protocol:
            # Closing before accepting answers the handshake with 403.
            await ws.close(code=REFUSED)
            return
        name = id or uuid.uuid4().hex[:12]
        shell = deps.terminals.get(name)
        if shell is None:
            try:
                cwd = deps.cfg.paths.paper_repo
                shell = deps.terminals.open(name, cwd, child_env(), cols, rows)
            except (ValueError, TooManyShells):
                await ws.close(code=REFUSED)
                return
        await ws.accept(subprotocol=protocol)
        feed = shell.attach()
        shell.fit(cols, rows)

        async def show() -> None:
            # Either may find the pane already closed, which ends this quietly.
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                while True:
                    chunk = await feed.get()
                    if not chunk:
                        break
                    await ws.send_bytes(chunk)
                # The shell exited: `exit`, Ctrl-D, closed, or killed. Said in
                # words, so the page can tell it from a connection that dropped.
                await ws.send_text(json.dumps({"ended": True}))
                await ws.close()

        showing = asyncio.create_task(show())
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                data, text = message.get("bytes"), message.get("text")
                if isinstance(data, bytes):
                    shell.write(data)
                elif isinstance(text, str) and text:
                    with contextlib.suppress(ValidationError):
                        command = TerminalCommand.model_validate_json(text)
                        if command.end:
                            await deps.terminals.end(name)
                        elif command.resize is not None:
                            shell.resize(*command.resize)
        except (RuntimeError, WebSocketDisconnect):
            # A receive after the shell's exit closed the socket from this end.
            pass
        finally:
            shell.detach(feed)
            showing.cancel()
