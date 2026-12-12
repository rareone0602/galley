"""The terminal: who may open one, and that it is a real shell."""

from __future__ import annotations

import json
import os
import re
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from galley.services.terminal import local_origin

HERE = {"origin": "http://127.0.0.1:8124", "host": "127.0.0.1:8124"}


def _connect(client, path):
    token = client.get("/api/csrf", headers=HERE).json()["token"]
    issued = client.post("/api/terminal/ticket", headers={**HERE, "X-Galley-CSRF": token})
    assert issued.status_code == 200
    return client.websocket_connect("ws://" + HERE["host"] + path, headers=HERE.copy(),
                                    subprotocols=[issued.json()["ticket"]])


def _read_until(ws, marker: bytes, seconds: float = 10.0) -> bytes:
    seen = b""
    deadline = time.time() + seconds
    while marker not in seen:
        assert time.time() < deadline, f"never printed {marker!r}; got {seen[-300:]!r}"
        seen += ws.receive_bytes()
    return seen


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "http://127.0.0.1:8124", "host": "127.0.0.1:8124"},
        {"origin": "http://127.0.0.1:8231", "host": "127.0.0.1:8231"},  # through a tunnel and the hub
    ],
)
def test_a_page_served_on_loopback_may_open_a_terminal(headers) -> None:
    assert local_origin(headers)


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "http://localhost:5173", "host": "127.0.0.1:8124"},
        {"host": "127.0.0.1:8124"},  # not a browser page at all
        {"origin": "https://example.com", "host": "127.0.0.1:8124"},  # any page you visit
        {"origin": "http://evil.test:8124", "host": "evil.test:8124"},  # a name that resolves to loopback
        {"origin": "null", "host": "127.0.0.1:8124"},  # a sandboxed frame or a file
        {"origin": "http://127.0.0.1.evil.test", "host": "127.0.0.1:8124"},
    ],
)
def test_any_other_page_may_not(headers) -> None:
    assert not local_origin(headers)


def test_the_handshake_is_refused_without_a_local_origin(client) -> None:
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/terminal", headers={"origin": "https://example.com"}):
            pass


def test_the_terminal_is_a_shell_in_the_repository(client, paper_repo, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    with _connect(client, "/api/terminal?cols=100&rows=30") as ws:
        ws.send_bytes(b"pwd; echo size=$(stty size); echo is-a-tty=$(test -t 0 && echo yes)\n")
        seen = _read_until(ws, b"is-a-tty=yes")
        assert str(paper_repo).encode() in seen
        assert b"size=30 100" in seen
        ws.send_text(json.dumps({"resize": [120, 40]}))
        ws.send_bytes(b"echo now=$(stty size)\n")
        _read_until(ws, b"now=40 120")


def test_a_paste_larger_than_the_terminal_buffer_arrives_whole(client, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    with _connect(client, "/api/terminal") as ws:
        # The marker is split so that the echo of this line is not mistaken
        # for the answer.
        ws.send_bytes(b"stty -echo; cat | wc -c; echo coun''ted\n")
        _read_until(ws, b"\n")
        lines = (b"x" * 59 + b"\n") * 5000
        ws.send_bytes(lines + b"\x04")
        seen = _read_until(ws, b"counted", seconds=20)
        assert str(len(lines)).encode() in seen


def _until_ended(ws, seconds: float = 10.0) -> bytes:
    """Everything printed until the server says the shell has gone."""
    seen = b""
    deadline = time.time() + seconds
    while time.time() < deadline:
        message = ws.receive()
        if message.get("bytes") is not None:
            seen += message["bytes"]
        elif message.get("text"):
            assert json.loads(message["text"]) == {"ended": True}
            return seen
        elif message["type"] == "websocket.close":
            break
    raise AssertionError(f"the shell did not end; saw {seen[-300:]!r}")


def test_exit_ends_the_terminal_and_says_so(client, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    with _connect(client, "/api/terminal?id=one") as ws:
        assert [t["id"] for t in client.get("/api/terminals").json()["terminals"]] == ["one"]
        ws.send_bytes(b"exit\n")
        _until_ended(ws)
    assert client.get("/api/terminals").json()["terminals"] == []


def test_a_shell_outlives_the_pane_and_shows_what_it_missed(client, monkeypatch) -> None:
    """Close the tab, lose the connection: the job runs on, and the next pane
    to attach is shown what was printed while nobody watched."""
    monkeypatch.setenv("SHELL", "/bin/sh")
    with _connect(client, "/api/terminal?id=job") as ws:
        ws.send_bytes(b"(sleep 0.6; echo fini''shed-unwatched) & echo star''ted\n")
        _read_until(ws, b"started")
    time.sleep(1.2)
    assert [t["id"] for t in client.get("/api/terminals").json()["terminals"]] == ["job"]
    with _connect(client, "/api/terminal?id=job") as ws:
        seen = _read_until(ws, b"finished-unwatched")
        assert b"started" in seen, "what was on the screen before is shown again"
        ws.send_bytes(b"echo same-sh''ell=$!\n")
        _read_until(ws, b"same-shell=")


def test_closing_a_terminal_hangs_up_what_ran_in_it(client, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    with _connect(client, "/api/terminal?id=doomed") as ws:
        ws.send_bytes(b"echo p''id=$$=; sleep 300\n")
        seen = b""
        while not (found := re.search(rb"pid=(\d+)=", seen)):
            seen += ws.receive_bytes()
        pid = int(found.group(1))
        ws.send_text(json.dumps({"end": True}))
        _until_ended(ws)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert client.get("/api/terminals").json()["terminals"] == []


def test_two_terminals_are_two_shells(client, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    with _connect(client, "/api/terminal?id=a") as a, \
            _connect(client, "/api/terminal?id=b") as b:
        a.send_bytes(b"X=in-a; echo se''t\n")
        _read_until(a, b"set")
        b.send_bytes(b"echo b-has=[$X]\n")
        _read_until(b, b"b-has=[]")
        assert len(client.get("/api/terminals").json()["terminals"]) == 2


def test_a_terminal_with_a_name_nobody_could_type_is_refused(client) -> None:
    with pytest.raises(WebSocketDisconnect):
        with _connect(client, "/api/terminal?id=../etc"):
            pass
