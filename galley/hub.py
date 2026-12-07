"""The hub: one page that lists every git repository on this machine and opens
any of them in its own Galley.

A Galley serves one repository. The hub does not change that; it starts one
Galley per repository on demand, each on its own port, and sends the browser
there. A repository without a `galley.local.toml` gets a generated config under
the hub's data directory, so opening a repository never writes into it.

The hub binds to loopback only, like Galley itself: anyone who can reach it can
start an agent in any repository it lists.
"""

from __future__ import annotations

import contextlib
import hashlib
import html
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .config import BILLING_ENV_VARS, CONFIG_NAME

#: Where the hub keeps generated configs, project state, logs and the registry.
HOME_ENV_VAR = "GALLEY_HUB_HOME"

#: The first port a project may be given. The hub itself uses 8124.
FIRST_PROJECT_PORT = 8130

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


@dataclass
class Project:
    """One repository the hub has opened at least once."""

    repo: Path
    port: int
    config: Path
    pid: int | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def as_dict(self) -> dict:
        return {"repo": str(self.repo), "port": self.port, "config": str(self.config), "pid": self.pid}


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


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # As uvicorn binds. Without it a port the project held a moment ago is
        # still in TIME_WAIT, reads as taken, and the project moves to a new
        # port, which breaks every bookmark to it.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def answers(port: int) -> bool:
    """Whether a Galley is serving on this port."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=1) as r:
            return r.status == 200
    except OSError:
        return False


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
            project = Project(Path(item["repo"]), int(item["port"]), Path(item["config"]), item.get("pid"))
            out[str(project.repo)] = project
        return out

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
            running = bool(project and answers(project.port))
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
        taken = {p.port for p in self.projects.values()}
        port = FIRST_PROJECT_PORT
        while port in taken or not port_is_free(port):
            port += 1
        project = Project(repo, port, config)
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
            if answers(project.port):
                return project
            if not port_is_free(project.port):
                # Something else took the port since it was assigned.
                project.port = max(p.port for p in self.projects.values()) + 1
                while not port_is_free(project.port):
                    project.port += 1
            log = self.data / "projects" / slug_for(repo) / "galley.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            env = os.environ.copy()
            for var in BILLING_ENV_VARS:
                env.pop(var, None)
            env["GALLEY_HUB_URL"] = os.environ.get("GALLEY_HUB_URL", "")
            with open(log, "ab") as out:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "galley", "--config", str(project.config),
                     "--port", str(project.port), "--bind", "127.0.0.1"],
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
                if answers(project.port):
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
        return {"roots": [str(r) for r in hub.roots], "repos": hub.repos(rescan)}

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
        return {"url": project.url, "port": project.port, "config": str(project.config)}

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

    @app.on_event("shutdown")
    def stop_all() -> None:
        hub.shutdown()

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
  <p class="intro">every repository on this machine, each one a click from its own galley.</p>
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
