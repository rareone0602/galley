"""How long a keystroke and a request take, with and without the hub between.

    .venv/bin/python probe/latency.py

Starts a hub on a socket in a throwaway directory, opens a throwaway
repository, and times two things on this machine: one key typed into the
terminal until its echo comes back, and one small request. Each is measured
straight to the project and through the hub, so the difference is what the
hub costs. A network adds its round trip to every number here.
"""

from __future__ import annotations

import asyncio
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from websockets.asyncio.client import unix_connect

KEYS = 2000
REQUESTS = 1000


def _line(what: str, times: list[float]) -> str:
    ms = sorted(t * 1000 for t in times)
    return (
        f"{what:<34} median {statistics.median(ms):6.3f} ms   "
        f"p95 {ms[int(len(ms) * 0.95)]:6.3f}   p99 {ms[int(len(ms) * 0.99)]:6.3f}"
    )


async def keys(sock: Path, path: str) -> list[float]:
    async with unix_connect(
        str(sock), f"ws://localhost{path}", origin="http://localhost", compression=None
    ) as ws:
        await ws.send(b"stty -echo; cat\n")  # cat gives each line straight back
        await asyncio.sleep(0.5)
        while True:  # drain the prompt
            try:
                await asyncio.wait_for(ws.recv(), 0.3)
            except asyncio.TimeoutError:
                break
        times = []
        for _ in range(KEYS):
            at = time.perf_counter()
            await ws.send(b"k\n")
            await ws.recv()
            times.append(time.perf_counter() - at)
        return times


async def requests(sock: Path, path: str) -> list[float]:
    async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(sock)), base_url="http://localhost") as c:
        times = []
        for _ in range(REQUESTS):
            at = time.perf_counter()
            (await c.get(path)).raise_for_status()
            times.append(time.perf_counter() - at)
        return times


async def main() -> int:
    from galley import hub as hubmod

    with tempfile.TemporaryDirectory(prefix="galley-latency-") as tmp:
        repo = Path(tmp) / "paper"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        env = {**os.environ, hubmod.HOME_ENV_VAR: f"{tmp}/data", "SHELL": "/bin/sh"}
        hub_sock = Path(tmp) / "hub.sock"
        hub = subprocess.Popen(
            [sys.executable, "-m", "galley", "hub", "--socket", str(hub_sock), "--root", tmp], env=env
        )
        try:
            while not hubmod.answers(hub_sock, "/hub/repos"):
                await asyncio.sleep(0.1)
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(hub_sock)), base_url="http://localhost", timeout=60) as c:
                url = (await c.post("/hub/open", json={"path": str(repo)})).json()["url"]
                project = Path((await c.get("/hub/repos")).json() and f"{tmp}/data/run").glob("*.sock")
            project_sock = next(p for p in project)
            print(_line("key echo, straight to the project", await keys(project_sock, "/api/terminal")))
            print(_line("key echo, through the hub", await keys(hub_sock, f"{url}api/terminal")))
            print(_line("request, straight to the project", await requests(project_sock, "/api/config")))
            print(_line("request, through the hub", await requests(hub_sock, f"{url}api/config")))
        finally:
            hub.terminate()
            hub.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
