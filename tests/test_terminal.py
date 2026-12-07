"""The terminal: who may open one, and that it is a real shell."""

from __future__ import annotations

import json
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from galley.services.terminal import local_origin

HERE = {"origin": "http://127.0.0.1:8124", "host": "127.0.0.1:8124"}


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
        {"origin": "http://localhost:5173", "host": "127.0.0.1:8124"},  # the dev server
        {"origin": "http://127.0.0.1:8231", "host": "localhost"},  # through a tunnel and the hub
    ],
)
def test_a_page_served_on_loopback_may_open_a_terminal(headers) -> None:
    assert local_origin(headers)


@pytest.mark.parametrize(
    "headers",
    [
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
    with client.websocket_connect("/api/terminal?cols=100&rows=30", headers=HERE) as ws:
        ws.send_bytes(b"pwd; echo size=$(stty size); echo is-a-tty=$(test -t 0 && echo yes)\n")
        seen = _read_until(ws, b"is-a-tty=yes")
        assert str(paper_repo).encode() in seen
        assert b"size=30 100" in seen
        ws.send_text(json.dumps({"resize": [120, 40]}))
        ws.send_bytes(b"echo now=$(stty size)\n")
        _read_until(ws, b"now=40 120")


def test_a_paste_larger_than_the_terminal_buffer_arrives_whole(client, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    with client.websocket_connect("/api/terminal", headers=HERE) as ws:
        # The marker is split so that the echo of this line is not mistaken
        # for the answer.
        ws.send_bytes(b"stty -echo; cat | wc -c; echo coun''ted\n")
        _read_until(ws, b"\n")
        lines = (b"x" * 59 + b"\n") * 5000
        ws.send_bytes(lines + b"\x04")
        seen = _read_until(ws, b"counted", seconds=20)
        assert str(len(lines)).encode() in seen


def test_exit_closes_the_pane_from_the_server(client, monkeypatch) -> None:
    monkeypatch.setenv("SHELL", "/bin/sh")
    with client.websocket_connect("/api/terminal", headers=HERE) as ws:
        ws.send_bytes(b"exit\n")
        with pytest.raises(WebSocketDisconnect):
            for _ in range(200):
                ws.receive_bytes()
