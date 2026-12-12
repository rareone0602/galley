"""Compose the Galley paper workbench and serve its built UI."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.responses import Response

from .config import Config, checked_main_tex, load
from .db import Database
from .loopback import LOOPBACK, LoopbackOnly
from .routes import Deps, register_all
from .services import worktree
from .services.evidence import EvidenceLedger, RegistryFetcher
from .services.quick import ActionRunner, Quick
from .services.work import WorkTable

UI_DIST = Path(__file__).resolve().parent.parent / "ui" / "dist"

#: Answers that are compressed already, and large: gzip would spend time on
#: them and save nothing.
ALREADY_COMPRESSED = ("/api/pdf", "/api/blob")


class Assets(StaticFiles):
    """The built UI, cached the way its file names allow.

    Vite puts a hash of each file's contents in its name, so a file under
    `assets/` never changes and the browser need never ask about it again.
    Without this it asks about every one on every load, which over a slow
    link is a round trip a file before the page appears. The page itself has
    no hash and is always asked about.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        if scope["path"].startswith("/api/"):
            raise HTTPException(404, "Not Found")
        response = await super().get_response(path, scope)
        hashed = path.startswith("assets/") and response.status_code == 200
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if hashed else "no-cache"
        return response


class Compress:
    """gzip for what compresses: the UI's two megabytes of script, a diff, a
    file's text. Event streams are left alone by the middleware itself."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not scope["path"].startswith(ALREADY_COMPRESSED):
            await self.gzip(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def create_dev_app() -> FastAPI:
    """The explicit --reload entry point used by dev.sh and its Vite proxy."""
    return create_app(dev_mode=True)


def create_app(
    cfg: Config | None = None,
    *,
    action_runner: ActionRunner | None = None,
    registry_fetcher: RegistryFetcher | None = None,
    dev_mode: bool = False,
) -> FastAPI:
    cfg = cfg or load(create_state=False)
    checked_main_tex(cfg.paths.paper_repo, cfg.paper.main_tex)
    deps = Deps(
        cfg=cfg,
        work=WorkTable(),
        quick=Quick(cfg, action_runner),
        evidence=EvidenceLedger(cfg.paths.paper_repo, registry_fetcher),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        worktree.ensure_ignored(cfg.paths.paper_repo)
        db = Database(cfg.db_path)
        deps.db = db
        app.state.db = db
        try:
            yield
        finally:
            await deps.work.shutdown()
            await deps.terminals.shutdown()
            db.close()
            deps.db = None

    app = FastAPI(title="Galley", version="0.1.0", lifespan=lifespan)
    app.state.cfg, app.state.work, app.state.deps = cfg, deps.work, deps
    register_all(app, deps)
    app.add_middleware(Compress)
    # A wildcard bind does not make an arbitrary Host trustworthy.
    app.add_middleware(LoopbackOnly, also=frozenset({cfg.server.bind}) - LOOPBACK, dev_mode=dev_mode)

    # The UI is mounted last: it claims "/", which would otherwise shadow the
    # API routes registered above it.
    if UI_DIST.is_dir():
        app.mount("/", Assets(directory=UI_DIST, html=True), name="ui")
    else:

        @app.get("/", response_class=HTMLResponse, response_model=None)
        def no_ui() -> str:
            return (
                "<h1>Galley backend is up</h1>"
                "<p>The UI has not been built. Run <code>npm install &amp;&amp; "
                "npm run build</code> in <code>ui/</code>.</p>"
                "<p>The API is under <code>/api</code>.</p>"
            )

    return app
