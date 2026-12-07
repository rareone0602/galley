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
    assert again.port == project.port, "a repository keeps its port"


def test_a_path_that_is_not_a_repository_is_refused(tmp_path) -> None:
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    (tmp_path / "plain").mkdir()
    with pytest.raises(ValueError, match="git repository"):
        hub.open(str(tmp_path / "plain"))


def test_open_starts_a_galley_that_answers_and_stop_ends_it(tmp_path, monkeypatch) -> None:
    repo = _repo(tmp_path / "draft", tex="\\documentclass{article}\n")
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    monkeypatch.setattr(hubmod, "FIRST_PROJECT_PORT", 18930)
    project = hub.open(str(repo))
    try:
        assert hubmod.answers(project.port)
        listed = {r["repo"]: r for r in hub.repos(rescan=True)}
        assert listed[str(repo.resolve())]["running"]
    finally:
        hub.stop(str(repo))
    assert not hubmod.answers(project.port)


def test_open_is_a_link_that_redirects_and_a_failure_says_why(tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    repo = _repo(tmp_path / "draft", tex="\\documentclass{article}\n")
    (tmp_path / "plain").mkdir()
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    monkeypatch.setattr(hubmod, "FIRST_PROJECT_PORT", 18940)
    client = TestClient(hubmod.create_app(hub))
    try:
        page = client.get("/").text
        assert "icon.svg" not in page
        res = client.get("/hub/go", params={"path": str(repo)}, follow_redirects=False)
        assert res.status_code == 303
        assert res.headers["location"].startswith("http://127.0.0.1:")
        res = client.get("/hub/go", params={"path": str(tmp_path / "plain")})
        assert res.status_code == 400
        assert "git repository" in res.text and "back to the list" in res.text
    finally:
        hub.stop(str(repo))


def test_a_project_keeps_its_port_across_a_stop(tmp_path, monkeypatch) -> None:
    repo = _repo(tmp_path / "draft", tex="\\documentclass{article}\n")
    hub = hubmod.Hub([tmp_path], data=tmp_path / "data")
    monkeypatch.setattr(hubmod, "FIRST_PROJECT_PORT", 18950)
    first = hub.open(str(repo)).port
    try:
        assert hubmod.answers(first)  # a real connection, so TIME_WAIT follows
        hub.stop(str(repo))
        assert hub.open(str(repo)).port == first
    finally:
        hub.stop(str(repo))
