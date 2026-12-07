"""The terminal pane: your shell, in the repository or in a chat's checkout."""

from __future__ import annotations

import asyncio
import contextlib
import json

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from ..config import child_env
from ..services.terminal import Shell, local_origin
from .deps import Deps

#: The close code for a handshake that is refused: a policy violation.
REFUSED = 1008


def register(app: FastAPI, deps: Deps) -> None:
    @app.websocket("/api/terminal")
    async def terminal(ws: WebSocket, session_id: str = "", cols: int = 80, rows: int = 24) -> None:
        """Keystrokes arrive as binary frames and output leaves as binary
        frames. A text frame is a message about the terminal itself:
        `{"resize": [cols, rows]}`."""
        if not local_origin(ws.headers):
            # Closing before accepting answers the handshake with 403.
            await ws.close(code=REFUSED)
            return
        try:
            cwd = deps.repo_for(session_id or None)
        except HTTPException:
            await ws.close(code=REFUSED)
            return
        await ws.accept()
        shell = Shell(cwd, child_env(), cols, rows)

        async def show() -> None:
            # Either may find the pane already closed, which ends this quietly.
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                async for chunk in shell.output():
                    await ws.send_bytes(chunk)
                # The shell exited: `exit`, Ctrl-D, or it was killed.
                await ws.close()

        showing = asyncio.create_task(show())
        try:
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes") is not None:
                    shell.write(message["bytes"])
                elif message.get("text"):
                    with contextlib.suppress(ValueError, TypeError, KeyError):
                        cols, rows = json.loads(message["text"])["resize"]
                        shell.resize(cols, rows)
        except (RuntimeError, WebSocketDisconnect):
            # A receive after the shell's exit closed the socket from this end.
            pass
        finally:
            showing.cancel()
            await shell.close()
