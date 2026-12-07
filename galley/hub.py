"""The hub: one page that lists every git repository on this machine and opens
any of them in its own Galley.

A Galley serves one repository. The hub does not change that; it starts one
Galley per repository on demand and serves each of them under its own address,
`/p/<slug>/`, so one address reaches everything: the list, every repository,
every terminal. A repository without a `galley.local.toml` gets a generated
config under the hub's data directory, so opening one never writes into it.

Each Galley listens on a Unix socket in a directory only you can enter, never
on a port. A port on loopback is open to every account on the machine, which
on a shared server means your shell is too. The hub itself listens on loopback
for a browser on this machine, or on a socket of its own (`--socket`) for a
browser at the far end of an SSH tunnel: `galley connect <host>`.

Anyone who can reach the hub can start an agent, and a shell, in any
repository it lists.
"""

from __future__ import annotations

import contextlib
import getpass
import hashlib
import html
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import anyio
import httpx
from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse

from .config import BILLING_ENV_VARS, CONFIG_NAME
from .services.terminal import local_origin

#: Where the hub keeps generated configs, project state, logs and the registry.
HOME_ENV_VAR = "GALLEY_HUB_HOME"

#: What the hub's own socket is called, in the runtime directory.
HUB_SOCKET = "hub.sock"

#: Headers that describe one connection, not the message, and so are not
#: passed through the hub.
HOP_BY_HOP = frozenset(
    {
        "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
        "te", "trailers", "transfer-encoding", "upgrade", "host",
    }
)

#: Directory names never searched for repositories: caches, dependencies, and
#: the places a toolchain unpacks other people's repositories.
SKIPPED = frozenset(
    {
        "node_modules", "site-packages", "__pycache__", "venv", "env", "snap",
        "go", "target", "build", "dist", "Trash", "miniconda3", "anaconda3",
    }
)

#: How deep below each root the scan looks for a `.git`.
SCAN_DEPTH = 5

#: How long a scan is reused before the next page load scans again.
SCAN_TTL_SECONDS = 300

#: How long a starting project is given to answer before it counts as failed.
START_TIMEOUT_SECONDS = 30


def home() -> Path:
    """The hub's data directory."""
    named = os.environ.get(HOME_ENV_VAR)
    if named:
        return Path(named).expanduser()
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "galley"


def runtime_dir(data: Path | None = None) -> Path:
    """Where the sockets live: a directory only you can enter.

    The directory's mode is the whole protection, since a socket file itself
    is connectable by anyone who can reach it. The data directory is tried
    first because it outlives a logout; a home directory on a filesystem that
    cannot hold a socket falls back to the session's runtime directory.
    """
    places = [(data or home()) / "run"]
    if os.environ.get("XDG_RUNTIME_DIR"):
        places.append(Path(os.environ["XDG_RUNTIME_DIR"]) / "galley")
    for place in places:
        try:
            place.mkdir(parents=True, exist_ok=True)
            os.chmod(place, 0o700)
            probe = place / f".probe-{os.getpid()}"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.bind(str(probe))
            probe.unlink()
            return place
        except OSError:
            continue
    raise RuntimeError(f"no directory can hold a socket; tried {', '.join(map(str, places))}")


@dataclass
class Project:
    """One repository the hub has opened at least once."""

    repo: Path
    socket: Path
    config: Path
    pid: int | None = None

    @property
    def slug(self) -> str:
        return slug_for(self.repo)

    @property
    def url(self) -> str:
        """Where the hub serves it. Relative, so it holds through a tunnel."""
        return f"/p/{self.slug}/"

    def as_dict(self) -> dict:
        return {"repo": str(self.repo), "socket": str(self.socket), "config": str(self.config), "pid": self.pid}


def slug_for(repo: Path) -> str:
    """A directory name for a repository: its name, plus a hash of its path."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", repo.name).strip("-") or "repo"
    return f"{name}-{hashlib.sha1(str(repo).encode()).hexdigest()[:8]}"


def is_repo(path: Path) -> bool:
    """A working tree's top level: `.git` is a directory, or a file for a worktree."""
    return (path / ".git").exists()


def scan(roots: list[Path], depth: int = SCAN_DEPTH) -> list[Path]:
    """Every repository under `roots`, without descending into repositories.

    Hidden directories are skipped, which also skips Galley's own `.worktrees`
    and the session checkouts in them.
    """
    found: list[Path] = []

    def walk(directory: Path, left: int) -> None:
        if is_repo(directory):
            found.append(directory)
            return
        if left == 0:
            return
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith(".") or entry.name in SKIPPED:
                continue
            with contextlib.suppress(OSError):
                if entry.is_dir(follow_symlinks=False):
                    walk(Path(entry.path), left - 1)

    for root in roots:
        if root.is_dir():
            walk(root.resolve(), depth)
    return sorted(set(found), key=lambda p: str(p).lower())


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=20
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def main_tex(repo: Path) -> str:
    """The file LaTeX compiles: `main.tex`, else a top-level file with a `\\documentclass`.

    When neither exists, "main.tex" is still returned; Galley then reports that
    the project builds no PDF and turns the LaTeX half off.
    """
    if (repo / "main.tex").is_file():
        return "main.tex"
    for candidate in sorted(repo.glob("*.tex")):
        with contextlib.suppress(OSError):
            if "\\documentclass" in candidate.read_text(encoding="utf-8", errors="replace")[:20000]:
                return candidate.name
    return "main.tex"


def generated_config(repo: Path, directory: Path) -> str:
    """A config for a repository that has none of its own."""
    branch = _git(repo, "symbolic-ref", "--short", "HEAD") or "main"
    remotes = _git(repo, "remote").split()
    remote = "origin" if "origin" in remotes else (remotes[0] if remotes else "origin")
    return (
        "# Written by `galley hub` for a repository with no galley.local.toml.\n"
        "# Edit it freely: the hub never overwrites it. See galley.example.toml.\n\n"
        "[paths]\n"
        f"paper_repo = {json.dumps(str(repo))}\n"
        f"state_dir = {json.dumps(str(directory / 'state'))}\n\n"
        "[paper]\n"
        f"main_branch = {json.dumps(branch)}\n"
        f"publish_remote = {json.dumps(remote)}\n"
        f"publish_branch = {json.dumps(branch)}\n"
        f"main_tex = {json.dumps(main_tex(repo))}\n"
    )


class _OverSocket(http.client.HTTPConnection):
    """One HTTP exchange over a Unix socket."""

    def __init__(self, path: Path, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = str(path)

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def answers(sock: Path, route: str = "/api/config") -> bool:
    """Whether a Galley, or with `/hub/repos` a hub, is serving on this socket."""
    conn = _OverSocket(sock, 1.0)
    try:
        conn.request("GET", route)
        return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Hub:
    """The registry of projects, and the processes serving them."""

    def __init__(self, roots: list[Path], data: Path | None = None) -> None:
        self.roots = roots
        self.data = data or home()
        self.data.mkdir(parents=True, exist_ok=True)
        self.run = runtime_dir(self.data)
        self._lock = threading.Lock()
        self._scanned: tuple[float, list[Path]] = (0.0, [])
        self.projects: dict[str, Project] = self._load()

    # -- the registry ------------------------------------------------------

    @property
    def _registry(self) -> Path:
        return self.data / "projects.json"

    def _load(self) -> dict[str, Project]:
        try:
            raw = json.loads(self._registry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out = {}
        for item in raw:
            repo = Path(item["repo"])
            # A registry written when each project had a port has no socket.
            sock = Path(item["socket"]) if item.get("socket") else self._socket_for(repo)
            project = Project(repo, sock, Path(item["config"]), item.get("pid"))
            out[str(project.repo)] = project
        return out

    def _socket_for(self, repo: Path) -> Path:
        # Short on purpose: a socket's path may not pass 107 bytes.
        return self.run / f"{hashlib.sha1(str(repo).encode()).hexdigest()[:12]}.sock"

    def by_slug(self, slug: str) -> Project | None:
        with self._lock:
            return next((p for p in self.projects.values() if p.slug == slug), None)

    def _save(self) -> None:
        body = json.dumps([p.as_dict() for p in self.projects.values()], indent=2)
        self._registry.write_text(body + "\n", encoding="utf-8")

    # -- what is on this machine ------------------------------------------

    def repos(self, rescan: bool = False) -> list[dict]:
        """Every repository under the roots, plus any opened from elsewhere."""
        at, cached = self._scanned
        if rescan or time.time() - at > SCAN_TTL_SECONDS:
            cached = scan(self.roots)
            self._scanned = (time.time(), cached)
        paths = {str(p): p for p in cached}
        for key, project in self.projects.items():
            paths.setdefault(key, project.repo)
        out = []
        for key in sorted(paths, key=str.lower):
            project = self.projects.get(key)
            running = bool(project and answers(project.socket))
            out.append(
                {
                    "repo": key,
                    "name": Path(key).name,
                    "opened": project is not None,
                    "running": running,
                    "url": project.url if project and running else None,
                    "own_config": (Path(key) / CONFIG_NAME).is_file(),
                }
            )
        return out

    # -- opening and stopping ---------------------------------------------

    def _project(self, repo: Path) -> Project:
        """The registry entry for a repository, made on first use."""
        key = str(repo)
        if key in self.projects:
            return self.projects[key]
        directory = self.data / "projects" / slug_for(repo)
        directory.mkdir(parents=True, exist_ok=True)
        own = repo / CONFIG_NAME
        config = own if own.is_file() else directory / "galley.toml"
        if config != own and not config.exists():
            config.write_text(generated_config(repo, directory), encoding="utf-8")
        project = Project(repo, self._socket_for(repo), config)
        self.projects[key] = project
        self._save()
        return project

    def open(self, path: str) -> Project:
        """Start the repository's Galley if it is not running, and return it."""
        repo = Path(path).expanduser().resolve()
        if not repo.is_dir():
            raise ValueError(f"{repo} is not a directory")
        if not is_repo(repo):
            raise ValueError(f"{repo} is not the top of a git repository")
        with self._lock:
            project = self._project(repo)
            if answers(project.socket):
                return project
            log = self.data / "projects" / slug_for(repo) / "galley.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            for var in BILLING_ENV_VARS:
                env.pop(var, None)
            # The toolbar's way back to the list. Relative, like `Project.url`.
            env["GALLEY_HUB_URL"] = "/"
            with open(log, "ab") as out:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "galley", "--config", str(project.config),
                     "--uds", str(project.socket)],
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=env,
                    start_new_session=True,
                )
            project.pid = proc.pid
            self._save()
            deadline = time.time() + START_TIMEOUT_SECONDS
            while time.time() < deadline:
                if answers(project.socket):
                    return project
                if proc.poll() is not None:
                    break
                time.sleep(0.2)
            tail = log.read_text(encoding="utf-8", errors="replace")[-1500:].strip()
            with contextlib.suppress(Exception):
                self._kill(project)
            raise RuntimeError(f"Galley for {repo.name} did not start.\n{tail}")

    def stop(self, path: str) -> None:
        repo = Path(path).expanduser().resolve()
        with self._lock:
            project = self.projects.get(str(repo))
            if project is not None:
                self._kill(project)
                self._save()

    def _kill(self, project: Project) -> None:
        if _alive(project.pid):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(project.pid, signal.SIGTERM)
            for _ in range(50):
                if not _alive(project.pid):
                    break
                time.sleep(0.1)
            else:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(project.pid, signal.SIGKILL)
        project.pid = None

    def shutdown(self) -> None:
        for project in self.projects.values():
            with contextlib.suppress(Exception):
                self._kill(project)
        self._save()


def create_app(hub: Hub) -> FastAPI:
    app = FastAPI(title="Galley hub")

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return PAGE

    @app.get("/hub/repos")
    def repos(rescan: bool = False) -> dict:
        return {
            "roots": [str(r) for r in hub.roots],
            "repos": hub.repos(rescan),
            # Which machine this is: with a tunnel open to two of them, the
            # two lists are otherwise the same page.
            "where": f"{getpass.getuser()}@{socket.gethostname()}",
        }

    # Sync routes run in a worker thread, so a slow start does not block the
    # page from listing.
    @app.post("/hub/open")
    def open_repo(body: dict = Body(...)) -> dict:
        path = str(body.get("path") or "").strip()
        if not path:
            raise HTTPException(400, "name a repository to open")
        try:
            project = hub.open(path)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(500, str(exc)) from exc
        return {"url": project.url, "config": str(project.config)}

    @app.get("/hub/go")
    def go(path: str = "") -> Response:
        """Start a repository's Galley and send the browser to it.

        A plain link, so that opening needs no popup and a middle click gives
        a new tab. A failure comes back as a page that says why.
        """
        try:
            project = hub.open(path.strip())
        except (ValueError, RuntimeError) as exc:
            return HTMLResponse(_failure(path, str(exc)), status_code=400 if isinstance(exc, ValueError) else 500)
        return RedirectResponse(project.url, status_code=303)

    @app.post("/hub/stop")
    def stop_repo(body: dict = Body(...)) -> dict:
        hub.stop(str(body.get("path") or ""))
        return {"ok": True}

    # -- every project, under one address -----------------------------------

    clients: dict[str, httpx.AsyncClient] = {}

    def client_for(project: Project) -> httpx.AsyncClient:
        """One pool of connections to a project's socket, kept between requests."""
        key = str(project.socket)
        if key not in clients:
            clients[key] = httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=key),
                base_url="http://localhost",
                # The session log is one response that never ends, and a build
                # answers when it is done: nothing here may time out but the
                # connection itself.
                timeout=httpx.Timeout(None, connect=5.0),
                limits=httpx.Limits(max_connections=None, max_keepalive_connections=32),
            )
        return clients[key]

    async def started(slug: str) -> Project:
        """The project, running. A bookmark to one that was stopped starts it."""
        project = hub.by_slug(slug)
        if project is None:
            raise HTTPException(404, f"no project is open as {slug}")
        try:
            return await run_in_threadpool(hub.open, str(project.repo))
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get("/p/{slug}")
    def to_the_directory(slug: str) -> Response:
        # The UI's addresses are relative to the page's directory.
        return RedirectResponse(f"/p/{slug}/", status_code=308)

    @app.api_route(
        "/p/{slug}/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    )
    async def through(slug: str, path: str, request: Request) -> Response:
        project = hub.by_slug(slug)
        if project is None:
            return HTMLResponse(_failure(slug, "the hub has not opened a project by that name"), status_code=404)
        headers = [(k, v) for k, v in request.headers.raw if k.decode("latin-1").lower() not in HOP_BY_HOP]
        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers

        async def send() -> httpx.Response:
            upstream = client_for(project).build_request(
                request.method,
                httpx.URL(path="/" + path, query=request.url.query.encode()),
                headers=headers,
                content=request.stream() if has_body else None,
            )
            return await client_for(project).send(upstream, stream=True)

        try:
            answer = await send()
        except httpx.TransportError:
            if has_body:
                # The body has been read once and cannot be sent again.
                return Response("the project stopped; reload the page", status_code=502)
            try:
                project = await started(slug)
                answer = await send()
            except (HTTPException, httpx.TransportError) as exc:
                reason = exc.detail if isinstance(exc, HTTPException) else "the project did not answer"
                return HTMLResponse(_failure(str(project.repo), str(reason)), status_code=502)

        async def body():
            try:
                # Raw: what the project compressed stays compressed, and
                # nothing is held back waiting to fill a buffer.
                async for chunk in answer.aiter_raw():
                    yield chunk
            finally:
                # A closed tab cancels this generator; the connection to the
                # project still has to be given back.
                with anyio.CancelScope(shield=True):
                    await answer.aclose()

        passed = [(k, v) for k, v in answer.headers.raw if k.decode("latin-1").lower() not in HOP_BY_HOP]
        response = StreamingResponse(body(), status_code=answer.status_code)
        response.raw_headers = passed
        return response

    @app.websocket("/p/{slug}/{path:path}")
    async def through_socket(ws: WebSocket, slug: str, path: str) -> None:
        """A project's WebSocket: today, its terminal."""
        from websockets.asyncio.client import unix_connect
        from websockets.exceptions import ConnectionClosed

        if not local_origin(ws.headers):
            await ws.close(code=1008)
            return
        try:
            project = await started(slug)
        except HTTPException:
            await ws.close(code=1008)
            return
        query = ws.url.query
        try:
            upstream = await unix_connect(
                str(project.socket),
                f"ws://localhost/{path}" + (f"?{query}" if query else ""),
                # This end checked the page's origin; the project checks ours.
                origin="http://localhost",
                compression=None,
                max_size=None,
            )
        except Exception:  # noqa: BLE001 - any refusal ends the same way
            await ws.close(code=1011)
            return
        await ws.accept()

        async def down() -> None:
            with contextlib.suppress(ConnectionClosed, RuntimeError, WebSocketDisconnect):
                async for message in upstream:
                    if isinstance(message, bytes):
                        await ws.send_bytes(message)
                    else:
                        await ws.send_text(message)

        async def up() -> None:
            with contextlib.suppress(ConnectionClosed, RuntimeError, WebSocketDisconnect):
                while True:
                    message = await ws.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    if message.get("bytes") is not None:
                        await upstream.send(message["bytes"])
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

        async with anyio.create_task_group() as both:

            async def until_done(pump) -> None:
                await pump()
                both.cancel_scope.cancel()

            both.start_soon(until_done, down)
            both.start_soon(until_done, up)
        with anyio.CancelScope(shield=True):
            await upstream.close()
            # The browser may have gone first, and then there is nobody to tell.
            with contextlib.suppress(Exception):
                await ws.close()

    @app.on_event("shutdown")
    async def stop_all() -> None:
        for client in clients.values():
            await client.aclose()
        await run_in_threadpool(hub.shutdown)

    return app


def _failure(path: str, reason: str) -> str:
    return FAILURE.replace("PATH", html.escape(path or "nothing")).replace("REASON", html.escape(reason))


KIT = "https://rareone0602.github.io/phy_friends/lib/style/site"

PAGE = """<!doctype html>
<html lang="en-GB">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>galley</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 16 16%27%3E%3Crect x=%273%27 y=%271.5%27 width=%2710%27 height=%2713%27 rx=%271%27 fill=%27%23fffdf7%27 stroke=%27%233d3c39%27/%3E%3Cpath d=%27M5 5h6M5 7.5h6M5 10h4%27 stroke=%27%233d3c39%27/%3E%3C/svg%3E">
<link rel="preload" href="KIT/fonts/ShantellSans-Latin.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="KIT/notebook.css">
<link rel="stylesheet" href="KIT/pencil.css">
<style>
  .repos { list-style: none; padding: 0; margin: 0; }
  .repos li { display: flex; gap: 1em; align-items: baseline; flex-wrap: wrap; }
  .repos .name { min-width: 10em; }
  .repos .where { color: var(--ink-2); font-size: 15px; flex: 1; overflow-wrap: anywhere; }
  .repos .btn { margin-left: auto; }
</style>
</head>
<body>
<script src="KIT/graphite.js"></script>
<header>
  <h1>galley</h1>
  <p class="intro">every repository on <span id="where">this machine</span>, each one a click from its own galley.</p>
</header>
<main>
  <div class="doc">
    <div class="row">
      <label for="filter">filter</label>
      <input id="filter" class="field" placeholder="part of a name or a path" autocomplete="off">
    </div>
    <div class="row">
      <label for="path">or open a path</label>
      <input id="path" class="field" placeholder="/home/you/papers/draft" autocomplete="off">
    </div>
    <div class="actions">
      <button id="open-path" class="btn">open</button>
      <button id="rescan" class="btn quiet">look again</button>
    </div>
    <p id="status" class="note" role="status"></p>
    <ul id="repos" class="repos"></ul>
  </div>
</main>
<footer><span class="meta" id="roots"></span></footer>
<script>
const list = document.getElementById('repos')
const status = document.getElementById('status')
const filter = document.getElementById('filter')
let repos = []

function say(text, error) {
  status.textContent = text
  status.className = error ? 'error' : 'note'
}

function draw() {
  const q = filter.value.trim().toLowerCase()
  const shown = repos.filter((r) => !q || r.repo.toLowerCase().includes(q))
  list.replaceChildren()
  if (!shown.length) {
    const li = document.createElement('li')
    li.className = 'empty'
    li.textContent = repos.length ? 'nothing matches.' : 'no repositories found.'
    list.append(li)
    return
  }
  for (const r of shown) {
    const li = document.createElement('li')
    const name = document.createElement('span')
    name.className = 'name'
    name.textContent = r.name + (r.running ? ' · running' : '')
    const where = document.createElement('span')
    where.className = 'where'
    where.textContent = r.repo
    li.append(name, where)
    const open = document.createElement('a')
    open.className = 'btn quiet'
    open.textContent = 'open'
    open.href = goTo(r.repo)
    li.append(open)
    if (r.running) {
      const stop = document.createElement('button')
      stop.className = 'btn quiet'
      stop.textContent = 'stop'
      stop.onclick = () => halt(r.repo)
      li.append(stop)
    }
    list.append(li)
  }
}

async function load(rescan) {
  say(rescan ? 'looking…' : '')
  try {
    const res = await fetch('/hub/repos' + (rescan ? '?rescan=true' : ''))
    const body = await res.json()
    repos = body.repos
    document.getElementById('roots').textContent = 'searching ' + body.roots.join(' · ')
    document.getElementById('where').textContent = body.where
    document.title = 'galley · ' + body.where
    say('')
    draw()
  } catch (e) {
    say('could not list the repositories: ' + e, true)
  }
}

function goTo(path) {
  return '/hub/go?path=' + encodeURIComponent(path)
}

async function halt(path) {
  await fetch('/hub/stop', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ path }),
  })
  load(false)
}

filter.addEventListener('input', draw)
document.getElementById('rescan').onclick = () => load(true)
document.getElementById('open-path').onclick = () => {
  const p = document.getElementById('path').value.trim()
  if (p) window.location = goTo(p)
}
document.getElementById('path').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') document.getElementById('open-path').click()
})
load(false)
</script>
</body>
</html>
""".replace("KIT", KIT)

FAILURE = PAGE[: PAGE.index("<header>")] + """<header>
  <h1>galley</h1>
</header>
<main>
  <div class="doc">
    <p>could not open PATH.</p>
    <p class="error">REASON</p>
    <div class="actions"><a class="btn quiet" href="/">back to the list</a></div>
  </div>
</main>
</body>
</html>
"""
