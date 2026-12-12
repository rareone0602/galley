"""Load and validate `galley.local.toml`.

A Galley is one git repository plus the things that repository happens to have.
Only the repository is required. A companion codebase, a remote to publish to,
a LaTeX root — each is named here when the project has one, and its absence is
an ordinary state rather than a misconfiguration.

Two things are checked hard at startup, because both fail silently otherwise:
an inherited API key (which bills the API instead of your subscription), and a
paper repo that is not actually a git repository.
"""

from __future__ import annotations

import contextlib
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import cast

CONFIG_NAME = "galley.local.toml"
PROJECT_INTERNAL = frozenset({".git", ".worktrees", ".galley"})

# A parent Git invocation (including a hook) can otherwise redirect a child
# away from the repository selected by its working directory.
GIT_ENV_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX", "GIT_NAMESPACE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
)

# If either of these is in the parent environment, the Agent SDK's child process
# inherits it and bills per token instead of using the logged-in subscription.
BILLING_ENV_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CODEX_API_KEY", "OPENAI_API_KEY")

#: The Codex counterpart. `codex exec` honors `CODEX_API_KEY` ahead of the
#: ChatGPT login, which would bill the API instead of the subscription. It is
#: stripped from Codex's environment, and `forced_login_method` makes the CLI
#: refuse to run on anything but the ChatGPT login.
#: Variables that describe *another* Claude Code session — the one you started
#: Galley from, if you started it from inside one. The agent here is its own
#: session and must not inherit someone else's identity, its message channel,
#: or its effort setting, which would quietly override the configured one.
#: `CLAUDE_CONFIG_DIR` is deliberately not in this list: that one is a setting,
#: not an identity, and stripping it would break a deliberately relocated
#: configuration.
SESSION_ENV_VARS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_BRIDGE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_EFFORT",
    "CLAUDE_PID",
)


class ConfigError(RuntimeError):
    """Raised for a configuration problem the user must fix before starting."""


def project_relative(rel: str) -> None:
    """Check the original spelling before pathlib can collapse components."""
    if "\0" in rel or any(part in ("", ".", "..") for part in rel.split("/")):
        raise ValueError("expected a canonical project-relative path")


def checked_main_tex(repo: Path, name: object) -> Path:
    """The root can be absent, but must always name a file in this checkout."""
    try:
        if not isinstance(name, str) or name.startswith("-") or "\\" in name:
            raise ValueError
        project_relative(name)
        root = repo.resolve()
        target = root / name
        resolved = target.resolve().relative_to(root)
        if (PROJECT_INTERNAL.intersection(Path(name).parts + resolved.parts)
                or target.suffix.lower() == ".pdf" or target.is_dir()):
            raise ValueError
        return target
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError("[paper] main_tex must be a relative source path inside paper_repo") from exc


@dataclass(frozen=True)
class Paths:
    paper_repo: Path
    state_dir: Path
    #: A codebase mounted beside the paper so the agent can read what the
    #: experiments did before it describes them. Most projects have no such
    #: thing, so it is None unless the config names one.
    code_mirror: Path | None = None
    #: A directory of skills the agent may use — operational habits you write
    #: down once and improve as you notice what it keeps getting wrong. Galley
    #: ships one and this points at it unless you name another; it is a local
    #: plugin directory, `<dir>/skills/<name>/SKILL.md`.
    skills_dir: Path | None = None
    #: Where the work the paper describes actually landed: outputs, run
    #: records, measured numbers. Read-only, like the codebase, and separate
    #: from it because on a real machine they are not in the same place — a
    #: repository lives in $HOME and its outputs live on a scratch filesystem
    #: behind a symlink, which resolves outside anything the codebase grants.
    #: A paper whose numbers are typed in by hand has none of these.
    artefacts: tuple[Path, ...] = ()
    #: Directories outside the worktree the agent may write to: a scratch
    #: area for runs, a results directory, the codebase itself when the
    #: research needs the agent to change it. Empty by default, so nothing
    #: outside the worktree is writable unless it is named here.
    writable: tuple[Path, ...] = ()

    @property
    def readable(self) -> tuple[Path, ...]:
        """Everything outside the worktree the agent may read.

        This is the single owner of that list. `add_dirs` is what grants access,
        and both the SDK options and the sentence the agent is told about its
        surroundings are built from here, so they cannot drift apart. A
        writable directory is readable as well.
        """
        mirror = (self.code_mirror,) if self.code_mirror is not None else ()
        found: list[Path] = []
        for directory in (*mirror, *self.artefacts, *self.writable):
            if directory not in found:
                found.append(directory)
        return tuple(found)


@dataclass(frozen=True)
class Paper:
    main_branch: str = "master"
    #: The remote you publish to. Overleaf's git bridge is the case this was
    #: built for — one branch, no force-push, a second writer in the web
    #: editor — but any ordinary remote behaves the same way, and a project
    #: with no remote at all is a normal state.
    publish_remote: str = "origin"
    publish_branch: str = "master"
    #: The file latexmk compiles. A project that builds no PDF leaves it
    #: pointing at nothing, and the LaTeX half of Galley reports itself
    #: unavailable rather than failing when pressed.
    main_tex: str = "main.tex"


@dataclass(frozen=True)
class Server:
    bind: str = "127.0.0.1"
    port: int = 8124


@dataclass(frozen=True)
class Usage:
    """Whether to keep a local record of how the workbench is used.

    On by default because it exists to answer questions about your own tool
    that are otherwise guesswork, and because it never leaves this machine —
    there is no reporting endpoint and no third party. It records what you did
    and never what you wrote; `galley usage` prints it and
    `galley usage --forget` deletes it.
    """

    enabled: bool = True


@dataclass(frozen=True)
class Config:
    paths: Paths
    paper: Paper
    server: Server
    source: Path
    usage: Usage = Usage()
    quick_model: str = "opus"

    @property
    def db_path(self) -> Path:
        return self.paths.state_dir / "galley.db"

    @property
    def worktrees_dir(self) -> Path:
        return self.paths.paper_repo / ".worktrees"

    @property
    def main_tex_path(self) -> Path:
        return checked_main_tex(self.paths.paper_repo, self.paper.main_tex)

    @property
    def builds_a_pdf(self) -> bool:
        """Whether this project has the LaTeX root it says it has.

        The one owner of that question: compiling, SyncTeX and the completion
        index all only mean something when it is true, and the UI hides them
        rather than offering a button that cannot work.
        """
        return self.main_tex_path.is_file()


#: Names the config file for a Galley started without `--config`. Set by the
#: `--reload` path, because uvicorn's reloader re-imports the app in a fresh
#: process that never saw the command line.
CONFIG_ENV_VAR = "GALLEY_CONFIG"


def find_config(start: Path | None = None) -> Path:
    named = os.environ.get(CONFIG_ENV_VAR)
    if named:
        candidate = Path(named).expanduser().resolve()
        if not candidate.is_file():
            raise ConfigError(f"{CONFIG_ENV_VAR} points at {candidate}, which is not a file")
        return candidate
    here = (start or Path.cwd()).resolve()
    for d in [here, *here.parents]:
        candidate = d / CONFIG_NAME
        if candidate.is_file():
            return candidate
    raise ConfigError(
        f"no {CONFIG_NAME} found in {here} or any parent. "
        f"Copy galley.example.toml to {CONFIG_NAME} and edit it."
    )


BUNDLED_SKILLS = Path(__file__).resolve().parent.parent / "galley-skills"


def check_state_dir(path: Path, *, create: bool = False) -> None:
    """Check the lexical path, including the state directory itself."""
    from .services.files import pinned_parent

    try:
        with pinned_parent(path / "galley.db", create=create):
            pass
    except FileNotFoundError as exc:
        if create:
            raise ConfigError(f"could not create state_dir {path}") from exc
    except (OSError, ValueError) as exc:
        raise ConfigError(f"invalid state_dir {path}: expected directories without symlinks") from exc


def load(path: Path | None = None, *, notices: bool = True, create_state: bool = True) -> Config:
    path = (path or find_config()).resolve()
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    root = path.parent

    def _path(section: dict[str, object], key: str) -> Path | None:
        """A path from the config, relative ones taken from beside the file."""
        value = section.get(key)
        if value is None:
            return None
        named = Path(str(value)).expanduser()
        if key == "state_dir":
            return root / named  # Resolving here would erase a symlink before the descriptor walk.
        return named if named.is_absolute() else (root / named).resolve()

    def _required(section: dict[str, object], key: str) -> Path:
        value = _path(section, key)
        if value is None:
            raise ConfigError(f"{path}: [paths] {key} is required")
        return value

    def _path_list(section: dict[str, object], key: str) -> tuple[Path, ...]:
        """A list of paths, or a single one written without the brackets."""
        value = section.get(key)
        if value is None:
            return ()
        items = cast("list[object] | tuple[object, ...]", value) if isinstance(value, (list, tuple)) else [value]
        return tuple(
            found
            for found in (_path({key: item}, key) for item in items)
            if found is not None
        )

    paths_raw = raw.get("paths", {})
    paths = Paths(
        paper_repo=_required(paths_raw, "paper_repo").resolve(),
        state_dir=_path(paths_raw, "state_dir") or (root / ".galley"),
        code_mirror=_path(paths_raw, "code_mirror"),
        # Galley's own, unless the config points elsewhere. Absent if neither
        # exists, which is an ordinary state: skills are a habit, not a
        # requirement.
        skills_dir=_path(paths_raw, "skills_dir") or (
            BUNDLED_SKILLS if BUNDLED_SKILLS.is_dir() else None
        ),
        artefacts=_path_list(paths_raw, "artefacts"),
        writable=_path_list(paths_raw, "writable"),
    )

    p = raw.get("paper", {})
    paper = Paper(
        main_branch=p.get("main_branch", "master"),
        # `overleaf_*` were the original names, from the one project this was
        # built against, whose remote *is* the Overleaf git bridge. They still
        # load, and `validate` says so once, so an existing config keeps working.
        publish_remote=p.get("publish_remote", p.get("overleaf_remote", "origin")),
        publish_branch=p.get("publish_branch", p.get("overleaf_branch", "master")),
        main_tex=p.get("main_tex", "main.tex"),
    )

    s = raw.get("server", {})
    server = Server(bind=s.get("bind", "127.0.0.1"), port=int(s.get("port", 8124)))

    usage = Usage(enabled=bool(raw.get("usage", {}).get("enabled", True)))
    model = raw.get("quick", {}).get("model") or raw.get("agent", {}).get("quick_model")
    cfg = Config(paths, paper, server, path, usage, str(model or Config.quick_model))
    validate(cfg, raw_paper=p, notices=notices)
    check_state_dir(cfg.paths.state_dir, create=create_state)
    return cfg


#: Config keys that changed name when Galley stopped assuming Overleaf.
RENAMED_KEYS = {"overleaf_remote": "publish_remote", "overleaf_branch": "publish_branch"}


def validate(
    cfg: Config, raw_paper: dict[str, object] | None = None, *, notices: bool = True
) -> None:
    """Fail loudly and early, rather than halfway through a request."""
    raw_paper = raw_paper or {}
    for old, new in RENAMED_KEYS.items():
        if notices and old in raw_paper:
            print(
                f"galley: [paper] {old} is the old name for {new}; both load, "
                f"but rename it in {cfg.source.name} and this notice goes away."
            )

    leaked = [v for v in BILLING_ENV_VARS if os.environ.get(v)]
    if leaked:
        raise ConfigError(
            f"{', '.join(leaked)} is set in this environment. Galley strips it "
            "from the agent's child process, but its presence here means your "
            "shell would bill the API rather than your Claude subscription. "
            "Unset it and start again."
        )

    if not (cfg.paths.paper_repo / ".git").exists():
        raise ConfigError(f"paper_repo {cfg.paths.paper_repo} is not a git repository")
    checked_main_tex(cfg.paths.paper_repo, cfg.paper.main_tex)
    # Named but absent is a mistake worth stopping for; not named at all is not.
    if cfg.paths.code_mirror is not None and not cfg.paths.code_mirror.is_dir():
        raise ConfigError(f"code_mirror {cfg.paths.code_mirror} does not exist")
    if cfg.paths.skills_dir is not None and not cfg.paths.skills_dir.is_dir():
        raise ConfigError(f"skills_dir {cfg.paths.skills_dir} does not exist")
    for artefacts in cfg.paths.artefacts:
        # These are the likeliest path in the file to go stale: a scratch
        # filesystem is reaped, and a directory the agent is told to read and
        # cannot is worse than one it was never offered.
        if not artefacts.is_dir():
            raise ConfigError(f"[paths] artefacts names {artefacts}, which does not exist")
    for writable in cfg.paths.writable:
        if not writable.is_dir():
            raise ConfigError(f"[paths] writable names {writable}, which does not exist")
    if notices and cfg.server.bind not in ("127.0.0.1", "localhost", "::1"):
        # Not fatal, but this port can spawn agents and write files in the
        # paper repo, so it should never be a surprise.
        import warnings

        warnings.warn(
            f"galley is bound to {cfg.server.bind}, not loopback: anyone who "
            "can reach this port can spawn agents and write to the paper repo.",
            stacklevel=2,
        )



def child_env() -> dict[str, str]:
    """The environment for a Galley child process.

    The billing keys, which would charge the API instead of your subscription,
    for Claude and for Codex alike. And anything naming the Claude Code session Galley itself was started from
    — start Galley from inside one and the agent would otherwise inherit that
    session's id, its message socket and its effort level. Git must also
    discover the checkout from its own working directory.
    """
    env = os.environ.copy()
    for var in (*BILLING_ENV_VARS, *SESSION_ENV_VARS, *GIT_ENV_VARS):
        env.pop(var, None)
    return env


# A cancelled task cannot interrupt a worker thread inside communicate().
# Each build worker sets its own event in the child command's context.
child_cancel: ContextVar[threading.Event | None] = ContextVar("child_cancel", default=None)


_REAP_SECONDS = 1.0
COMPILERS = ("latexmk", "latexdiff")
_COMPILER_FD = "GALLEY_COMPILER_FD"


@dataclass(frozen=True)
class _CompilerGroup:
    pid: int
    start: int

    @classmethod
    def identify(cls, pid: int, owner: int | None = None) -> _CompilerGroup | None:
        try:
            # comm can contain spaces and closing parentheses. Fields after it
            # start at 3 (state). Check parent, group, session and starttime.
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
            if (pid <= 1 or int(fields[2]) != pid or int(fields[3]) != pid
                    or (owner is not None and int(fields[1]) != owner)):
                return None
            return cls(pid, int(fields[19]))
        except (OSError, IndexError, ValueError):
            return None

    def _owned(self) -> bool:
        leader = self.identify(self.pid)
        if leader is not None:
            return self == leader
        # A session survives its leader. A remaining member must belong to
        # both the original session and group, and cannot predate the leader.
        # Never fall back to a member if a different process owns the PID.
        if self.pid <= 1 or Path(f"/proc/{self.pid}").exists():
            return False
        try:
            os.killpg(self.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                if entry.stat().st_uid != os.getuid():
                    continue
                fields = (entry / "stat").read_bytes().rsplit(b") ", 1)[1].split()
                if int(fields[2]) == int(fields[3]) == self.pid and int(fields[19]) >= self.start:
                    return not Path(f"/proc/{self.pid}").exists()
            except (OSError, IndexError, ValueError):
                continue
        return False

    def kill(self, *, wait: bool = True) -> None:
        deadline = time.monotonic() + _REAP_SECONDS
        while self._owned():
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            if not wait:
                return
            # Normally the supervisor or init reaps the group. If the caller
            # is itself a subreaper, collect only children of this group.
            with contextlib.suppress(ChildProcessError):
                if os.waitpid(-self.pid, os.WNOHANG)[0]:
                    continue
            if time.monotonic() >= deadline:
                raise subprocess.SubprocessError("compiler group did not exit after SIGKILL")
            time.sleep(0.01)


def _stop_group(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str], *, grace: float = 0.25,
    compiler: _CompilerGroup | None = None,
) -> None:
    """Bound both the leader wait and collection of adopted group members."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)
    if compiler is not None:
        # A stopped supervisor cannot forward TERM. Kill the independently
        # verified session first, then let the supervisor reap its children.
        compiler.kill(wait=False)
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, subprocess.TimeoutExpired):
                proc.send_signal(signal.SIGCONT)
                proc.wait(timeout=_REAP_SECONDS)
        if proc.poll() is not None:
            return
    # A helper can ignore TERM, even after the leader has exited.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    deadline = time.monotonic() + _REAP_SECONDS
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_REAP_SECONDS)
    with contextlib.suppress(ProcessLookupError):
        while time.monotonic() < deadline:
            with contextlib.suppress(ChildProcessError):
                if os.waitpid(-proc.pid, os.WNOHANG)[0]:
                    continue
            os.killpg(proc.pid, 0)
            time.sleep(0.01)


def compiler_supervisor(owner: int) -> list[str]:
    return [sys.executable, "-I", "-S", str(Path(__file__).resolve()), "--compiler", str(owner)]


def _supervise_compiler(owner: int, argv: list[str]) -> int:
    """Own and reap TeX's group even if the project server stops responding."""
    import ctypes

    # Linux PR_SET_CHILD_SUBREAPER. Only this small process adopts helpers,
    # so a threaded server never waits on another worker's or terminal's PID.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "cannot supervise compiler descendants")
    stopping = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    if os.getppid() != owner or stopping:
        return 1
    # The wrapper keeps its PID across exec and cannot start TeX until the
    # project has independently verified and acknowledged this group.
    fd = int(os.environ.pop(_COMPILER_FD))
    proc = subprocess.Popen(
        [sys.executable, "-I", "-S", __file__, "--start-compiler", str(fd), *argv],
        start_new_session=True, pass_fds=(fd,),
    )
    try:
        group = _CompilerGroup.identify(proc.pid, os.getpid())
        if group is None:
            raise RuntimeError("cannot identify compiler group")
        os.write(fd, f"{group.pid} {group.start}".encode())
        os.close(fd)
        while not stopping and os.getppid() == owner:
            try:
                return proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
        return 1
    finally:
        # Also collect background helpers left behind by a successful leader.
        # ECHILD means that the process group is no longer ours.
        with contextlib.suppress(ChildProcessError):
            os.waitid(os.P_PGID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            _stop_group(proc)


def run_child(
    argv: list[str], *, timeout: float, cwd: Path | None = None, env_extra: dict[str, str] | None = None,
    stdin: int | None = None, git_index: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Keep a timed-out command's helpers from outliving their scratch tree."""
    env = child_env()
    if env_extra:
        env.update((k, v) for k, v in env_extra.items() if k not in GIT_ENV_VARS)
    if git_index is not None:
        env["GIT_INDEX_FILE"] = str(git_index)
    cancel = child_cancel.get()
    if cancel is not None and cancel.is_set():
        raise subprocess.SubprocessError("build cancelled")
    supervised = sys.platform == "linux" and argv[0] in COMPILERS
    command = [*compiler_supervisor(os.getpid()), *argv] if supervised else argv
    compiler: _CompilerGroup | None = None
    with contextlib.ExitStack() as stack:
        channel = report = None
        if supervised:
            channel, report = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            stack.enter_context(channel)
            stack.enter_context(report)
            env[_COMPILER_FD] = str(report.fileno())
        proc = subprocess.Popen(
            command, cwd=cwd, env=env, start_new_session=True, stdin=stdin,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            pass_fds=(report.fileno(),) if report is not None else (),
        )
        # Popen.__exit__ performs an unbounded wait even after a timed wait
        # fails. Close the pipes explicitly and keep every wait bounded.
        assert proc.stdout is not None and proc.stderr is not None
        stack.enter_context(proc.stdout)
        stack.enter_context(proc.stderr)
        try:
            deadline = time.monotonic() + timeout
            if channel is not None and report is not None:
                report.close()
                ready = select.poll()
                ready.register(channel, select.POLLIN)
                while True:
                    remaining = deadline - time.monotonic()
                    if cancel is not None and cancel.is_set():
                        raise subprocess.SubprocessError("build cancelled")
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    if ready.poll(max(1, int(min(remaining, 0.2) * 1000))):
                        break
                packet = channel.recv(128).split()
                if len(packet) != 2 or not all(part.isdigit() for part in packet):
                    raise subprocess.SubprocessError("compiler supervisor did not report its group")
                pid, start = map(int, packet)
                group = _CompilerGroup(pid, start)
                if group != _CompilerGroup.identify(pid, proc.pid):
                    raise subprocess.SubprocessError("compiler process identity changed")
                compiler = group
                channel.sendall(b"1")
                channel.close()
            while True:
                remaining = deadline - time.monotonic()
                try:
                    monitor = cancel is not None or compiler is not None
                    stdout, stderr = proc.communicate(timeout=min(0.2, remaining) if monitor else remaining)
                    if cancel is not None and cancel.is_set():
                        raise subprocess.SubprocessError("build cancelled")
                    break
                except subprocess.TimeoutExpired as exc:
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(argv, timeout, exc.output, exc.stderr) from exc
                    if cancel is not None and cancel.is_set():
                        raise subprocess.SubprocessError("build cancelled") from None
                    if compiler is not None and proc.poll() is not None:
                        # A helper can retain both pipes after supervisor death.
                        compiler.kill()
        except BaseException:
            if not supervised or proc.poll() is None:
                _stop_group(proc, grace=2.0 if supervised else 0.25, compiler=compiler)
            raise
        finally:
            # EOF alone is no proof of cleanup. The supervisor may have been
            # killed while the compiler was still running with closed pipes.
            if compiler is not None:
                compiler.kill()
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


if __name__ == "__main__" and sys.argv[1:2] == ["--compiler"]:
    sys.exit(_supervise_compiler(int(sys.argv[2]), sys.argv[3:]))

if __name__ == "__main__" and sys.argv[1:2] == ["--start-compiler"]:
    control = int(sys.argv[2])
    if os.read(control, 1) != b"1":
        sys.exit(1)
    os.close(control)
    os.execvp(sys.argv[3], sys.argv[3:])
