"""A shell in the browser: one pseudo-terminal for each open terminal pane.

The shell is yours, not the agent's. It starts in the paper repository as the
user Galley runs as, with everything that user can do, so the one thing this
module is strict about is who may open one: `local_origin` refuses any
handshake that did not come from a page served over loopback.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import os
import signal
import struct
import subprocess
import termios
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from urllib.parse import urlsplit

#: The names a browser on this machine, or at the near end of an SSH tunnel,
#: calls Galley by.
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})

#: How much is read from the shell at once.
CHUNK = 65536

#: How long a shell is given to leave after its pane closes.
HANGUP_SECONDS = 2.0


def local_origin(headers: Mapping[str, str]) -> bool:
    """Whether a WebSocket handshake came from a page Galley served on loopback.

    A WebSocket is not covered by the browser's same-origin rule: any page you
    visit may open one to 127.0.0.1. So the page's origin must itself be
    loopback, and so must the name the request was sent to, which is what
    stops a hostile name that resolves to 127.0.0.1. A request with no Origin
    is not from a browser page and is refused too.
    """
    origin = urlsplit(headers.get("origin") or "")
    host = urlsplit("//" + (headers.get("host") or "")).hostname or ""
    return origin.scheme in ("http", "https") and (origin.hostname or "") in LOOPBACK and host in LOOPBACK


def _size(cols: int, rows: int) -> bytes:
    cols, rows = max(2, min(int(cols), 1000)), max(1, min(int(rows), 1000))
    return struct.pack("HHHH", rows, cols, 0, 0)


class Shell:
    """A login shell on a pseudo-terminal, read and written without blocking."""

    def __init__(self, cwd: Path, env: dict[str, str], cols: int = 80, rows: int = 24) -> None:
        self._loop = asyncio.get_running_loop()
        self._out: asyncio.Queue[bytes] = asyncio.Queue()
        self._pending = b""
        self._closed = False
        self.master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, _size(cols, rows))
        env = {**env, "TERM": "xterm-256color", "COLORTERM": "truecolor", "GALLEY_TERMINAL": "1"}
        shell = env.get("SHELL") or "/bin/bash"

        def take_terminal() -> None:
            # In the child, after its standard streams became the terminal and
            # it began a session of its own: make that terminal the session's
            # controlling one, so Ctrl-C and job control work.
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            self.proc = subprocess.Popen(
                [shell, "-l"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=str(cwd),
                env=env,
                start_new_session=True,
                preexec_fn=take_terminal,
            )
        except BaseException:
            os.close(self.master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(self.master, False)
        self._loop.add_reader(self.master, self._readable)

    # -- from the shell ----------------------------------------------------

    def _readable(self) -> None:
        try:
            data = os.read(self.master, CHUNK)
        except BlockingIOError:
            return
        except OSError:
            # EIO: the shell has gone and took the other end with it.
            data = b""
        if not data:
            self._loop.remove_reader(self.master)
        self._out.put_nowait(data)

    async def output(self) -> AsyncIterator[bytes]:
        """What the shell prints, until it exits."""
        while True:
            data = await self._out.get()
            if not data:
                return
            yield data

    # -- to the shell ------------------------------------------------------

    def write(self, data: bytes) -> None:
        """Type into the shell. A paste larger than the terminal's buffer is
        fed in as the shell reads it."""
        if self._closed or not data:
            return
        waiting = bool(self._pending)
        self._pending += data
        if not waiting:
            self._drain()

    def _drain(self) -> None:
        try:
            while self._pending:
                sent = os.write(self.master, self._pending)
                self._pending = self._pending[sent:]
        except BlockingIOError:
            self._loop.add_writer(self.master, self._writable)
            return
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            self._pending = b""

    def _writable(self) -> None:
        self._loop.remove_writer(self.master)
        if not self._closed:
            self._drain()

    def resize(self, cols: int, rows: int) -> None:
        if not self._closed:
            with contextlib.suppress(OSError):
                fcntl.ioctl(self.master, termios.TIOCSWINSZ, _size(cols, rows))

    # -- the end -----------------------------------------------------------

    async def close(self) -> None:
        """Hang up: what closing a terminal window does to what runs in it."""
        if self._closed:
            return
        self._closed = True
        self._loop.remove_reader(self.master)
        self._loop.remove_writer(self.master)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.proc.pid, signal.SIGHUP)
        os.close(self.master)
        self._out.put_nowait(b"")
        try:
            await asyncio.to_thread(self.proc.wait, HANGUP_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            await asyncio.to_thread(self.proc.wait)
