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
for a browser on this machine, and on a socket of its own for the far end of
an SSH tunnel.

The hub lists local projects and can be reached through a direct SSH tunnel.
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
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable

from pydantic import BaseModel, TypeAdapter

import anyio
import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse

from .config import COMPILERS, CONFIG_NAME, child_env, compiler_supervisor
from .loopback import CSRF_HEADER, LoopbackOnly
from .services import git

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
# Uvicorn allows five seconds for outstanding requests before lifespan cleanup.
STOP_TIMEOUT_SECONDS = 8.0
KILL_TIMEOUT_SECONDS = 2.0

#: What starts the hub on another machine. A shell that SSH starts for a
#: command often lacks ~/.local/bin, which is where the installer puts Galley.
REMOTE_HUB = 'g=$(command -v galley || echo "$HOME/.local/bin/galley"); exec "$g" hub --socket --detach'

#: A tunnel that notices within the minute that the far end has gone, and
#: does not spend time compressing keystrokes.
SSH_TUNNEL = (
    "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
    "-o", "Compression=no", "-o", "StreamLocalBindUnlink=yes",
)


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
    #: When you last opened it, which is what puts it near the top of the list.
    opened_at: float | None = None
    start_ticks: int | None = None
    executable: str | None = None
    process: subprocess.Popen[bytes] | None = None
    lifecycle: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def slug(self) -> str:
        return slug_for(self.repo)

    @property
    def url(self) -> str:
        """Where the hub serves it, from the hub's own page."""
        return f"p/{self.slug}/"

    def as_dict(self) -> dict[str, str | int | float | None]:
        return {
            "repo": str(self.repo), "socket": str(self.socket), "config": str(self.config),
            "pid": self.pid, "opened_at": self.opened_at,
            "start_ticks": self.start_ticks, "executable": self.executable,
        }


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
    try:
        return git.run(repo, *args, timeout=20).strip()
    except git.GitError:
        return ""


def main_tex(repo: Path) -> str:
    """The file LaTeX compiles: `main.tex`, else a top-level file with a `\\documentclass`.

    When neither exists, "main.tex" is still returned; Galley then reports that
    the project builds no PDF and turns the LaTeX half off.
    """
    if (repo / "main.tex").is_file():
        return "main.tex"
    for candidate in sorted(repo.glob("*.tex")):
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            resolved = candidate.resolve()
            resolved.relative_to(repo.resolve())
            if "\\documentclass" in resolved.read_text(encoding="utf-8", errors="replace")[:20000]:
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


def address() -> str:
    """This machine's address on the network, as another machine would SSH to it."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            # Nothing is sent: connecting a datagram socket only picks the route.
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return socket.gethostname()


class ProcessIdentity(BaseModel):
    pid: int
    start_ticks: int
    executable: str
    argv: list[str]


def process_identity(pid: int) -> ProcessIdentity | None:
    if pid <= 1:
        return None
    proc = Path("/proc") / str(pid)
    try:
        # Field 2 is a parenthesized name which may itself contain ')'.
        fields = (proc / "stat").read_bytes().rpartition(b") ")[2].split()
        start = int(fields[19])  # field 22
        executable = str((proc / "exe").readlink())
        args = (proc / "cmdline").read_bytes().removesuffix(b"\0").split(b"\0")
        return ProcessIdentity(pid=pid, start_ticks=start, executable=executable, argv=list(map(os.fsdecode, args)))
    except (OSError, ValueError, IndexError):
        pass
    return None


def _identity(pid: int, config: Path, sock: Path) -> tuple[int, str] | None:
    """Only a Galley launched for this exact config and socket can match."""
    process = process_identity(pid)
    if process and process.argv[1:] == ["-m", "galley", "--config", str(config), "--uds", str(sock)]:
        return process.start_ticks, process.executable
    return None


def _stop_compilers(owner: int) -> None:
    """On forced shutdown, let each verified supervisor reap its own group first."""
    if not hasattr(os, "pidfd_open"):
        return
    prefix = compiler_supervisor(owner)
    poll = select.poll()
    pending: set[int] = set()
    with contextlib.ExitStack() as stack:
        # Each worker thread has its own children list. Never signal a
        # terminal, or an arbitrary child just because it belongs to Galley.
        for children in (Path("/proc") / str(owner) / "task").glob("*/children"):
            try:
                candidates = children.read_bytes().split()
            except (FileNotFoundError, ProcessLookupError):
                continue
            for raw in candidates:
                with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                    pid = int(raw)
                    fd = os.pidfd_open(pid)
                    stack.callback(os.close, fd)
                    child = process_identity(pid)
                    if (child is None or len(child.argv) <= len(prefix)
                            or child.argv[:len(prefix)] != prefix or child.argv[len(prefix)] not in COMPILERS
                            or raw not in children.read_bytes().split()):
                        continue
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                    poll.register(fd, select.POLLIN)
                    pending.add(fd)
        deadline = time.monotonic() + KILL_TIMEOUT_SECONDS
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Compiler cleanup timed out. Retry stopping the project.")
            for fd, _ in poll.poll(max(1, int(remaining * 1000))):
                poll.unregister(fd)
                pending.remove(fd)


class RepoSummary(BaseModel):
    repo: str
    name: str
    opened: bool
    opened_at: float | None
    running: bool
    url: str | None
    own_config: bool


class HubAddress(BaseModel):
    login: str
    socket: str


class HubRepos(BaseModel):
    roots: list[str]
    repos: list[RepoSummary]
    where: str
    reach: HubAddress


class RepoRequest(BaseModel):
    path: str


class OpenRepoResponse(BaseModel):
    url: str
    config: str


class StopRepoResponse(BaseModel):
    ok: bool


class RegistryProject(BaseModel):
    repo: Path
    socket: Path | None = None
    config: Path
    pid: int | None = None
    opened_at: float | None = None
    start_ticks: int | None = None
    executable: str | None = None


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
        self.pid_record: bytes | None = None

    # -- the registry ------------------------------------------------------

    @property
    def _registry(self) -> Path:
        return self.data / "projects.json"

    def _load(self) -> dict[str, Project]:
        try:
            raw = TypeAdapter(list[RegistryProject]).validate_json(self._registry.read_bytes())
        except (OSError, ValueError):
            return {}
        out: dict[str, Project] = {}
        for item in raw:
            repo = item.repo
            if not is_repo(repo):
                # Deleted or moved since. Listing it would offer a link that
                # can only fail.
                continue
            # A registry written when each project had a port has no socket.
            sock = item.socket or self._socket_for(repo)
            project = Project(repo, sock, item.config, item.pid, item.opened_at, item.start_ticks, item.executable)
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

    def repos(self, rescan: bool = False) -> list[RepoSummary]:
        """Every repository under the roots, plus any opened from elsewhere."""
        at, cached = self._scanned
        if rescan or time.time() - at > SCAN_TTL_SECONDS:
            cached = scan(self.roots)
            self._scanned = (time.time(), cached)
        paths = {str(p): p for p in cached}
        with self._lock:
            projects = self.projects.copy()
        for key, project in projects.items():
            if is_repo(project.repo):
                paths.setdefault(key, project.repo)
        out: list[RepoSummary] = []
        for key in sorted(paths, key=str.lower):
            project = projects.get(key)
            running = bool(project and answers(project.socket))
            out.append(RepoSummary(
                repo=key, name=Path(key).name, opened=project is not None,
                opened_at=project.opened_at if project else None, running=running,
                url=project.url if project and running else None,
                own_config=(Path(key) / CONFIG_NAME).is_file(),
            ))
        # What is open now, then what you opened last, then everything else.
        out.sort(key=lambda r: (not r.running, -(r.opened_at or 0)))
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

    def open(self, path: str, note: bool = True) -> Project:
        """Start the repository's Galley if it is not running, and return it.

        `note` is whether you asked for it, rather than a request that found
        it stopped: only the first moves it up the list."""
        repo = Path(path).expanduser().resolve()
        if not repo.is_dir():
            raise ValueError(f"{repo} is not a directory")
        if not is_repo(repo):
            raise ValueError(f"{repo} is not the top of a git repository")
        with self._lock:
            project = self._project(repo)
            if note:
                project.opened_at = time.time()
                self._save()
        with project.lifecycle:
            if answers(project.socket):
                return project
            # A timed-out stop still owns its socket and registry record.
            if (project.process is not None and project.process.poll() is None) or (
                project.pid and project.start_ticks and project.executable
                and _identity(project.pid, project.config, project.socket) == (project.start_ticks, project.executable)
            ):
                raise RuntimeError(f"Galley for {repo.name} is unresponsive. Retry stopping it first.")
            log = self.data / "projects" / slug_for(repo) / "galley.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            env = child_env()
            # The toolbar's way back to the list, from the project's page at
            # `p/<slug>/`. Relative, like every address the hub hands out.
            env["GALLEY_HUB_URL"] = "../../"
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
            identity = _identity(proc.pid, project.config, project.socket)
            with self._lock:
                project.pid = proc.pid
                project.process = proc
                project.start_ticks, project.executable = identity or (None, None)
                self._save()
            deadline = time.monotonic() + START_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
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
            with project.lifecycle:
                self._kill(project)

    def _kill(self, project: Project) -> None:
        proc, pid = project.process, project.pid
        try:
            if proc is not None:
                if proc.pid != pid:
                    raise RuntimeError("Project process identity changed.")
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=STOP_TIMEOUT_SECONDS)
                    except subprocess.TimeoutExpired:
                        _stop_compilers(proc.pid)
                        proc.kill()
                        proc.wait(timeout=KILL_TIMEOUT_SECONDS)
            elif pid is not None and pid > 1 and project.start_ticks and project.executable:
                self._stop_registered(project, pid)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Could not stop {project.repo.name}. Retry stopping it.") from exc
        # Only a completed stop (or a stale identity) releases this record.
        with self._lock:
            project.process = None
            project.pid = None
            project.start_ticks = None
            project.executable = None
            self._save()

    def _stop_registered(self, project: Project, pid: int) -> None:
        # Pin the process *before* inspecting /proc. PID reuse between the
        # check and the signal can then only produce ProcessLookupError.
        if project.socket != self._socket_for(project.repo):
            return
        if not hasattr(os, "pidfd_open"):
            raise RuntimeError("Cannot safely stop this project without pidfds.")
        expected = (project.start_ticks, project.executable)
        with contextlib.suppress(ProcessLookupError):
            fd = os.pidfd_open(pid)
            try:
                for sig, timeout in ((signal.SIGTERM, STOP_TIMEOUT_SECONDS), (signal.SIGKILL, KILL_TIMEOUT_SECONDS)):
                    if _identity(pid, project.config, project.socket) != expected:
                        return
                    if sig == signal.SIGKILL:
                        _stop_compilers(pid)
                        if _identity(pid, project.config, project.socket) != expected:
                            return
                    signal.pidfd_send_signal(fd, sig)
                    deadline = time.monotonic() + timeout
                    while _identity(pid, project.config, project.socket) == expected:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(0.1, remaining))
                    else:
                        return
                raise RuntimeError(f"Timed out stopping {project.repo.name}. Retry stopping it.")
            finally:
                os.close(fd)

    def shutdown(self) -> None:
        with self._lock:
            projects = list(self.projects.values())
        for project in projects:
            with contextlib.suppress(Exception), project.lifecycle:
                self._kill(project)
        # Uvicorn can re-raise SIGTERM after lifespan shutdown, before the
        # CLI's finally block gets control.
        self.clear_pidfile()

    def clear_pidfile(self) -> None:
        path = self.data / "hub.pid"
        with contextlib.suppress(OSError):
            if self.pid_record is not None and path.read_bytes() == self.pid_record:
                path.unlink()


def create_app(hub: Hub) -> FastAPI:
    clients: dict[str, httpx.AsyncClient] = {}

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        try:
            yield
        finally:
            for client in clients.values():
                await client.aclose()
            await run_in_threadpool(hub.shutdown)

    app = FastAPI(title="Galley hub", lifespan=lifespan)
    app.add_middleware(LoopbackOnly)

    @app.get("/", response_class=HTMLResponse, response_model=None)
    def page() -> str:
        return PAGE

    @app.get("/hub/repos", response_model=HubRepos)
    def repos(rescan: bool = False) -> HubRepos:
        user = getpass.getuser()
        return HubRepos(
            roots=[str(r) for r in hub.roots], repos=hub.repos(rescan),
            where=f"{user}@{socket.gethostname()}",
            reach=HubAddress(login=f"{user}@{address()}", socket=str(hub.run / HUB_SOCKET)),
        )

    # Sync routes run in a worker thread, so a slow start does not block the
    # page from listing.
    @app.post("/hub/open", response_model=OpenRepoResponse)
    def open_repo(body: RepoRequest) -> OpenRepoResponse:
        path = body.path.strip()
        if not path:
            raise HTTPException(400, "name a repository to open")
        try:
            project = hub.open(path)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(500, str(exc)) from exc
        return OpenRepoResponse(url=project.url, config=str(project.config))

    @app.get("/hub/go", response_class=HTMLResponse, response_model=None)
    def go(request: Request, path: str = "") -> Response:
        """Start a repository's Galley and send the browser to it.

        A plain link, so that opening needs no popup and a middle click gives
        a new tab. A failure comes back as a page that says why.
        """
        if getattr(request.state, "browser_navigation", False):
            # Keep middle-click and new tabs, but only open a project through
            # the token-checked POST. Never interpolate the path into script.
            return HTMLResponse(OPEN_PROJECT, headers={"Cache-Control": "no-store"})
        try:
            project = hub.open(path.strip())
        except (ValueError, RuntimeError) as exc:
            return HTMLResponse(_failure(path, str(exc), "../"), status_code=400 if isinstance(exc, ValueError) else 500)
        return RedirectResponse("../" + project.url, status_code=303)

    @app.post("/hub/stop", response_model=StopRepoResponse)
    def stop_repo(body: RepoRequest) -> StopRepoResponse:
        try:
            hub.stop(body.path)
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        return StopRepoResponse(ok=True)

    # -- everything else, under one address ---------------------------------

    def client_for(sock: Path) -> httpx.AsyncClient:
        """One pool of connections to a socket, kept between requests."""
        key = str(sock)
        if key not in clients:
            clients[key] = httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=key),
                base_url="http://localhost",
                timeout=httpx.Timeout(None, connect=5.0),
                limits=httpx.Limits(max_connections=None, max_keepalive_connections=32),
            )
        return clients[key]

    async def started(slug: str) -> Path:
        """A project's socket, with the project running behind it. A bookmark
        to one that was stopped starts it."""
        project = hub.by_slug(slug)
        if project is None:
            raise HTTPException(404, "the hub has not opened a project by that name")
        try:
            return (await run_in_threadpool(hub.open, str(project.repo), False)).socket
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(502, str(exc)) from exc

    def upstream_target(request: Request | WebSocket, slug: str) -> bytes:
        # ASGI's path parameter is already decoded. Reusing it as a URL
        # would decode a literal percent escape for a second time upstream.
        prefix = f"/p/{slug}/".encode()
        raw = request.scope["raw_path"]
        if not raw.startswith(prefix):
            raise HTTPException(400, "invalid project prefix")
        query = request.scope["query_string"]
        return b"/" + raw[len(prefix):] + (b"?" + query if query else b"")

    async def relay(request: Request, sock: Path, slug: str, again: Callable[[], Awaitable[Path]], name: str, back: str) -> Response:
        """Pass a request to what listens on `sock`, and its answer back.

        `again` brings the far end back when it has gone, a stopped project or
        a dropped tunnel, and the request is then sent once more.
        """
        # The hub has validated the browser session. Keep its credentials and
        # browser metadata out of the internal Unix-socket request.
        private = HOP_BY_HOP | {"origin", "referer", "cookie", "user-agent", CSRF_HEADER.lower()}
        headers = [(k, v) for k, v in request.headers.raw
                   if k.decode("latin-1").lower() not in private and not k.lower().startswith(b"sec-fetch-")]
        url = httpx.URL("http://localhost", raw_path=upstream_target(request, slug))
        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers

        async def send(to: Path) -> httpx.Response:
            upstream = client_for(to).build_request(
                request.method,
                url,
                headers=headers,
                content=request.stream() if has_body else None,
            )
            return await client_for(to).send(upstream, stream=True)

        try:
            answer = await send(sock)
        except httpx.TransportError:
            if has_body:
                # The body has been read once and cannot be sent again.
                return Response("the connection dropped; try that again", status_code=502)
            try:
                answer = await send(await again())
            except (HTTPException, httpx.TransportError) as exc:
                reason = exc.detail if isinstance(exc, HTTPException) else "it did not answer"
                return HTMLResponse(_failure(name, str(reason), back), status_code=502)

        async def body() -> AsyncIterator[bytes]:
            try:
                # Raw: what the far end compressed stays compressed, and
                # nothing is held back waiting to fill a buffer.
                async for chunk in answer.aiter_raw():
                    yield chunk
            except httpx.TransportError:
                # The far end went mid-answer. The page notices a stream that
                # stopped; there is nothing truthful left to send.
                return
            finally:
                # A closed tab cancels this generator; the connection still
                # has to be given back.
                with anyio.CancelScope(shield=True):
                    await answer.aclose()

        passed = [(k, v) for k, v in answer.headers.raw if k.decode("latin-1").lower() not in HOP_BY_HOP]
        response = StreamingResponse(body(), status_code=answer.status_code)
        response.raw_headers = passed
        return response

    async def relay_socket(ws: WebSocket, ready: Callable[[], Awaitable[Path]], slug: str) -> None:
        """A WebSocket, passed through: a terminal, here or a machine away."""
        from websockets.asyncio.client import unix_connect
        from websockets.exceptions import ConnectionClosed

        protocol = getattr(ws.state, "terminal_protocol", None)
        if not protocol:
            await ws.close(code=1008)
            return
        try:
            target = upstream_target(ws, slug).decode("ascii")
            sock = await ready()
        except (HTTPException, UnicodeError):
            await ws.close(code=1008)
            return
        try:
            # The browser ticket was consumed before starting this project.
            # Use an independent one-shot session on the private socket so
            # concurrent handshakes cannot overwrite each other's cookies.
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(sock)), base_url="http://localhost",
            ) as session:
                bootstrap = await session.get("/api/csrf")
                token = bootstrap.raise_for_status().json()["token"]
                issued = await session.post(
                    "/api/terminal/ticket", headers={"Origin": "http://localhost", CSRF_HEADER: token},
                )
                ticket = issued.raise_for_status().json()["ticket"]
                cookie = session.build_request("GET", "/api/terminal").headers["cookie"]
            upstream = await unix_connect(
                str(sock),
                f"ws://localhost{target}",
                additional_headers={"Cookie": cookie},
                subprotocols=[ticket],
                origin="http://localhost",
                compression=None,
                max_size=None,
            )
        except Exception:  # noqa: BLE001 - any refusal ends the same way
            await ws.close(code=1011)
            return
        await ws.accept(subprotocol=protocol)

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

            async def until_done(pump: Callable[[], Awaitable[None]]) -> None:
                await pump()
                both.cancel_scope.cancel()

            both.start_soon(until_done, down)
            both.start_soon(until_done, up)
        with anyio.CancelScope(shield=True):
            await upstream.close()
            # The browser may have gone first, and then there is nobody to tell.
            with contextlib.suppress(Exception):
                await ws.close()

    EVERY = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

    @app.get("/p/{slug}", response_class=RedirectResponse, response_model=None)
    def to_the_project(slug: str) -> Response:
        # The UI's addresses are relative to the page's directory.
        return RedirectResponse(f"{slug}/", status_code=308)

    @app.api_route("/p/{slug}/{path:path}", methods=EVERY, include_in_schema=False)
    async def through(slug: str, path: str, request: Request) -> Response:
        back = "../" * (2 + path.count("/"))
        project = hub.by_slug(slug)
        if project is None:
            return HTMLResponse(_failure(slug, "the hub has not opened a project by that name", back), status_code=404)
        return await relay(request, project.socket, slug, lambda: started(slug), str(project.repo), back)

    @app.websocket("/p/{slug}/{path:path}")
    async def through_socket(ws: WebSocket, slug: str, path: str) -> None:
        await relay_socket(ws, lambda: started(slug), slug)

    return app


def _failure(what: str, reason: str, back: str) -> str:
    """The page for something that could not be opened. `back` is the way to
    the list from wherever this is served."""
    return (
        FAILURE.replace("WHAT", html.escape(what or "nothing"))
        .replace("REASON", html.escape(reason))
        .replace("BACK", html.escape(back))
    )


KIT = "https://rareone0602.github.io/phy_friends/lib/style/site"

OPEN_PROJECT = """<!doctype html><title>Galley</title><body><script>
async function openProject() {
  const path = new URL(location.href).searchParams.get('path')
  const { token } = await (await fetch('../api/csrf', { cache: 'no-store' })).json()
  const response = await fetch('open', {
    method: 'POST', headers: { 'content-type': 'application/json', 'X-Galley-CSRF': token },
    body: JSON.stringify({ path })
  })
  const result = await response.json()
  if (!response.ok) throw new Error(result.detail)
  location.replace('../' + result.url)
}
openProject().catch(error => { document.body.textContent = error.message })
</script></body>"""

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
  header h1 { margin-bottom: 0; }
  .repos { list-style: none; padding: 0; margin: 0; }
  .repos li { display: flex; gap: 1em; align-items: baseline; flex-wrap: wrap; }
  .repos li.group { color: var(--ink-2); font-size: 15px; margin-top: .9em; }
  .repos li.first .name { font-weight: 600; }
  .repos .name { min-width: 10em; }
  .repos .state { color: var(--ink-2); font-size: 15px; }
  .repos .where { color: var(--ink-2); font-size: 15px; flex: 1; overflow-wrap: anywhere; }
  .repos .btn { margin-left: auto; }
  .elsewhere { color: var(--ink-2); font-size: 15px; margin-top: 2em; }
  .elsewhere code { user-select: all; overflow-wrap: anywhere; }
</style>
</head>
<body>
<script src="KIT/graphite.js"></script>
<header>
  <h1>galley</h1>
  <p class="intro" id="where"></p>
</header>
<main>
  <div class="doc">
    <div class="row">
      <label for="find">find a repository, or type a path to open. Enter opens the first.</label>
      <input id="find" class="field" placeholder="part of a name, or /a/path/to/open" autocomplete="off" autofocus>
    </div>
    <p id="status" class="note" role="status"></p>
    <ul id="repos" class="repos"></ul>
    <details class="elsewhere">
      <summary>open this from another computer</summary>
      <p>On a computer that can SSH to this one, with nothing installed, run</p>
      <p><code id="tunnel"></code></p>
      <p>and open <code>http://127.0.0.1:8120/</code> in its browser. Closing it stops nothing here.</p>
    </details>
  </div>
</main>
<footer><span class="meta" id="roots"></span> <button id="rescan" class="btn quiet">look again</button></footer>
<script>
const list = document.getElementById('repos')
const status = document.getElementById('status')
const find = document.getElementById('find')
let repos = []

function say(text, error) {
  status.textContent = text
  status.className = error ? 'error' : 'note'
}

const goTo = (path) => 'hub/go?path=' + encodeURIComponent(path)
const wantsPath = (q) => q.startsWith('/') || q.startsWith('~')

function el(tag, cls, text) {
  const node = document.createElement(tag)
  if (cls) node.className = cls
  if (text !== undefined) node.textContent = text
  return node
}

function shown() {
  const q = find.value.trim().toLowerCase()
  return repos.filter((r) => !q || r.repo.toLowerCase().includes(q))
}

function draw() {
  const rows = shown()
  const q = find.value.trim()
  list.replaceChildren()
  if (!rows.length) {
    list.append(el('li', 'empty', wantsPath(q) ? 'Enter opens ' + q : repos.length ? 'nothing matches.' : 'no repositories found.'))
    return
  }
  const group = (r) => (r.running ? 'open now' : r.opened_at ? 'opened before' : 'everything else')
  const groups = new Set(rows.map(group))
  let last = null
  rows.forEach((r, i) => {
    if (groups.size > 1 && group(r) !== last) list.append(el('li', 'group', (last = group(r))))
    const li = el('li', i === 0 && q ? 'first' : '')
    const name = el('a', 'name', r.name)
    name.href = goTo(r.repo)
    li.append(name)
    li.append(el('span', 'where', r.repo))
    if (r.running) {
      const stop = el('button', 'btn quiet', 'stop')
      stop.title = 'Stops its Galley and any open terminals'
      stop.onclick = () => post('hub/stop', { path: r.repo }).then(() => load(false))
      li.append(stop)
    }
    list.append(li)
  })
}

async function post(url, body) {
  const { token } = await (await fetch('api/csrf', { cache: 'no-store' })).json()
  return fetch(url, { method: 'POST', headers: { 'content-type': 'application/json', 'X-Galley-CSRF': token }, body: JSON.stringify(body) })
}

async function load(rescan) {
  if (rescan) say('looking\\u2026')
  try {
    const body = await (await fetch('hub/repos' + (rescan ? '?rescan=true' : ''))).json()
    repos = body.repos
    document.getElementById('roots').textContent = 'searching ' + body.roots.join(' \\u00b7 ')
    document.getElementById('tunnel').textContent = 'ssh -N -L 8120:' + body.reach.socket + ' ' + body.reach.login
    document.title = 'galley \\u00b7 ' + body.where
    document.getElementById('where').textContent = body.where
    say('')
    draw()
  } catch (e) {
    say('could not list the repositories: ' + e, true)
  }
}

find.addEventListener('input', draw)
find.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter') return
  const q = find.value.trim()
  const first = shown()[0]
  if (wantsPath(q) && !(first && first.repo === q)) window.location = goTo(q)
  else if (first) window.location = goTo(first.repo)
})
document.getElementById('rescan').onclick = () => load(true)
// Projects can stop while this page sits in a tab.
setInterval(() => { if (!document.hidden) load(false) }, 15000)
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(false) })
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
    <p>could not open WHAT.</p>
    <p class="error">REASON</p>
    <div class="actions"><a class="btn quiet" href="BACK">back to the list</a></div>
  </div>
</main>
</body>
</html>
"""
