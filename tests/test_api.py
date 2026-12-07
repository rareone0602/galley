"""End-to-end tests: the real app, on a real (throwaway) git repository.

Nothing here mocks git. A session really creates a worktree, the diff really
comes from `git diff`, and the write-back really lands on disk.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from conftest import opening


def test_config_reports_the_paper_and_the_backend(client) -> None:
    body = client.get("/api/config").json()
    assert body["main_branch"] == "main"
    assert body["max_concurrent_sessions"] == 2
    # Which Claude answers is the one thing about a session you cannot tell by
    # reading what it wrote, so the toolbar shows it.
    assert body["agent_model"] == "opus"


def test_creating_a_session_makes_a_worktree_and_a_branch(client, paper_repo, git_helper) -> None:
    row = client.post(
        "/api/sessions", json={"prompt": "tighten the ablation paragraph", "start": False}
    ).json()
    assert row["branch"] == "claude/tighten-the-ablation-paragraph"
    assert Path(row["worktree_path"]).is_dir()
    assert "claude/tighten-the-ablation-paragraph" in git_helper(paper_repo, "branch", "--list", "claude/*")


def test_two_sessions_from_the_same_prompt_get_distinct_branches(client) -> None:
    a = client.post("/api/sessions", json={"prompt": "same idea", "start": False}).json()
    b = client.post("/api/sessions", json={"prompt": "same idea", "start": False}).json()
    assert a["branch"] != b["branch"]
    assert b["branch"].endswith("-2")


def test_the_session_cap_is_enforced(client, config) -> None:
    # The cap counts *running* sessions; unstarted ones do not consume it.
    from galley.db import Database

    db = Database(config.db_path)
    for n in range(config.limits.max_concurrent_sessions):
        row = client.post("/api/sessions", json={"prompt": f"idea {n}", "start": False}).json()
        db.update_session(row["id"], status="running")
    resp = client.post("/api/sessions", json={"prompt": "one too many", "start": False})
    assert resp.status_code == 429
    assert "cap" in resp.json()["detail"]


def test_the_diff_is_sentence_shaped(client, paper_repo, git_helper) -> None:
    row = client.post("/api/sessions", json={"prompt": "rewrite the claim", "start": False}).json()
    worktree = Path(row["worktree_path"])
    text = (worktree / "main.tex").read_text()
    (worktree / "main.tex").write_text(
        text.replace(
            "by a large margin across all settings",
            "by 4.2 BLEU on average, though the gain narrows to 0.8",
        )
    )
    git_helper(worktree, "commit", "-qam", "rewrite")

    body = client.get("/api/diff", params={"branch": row["branch"]}).json()
    assert [f["path"] for f in body["files"]] == ["main.tex"]
    ops = body["files"][0]["ops"]
    changes = [o for o in ops if o["type"] == "change"]
    assert len(changes) == 1, "one sentence changed, so one change op"
    assert "4.2 BLEU" in changes[0]["new"]
    assert "\\S4.1" not in changes[0]["old"], "the untouched sentence is not in the change"
    assert any(w["op"] == "ins" for w in changes[0]["new_words"])


def test_accepting_nothing_and_everything_reproduce_both_sides(client, paper_repo, git_helper) -> None:
    row = client.post("/api/sessions", json={"prompt": "rewrite again", "start": False}).json()
    worktree = Path(row["worktree_path"])
    before = (paper_repo / "main.tex").read_text()
    (worktree / "main.tex").write_text(before.replace("three benchmarks", "five benchmarks"))
    git_helper(worktree, "commit", "-qam", "five")
    after = (worktree / "main.tex").read_text()

    ops = client.get("/api/diff", params={"branch": row["branch"]}).json()["files"][0]["ops"]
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
    client.post("/api/sessions", json={"prompt": "a change", "start": False})
    body = client.get("/api/git/status").json()
    assert body["branch"] == "main"
    assert any(w["branch"].startswith("claude/") for w in body["worktrees"])


def test_commit_refuses_to_stage_everything(client) -> None:
    resp = client.post("/api/git/commit", json={"message": "x", "paths": []})
    assert resp.status_code == 400
    assert "explicit paths" in resp.json()["detail"]


def test_removing_a_session_drops_the_worktree_and_keeps_the_branch(
    client, paper_repo, git_helper
) -> None:
    row = client.post("/api/sessions", json={"prompt": "disposable", "start": False}).json()
    assert Path(row["worktree_path"]).is_dir()
    client.delete(f"/api/sessions/{row['id']}")
    assert not Path(row["worktree_path"]).is_dir()
    assert row["branch"] in git_helper(paper_repo, "branch", "--list", "claude/*")


def test_a_branch_left_by_a_deleted_chat_can_be_deleted(client, paper_repo, git_helper) -> None:
    # Chats deleted before deleting took the branch too: the branch stayed,
    # under "other branches", with nothing on the rail that could remove it.
    row = client.post("/api/sessions", json={"prompt": "left behind", "start": False}).json()
    client.delete(f"/api/sessions/{row['id']}")
    listed = {b["branch"]: b for b in client.get("/api/branches").json()}
    assert listed[row["branch"]]["made_here"] and listed[row["branch"]]["session_id"] is None

    assert client.delete("/api/branches", params={"branch": row["branch"]}).json()["ok"]
    assert row["branch"] not in git_helper(paper_repo, "branch", "--list", "claude/*")


def test_a_branch_is_not_deleted_out_from_under_its_chat(client, paper_repo, git_helper) -> None:
    row = client.post("/api/sessions", json={"prompt": "still talking", "start": False}).json()
    resp = client.delete("/api/branches", params={"branch": row["branch"]})
    assert resp.status_code == 409
    assert "delete the chat" in resp.json()["detail"]
    assert row["branch"] in git_helper(paper_repo, "branch", "--list", "claude/*")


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
    row = client.post("/api/sessions", json={"prompt": "any change", "start": False}).json()
    assert Path(row["worktree_path"]).is_dir()

    exclude = (paper_repo / ".git" / "info" / "exclude").read_text()
    assert ".worktrees/" in exclude
    assert not (paper_repo / ".gitignore").exists() or ".worktrees" not in (
        paper_repo / ".gitignore"
    ).read_text()

    status = client.get("/api/git/status").json()
    assert not any(f["path"].startswith(".worktrees") for f in status["files"])


# -- actually starting an agent -------------------------------------------


class _Text:
    def __init__(self, text: str) -> None:
        self.text = text


class TextBlock(_Text): ...


class AssistantMessage:
    def __init__(self, content) -> None:
        self.content = content


@pytest.fixture
def fake_agent(monkeypatch):
    """Stand in for the SDK, so the spawn path runs without spending anything."""
    seen = {}

    async def fake_query(prompt, options):
        seen["prompt"] = await opening(prompt)
        seen["options"] = options
        # The agent writes a file, the way a real one would.
        (Path(options.cwd) / "main.tex").write_text("Rewritten by the agent.\n")
        yield AssistantMessage([TextBlock("Rewrote one sentence.")])

    monkeypatch.setattr("galley.services.agent.query", fake_query)
    return seen


async def test_starting_a_session_runs_the_agent_and_logs_it(client, fake_agent) -> None:
    """A sync route would run this in a worker thread, where creating the
    agent's asyncio task fails with 'no running event loop'."""
    row = client.post("/api/sessions", json={"prompt": "tighten one sentence"}).json()
    for _ in range(50):
        if client.get(f"/api/sessions/{row['id']}").json()["status"] == "idle":
            break
        await asyncio.sleep(0.05)

    session = client.get(f"/api/sessions/{row['id']}").json()
    assert session["status"] == "idle", session.get("error")
    assert fake_agent["prompt"] == "tighten one sentence"
    assert fake_agent["options"].cwd == row["worktree_path"]


async def test_the_agents_work_is_committed_and_shows_in_the_merge_pane(
    client, fake_agent
) -> None:
    row = client.post("/api/sessions", json={"prompt": "rewrite it"}).json()
    for _ in range(50):
        if client.get(f"/api/sessions/{row['id']}").json()["status"] == "idle":
            break
        await asyncio.sleep(0.05)

    body = client.get("/api/diff", params={"branch": row["branch"]}).json()
    assert [f["path"] for f in body["files"]] == ["main.tex"]
    assert any("Rewritten by the agent." in op["new"] for op in body["files"][0]["ops"])


async def test_a_follow_up_message_starts_another_turn(client, fake_agent) -> None:
    row = client.post("/api/sessions", json={"prompt": "first", "start": False}).json()
    assert client.post(f"/api/sessions/{row['id']}/message", json={"text": "second"}).json()["ok"]
    for _ in range(50):
        if client.get(f"/api/sessions/{row['id']}").json()["status"] == "idle":
            break
        await asyncio.sleep(0.05)
    assert fake_agent["prompt"] == "second"


async def _settled(client, session_id: str) -> dict:
    for _ in range(50):
        row = client.get(f"/api/sessions/{session_id}").json()
        if row["status"] != "running":
            return row
        await asyncio.sleep(0.05)
    return client.get(f"/api/sessions/{session_id}").json()


def _turn(monkeypatch, seen: dict, *, cost: float, context: dict):
    """A fake SDK whose one turn costs `cost` and ends with a call this big."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock

    async def fake_query(prompt, options):
        prompt = await opening(prompt)
        seen.setdefault("prompts", []).append(prompt)
        if prompt == "/compact":
            yield SystemMessage(
                subtype="compact_boundary",
                data={"compact_metadata": {"trigger": "manual", "pre_tokens": 26222, "post_tokens": 1871}},
            )
        else:
            yield SystemMessage(subtype="init", data={"session_id": "claude-1", "model": "m"})
            yield SystemMessage(subtype="status", data={"status": "requesting"})
            yield AssistantMessage([TextBlock("Done.")], model="m", usage=context)
        yield ResultMessage(
            subtype="success", duration_ms=10, duration_api_ms=9, is_error=False,
            num_turns=1, session_id="claude-1", total_cost_usd=cost,
        )

    monkeypatch.setattr("galley.services.agent.query", fake_query)


async def test_a_turn_records_what_it_cost_and_how_big_the_context_grew(client, monkeypatch) -> None:
    """The two numbers that say whether a session is worth compacting, on the
    row so the rail can show them without replaying the log."""
    seen: dict = {}
    _turn(monkeypatch, seen, cost=0.5,
          context={"input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10})
    row = client.post("/api/sessions", json={"prompt": "first"}).json()
    row = await _settled(client, row["id"])
    assert row["context_tokens"] == 112
    assert row["cost_usd"] == 0.5

    client.post(f"/api/sessions/{row['id']}/message", json={"text": "again"})
    row = await _settled(client, row["id"])
    assert row["cost_usd"] == 1.0, "a session's cost is the sum of its turns"


async def test_stopping_a_session_that_is_not_running_changes_nothing(client) -> None:
    """Shutdown stops every session, so before this every idle session read
    'stopped' after each restart of the server."""
    row = client.post("/api/sessions", json={"prompt": "first", "start": False}).json()
    assert client.post(f"/api/sessions/{row['id']}/stop").json()["ok"]
    assert client.get(f"/api/sessions/{row['id']}").json()["status"] == "created"


def _hanging_turn(monkeypatch, seen: dict):
    """A turn that writes one thing and then never ends, like a real one that
    has gone wrong: the only way out of it is Stop."""
    from claude_agent_sdk import SystemMessage

    async def fake_query(prompt, options):
        try:
            yield SystemMessage(subtype="init", data={"session_id": "claude-1", "model": "m"})
            (Path(options.cwd) / "half.tex").write_text("\\section{Half a patch}\n")
            seen["writing"] = True
            await asyncio.sleep(3600)
            yield SystemMessage(subtype="init", data={"session_id": "claude-1", "model": "m"})
        finally:
            # The SDK terminates the CLI subprocess here. Nothing does it if
            # the generator is never closed.
            seen["closed"] = True

    monkeypatch.setattr("galley.services.agent.query", fake_query)


async def _until(check, tries: int = 80) -> None:
    for _ in range(tries):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("never happened")


async def test_stopping_a_turn_ends_it(client, monkeypatch) -> None:
    """The route reaches the running turn at all. What the teardown does is
    pinned in test_agent, where it can be observed the moment stop returns."""
    seen: dict = {}
    _hanging_turn(monkeypatch, seen)
    row = client.post("/api/sessions", json={"prompt": "runs away"}).json()
    await _until(lambda: seen.get("writing"))

    assert client.post(f"/api/sessions/{row['id']}/stop").json()["ok"]
    assert client.get(f"/api/sessions/{row['id']}").json()["status"] == "stopped"
    assert seen.get("closed")


async def test_stopping_a_turn_keeps_what_it_had_already_written(
    client, monkeypatch
) -> None:
    """Half a patch is still a patch. It was being left uncommitted in the
    worktree, which meant Review showed nothing and the work was invisible."""
    seen: dict = {}
    _hanging_turn(monkeypatch, seen)
    row = client.post("/api/sessions", json={"prompt": "half a job"}).json()
    await _until(lambda: seen.get("writing"))
    client.post(f"/api/sessions/{row['id']}/stop")

    changed = [f["path"] for f in client.get(f"/api/sessions/{row['id']}").json()["files"]]
    assert changed == ["half.tex"]

    kinds = [e["kind"] for e in client.app.state.db.session_events(row["id"])]
    assert kinds.count("turn_end") == 1, "stopping is an ending, and the log says so"


async def test_compacting_before_the_first_turn_is_refused(client) -> None:
    row = client.post("/api/sessions", json={"prompt": "first", "start": False}).json()
    resp = client.post(f"/api/sessions/{row['id']}/compact")
    assert resp.status_code == 409
    assert "not had a turn" in resp.json()["detail"]


async def test_compacting_sends_the_clis_own_command_and_logs_only_the_boundary(
    client, monkeypatch
) -> None:
    """`/compact` is not something you said, so the log carries the boundary
    it produced and no prompt. The context is unknown until the next call."""
    seen: dict = {}
    _turn(monkeypatch, seen, cost=0.25,
          context={"input_tokens": 2, "cache_read_input_tokens": 26000, "cache_creation_input_tokens": 100})
    row = client.post("/api/sessions", json={"prompt": "first"}).json()
    row = await _settled(client, row["id"])
    assert row["context_tokens"] == 26102

    assert client.post(f"/api/sessions/{row['id']}/compact").json()["ok"]
    row = await _settled(client, row["id"])
    assert seen["prompts"][-1] == "/compact"
    assert row["context_tokens"] is None
    assert row["cost_usd"] == 0.5

    events = client.app.state.db.session_events(row["id"])
    kinds = [e["kind"] for e in events]
    assert kinds.count("prompt") == 1, kinds
    assert "status" not in kinds and "session" in kinds
    folded = next(e for e in events if e["kind"] == "compact")["payload"]
    assert (folded["pre_tokens"], folded["post_tokens"]) == (26222, 1871)


async def test_a_failed_start_leaves_no_worktree_behind(client, paper_repo, monkeypatch) -> None:
    """Otherwise the slug is silently claimed and the next identical prompt
    becomes '-2' for no reason a human can see."""

    def explode(*_a, **_k):
        raise RuntimeError("no running event loop")

    monkeypatch.setattr(client.app.state.agents, "start", explode)
    resp = client.post("/api/sessions", json={"prompt": "doomed session"})
    assert resp.status_code == 500
    assert "could not start the agent" in resp.json()["detail"]
    assert not (paper_repo / ".worktrees" / "doomed-session").exists()
    assert client.get("/api/git/status").json()["worktrees"] == []


async def test_a_session_whose_worktree_vanished_stops_being_listed(client, config) -> None:
    """A crash between creating the worktree and starting the agent used to
    leave a row pointing at nothing, which the rail still offered you."""
    import shutil

    from galley.app import create_app
    from fastapi.testclient import TestClient

    row = client.post("/api/sessions", json={"prompt": "will vanish", "start": False}).json()
    shutil.rmtree(row["worktree_path"])

    with TestClient(create_app(config), base_url="http://127.0.0.1") as fresh:
        listed = [s["id"] for s in fresh.get("/api/sessions").json() if s["status"] != "removed"]
        assert row["id"] not in listed


# -- long jobs run in the background --------------------------------------
#
# Everything that starts one must be reached from an async route: a sync route
# runs in a worker thread, where asyncio.create_task raises "no running event
# loop". That bug shipped twice, so every such endpoint is exercised here.


async def test_compile_starts_in_the_background_and_reports_progress(client, monkeypatch) -> None:
    import galley.services.latex as latex

    monkeypatch.setattr(
        latex, "compile_pdf", lambda *a, **k: latex.CompileResult(True, None, [], "")
    )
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


async def test_review_starts_in_the_background(client, monkeypatch) -> None:
    import galley.services.latex as latex

    monkeypatch.setattr(
        latex, "latexdiff_pdf", lambda *a, **k: latex.CompileResult(True, None, [], "")
    )
    row = client.post("/api/sessions", json={"prompt": "review me", "start": False}).json()
    started = client.post("/api/review", json={"branch": row["branch"]}).json()
    assert started["state"] in ("running", "done")

    for _ in range(50):
        state = client.get("/api/review", params={"branch": row["branch"]}).json()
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
        return latex.CompileResult(True, None, [], "")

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

    monkeypatch.setattr(
        latex, "compile_pdf", lambda *a, **k: latex.CompileResult(True, None, [], "")
    )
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


# -- a session starts from the paper as you see it, not as you last committed --


def test_a_session_carries_your_uncommitted_work_in(client, paper_repo: Path) -> None:
    source = paper_repo / "main.tex"
    source.write_text(source.read_text().replace("three benchmarks", "seven benchmarks"))
    (paper_repo / "unsaved.tex").write_text("\\section{Draft}\n")

    row = client.post("/api/sessions", json={"prompt": "carry it", "start": False}).json()
    tree = Path(row["worktree_path"])
    assert "seven benchmarks" in (tree / "main.tex").read_text()
    assert (tree / "unsaved.tex").is_file()


def test_your_own_edits_are_not_reported_as_the_agents(client, paper_repo: Path) -> None:
    source = paper_repo / "main.tex"
    source.write_text(source.read_text().replace("three benchmarks", "seven benchmarks"))

    row = client.post("/api/sessions", json={"prompt": "quiet", "start": False}).json()
    assert client.get(f"/api/sessions/{row['id']}").json()["files"] == []

    body = client.get("/api/diff", params={"branch": row["branch"]}).json()
    assert body["files"] == [], "the agent changed nothing, so there is nothing to merge"


def test_a_deleted_file_is_carried_in_as_a_deletion(client, paper_repo: Path, git_helper) -> None:
    (paper_repo / "old.tex").write_text("\\section{Old}\n")
    git_helper(paper_repo, "add", "-A")
    git_helper(paper_repo, "commit", "-qm", "add old")
    (paper_repo / "old.tex").unlink()

    row = client.post("/api/sessions", json={"prompt": "gone", "start": False}).json()
    assert not (Path(row["worktree_path"]) / "old.tex").exists()


def test_a_session_left_running_by_a_hard_quit_does_not_hold_the_cap(config) -> None:
    """The second Ctrl-C skips the shutdown, so the row still says running.
    A process that has just started is running nothing."""
    from fastapi.testclient import TestClient

    from galley.app import create_app
    from galley.db import Database

    with TestClient(create_app(config), base_url="http://127.0.0.1") as c:
        rows = [
            c.post("/api/sessions", json={"prompt": f"idea {n}", "start": False}).json()
            for n in range(config.limits.max_concurrent_sessions)
        ]
    db = Database(config.db_path)
    for row in rows:
        db.update_session(row["id"], status="running")

    with TestClient(create_app(config), base_url="http://127.0.0.1") as c:
        assert {r["status"] for r in c.get("/api/sessions").json()} == {"stopped"}
        resp = c.post("/api/sessions", json={"prompt": "after the restart", "start": False})
        assert resp.status_code == 200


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


def test_a_crlf_file_matches_the_fingerprint_either_reader_was_given(client, paper_repo) -> None:
    from galley.services import files

    (paper_repo / "notes.txt").write_bytes(b"a\r\nb\r\n")
    for seen in ("a\r\nb\r\n", "a\nb\n"):
        (paper_repo / "notes.txt").write_bytes(b"a\r\nb\r\n")
        resp = client.put(
            "/api/files/notes.txt", json={"content": seen, "if_match": files.digest(seen)}
        )
        assert resp.status_code == 200, seen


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
        config = client.get("/api/config").json()
        assert "no commits yet" in config["providers"]["claude"]
        res = client.post("/api/sessions", json={"prompt": "fix it", "start": False})
        assert res.status_code == 400 and "no commits yet" in res.json()["detail"]

        assert client.post("/api/git/commit", json={"message": "Start", "paths": ["report.tex"]}).status_code == 200
        assert client.get("/api/config").json()["providers"]["claude"] is None


async def test_a_message_sent_while_claude_works_joins_the_turn(client, monkeypatch) -> None:
    """Steering: the message goes into the running turn rather than being
    refused, and the log puts it where Claude read it."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, UserMessage

    heard: list[str] = []
    release = asyncio.Event()

    async def fake_query(prompt, options):
        assert options.extra_args.get("replay-user-messages", "") is None
        stream = aiter(prompt)
        first = (await anext(stream))["message"]["content"]
        yield UserMessage(first)  # the CLI repeats each prompt it takes
        yield AssistantMessage([TextBlock("Working on it.")], model="m")
        await release.wait()
        said = (await anext(stream))["message"]["content"]
        heard.append(said)
        yield UserMessage(said)
        yield AssistantMessage([TextBlock("Changed course.")], model="m")
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=2, session_id="c-1",
        )
        # The stream ends once nothing is owed, and that ends the turn.
        assert await anext(stream, None) is None

    monkeypatch.setattr("galley.services.agent.query", fake_query)
    row = client.post("/api/sessions", json={"prompt": "do the long thing"}).json()
    await asyncio.sleep(0.05)
    reply = client.post(f"/api/sessions/{row['id']}/message", json={"text": "skip section 3"}).json()
    assert reply["how"] == "steered"
    release.set()
    row = await _settled(client, row["id"])

    assert row["status"] == "idle" and heard == ["skip section 3"]
    log = [(e["kind"], e["payload"]) for e in client.app.state.db.session_events(row["id"])]
    prompts = [p for kind, p in log if kind == "prompt"]
    assert prompts == [
        {"text": "do the long thing"},
        {"text": "skip section 3", "while_working": True},
    ]
    texts = [p["text"] for kind, p in log if kind == "text"]
    assert texts == ["Working on it.", "Changed course."], "the echo is not shown as text"


async def test_a_message_to_a_working_codex_stops_its_turn_and_starts_the_next(client, monkeypatch) -> None:
    """Codex takes nothing mid-turn, so the turn is stopped — its work
    committed — and the message is the next one."""
    from galley.services import codex

    started: list[str] = []

    async def fake_run(cfg, cwd, prompt, thread):
        started.append(prompt)
        yield {"kind": "session", "payload": {"subtype": "init", "claude_session_id": "t-1"}}
        if len(started) == 1:
            (cwd / "half.tex").write_text("half\n")
            await asyncio.sleep(3600)

    monkeypatch.setattr(codex, "run", fake_run)
    monkeypatch.setattr(codex, "available", lambda: True)
    row = client.post("/api/sessions", json={"prompt": "long", "provider": "codex"}).json()
    await _until(lambda: len(started) == 1)
    await asyncio.sleep(0.05)
    reply = client.post(f"/api/sessions/{row['id']}/message", json={"text": "stop and do this"}).json()
    assert reply["how"] == "interrupted"
    row = await _settled(client, row["id"])

    assert started[1] == "stop and do this"
    ends = [e["payload"] for e in client.app.state.db.session_events(row["id"]) if e["kind"] == "turn_end"]
    assert ends[0]["stopped"] and ends[0]["steered"] and ends[0]["committed"]
