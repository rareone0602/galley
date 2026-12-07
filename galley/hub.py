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

It also reaches the hubs of other machines. Name one, `user@host`, and this
hub starts the hub there over SSH, keeps a tunnel to it and serves it under
`/m/<host>/`: the same page, that machine's repositories, one address. So
every address the hub hands out is relative. The same page is served at `/`
and at `/m/<host>/`, and a link written from the root would leave the machine
it was about.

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
from .loopback import LoopbackOnly, local_origin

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

#: What starts the hub on another machine. A shell that SSH starts for a
#: command often lacks ~/.local/bin, which is where the installer puts Galley.
REMOTE_HUB = 'g=$(command -v galley || echo "$HOME/.local/bin/galley"); exec "$g" hub --socket --detach'

#: What another machine may be called: what you would type after `ssh`.
HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._@:\[\]-]*")

#: The hub has no terminal to ask for a password in, and waits for nobody.
SSH_UNATTENDED = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=8")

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

    @property
    def slug(self) -> str:
        return slug_for(self.repo)

    @property
    def url(self) -> str:
        """Where the hub serves it, from the hub's own page."""
        return f"p/{self.slug}/"

    def as_dict(self) -> dict:
        return {
            "repo": str(self.repo), "socket": str(self.socket), "config": str(self.config),
            "pid": self.pid, "opened_at": self.opened_at,
        }


@dataclass
class Machine:
    """Another machine whose hub this one serves."""

    host: str
    #: This end of the tunnel to its hub.
    socket: Path
    #: What it calls itself, `user@hostname`, once it has been reached.
    where: str | None = None
    tunnel: subprocess.Popen | None = None

    @property
    def slug(self) -> str:
        return re.sub(r"[^A-Za-z0-9._@-]+", "-", self.host)

    @property
    def url(self) -> str:
        return f"m/{self.slug}/"

    @property
    def up(self) -> bool:
        return self.tunnel is not None and self.tunnel.poll() is None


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


def asked(sock: Path, route: str, timeout: float = 2.0):
    """What a Galley or a hub on this socket says to a GET, or None."""
    conn = _OverSocket(sock, timeout)
    try:
        conn.request("GET", route)
        answer = conn.getresponse()
        return json.loads(answer.read()) if answer.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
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


def why_not(host: str, code: int, said: str) -> str:
    """An SSH failure, as something you can act on."""
    low = said.lower()
    if "permission denied" in low or "host key verification failed" in low:
        return (
            f"could not log in to {host} without being asked something. The hub has no terminal "
            f"to type in: in a terminal of your own, run `ssh-copy-id {host}` (or just `ssh {host}` "
            "once, to accept its key), then try again."
        )
    if code == 127 or "not found" in low or "no such file" in low:
        return (
            f"Galley is not installed on {host}. Clone it there and run deploy/install.sh, "
            "then try again."
        )
    tail = said.strip().splitlines()[-3:]
    return f"could not reach {host}: " + (" ".join(tail) or f"ssh ended with {code}")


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
        self._reaching = threading.Lock()
        self.machines: dict[str, Machine] = self._load_machines()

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
            if not is_repo(repo):
                # Deleted or moved since. Listing it would offer a link that
                # can only fail.
                continue
            # A registry written when each project had a port has no socket.
            sock = Path(item["socket"]) if item.get("socket") else self._socket_for(repo)
            project = Project(repo, sock, Path(item["config"]), item.get("pid"), item.get("opened_at"))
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
            if is_repo(project.repo):
                paths.setdefault(key, project.repo)
        out = []
        for key in sorted(paths, key=str.lower):
            project = self.projects.get(key)
            running = bool(project and answers(project.socket))
            working = 0
            if running:
                chats = asked(project.socket, "/api/sessions") or []
                working = sum(1 for chat in chats if chat.get("running"))
            out.append(
                {
                    "repo": key,
                    "name": Path(key).name,
                    "opened": project is not None,
                    "opened_at": project.opened_at if project else None,
                    "running": running,
                    # How many agents are at work in it: what you came to see
                    # when you left some running overnight.
                    "working": working,
                    "url": project.url if project and running else None,
                    "own_config": (Path(key) / CONFIG_NAME).is_file(),
                }
            )
        # What is open now, then what you opened last, then everything else.
        out.sort(key=lambda r: (not r["running"], -(r["opened_at"] or 0)))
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
            if answers(project.socket):
                return project
            log = self.data / "projects" / slug_for(repo) / "galley.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            for var in BILLING_ENV_VARS:
                env.pop(var, None)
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
        # The tunnels go; the hubs at their far ends, and their agents, stay.
        for machine in self.machines.values():
            self._hang_up(machine)

    # -- other machines ----------------------------------------------------

    @property
    def _machine_list(self) -> Path:
        return self.data / "machines.json"

    def _tunnel_socket(self, host: str) -> Path:
        return self.run / f"m-{hashlib.sha1(host.encode()).hexdigest()[:12]}.sock"

    def _load_machines(self) -> dict[str, Machine]:
        try:
            raw = json.loads(self._machine_list.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {
            item["host"]: Machine(item["host"], self._tunnel_socket(item["host"]), item.get("where"))
            for item in raw
            if HOST.fullmatch(str(item.get("host") or ""))
        }

    def _save_machines(self) -> None:
        body = json.dumps([{"host": m.host, "where": m.where} for m in self.machines.values()], indent=2)
        self._machine_list.write_text(body + "\n", encoding="utf-8")

    def machine(self, slug: str) -> Machine | None:
        return next((m for m in self.machines.values() if m.slug == slug), None)

    def reach(self, host: str) -> Machine:
        """Start the hub on another machine and open a tunnel to it.

        Remembered once it has worked, so it is on the page from then on. A
        tunnel that has dropped is opened again by the next request for it.
        """
        host = host.strip()
        if not HOST.fullmatch(host):
            raise ValueError("name the machine the way you would after `ssh`: user@host")
        with self._reaching:
            machine = self.machines.get(host) or Machine(host, self._tunnel_socket(host))
            if machine.up and answers(machine.socket, "/hub/repos"):
                return machine
            self._hang_up(machine)
            try:
                started = subprocess.run(
                    ["ssh", *SSH_UNATTENDED, "--", host, REMOTE_HUB],
                    capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"{host} did not answer within a minute") from exc
            lines = [line.strip() for line in started.stdout.splitlines() if line.strip()]
            far = lines[-1] if lines else ""
            if started.returncode != 0 or not (far.startswith("/") and far.endswith(".sock")):
                raise RuntimeError(why_not(host, started.returncode, started.stderr))
            log = self.data / "tunnels.log"
            with open(log, "ab") as out:
                machine.tunnel = subprocess.Popen(
                    ["ssh", "-N", *SSH_UNATTENDED, *SSH_TUNNEL, "-L", f"{machine.socket}:{far}", "--", host],
                    stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                )
            deadline = time.time() + 20
            while time.time() < deadline and machine.tunnel.poll() is None:
                said = asked(machine.socket, "/hub/repos")
                if said is not None:
                    machine.where = said.get("where") or machine.where
                    self.machines[host] = machine
                    self._save_machines()
                    return machine
                time.sleep(0.1)
            self._hang_up(machine)
            tail = log.read_text(encoding="utf-8", errors="replace")[-600:]
            raise RuntimeError(why_not(host, 1, tail or "the tunnel did not open"))

    def forget(self, host: str) -> None:
        with self._reaching:
            machine = self.machines.pop(host.strip(), None)
            if machine is not None:
                self._hang_up(machine)
                self._save_machines()

    def _hang_up(self, machine: Machine) -> None:
        if machine.tunnel is not None and machine.tunnel.poll() is None:
            machine.tunnel.terminate()
            try:
                machine.tunnel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                machine.tunnel.kill()
        machine.tunnel = None
        with contextlib.suppress(OSError):
            machine.socket.unlink()


def create_app(hub: Hub) -> FastAPI:
    app = FastAPI(title="Galley hub")
    app.add_middleware(LoopbackOnly)

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return PAGE

    @app.get("/hub/repos")
    def repos(rescan: bool = False) -> dict:
        user = getpass.getuser()
        return {
            "roots": [str(r) for r in hub.roots],
            "repos": hub.repos(rescan),
            # Which machine this is: with two of them open, the two lists are
            # otherwise the same page.
            "where": f"{user}@{socket.gethostname()}",
            "machines": [
                {"host": m.host, "where": m.where, "url": m.url, "up": m.up} for m in hub.machines.values()
            ],
            # What a computer with nothing but SSH needs to open this hub.
            "reach": {"login": f"{user}@{address()}", "socket": str(hub.run / HUB_SOCKET)},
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
            return HTMLResponse(_failure(path, str(exc), "../"), status_code=400 if isinstance(exc, ValueError) else 500)
        return RedirectResponse("../" + project.url, status_code=303)

    @app.post("/hub/stop")
    def stop_repo(body: dict = Body(...)) -> dict:
        hub.stop(str(body.get("path") or ""))
        return {"ok": True}

    @app.post("/hub/machines")
    def add_machine(request: Request, body: dict = Body(...)) -> dict:
        """Reach a machine for the first time, and remember it.

        What it serves is shown under this hub's own address, so a machine
        you add is trusted as this one is. That is why adding one is not a
        link: a link is something any page can make your browser follow.
        """
        if "origin" in request.headers and not local_origin(request.headers):
            raise HTTPException(403, "machines are added from the hub's own page")
        try:
            machine = hub.reach(str(body.get("host") or ""))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"url": machine.url, "where": machine.where}

    @app.get("/hub/reach")
    def reach(host: str = "") -> Response:
        """Go to a machine the hub knows, opening the tunnel again if it has
        dropped. A link, like `/hub/go`."""
        if host.strip() not in hub.machines:
            return HTMLResponse(_failure(host, "the hub does not know that machine; add it from the list", "../"), status_code=404)
        try:
            machine = hub.reach(host)
        except (ValueError, RuntimeError) as exc:
            return HTMLResponse(_failure(host, str(exc), "../"), status_code=502)
        return RedirectResponse("../" + machine.url, status_code=303)

    @app.post("/hub/forget")
    def forget(body: dict = Body(...)) -> dict:
        hub.forget(str(body.get("host") or ""))
        return {"ok": True}

    # -- everything else, under one address ---------------------------------

    clients: dict[str, httpx.AsyncClient] = {}

    def client_for(sock: Path) -> httpx.AsyncClient:
        """One pool of connections to a socket, kept between requests."""
        key = str(sock)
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

    async def reached(slug: str) -> Path:
        """This end of the tunnel to a machine, with the tunnel up."""
        machine = hub.machine(slug)
        if machine is None:
            raise HTTPException(404, "the hub does not know a machine by that name")
        try:
            return (await run_in_threadpool(hub.reach, machine.host)).socket
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(502, str(exc)) from exc

    async def relay(request: Request, sock: Path, path: str, again, name: str, back: str) -> Response:
        """Pass a request to what listens on `sock`, and its answer back.

        `again` brings the far end back when it has gone, a stopped project or
        a dropped tunnel, and the request is then sent once more.
        """
        headers = [(k, v) for k, v in request.headers.raw if k.decode("latin-1").lower() not in HOP_BY_HOP]
        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers

        async def send(to: Path) -> httpx.Response:
            upstream = client_for(to).build_request(
                request.method,
                httpx.URL(path="/" + path, query=request.url.query.encode()),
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

        async def body():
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

    async def relay_socket(ws: WebSocket, ready, path: str) -> None:
        """A WebSocket, passed through: a terminal, here or a machine away."""
        from websockets.asyncio.client import unix_connect
        from websockets.exceptions import ConnectionClosed

        if not local_origin(ws.headers):
            await ws.close(code=1008)
            return
        try:
            sock = await ready()
        except HTTPException:
            await ws.close(code=1008)
            return
        query = ws.url.query
        try:
            upstream = await unix_connect(
                str(sock),
                f"ws://localhost/{path}" + (f"?{query}" if query else ""),
                # This end checked the page's origin; the far end checks ours.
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

    EVERY = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

    @app.get("/p/{slug}")
    def to_the_project(slug: str) -> Response:
        # The UI's addresses are relative to the page's directory.
        return RedirectResponse(f"{slug}/", status_code=308)

    @app.api_route("/p/{slug}/{path:path}", methods=EVERY)
    async def through(slug: str, path: str, request: Request) -> Response:
        back = "../" * (2 + path.count("/"))
        project = hub.by_slug(slug)
        if project is None:
            return HTMLResponse(_failure(slug, "the hub has not opened a project by that name", back), status_code=404)
        return await relay(request, project.socket, path, lambda: started(slug), str(project.repo), back)

    @app.websocket("/p/{slug}/{path:path}")
    async def through_socket(ws: WebSocket, slug: str, path: str) -> None:
        await relay_socket(ws, lambda: started(slug), path)

    @app.get("/m/{name}")
    def to_the_machine(name: str) -> Response:
        return RedirectResponse(f"{name}/", status_code=308)

    @app.api_route("/m/{name}/{path:path}", methods=EVERY)
    async def across(name: str, path: str, request: Request) -> Response:
        back = "../" * (2 + path.count("/"))
        machine = hub.machine(name)
        if machine is None:
            return HTMLResponse(_failure(name, "the hub does not know a machine by that name", back), status_code=404)
        return await relay(request, machine.socket, path, lambda: reached(name), machine.host, back)

    @app.websocket("/m/{name}/{path:path}")
    async def across_socket(ws: WebSocket, name: str, path: str) -> None:
        await relay_socket(ws, lambda: reached(name), path)

    @app.on_event("shutdown")
    async def stop_all() -> None:
        for client in clients.values():
            await client.aclose()
        await run_in_threadpool(hub.shutdown)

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
  .machines { display: flex; flex-wrap: wrap; gap: .2em 1.1em; align-items: baseline; margin: 0; }
  .machines .here { font-weight: 600; }
  .machines .down { color: var(--ink-2); }
  .machines input { width: 14em; }
  .machines .forget { color: var(--ink-2); cursor: pointer; background: none; border: 0; font: inherit; padding: 0 .2em; }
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
  <nav class="machines intro" id="machines" aria-label="machines"><span class="here" id="where">this machine</span></nav>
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
// Every address here is relative: this page is served at / and, through
// another machine's hub, at /m/<host>/.
const list = document.getElementById('repos')
const status = document.getElementById('status')
const find = document.getElementById('find')
const nav = document.getElementById('machines')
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
    if (r.working) li.append(el('span', 'state', r.working + (r.working === 1 ? ' agent' : ' agents') + ' working'))
    li.append(el('span', 'where', r.repo))
    if (r.running) {
      const stop = el('button', 'btn quiet', 'stop')
      stop.title = r.working ? 'Stops its agents and its terminals too' : 'Stops its Galley, and any terminal open in it'
      stop.onclick = () => post('hub/stop', { path: r.repo }).then(() => load(false))
      li.append(stop)
    }
    list.append(li)
  })
}

function post(url, body) {
  return fetch(url, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) })
}

function machines(body) {
  // Not while you are typing a machine's name into it.
  if (nav.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return
  nav.replaceChildren()
  // Reached through another hub, this page sits at .../m/<host>/ and the hub
  // you came from is two steps up.
  if (/\\/m\\/[^/]+\\/$/.test(location.pathname)) {
    const back = el('a', '', '\\u2190 back')
    back.href = '../../'
    nav.append(back)
    fetch('../../hub/repos').then((r) => r.json()).then((outer) => { back.textContent = '\\u2190 ' + outer.where }).catch(() => {})
  }
  nav.append(el('span', 'here', body.where))
  for (const m of body.machines) {
    const one = el('span')
    const link = el('a', m.up ? '' : 'down', m.where || m.host)
    link.href = 'hub/reach?host=' + encodeURIComponent(m.host)
    link.title = m.host + (m.up ? '' : ' \\u2014 not connected; opening it connects')
    const forget = el('button', 'forget', '\\u00d7')
    forget.title = 'Forget ' + m.host + '. Nothing on it is stopped.'
    forget.onclick = () => post('hub/forget', { host: m.host }).then(() => load(false))
    one.append(link, forget)
    nav.append(one)
  }
  const add = el('button', 'btn quiet', '+ another machine')
  add.onclick = () => {
    const field = el('input', 'field')
    field.placeholder = 'user@host, as for ssh'
    field.autocomplete = 'off'
    field.onkeydown = async (e) => {
      if (e.key === 'Escape') {
        field.remove()
        add.hidden = false
      }
      const host = field.value.trim()
      if (e.key !== 'Enter' || !host) return
      say('connecting to ' + host + '\\u2026')
      field.disabled = true
      try {
        const res = await post('hub/machines', { host })
        const body = await res.json()
        if (!res.ok) throw new Error(body.detail || res.statusText)
        window.location = body.url
      } catch (err) {
        say(String(err.message || err), true)
        field.disabled = false
        field.focus()
      }
    }
    add.hidden = true
    nav.append(field)
    field.focus()
  }
  nav.append(add)
}

async function load(rescan) {
  if (rescan) say('looking\\u2026')
  try {
    const body = await (await fetch('hub/repos' + (rescan ? '?rescan=true' : ''))).json()
    repos = body.repos
    document.getElementById('roots').textContent = 'searching ' + body.roots.join(' \\u00b7 ')
    document.getElementById('tunnel').textContent = 'ssh -N -L 8120:' + body.reach.socket + ' ' + body.reach.login
    document.title = 'galley \\u00b7 ' + body.where
    machines(body)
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
// Agents finish and projects stop while this page sits in a tab.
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
