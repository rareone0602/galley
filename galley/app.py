"""The Galley backend.

One job: let Claude propose a patch on its own branch, and let you accept it a
sentence at a time. Everything downstream of that — committing, pushing to
Overleaf, compiling — is yours, and the routes for it are here because they are
the things you do while reviewing, not because an agent touches them.

This module is the composer. The routes themselves live in `galley/routes/`,
one module per area of the screen; everything they share is on `Deps`.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from .bus import EventBus
from .config import Config, load
from .db import Database
from .loopback import LOOPBACK, LoopbackOnly
from .routes import Deps, register_all
from .services import worktree
from .services.agent import AgentService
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

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        hashed = path.startswith("assets/") and response.status_code == 200
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if hashed else "no-cache"
        return response


class Compress:
    """gzip for what compresses: the UI's two megabytes of script, a diff, a
    file's text. Event streams are left alone by the middleware itself."""

    def __init__(self, app) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and not scope["path"].startswith(ALREADY_COMPRESSED):
            await self.gzip(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or load()
    db = Database(cfg.db_path)
    bus = EventBus()
    agents = AgentService(cfg, db, bus)
    work = WorkTable()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        worktree.ensure_ignored(cfg.paths.paper_repo)
        _retire_vanished_sessions(db)
        try:
            yield
        finally:
            await work.shutdown()
            await agents.shutdown()
            await deps.quick.shutdown()
            await deps.terminals.shutdown()
            db.close()

    app = FastAPI(title="Galley", version="0.1.0", lifespan=lifespan)
    app.state.cfg, app.state.db, app.state.bus = cfg, db, bus
    app.state.agents, app.state.work = agents, work

    deps = Deps(cfg=cfg, db=db, bus=bus, agents=agents, work=work)
    app.state.deps = deps
    register_all(app, deps)
    app.add_middleware(Compress)
    # Bound to every address, Galley was opened to the network on purpose and
    # goes by whatever name the network gives it. Otherwise it answers to this
    # machine's own names, and to the one address it was told to listen on.
    if cfg.server.bind not in ("0.0.0.0", "::"):
        app.add_middleware(LoopbackOnly, also=frozenset({cfg.server.bind}) - LOOPBACK)

    # The UI is mounted last: it claims "/", which would otherwise shadow the
    # API routes registered above it.
    if UI_DIST.is_dir():
        app.mount("/", Assets(directory=UI_DIST, html=True), name="ui")
    else:

        @app.get("/", response_class=HTMLResponse)
        def no_ui() -> str:
            return (
                "<h1>Galley backend is up</h1>"
                "<p>The UI has not been built. Run <code>npm install &amp;&amp; "
                "npm run build</code> in <code>ui/</code>.</p>"
                "<p>The API is under <code>/api</code>.</p>"
            )

    return app


def _retire_vanished_sessions(db: Database) -> None:
    """A session whose checkout is gone cannot be used; stop listing it.

    Worktrees outlive the process, but not always: one removed by hand, or by a
    crash between creating it and starting the agent, leaves a row pointing at
    nothing. Clicking it would only produce an error.
    """
    for row in db.list_sessions():
        if row["status"] != "removed" and not Path(row["worktree_path"]).is_dir():
            db.update_session(
                row["id"], status="removed", error="worktree no longer exists"
            )
        elif row["status"] == "running":
            # Nothing is running in a process that has just started. A row
            # still saying so was left by a quit that skipped the shutdown —
            # the second Ctrl-C, a crash — and it counted against
            # max_concurrent_sessions forever, so enough of them refused every
            # new session with a cap nobody was using.
            db.update_session(row["id"], status="stopped")
