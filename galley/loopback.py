"""Browser boundaries shared by the hub and each standalone Galley.

SSH forwards the browser's Host unchanged, including the local tunnel port.
Vite rewrites Host to its configured backend, so only that specific pairing
needs an exception. A different loopback port is a different application.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Mapping
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
_DEV_ORIGINS = {"http://localhost:5173", "http://127.0.0.1:5173", "http://[::1]:5173"}
_CSRF_PATH = re.compile(r"(?:/p/[^/]+)?/api/csrf")
_TERMINAL_PATH = re.compile(r"(?:/p/[^/]+)?/api/terminal")
TICKET_LIFETIME = 30
MAX_TICKETS = 1024
CSRF_HEADER = "X-Galley-CSRF"


def _name(host: str) -> str:
    if not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?", host):
        return ""
    try:
        address = urlsplit("//" + host)
        if address.port == 0:
            return ""
        return address.hostname or ""
    except ValueError:
        return ""


def _trusted(origin: str, scheme: str, host: str, dev_mode: bool = False) -> bool:
    return origin == f"{scheme}://{host}" or (
        dev_mode and scheme == "http" and host == "127.0.0.1:8124" and origin in _DEV_ORIGINS
    )


def local_origin(headers: Mapping[str, str]) -> bool:
    """The middleware additionally checks the transport scheme at the edge."""
    host = headers.get("host", "").lower()
    origin = headers.get("origin", "")
    return _name(host) in LOOPBACK and any(_trusted(origin, scheme, host) for scheme in ("http", "https"))


class LoopbackOnly:
    """Reject rebound hosts and check browser mutations before consuming a body."""

    def __init__(self, app: ASGIApp, also: frozenset[str] = frozenset(), dev_mode: bool = False) -> None:
        self.app = app
        self.names = LOOPBACK | also
        self.secret = secrets.token_bytes(32)
        self.dev_mode = dev_mode
        self.tickets: OrderedDict[str, tuple[float, str, str, str]] = OrderedDict()

    def _token(self, host: str, session: str) -> str:
        return hmac.digest(self.secret, f"{host}/{session}".encode(), "sha256").hex()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        scheme = "https" if scope["scheme"] in ("https", "wss") else "http"
        origin = headers.get("origin")
        allowed = (
            len(headers.getlist("host")) == 1 and _name(host) in self.names
            and len(headers.getlist("origin")) <= 1
            and (origin is None or _trusted(origin, scheme, host, self.dev_mode))
        )
        # Cookies are shared between ports. Isolate sessions by authority.
        cookie = "galley_session_" + hashlib.sha256(host.encode()).hexdigest()[:12]
        session = HTTPConnection(scope).cookies.get(cookie, "")
        if scope["type"] == "websocket":
            # Use a subprotocol to keep credentials out of request URLs and logs.
            protocols = scope.get("subprotocols", [])
            if (not allowed or not origin or _name(host) not in LOOPBACK or not session
                    or len(protocols) != 1 or not _TERMINAL_PATH.fullmatch(scope["path"])):
                await send({"type": "websocket.close", "code": 1008})
                return
            ticket = self.tickets.pop(protocols[0], None)
            if (ticket is None or ticket[0] <= time.monotonic()
                    or ticket[1:] != (self._token(host, session), origin, scope["path"])):
                await send({"type": "websocket.close", "code": 1008})
                return
            scope.setdefault("state", {})["terminal_protocol"] = protocols[0]
            await self.app(scope, receive, send)
            return

        # Also protect links that can start a stopped project. Bookmarks have
        # Sec-Fetch-Site: none. The Vite proxy preserves same-origin metadata.
        if not allowed or headers.get("sec-fetch-site") in ("cross-site", "same-site"):
            await JSONResponse({"detail": "Untrusted host or origin"}, 403)(scope, receive, send)
            return

        browser = (
            origin is not None or "referer" in headers or "cookie" in headers
            or any(key.startswith("sec-fetch-") for key in headers)
            or headers.get("user-agent", "").startswith("Mozilla/")
            or CSRF_HEADER in headers
        )
        if scope["path"] == "/hub/go" and browser:
            if headers.get("sec-fetch-site") != "same-origin":
                await JSONResponse({"detail": "Open the project from the hub"}, 403)(scope, receive, send)
                return
            scope.setdefault("state", {})["browser_navigation"] = True

        if scope["method"] == "GET" and _CSRF_PATH.fullmatch(scope["path"]):
            if not re.fullmatch("[0-9a-f]{64}", session):
                session = secrets.token_hex(32)
            response = JSONResponse({"token": self._token(host, session)}, headers={"Cache-Control": "no-store"})
            response.set_cookie(cookie, session, httponly=True, samesite="strict", secure=scheme == "https")
            await response(scope, receive, send)
            return

        if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            # Headerless CLI callers and the hub's private Unix-socket hop do
            # not carry ambient browser authority. A missing Origin alone is
            # never enough to exempt a request with browser metadata.
            supplied = headers.get(CSRF_HEADER, "")
            terminal = scope["path"].removesuffix("/ticket")
            mint = (scope["method"] == "POST" and terminal != scope["path"]
                    and _TERMINAL_PATH.fullmatch(terminal) is not None)
            if (browser or mint) and not (
                origin and session and len(headers.getlist(CSRF_HEADER)) == 1
                and hmac.compare_digest(supplied.encode(), self._token(host, session).encode())
            ):
                response = JSONResponse(
                    {"detail": "Missing or invalid CSRF token"}, 403, headers={CSRF_HEADER: "required"},
                )
                await response(scope, receive, send)
                return
            if mint and origin:
                now = time.monotonic()
                while self.tickets and (
                    len(self.tickets) >= MAX_TICKETS or next(iter(self.tickets.values()))[0] <= now
                ):
                    self.tickets.popitem(last=False)
                key = "galley.terminal." + secrets.token_hex(32)
                self.tickets[key] = (now + TICKET_LIFETIME, self._token(host, session), origin, terminal)
                await JSONResponse({"ticket": key}, headers={"Cache-Control": "no-store"})(scope, receive, send)
                return
        await self.app(scope, receive, send)
