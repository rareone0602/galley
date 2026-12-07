"""The hub: finding repositories, configuring one, and starting its Galley."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest

from galley import hub as hubmod


def _repo(path: Path, tex: str | None = None, branch: str = "main") -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True)
    if tex is not None:
        (path / "paper.tex").write_text(tex)
    return path


def test_a_scan_finds_repositories_and_stays_out_of_them(tmp_path) -> None:
    a = _repo(tmp_path / "papers" / "a")
    _repo(a / "vendor" / "nested")
    b = _repo(tmp_path / "code" / "deep" / "b")
    _repo(tmp_path / "node_modules" / "dep")
    _repo(tmp_path / ".hidden" / "c")
    assert hubmod.scan([tmp_path]) == sorted([a.resolve(), b.resolve()], key=lambda p: str(p).lower())


def test_a_generated_config_names_the_branch_and_the_document(tmp_path) -> None:
    repo = _repo(tmp_path / "draft", tex="\\documentclass{article}\n", branch="trunk")
    body = tomllib.loads(hubmod.generated_config(repo, tmp_path / "state-here"))
    assert body["paths"]["paper_repo"] == str(repo)
    assert body["paper"]["main_branch"] == "trunk"
    assert body["paper"]["main_tex"] == "paper.tex"


def test_opening_never_writes_into_the_repository(tmp_path) -> None:
    repo = _repo(tmp_path / "draft")
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    project = hub._project(repo.resolve())
    assert project.config.is_relative_to(tmp_path / "data")
    assert not (repo / "galley.local.toml").exists()
    assert subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                          capture_output=True, text=True).stdout == ""
    again = hubmod.Hub([tmp_path], data=tmp_path / "data")._project(repo.resolve())
    assert again.socket == project.socket, "a repository keeps its address"
    assert again.url == project.url == f"p/{hubmod.slug_for(repo.resolve())}/"


def test_a_path_that_is_not_a_repository_is_refused(tmp_path) -> None:
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    (tmp_path / "plain").mkdir()
    with pytest.raises(ValueError, match="git repository"):
        hub.open(str(tmp_path / "plain"))


def test_open_starts_a_galley_that_answers_and_stop_ends_it(tmp_path) -> None:
    repo = _repo(tmp_path / "draft", tex="\\documentclass{article}\n")
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    project = hub.open(str(repo))
    try:
        assert hubmod.answers(project.socket)
        listed = {r["repo"]: r for r in hub.repos(rescan=True)}
        assert listed[str(repo.resolve())]["running"]
    finally:
        hub.stop(str(repo))
    assert not hubmod.answers(project.socket)


def test_sockets_live_where_only_you_can_reach(tmp_path) -> None:
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    assert hub.run.stat().st_mode & 0o777 == 0o700
    project = hub._project(_repo(tmp_path / "draft").resolve())
    assert project.socket.parent == hub.run
    assert len(str(project.socket).encode()) < 108, "a socket's path has a hard limit"


def test_open_is_a_link_that_redirects_and_a_failure_says_why(tmp_path) -> None:
    from fastapi.testclient import TestClient

    repo = _repo(tmp_path / "draft", tex="\\documentclass{article}\n")
    (tmp_path / "plain").mkdir()
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    client = TestClient(hubmod.create_app(hub), base_url="http://127.0.0.1")
    try:
        page = client.get("/").text
        assert "icon.svg" not in page
        res = client.get("/hub/go", params={"path": str(repo)}, follow_redirects=False)
        assert res.status_code == 303
        # Relative, so the same answer is right through a tunnel and from
        # another machine's hub.
        assert res.headers["location"] == f"../p/{hubmod.slug_for(repo.resolve())}/"
        assert 'href="/' not in page and "fetch('/" not in page, "the page writes no address from the root"
        res = client.get("/hub/go", params={"path": str(tmp_path / "plain")})
        assert res.status_code == 400
        assert "git repository" in res.text and 'href="../">back to the list' in res.text
    finally:
        hub.stop(str(repo))


def test_the_hub_serves_a_project_under_its_own_address(tmp_path, monkeypatch) -> None:
    """Everything a project serves, through the hub: a route, a write with a
    body, a stream that never ends, and its terminal."""
    import json

    from fastapi.testclient import TestClient

    monkeypatch.setenv("SHELL", "/bin/sh")
    repo = _repo(tmp_path / "draft", tex="\\documentclass{article}\n")
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    slug = hubmod.slug_for(repo.resolve())
    with TestClient(hubmod.create_app(hub), base_url="http://127.0.0.1") as client:
        assert client.get(f"/p/{slug}/api/config").status_code == 404, "not opened yet"
        hub.open(str(repo))
        try:
            assert client.get(f"/p/{slug}", follow_redirects=False).headers["location"] == f"{slug}/"
            config = client.get(f"/p/{slug}/api/config").json()
            assert config["paper_repo"] == str(repo.resolve())
            assert config["hub"] == "../../"

            made = client.post(f"/p/{slug}/api/files", json={"parent": "", "name": "notes.md"})
            assert made.status_code == 200, made.text
            wrote = client.put(f"/p/{slug}/api/files/notes.md", json={"content": "one\n"})
            assert wrote.status_code == 200, wrote.text
            assert (repo / "notes.md").read_text() == "one\n"
            assert client.get(f"/p/{slug}/api/file", params={"path": "notes.md"}).json()["content"] == "one\n"
            assert client.get(f"/p/{slug}/api/file", params={"path": "absent.md"}).status_code == 404

            here = {"origin": "http://127.0.0.1:8120", "host": "127.0.0.1:8120"}
            with client.websocket_connect(f"/p/{slug}/api/terminal?cols=90&rows=20", headers=here) as ws:
                ws.send_bytes(b"pwd; echo size=$(stty size)\n")
                seen = b""
                while b"size=20 90" not in seen:
                    seen += ws.receive_bytes()
                assert str(repo.resolve()).encode() in seen
                ws.send_text(json.dumps({"resize": [70, 10]}))
                ws.send_bytes(b"echo now=$(stty size)\n")
                while b"now=10 70" not in seen:
                    seen += ws.receive_bytes()

            # A bookmark to a project that was stopped starts it again.
            hub.stop(str(repo))
            assert client.get(f"/p/{slug}/api/config").status_code == 200
        finally:
            hub.stop(str(repo))


def test_the_hub_refuses_a_terminal_to_a_page_from_elsewhere(tmp_path) -> None:
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    repo = _repo(tmp_path / "draft")
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    hub._project(repo.resolve())
    slug = hubmod.slug_for(repo.resolve())
    with TestClient(hubmod.create_app(hub), base_url="http://127.0.0.1") as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f"/p/{slug}/api/terminal", headers={"origin": "https://example.com"}):
                pass
    assert not hubmod.answers(hub.by_slug(slug).socket), "a refused page must not start anything"


def test_the_list_puts_what_you_use_first_and_drops_what_is_gone(tmp_path) -> None:
    import json
    import shutil

    from fastapi.testclient import TestClient

    for name in ("alpha", "beta", "gamma"):
        _repo(tmp_path / name)
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    hub._project((tmp_path / "gamma").resolve()).opened_at = 200.0
    hub._project((tmp_path / "beta").resolve()).opened_at = 100.0
    hub._save()
    with TestClient(hubmod.create_app(hub), base_url="http://127.0.0.1") as client:
        body = client.get("/hub/repos").json()
        assert [r["name"] for r in body["repos"]] == ["gamma", "beta", "alpha"]
        assert body["reach"]["socket"].endswith("hub.sock") and "@" in body["reach"]["login"]
    shutil.rmtree(tmp_path / "gamma")
    again = hubmod.Hub([tmp_path], data=tmp_path / "data")
    assert [r["name"] for r in again.repos()] == ["beta", "alpha"]
    assert "gamma" not in json.dumps([p.as_dict() for p in again.projects.values()])


def test_the_hub_answers_only_to_this_machines_own_names(tmp_path) -> None:
    """A page from elsewhere whose name resolves to 127.0.0.1 is same-origin
    with the hub as far as a browser can tell. The name gives it away."""
    from fastapi.testclient import TestClient

    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    with TestClient(hubmod.create_app(hub), base_url="http://rebound.example:8120") as client:
        assert client.get("/hub/repos").status_code == 403
        assert client.post("/hub/open", json={"path": str(tmp_path)}).status_code == 403
    with TestClient(hubmod.create_app(hub), base_url="http://localhost:8120") as client:
        assert client.get("/hub/repos").status_code == 200


def test_a_machine_is_named_the_way_ssh_is_told(tmp_path) -> None:
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    for bad in ("", "-oProxyCommand=sh", "host; rm -rf ~", "a b"):
        with pytest.raises(ValueError):
            hub.reach(bad)
    assert hubmod.HOST.fullmatch("pohungyeh@10.96.182.107") and hubmod.HOST.fullmatch("wsserver1")
    assert "ssh-copy-id" in hubmod.why_not("u@h", 255, "u@h: Permission denied (publickey,password).")
    assert "install.sh" in hubmod.why_not("u@h", 127, "sh: 1: galley: not found")
