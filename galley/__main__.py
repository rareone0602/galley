"""`galley` — start the backend, or read back how you have been using it."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
import zlib
from pathlib import Path
from io import TextIOWrapper
from typing import BinaryIO, cast

import uvicorn

from .config import CONFIG_ENV_VAR, Config, ConfigError, child_env, load


class Arguments(argparse.Namespace):
    config: Path | None
    port: int | None
    bind: str | None
    uds: Path | None
    reload: bool
    command: str | None
    root: list[Path] | None
    stop: bool
    socket: str | None
    detach: bool
    host: str
    local_port: int | None
    no_browser: bool
    forget: str | None
    json: bool
    days: float


def main() -> int:
    # A line is for whoever is waiting on it: `connect` reads the socket a
    # far hub prints, and a log is read while the server still runs.
    stdout = sys.stdout
    if isinstance(stdout, TextIOWrapper):
        cast("TextIOWrapper[BinaryIO]", stdout).reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(prog="galley", description="Galley backend")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--bind", type=str, default=None)
    parser.add_argument(
        "--uds",
        type=Path,
        default=None,
        help="listen on this Unix socket instead of a port (how the hub runs each project)",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="development mode with Vite on 5173 and automatic backend restarts",
    )

    sub = parser.add_subparsers(dest="command")
    look = sub.add_parser(
        "usage",
        help="what you have been doing with the workbench",
        description=(
            "A local record of how you use Galley, kept so it can be made "
            "better. It holds no sentence of the paper and never leaves this "
            "machine."
        ),
    )
    look.add_argument("--days", type=float, default=30, help="how far back to look")
    look.add_argument("--json", action="store_true", help="the report as data")
    look.add_argument(
        "--forget",
        nargs="?",
        const="all",
        metavar="DAYS",
        help="delete the record: everything, or everything older than DAYS",
    )
    hub = sub.add_parser(
        "hub",
        help="list every repository on this machine and open any of them",
        description=(
            "Serve one page that lists the git repositories under the roots and "
            "starts a Galley for whichever you open, each under /p/<name>/."
        ),
    )
    hub.add_argument("--port", type=int, default=8124, help="the hub's own port")
    hub.add_argument(
        "--socket",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help=(
            "listen on a Unix socket only you can reach instead of a port: "
            "what a shared machine needs, and what `galley connect` tunnels to"
        ),
    )
    hub.add_argument(
        "--detach",
        action="store_true",
        help="with --socket: start the hub if it is not running, print its socket, and return",
    )
    hub.add_argument(
        "--stop",
        action="store_true",
        help="stop the hub that --socket started, and every Galley it runs",
    )
    hub.add_argument(
        "--root",
        type=Path,
        action="append",
        help="where to look for repositories (repeatable; default: your home directory)",
    )
    connect = sub.add_parser(
        "connect",
        help="open the hub of another machine, over SSH",
        description=(
            "Start the hub on HOST if it is not running, forward a local port "
            "to its socket over SSH, and open it in the browser. SSH is the "
            "login: you reach exactly what your account on HOST can. Closing "
            "the tunnel leaves the hub running."
        ),
    )
    connect.add_argument("host", help="as you would give it to ssh: a name from ~/.ssh/config, or user@address")
    connect.add_argument("--local-port", type=int, default=None, help="default: one derived from HOST, so bookmarks hold")
    connect.add_argument("--no-browser", action="store_true", help="print the address and do not open it")
    args = parser.parse_args(namespace=Arguments())

    if args.command == "hub":
        return _hub(args)
    if args.command == "connect":
        return _connect(args)

    try:
        cfg = load(args.config)
    except ConfigError as exc:
        print(f"galley: {exc}", file=sys.stderr)
        return 2

    if args.command == "usage":
        return _usage(cfg, args)

    host = args.bind or cfg.server.bind
    port = args.port or cfg.server.port
    # Where to listen: a socket when one is named, a port otherwise.
    uds = str(args.uds) if args.uds else None
    print(f"galley: paper  {cfg.paths.paper_repo}")
    if cfg.paths.code_mirror is not None:
        print(f"galley: code   {cfg.paths.code_mirror}")
    if not cfg.builds_a_pdf:
        print(
            f"galley: no {cfg.paper.main_tex} in the paper — the PDF, SyncTeX "
            "and LaTeX completion are off for this project"
        )
    print(f"galley: config {cfg.source}")
    print(f"galley: serving on {args.uds}" if args.uds else f"galley: serving on http://{host}:{port}")

    if args.reload:
        # The reloader runs the app in a fresh process, which never saw this
        # command line — hence an import string and the config in the
        # environment, rather than the object we already built.
        os.environ[CONFIG_ENV_VAR] = str(cfg.source)
        print("galley: reloading on changes under galley/")
        uvicorn.run(
            "galley.app:create_dev_app",
            factory=True,
            host=host, port=port, uds=uds,
            reload=True,
            reload_dirs=[str(Path(__file__).resolve().parent)],
            log_level="info",
        )
        return 0

    from .app import create_app

    uvicorn.run(create_app(cfg), host=host, port=port, uds=uds, ws_per_message_deflate=False,
                timeout_graceful_shutdown=5, log_level="info")
    return 0


def _stop_hub(pidfile: Path) -> int | None:
    from .hub import ProcessIdentity, process_identity

    try:
        expected = ProcessIdentity.model_validate_json(pidfile.read_bytes(), strict=True)
        pid, argv = expected.pid, expected.argv
        # Both python -m galley and the installed console script run under
        # Python. A similar command or an old PID-only record is insufficient.
        module = argv[1:4] == ["-m", "galley", "hub"]
        script = len(argv) >= 3 and Path(argv[1]).name == "galley" and argv[2] == "hub"
        if pid <= 1 or not (module or script) or "--stop" in argv:
            return None
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            fd = os.pidfd_open(pid)
            try:
                if process_identity(pid) != expected:
                    return None
                signal.pidfd_send_signal(fd, signal.SIGTERM)
            finally:
                os.close(fd)
        elif process_identity(pid) == expected:
            os.kill(pid, signal.SIGTERM)
        else:
            return None
        return pid
    except (OSError, ValueError, OverflowError):
        return None


def _hub(args: Arguments) -> int:
    """Serve the hub until interrupted. It stops every Galley it started."""
    from . import hub as hubmod

    roots = [r.expanduser() for r in (args.root or [Path.home()])]
    pidfile = hubmod.home() / "hub.pid"
    if args.stop:
        pid = _stop_hub(pidfile)
        if pid is not None:
            print(f"galley hub: stopped {pid}")
        else:
            print("galley hub: no verified running hub")
        return 0
    if args.detach and args.socket is None:
        print("galley hub: --detach needs --socket", file=sys.stderr)
        return 2

    # One hub an account, whichever way it was asked for: the service on its
    # port and `galley connect` from elsewhere must find the same one, or each
    # would start every project again. The socket is where they meet, so the
    # hub always listens there, and on the port as well unless told --socket.
    sock = Path(args.socket).expanduser() if args.socket else hubmod.runtime_dir() / hubmod.HUB_SOCKET
    if hubmod.answers(sock, "/hub/repos"):
        if args.socket is None:
            print(
                f"galley hub: one is already running on {sock}. "
                "Stop it with `galley hub --stop` to start one on a port.",
                file=sys.stderr,
            )
            return 1
        print(sock)
        return 0
    if args.detach:
        return _hub_detached(args, sock)

    listeners = [_unix_listener(sock)]
    if args.socket is None:
        listeners.append(socket.create_server(("127.0.0.1", (args.port or 8124)), reuse_port=False))
    hub = hubmod.Hub(roots)
    print(f"galley hub: looking in {', '.join(str(r) for r in roots)}")
    print(f"galley hub: data in {hub.data}")
    if args.socket is None:
        print(f"galley hub: serving on http://127.0.0.1:{args.port}/")
    print(f"galley hub: serving on {sock}")
    from .services.files import atomic_write

    identity = hubmod.process_identity(os.getpid())
    if identity is not None:
        hub.pid_record = identity.model_dump_json().encode()
        atomic_write(pidfile, hub.pid_record, mode=0o600)
    server = uvicorn.Server(uvicorn.Config(hubmod.create_app(hub), ws_per_message_deflate=False, log_level="warning"))
    try:
        server.run(sockets=listeners)
    finally:
        hub.clear_pidfile()
    return 0


def _unix_listener(path: Path) -> socket.socket:
    """A socket bound at `path`. Nothing answers there, so a file left by a
    hub that was killed is cleared first."""
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    return listener


def _hub_detached(args: Arguments, sock: Path) -> int:
    """Start the hub in a session of its own, and return once it answers.

    The last line printed is the socket, which is what `galley connect` reads.
    """
    from . import hub as hubmod

    log = hubmod.home() / "hub.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-m", "galley", "hub", "--socket", str(sock)]
    for root in args.root or []:
        command += ["--root", str(root)]
    with open(log, "ab") as out:
        proc = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True, env=child_env()
        )
    deadline = time.time() + 20
    while time.time() < deadline:
        if hubmod.answers(sock, "/hub/repos"):
            print(sock)
            return 0
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    tail = log.read_text(encoding="utf-8", errors="replace")[-1500:].strip()
    print(f"galley hub: did not start.\n{tail}", file=sys.stderr)
    return 1


def _free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _hub_on(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/hub/repos", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def _connect(args: Arguments) -> int:
    """Open another machine's hub here, through SSH, and keep it open.

    A tunnel that drops, with the VPN or a laptop's lid, is opened again on
    the same port, so the page in the browser picks up where it was.
    """
    from . import hub as hubmod

    host = args.host
    # The same port for the same host every time, so a bookmark holds.
    port = args.local_port or 8200 + zlib.crc32(host.encode()) % 700
    while not _free(port):
        port += 1
    url = f"http://127.0.0.1:{port}/"
    opened = False
    wait = 1.0
    try:
        while True:
            if not opened:
                print(f"galley: starting the hub on {host}")
            # stderr is left alone so a password or passphrase prompt reaches you.
            started = subprocess.run(["ssh", "--", host, hubmod.REMOTE_HUB], stdout=subprocess.PIPE, text=True, env=child_env())
            lines = [line.strip() for line in started.stdout.splitlines() if line.strip()]
            sock = lines[-1] if lines else ""
            tunnel = None
            if started.returncode == 0 and sock.startswith("/") and sock.endswith(".sock"):
                tunnel = subprocess.Popen(
                    ["ssh", "-N", *hubmod.SSH_TUNNEL, "-L", f"127.0.0.1:{port}:{sock}", "--", host], env=child_env(),
                )
                deadline = time.time() + 30
                while not _hub_on(port) and tunnel.poll() is None and time.time() < deadline:
                    time.sleep(0.2)
            elif not opened:
                print(
                    f"galley: could not start the hub on {host}. Is Galley installed there? "
                    "Run deploy/install.sh from a checkout on that machine.",
                    file=sys.stderr,
                )
                return 1
            if tunnel is not None and tunnel.poll() is None and _hub_on(port):
                if not opened:
                    print(f"galley: {host} is at {url}")
                    print("galley: Ctrl-C closes the tunnel; the hub keeps running there")
                    if not args.no_browser:
                        webbrowser.open(url)
                else:
                    print(f"galley: back in touch with {host}")
                opened, wait = True, 1.0
                try:
                    tunnel.wait()
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        tunnel.terminate()
            else:
                if tunnel is not None:
                    with contextlib.suppress(ProcessLookupError):
                        tunnel.terminate()
                if not opened:
                    print(f"galley: the tunnel to {host} did not open", file=sys.stderr)
                    return 1
            print(f"galley: lost {host}; trying again in {wait:.0f} s (Ctrl-C to stop)")
            time.sleep(wait)
            wait = min(wait * 2, 30.0)
    except KeyboardInterrupt:
        return 0


def _usage(cfg: Config, args: Arguments) -> int:
    """Print the usage log, or delete it. Never both."""
    from .db import Database
    from .services import usage

    db = Database(cfg.db_path)
    try:
        if args.forget is not None:
            if args.forget == "all":
                gone = db.forget_usage()
                print(f"galley: deleted {gone} usage entries. The record starts again now.")
            else:
                before = time.time() - float(args.forget) * 86400
                gone = db.forget_usage(before)
                print(f"galley: deleted {gone} entries older than {args.forget} days.")
            return 0

        data = usage.report(db, args.days)
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print(usage.render(data))
            if not cfg.usage.enabled:
                print("\nRecording is off ([usage] enabled = false), so this stops here.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
