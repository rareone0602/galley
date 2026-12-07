"""`galley connect`: another machine's hub, opened here through SSH.

SSH itself is stood in for by a script that does the two things `connect`
asks of it on this machine: run a command, and forward a local port to a Unix
socket. Everything else is the real thing: the detached hub on its socket, the
tunnel's far end, a project started and served through both.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from galley import hub as hubmod

FAKE_SSH = '''#!{python}
import asyncio, os, sys

args = sys.argv[1:]
forward = None
rest = []
i = 0
while i < len(args):
    if args[i] == "-L":
        forward = args[i + 1]; i += 2
    elif args[i] == "-o":
        i += 2
    elif args[i] in ("-N", "--"):
        i += 1
    else:
        rest.append(args[i]); i += 1

if forward is None:
    # ssh HOST COMMAND
    os.execvp("sh", ["sh", "-c", rest[1]])

if forward.startswith("/"):
    # -L /this/end.sock:/far/end.sock, which is how a hub reaches another
    near, sock = forward.split(":", 1)
    port = None
else:
    _, port, sock = forward.split(":", 2)

async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()

async def serve(reader, writer):
    far_reader, far_writer = await asyncio.open_unix_connection(sock)
    await asyncio.gather(pipe(reader, far_writer), pipe(far_reader, writer), return_exceptions=True)

async def main():
    if port is None:
        if os.path.exists(near):
            os.unlink(near)
        server = await asyncio.start_unix_server(serve, near)
    else:
        server = await asyncio.start_server(serve, "127.0.0.1", int(port))
    async with server:
        await server.serve_forever()

asyncio.run(main())
'''


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


@pytest.fixture
def far_machine(tmp_path, monkeypatch):
    """An `ssh` and a `galley` on PATH that both mean this checkout, and a hub
    home of its own. Stops the hub it leaves running."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ssh").write_text(FAKE_SSH.format(python=sys.executable))
    (bin_dir / "galley").write_text(f'#!/bin/sh\nexec {sys.executable} -m galley "$@"\n')
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    data = tmp_path / "data"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(Path(hubmod.__file__).resolve().parent.parent),
        hubmod.HOME_ENV_VAR: str(data),
    }
    yield env, data
    subprocess.run([sys.executable, "-m", "galley", "hub", "--stop"], env=env, check=False)


def test_connect_opens_the_far_hub_and_closing_it_leaves_the_hub_running(tmp_path, far_machine) -> None:
    env, data = far_machine
    repo = tmp_path / "home" / "draft"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    port = _free_port()

    connect = subprocess.Popen(
        [sys.executable, "-m", "galley", "connect", "far", "--no-browser", "--local-port", str(port)],
        env=env, stdout=subprocess.PIPE, text=True,
    )
    try:
        said = ""
        while f"http://127.0.0.1:{port}/" not in said:
            line = connect.stdout.readline()
            assert line, f"connect ended early: {said}"
            said += line
        here = f"http://127.0.0.1:{port}"
        assert "@" in _get(f"{here}/hub/repos")["where"]

        request = urllib.request.Request(
            f"{here}/hub/open", json.dumps({"path": str(repo)}).encode(), {"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=60) as r:
            url = json.load(r)["url"]
        assert url == f"p/{hubmod.slug_for(repo.resolve())}/"
        assert _get(f"{here}/{url}api/config")["paper_repo"] == str(repo.resolve())
        with urllib.request.urlopen(f"{here}/{url}", timeout=30) as r:
            assert r.status == 200  # the page itself, or the note that the UI is not built
    finally:
        connect.send_signal(signal.SIGINT)
        connect.wait(timeout=10)

    sock = hubmod.runtime_dir(data) / hubmod.HUB_SOCKET
    assert hubmod.answers(sock, "/hub/repos"), "closing the tunnel must not stop the hub"
    with pytest.raises(OSError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/hub/repos", timeout=2)

    # And asking for the hub again finds the one that is running.
    again = subprocess.run(
        [sys.executable, "-m", "galley", "hub", "--socket", "--detach"], env=env, capture_output=True, text=True
    )
    assert again.stdout.strip().splitlines()[-1] == str(sock)

    subprocess.run([sys.executable, "-m", "galley", "hub", "--stop"], env=env, check=True)
    deadline = time.time() + 15
    while hubmod.answers(sock, "/hub/repos") and time.time() < deadline:
        time.sleep(0.2)
    assert not hubmod.answers(sock, "/hub/repos")


def test_connect_says_what_to_do_when_galley_is_not_there(far_machine, tmp_path) -> None:
    env, _ = far_machine
    # A far machine with no galley anywhere: not on PATH, not in ~/.local/bin.
    bin_dir = Path(env["PATH"].split(os.pathsep)[0])
    (bin_dir / "galley").unlink()
    env = {**env, "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin", "HOME": str(tmp_path / "nobody")}
    out = subprocess.run(
        [sys.executable, "-m", "galley", "connect", "far", "--no-browser"], env=env, capture_output=True, text=True
    )
    assert out.returncode == 1
    assert "deploy/install.sh" in out.stderr


def test_a_hub_on_a_port_is_the_one_connect_finds(tmp_path, far_machine) -> None:
    """The service's hub and the one `connect` asks for are the same hub."""
    env, data = far_machine
    port = _free_port()
    hub = subprocess.Popen([sys.executable, "-m", "galley", "hub", "--port", str(port), "--root", str(tmp_path)], env=env)
    try:
        sock = hubmod.runtime_dir(data) / hubmod.HUB_SOCKET
        deadline = time.time() + 20
        while not hubmod.answers(sock, "/hub/repos"):
            assert time.time() < deadline and hub.poll() is None, "the hub did not start"
            time.sleep(0.1)
        assert _get(f"http://127.0.0.1:{port}/hub/repos")["where"]
        asked = subprocess.run(
            [sys.executable, "-m", "galley", "hub", "--socket", "--detach"], env=env, capture_output=True, text=True
        )
        assert asked.stdout.strip().splitlines()[-1] == str(sock)
        second = subprocess.run(
            [sys.executable, "-m", "galley", "hub", "--port", str(_free_port())], env=env, capture_output=True, text=True
        )
        assert second.returncode == 1 and "already running" in second.stderr
    finally:
        hub.terminate()
        hub.wait(timeout=15)


def test_a_hub_serves_another_machines_hub_under_its_own_address(tmp_path, far_machine, monkeypatch) -> None:
    """Name a machine and this hub starts the hub there, tunnels to it, and
    serves all of it under /m/<host>/: its list, a project, the way back."""
    from fastapi.testclient import TestClient

    env, far_data = far_machine
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    repo = tmp_path / "far-home" / "draft"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    slug = hubmod.slug_for(repo.resolve())

    near = hubmod.Hub([tmp_path / "nothing-here"], data=tmp_path / "near")
    with TestClient(hubmod.create_app(near), base_url="http://127.0.0.1") as client:
        # A link cannot add a machine, only go to one that is known.
        assert client.get("/hub/reach", params={"host": "far"}, follow_redirects=False).status_code == 404
        elsewhere = client.post("/hub/machines", json={"host": "far"}, headers={"origin": "https://example.com"})
        assert elsewhere.status_code == 403
        added = client.post("/hub/machines", json={"host": "far"})
        assert added.status_code == 200 and added.json()["url"] == "m/far/"
        gone = client.get("/hub/reach", params={"host": "far"}, follow_redirects=False)
        assert gone.status_code == 303 and gone.headers["location"] == "../m/far/"
        assert client.get("/m/far", follow_redirects=False).headers["location"] == "far/"
        listed = client.get("/hub/repos").json()["machines"]
        assert [(m["host"], m["up"]) for m in listed] == [("far", True)] and "@" in listed[0]["where"]

        # The far hub's own page and list, which is not this hub's.
        assert "find a repository" in client.get("/m/far/").text
        far = client.get("/m/far/hub/repos").json()
        assert far["reach"]["socket"] == str(hubmod.runtime_dir(far_data) / hubmod.HUB_SOCKET)

        went = client.get("/m/far/hub/go", params={"path": str(repo)}, follow_redirects=False)
        assert went.headers["location"] == f"../p/{slug}/"
        config = client.get(f"/m/far/p/{slug}/api/config").json()
        assert config["paper_repo"] == str(repo.resolve())
        assert config["hub"] == "../../", "from the project, the list is the far machine's"

        # A tunnel that dropped is opened again by the next request for it.
        near.machines["far"].tunnel.kill()
        near.machines["far"].tunnel.wait()
        assert client.get("/m/far/hub/repos").status_code == 200

        client.post("/hub/forget", json={"host": "far"})
        assert client.get("/hub/repos").json()["machines"] == []
        assert client.get("/m/far/hub/repos").status_code == 404
    assert hubmod.answers(hubmod.runtime_dir(far_data) / hubmod.HUB_SOCKET, "/hub/repos"), "the far hub stays up"
