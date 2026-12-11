"""Who Galley answers to: a browser on this machine, and nothing else.

Galley listens on loopback, or on a Unix socket behind a hub that does. That
keeps other machines out, but not other web pages: a page from anywhere, open
in your browser, can send requests to 127.0.0.1. The browser's same-origin
rule stops it reading most answers, with two holes, and each has a check here.

A WebSocket is not covered by that rule at all, so `local_origin` requires
the page that opens one to have been served on loopback itself.

A hostile name that resolves to 127.0.0.1 makes its own page same-origin with
Galley, as far as the browser can tell. The request still carries the name it
was sent to, so `LoopbackOnly` refuses any name but this machine's own.
"""

from __future__ import annotations

from collections.abc import Mapping
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

#: The names a browser on this machine, or at the near end of an SSH tunnel,
#: calls Galley by.
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


def _name(host: str) -> str:
    return urlsplit("//" + host).hostname or ""


def local_origin(headers: Mapping[str, str]) -> bool:
    """Whether a WebSocket handshake came from a page Galley served on loopback.

    The page's origin must itself be loopback, and so must the name the
    request was sent to. A request with no Origin is not from a browser page
    and is refused too.
    """
    origin = urlsplit(headers.get("origin") or "")
    host = _name(headers.get("host") or "")
    return origin.scheme in ("http", "https") and (origin.hostname or "") in LOOPBACK and host in LOOPBACK


class LoopbackOnly:
    """Refuse a request that was sent to any name but this machine's own."""

    def __init__(self, app: ASGIApp, also: frozenset[str] = frozenset()) -> None:
        self.app = app
        self.names = LOOPBACK | also

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            sent_to = next((v for k, v in scope["headers"] if k == b"host"), b"").decode("latin-1")
            if _name(sent_to) not in self.names:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = (
                    b"Galley answers only when it is called 127.0.0.1 or localhost. "
                    b"From another computer, reach it through SSH: see `galley connect`.\n"
                )
                await send({"type": "http.response.start", "status": 403, "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
