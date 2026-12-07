"""Shells in the browser: a pseudo-terminal for each terminal you open.

The shell is yours, not the agent's. It starts in the paper repository as the
user Galley runs as, with everything that user can do, so the one thing this
module is strict about is who may open one: `local_origin` refuses any
handshake that did not come from a page served over loopback.

A shell belongs to the project, not to the pane that shows it. Close the tab,
lose the VPN, open the page from another computer: the shell and whatever it
was running are still there, and the pane that attaches next is first shown
what was printed while nobody was looking. A shell ends when it exits or when
you close it.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import os
import signal
import struct
import re
import subprocess
import termios
import time
from collections.abc import AsyncIterator
from pathlib import Path

from ..loopback import LOOPBACK, local_origin  # noqa: F401 - where the routes look for them

#: How much is read from the shell at once.
CHUNK = 65536

#: How long a shell is given to leave after it is closed.
HANGUP_SECONDS = 2.0

#: How much of what a shell printed is kept for a pane that attaches later.
KEPT_BYTES = 256 * 1024

#: How many shells one project keeps. Each is a process on somebody's machine.
MOST_SHELLS = 12

#: What a terminal may be called by the page that opens it.
NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")

#: A program taking over the whole screen (an editor, a pager), and giving it
#: back. One that has the screen is asked to draw it again for a new pane.
_TAKES_SCREEN, _GIVES_SCREEN = b"\x1b[?1049h", b"\x1b[?1049l"


class TooManyShells(RuntimeError):
    pass


def _size(cols: int, rows: int) -> bytes:
    cols, rows = max(2, min(int(cols), 1000)), max(1, min(int(rows), 1000))
    return struct.pack("HHHH", rows, cols, 0, 0)


class Shell:
    """A login shell on a pseudo-terminal, read and written without blocking."""

    def __init__(self, cwd: Path, env: dict[str, str], cols: int = 80, rows: int = 24) -> None:
        self._loop = asyncio.get_running_loop()
        #: Every pane watching, each with a queue of its own.
        self._watching: set[asyncio.Queue[bytes]] = set()
        #: The last of what was printed, for a pane that was not there.
        self._kept = bytearray()
        self._full_screen = False
        self._size = (cols, rows)
        self._pending = b""
        self._closed = False
        self.ended = False
        self.cwd = cwd
        self.started_at = time.time()
        #: Called once, when the shell has ended, however it ended.
        self.on_end = lambda: None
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
        # The terminal only reports the end once nothing holds it open, and a
        # job left in the background holds it open. The shell's own exit is
        # what ends a terminal.
        self._reaper = self._loop.create_task(self._reap())

    async def _reap(self) -> None:
        await asyncio.to_thread(self.proc.wait)
        # Whatever it printed last is still on its way through the terminal.
        await asyncio.sleep(0.05)
        self._end()

    def _end(self) -> None:
        if self.ended:
            return
        self.ended = True
        if not self._closed:
            # It left by itself; nobody else will give the terminal back.
            self._closed = True
            self._loop.remove_reader(self.master)
            self._loop.remove_writer(self.master)
            os.close(self.master)
        for queue in self._watching:
            queue.put_nowait(b"")
        self.on_end()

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
            self._end()
            return
        self._kept += data
        if len(self._kept) > KEPT_BYTES:
            # Cut at a line, so what is replayed does not begin mid-sequence.
            cut = len(self._kept) - KEPT_BYTES
            line = self._kept.find(b"\n", cut, cut + 4096)
            del self._kept[: line + 1 if line >= 0 else cut]
        took, gave = data.rfind(_TAKES_SCREEN), data.rfind(_GIVES_SCREEN)
        if took >= 0 or gave >= 0:
            self._full_screen = took > gave
        for queue in self._watching:
            queue.put_nowait(data)

    def attach(self) -> asyncio.Queue[bytes]:
        """Start watching: first what was printed already, then what is printed.

        An empty chunk is the end.
        """
        queue: asyncio.Queue[bytes] = asyncio.Queue()
        if self._kept:
            queue.put_nowait(bytes(self._kept))
        if self.ended:
            queue.put_nowait(b"")
        self._watching.add(queue)
        return queue

    def detach(self, queue: asyncio.Queue[bytes]) -> None:
        self._watching.discard(queue)

    async def output(self) -> AsyncIterator[bytes]:
        """What the shell prints, until it exits."""
        queue = self.attach()
        try:
            while True:
                data = await queue.get()
                if not data:
                    return
                yield data
        finally:
            self.detach(queue)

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
            self._size = (cols, rows)
            with contextlib.suppress(OSError):
                fcntl.ioctl(self.master, termios.TIOCSWINSZ, _size(cols, rows))

    def fit(self, cols: int, rows: int) -> None:
        """A pane has attached at this size. A program that has the whole
        screen is told the size changed even when it did not, which is how a
        terminal asks it to draw itself again."""
        if self._full_screen and (cols, rows) == self._size:
            self.resize(cols, max(1, rows - 1))
        self.resize(cols, rows)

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
        try:
            await asyncio.to_thread(self.proc.wait, HANGUP_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            await asyncio.to_thread(self.proc.wait)
        self._end()
        with contextlib.suppress(asyncio.CancelledError):
            await self._reaper


class Terminals:
    """The shells of one project, by the name the page gave each."""

    def __init__(self) -> None:
        self._shells: dict[str, Shell] = {}
        self._where: dict[str, str] = {}

    def get(self, name: str) -> Shell | None:
        return self._shells.get(name)

    def open(
        self, name: str, cwd: Path, env: dict[str, str], cols: int, rows: int, session_id: str = ""
    ) -> Shell:
        if not NAME.fullmatch(name):
            raise ValueError("a terminal's name is letters, digits, - and _")
        if len(self._shells) >= MOST_SHELLS:
            raise TooManyShells(f"{MOST_SHELLS} terminals are open here already; close one first")
        shell = Shell(cwd, env, cols, rows)
        self._shells[name] = shell
        self._where[name] = session_id

        def forget() -> None:
            if self._shells.get(name) is shell:
                del self._shells[name]
                self._where.pop(name, None)

        shell.on_end = forget
        return shell

    def listing(self) -> list[dict]:
        """Oldest first, which is the order their tabs were opened in."""
        rows = [
            {"id": name, "cwd": str(shell.cwd), "session_id": self._where.get(name) or None,
             "started_at": shell.started_at}
            for name, shell in self._shells.items()
        ]
        return sorted(rows, key=lambda row: row["started_at"])

    async def end(self, name: str) -> None:
        shell = self._shells.get(name)
        if shell is not None:
            await shell.close()

    async def shutdown(self) -> None:
        await asyncio.gather(*(shell.close() for shell in list(self._shells.values())), return_exceptions=True)
