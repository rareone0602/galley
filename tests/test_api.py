"""End-to-end tests: the real app, on a real (throwaway) git repository.

Diffs come from git and write-back lands on disk.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from galley.services import worktree


def test_config_reports_the_paper_and_the_backend(client) -> None:
    body = client.get("/api/config").json()
    assert body["main_branch"] == "main"
    assert body["quick_model"] == "opus"
    assert body["source_rev"]


def test_the_diff_is_sentence_shaped(client, paper_repo, git_helper) -> None:
    tree = worktree.create(paper_repo, "rewrite-the-claim", "main")
    checkout = tree.path
    text = (checkout / "main.tex").read_text()
    (checkout / "main.tex").write_text(
        text.replace(
            "by a large margin across all settings",
            "by 4.2 BLEU on average, though the gain narrows to 0.8",
        )
    )
    git_helper(checkout, "commit", "-qam", "rewrite")

    body = client.get("/api/diff", params={"branch": tree.branch}).json()
    assert [f["path"] for f in body["files"]] == ["main.tex"]
    ops = body["files"][0]["ops"]
    changes = [o for o in ops if o["type"] == "change"]
    assert len(changes) == 1, "one sentence changed, so one change op"
    assert "4.2 BLEU" in changes[0]["new"]
    assert "\\S4.1" not in changes[0]["old"], "the untouched sentence is not in the change"
    assert any(w["op"] == "ins" for w in changes[0]["new_words"])


def test_accepting_nothing_and_everything_reproduce_both_sides(client, paper_repo, git_helper) -> None:
    tree = worktree.create(paper_repo, "rewrite-again", "main")
    checkout = tree.path
    before = (paper_repo / "main.tex").read_text()
    (checkout / "main.tex").write_text(before.replace("three benchmarks", "five benchmarks"))
    git_helper(checkout, "commit", "-qam", "five")
    after = (checkout / "main.tex").read_text()

    ops = client.get("/api/diff", params={"branch": tree.branch}).json()["files"][0]["ops"]
    reject_all = "".join(o["old"] if o["type"] == "change" else o["new"] for o in ops)
    accept_all = "".join(o["new"] for o in ops)
    assert reject_all == before
    assert accept_all == after


def test_write_back_writes_the_whole_buffer(client, paper_repo) -> None:
    merged = "\\documentclass{article}\n\\begin{document}\nAccepted.\n\\end{document}\n"
    body = client.put("/api/files/main.tex", json={"content": merged}).json()
    assert body["ok"]
    assert (paper_repo / "main.tex").read_text() == merged


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",              # absolute: pathlib lets it win over the repo root
        "sections/..%2f..%2fout.tex",  # encoded traversal, not normalised by the client
    ],
)
def test_write_back_refuses_to_escape_the_paper_repo(client, tmp_path, path: str) -> None:
    resp = client.put(f"/api/files/{path}", json={"content": "no"})
    assert resp.status_code == 400
    assert "escapes" in resp.json()["detail"]
    assert not (tmp_path / "out.tex").exists()


def test_git_status_shows_the_branch_and_the_worktrees(client, paper_repo) -> None:
    worktree.create(paper_repo, "a-change", "main")
    body = client.get("/api/git/status").json()
    assert body["branch"] == "main"
    assert any(w["branch"].startswith("claude/") for w in body["worktrees"])


def test_commit_refuses_to_stage_everything(client) -> None:
    resp = client.post("/api/git/commit", json={"message": "x", "paths": []})
    assert resp.status_code == 400
    assert "explicit paths" in resp.json()["detail"]


def test_a_galley_owned_branch_can_be_deleted(client, paper_repo, git_helper) -> None:
    tree = worktree.create(paper_repo, "disposable", "main")
    assert client.delete("/api/branches", params={"branch": tree.branch}).json()["ok"]
    assert not tree.path.exists()
    assert tree.branch not in git_helper(paper_repo, "branch", "--list", "claude/*")


def test_galley_does_not_delete_a_branch_it_did_not_make(client, paper_repo, git_helper) -> None:
    git_helper(paper_repo, "branch", "mine")
    listed = {b["branch"]: b for b in client.get("/api/branches").json()}
    assert not listed["mine"]["made_here"]
    resp = client.delete("/api/branches", params={"branch": "mine"})
    assert resp.status_code == 409
    assert "git branch -D mine" in resp.json()["detail"]
    assert "mine" in git_helper(paper_repo, "branch", "--list", "mine")


def test_sync_refuses_on_a_dirty_tree(client, paper_repo) -> None:
    (paper_repo / "main.tex").write_text("dirty\n")
    body = client.post("/api/git/sync", json={}).json()
    assert not body["ok"]
    assert body["step"] == "precondition"
    assert "uncommitted" in body["message"]


def test_sync_refuses_off_the_main_branch(client, paper_repo, git_helper) -> None:
    git_helper(paper_repo, "checkout", "-q", "-b", "somewhere-else")
    body = client.post("/api/git/sync", json={}).json()
    assert not body["ok"]
    assert "not main" in body["message"]


def test_worktrees_are_excluded_locally_not_via_gitignore(client, paper_repo) -> None:
    """A session's checkout must not show up as untracked, and must never be
    committable — Overleaf should only ever see prose you accepted."""
    tree = worktree.create(paper_repo, "any-change", "main")
    assert tree.path.is_dir()

    exclude = (paper_repo / ".git" / "info" / "exclude").read_text()
    assert ".worktrees/" in exclude
    assert not (paper_repo / ".gitignore").exists() or ".worktrees" not in (
        paper_repo / ".gitignore"
    ).read_text()

    status = client.get("/api/git/status").json()
    assert not any(f["path"].startswith(".worktrees") for f in status["files"])


# -- long jobs run in the background --------------------------------------
#
# Everything that starts one must be reached from an async route: a sync route
# runs in a worker thread, where asyncio.create_task raises "no running event
# loop". That bug shipped twice, so every such endpoint is exercised here.


def _successful_compile(repo, main_tex, outdir, **_kwargs):
    from galley.services.latex import CompileResult

    pdf = outdir / Path(main_tex).with_suffix(".pdf").name
    pdf.write_bytes(b"%PDF successful")
    return CompileResult(True, pdf, [], "")


async def test_compile_starts_in_the_background_and_reports_progress(client, monkeypatch) -> None:
    import galley.services.latex as latex

    monkeypatch.setattr(latex, "compile_pdf", _successful_compile)
    started = client.post("/api/compile", json={}).json()
    assert started["state"] in ("running", "done")

    for _ in range(50):
        state = client.get("/api/compile").json()
        if state["state"] != "running":
            break
        await asyncio.sleep(0.05)
    assert state["state"] == "done"
    assert state["ok"] is True
    assert state["elapsed_seconds"] is not None


async def test_a_good_build_renews_the_pdf_beside_the_source(
    client, config, paper_repo, monkeypatch
) -> None:
    # The PDF beside main.tex has the paper's name. Left as old as the last
    # hand-run latexmk, it disagreed with every build after it.
    import galley.services.latex as latex

    stale = paper_repo / Path(config.paper.main_tex).with_suffix(".pdf")
    stale.write_bytes(b"%PDF old")

    def build(repo, main_tex, outdir, **_k):
        outdir.mkdir(parents=True, exist_ok=True)
        pdf = outdir / (Path(main_tex).stem + ".pdf")
        pdf.write_bytes(b"%PDF new")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", build)
    client.post("/api/compile", json={})
    for _ in range(50):
        if client.get("/api/compile").json()["state"] != "running":
            break
        await asyncio.sleep(0.05)
    assert stale.read_bytes() == b"%PDF new"

    # A failed build leaves it alone: the last good paper is still the paper.
    monkeypatch.setattr(latex, "compile_pdf", lambda *a, **k: latex.CompileResult(False, None, [], ""))
    stale.write_bytes(b"%PDF good")
    client.post("/api/compile", json={})
    for _ in range(50):
        if client.get("/api/compile").json()["state"] != "running":
            break
        await asyncio.sleep(0.05)
    assert stale.read_bytes() == b"%PDF good"


async def test_review_starts_in_the_background(client, monkeypatch, paper_repo) -> None:
    import galley.services.latex as latex

    monkeypatch.setattr(
        latex, "latexdiff_pdf", lambda *a, **k: latex.CompileResult(True, None, [], "")
    )
    tree = worktree.create(paper_repo, "review-me", "main")
    started = client.post("/api/review", json={"branch": tree.branch}).json()
    assert started["state"] in ("running", "done")

    for _ in range(50):
        state = client.get("/api/review", params={"branch": tree.branch}).json()
        if state["state"] != "running":
            break
        await asyncio.sleep(0.05)
    assert state["state"] == "done"


async def test_a_failing_job_is_reported_not_swallowed(client, monkeypatch) -> None:
    import galley.services.latex as latex

    def explode(*_a, **_k):
        raise RuntimeError("latexmk is not installed")

    monkeypatch.setattr(latex, "compile_pdf", explode)
    client.post("/api/compile", json={})
    for _ in range(50):
        state = client.get("/api/compile").json()
        if state["state"] != "running":
            break
        await asyncio.sleep(0.05)
    assert state["state"] == "failed"
    assert "latexmk is not installed" in state["error"]


async def test_asking_twice_joins_the_run_already_going(client, monkeypatch) -> None:
    """A second click must not start a second latexmk over the same output."""
    import time

    import galley.services.latex as latex

    calls = []

    def slow(*_a, **_k):
        calls.append(1)
        time.sleep(0.4)
        return _successful_compile(*_a, **_k)

    monkeypatch.setattr(latex, "compile_pdf", slow)
    client.post("/api/compile", json={})
    await asyncio.sleep(0.05)
    second = client.post("/api/compile", json={}).json()
    assert second["state"] == "running"

    for _ in range(60):
        if client.get("/api/compile").json()["state"] != "running":
            break
        await asyncio.sleep(0.05)
    assert len(calls) == 1


async def test_a_build_records_whether_a_save_set_it_off(client, monkeypatch) -> None:
    """Saving a file rebuilds the paper, the way Overleaf does. Whether that
    earns its place is a question only the usage log can answer, so a build
    says which of the two it was."""
    import galley.services.latex as latex

    monkeypatch.setattr(latex, "compile_pdf", _successful_compile)
    client.post("/api/compile", json={"auto": True})
    for _ in range(50):
        if client.get("/api/compile").json()["state"] != "running":
            break
        await asyncio.sleep(0.05)

    rows = client.app.state.db.usage_since(0)
    runs = [r for r in rows if r["kind"] == "compile.run"]
    assert runs and runs[-1]["detail"]["auto"] is True


def test_a_review_needs_a_branch(client) -> None:
    assert client.post("/api/review", json={}).status_code == 400


def test_segments_cannot_read_outside_the_project(client) -> None:
    resp = client.get("/api/segments", params={"path": "../../../../etc/passwd"})
    assert resp.status_code == 400


def test_a_write_into_git_plumbing_is_refused(client, paper_repo) -> None:
    before = (paper_repo / ".git" / "config").read_text()
    resp = client.put("/api/files/.git/config", json={"content": "oops"})
    assert resp.status_code == 409
    assert (paper_repo / ".git" / "config").read_text() == before


def test_a_guarded_write_can_be_followed_by_another(client, paper_repo) -> None:
    """The merge pane saves a file, you answer one more change, and save again.
    The second write is guarded by the fingerprint the first one returned."""
    from galley.services import files

    first_sha = files.digest((paper_repo / "main.tex").read_text())
    one = client.put("/api/files/main.tex", json={"content": "one\n", "if_match": first_sha})
    assert one.status_code == 200
    two = client.put("/api/files/main.tex", json={"content": "two\n", "if_match": one.json()["sha"]})
    assert two.status_code == 200
    stale = client.put("/api/files/main.tex", json={"content": "three\n", "if_match": first_sha})
    assert stale.status_code == 409
    assert (paper_repo / "main.tex").read_text() == "two\n"


def test_a_crlf_file_matches_only_its_exact_fingerprint(client, paper_repo) -> None:
    from galley.services import files

    (paper_repo / "notes.txt").write_bytes(b"a\r\nb\r\n")
    for seen in ("a\r\nb\r\n", "a\nb\n"):
        (paper_repo / "notes.txt").write_bytes(b"a\r\nb\r\n")
        resp = client.put(
            "/api/files/notes.txt", json={"content": seen, "if_match": files.digest(seen)}
        )
        assert resp.status_code == (200 if seen == "a\r\nb\r\n" else 409), seen
        assert (paper_repo / "notes.txt").read_bytes() == b"a\r\nb\r\n"


def test_a_repository_with_no_commits_opens_and_says_what_it_needs(tmp_path) -> None:
    """`git init` and nothing else: the page must load, the first commit must
    be possible from the Git panel, and a session must say why it cannot
    start rather than fail with an internal error."""
    import subprocess

    from fastapi.testclient import TestClient

    from galley.app import create_app
    from galley.config import load

    repo = tmp_path / "fresh"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in (("user.email", "t@localhost"), ("user.name", "T")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    (repo / "report.tex").write_text("\\documentclass{article}\n\\begin{document}\nHi.\n\\end{document}\n")
    path = tmp_path / "galley.toml"
    path.write_text(
        f'[paths]\npaper_repo = "{repo}"\nstate_dir = "{tmp_path / "state"}"\n'
        '[paper]\nmain_branch = "main"\nmain_tex = "report.tex"\n'
    )
    with TestClient(create_app(load(path)), base_url="http://127.0.0.1") as client:
        assert client.get("/api/branches").json() == []
        status = client.get("/api/git/status").json()
        assert status["branch"] == "main" and status["head"] is None
        assert client.get("/api/config").json()["source_rev"].startswith("unborn+")

        assert client.post("/api/git/commit", json={"message": "Start", "paths": ["report.tex"]}).status_code == 200
        assert not client.get("/api/config").json()["source_rev"].startswith("unborn+")
