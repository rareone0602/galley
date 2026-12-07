"""Codex as the session's agent: the command, the events, and a whole turn.

The whole-turn tests run a stand-in for the `codex` executable that prints the
events a real one prints. The shapes are copied from a real `codex exec --json`
run, so the translation is tested against what the CLI actually says.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from galley.bus import EventBus
from galley.db import Database
from galley.services import codex, git
from galley.services.agent import AgentService, UnknownProvider

REAL_TURN = [
    {"type": "thread.started", "thread_id": "01a17746-9a65-7de3-adad-3c1bc881aee5"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "I'll look."}},
    {
        "type": "item.started",
        "item": {"id": "item_1", "type": "command_execution", "command": "/bin/bash -lc ls",
                 "aggregated_output": "", "exit_code": None, "status": "in_progress"},
    },
    {
        "type": "item.completed",
        "item": {"id": "item_1", "type": "command_execution", "command": "/bin/bash -lc ls",
                 "aggregated_output": "a.txt\n", "exit_code": 0, "status": "completed"},
    },
    {"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": "DONE"}},
    {"type": "turn.completed", "usage": {"input_tokens": 34418, "cached_input_tokens": 30208,
                                         "output_tokens": 79}},
]


def _fake_codex(tmp_path: Path, events: list[dict], edit: str | None = None, code: int = 0) -> Path:
    """An executable that reads the prompt, optionally edits a file, and prints events."""
    script = tmp_path / "codex"
    lines = "\n".join(json.dumps(e) for e in events)
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, json, os\n"
        "prompt = sys.stdin.read()\n"
        "open(os.path.join(os.environ['FAKE_LOG'], 'argv.json'), 'w').write("
        "json.dumps({'argv': sys.argv[1:], 'prompt': prompt, 'cwd': os.getcwd()}))\n"
        + (f"open({edit!r}, 'w').write('edited by codex\\n')\n" if edit else "")
        + f"print({lines!r})\n"
        + f"sys.exit({code})\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


@pytest.fixture
def codex_agents(config, tmp_path, monkeypatch):
    log = tmp_path / "log"
    log.mkdir()
    monkeypatch.setenv("FAKE_LOG", str(log))
    return AgentService(config, Database(config.db_path), EventBus()), log


def test_a_real_turn_becomes_the_events_the_log_already_renders() -> None:
    events = [e for raw in REAL_TURN for e in codex.normalise(raw)]
    kinds = [e["kind"] for e in events]
    assert kinds == ["session", "text", "tool_use", "tool_result", "text", "result"]
    assert events[0]["payload"]["claude_session_id"] == REAL_TURN[0]["thread_id"]
    assert events[2]["payload"]["name"] == "Bash"
    assert events[3]["payload"]["content"] == "a.txt\n"
    assert events[3]["payload"]["id"] == events[2]["payload"]["id"]
    assert events[-1]["payload"]["context_tokens"] == 34418


def test_a_failed_command_is_marked_as_an_error() -> None:
    raw = {"type": "item.completed", "item": {"id": "i", "type": "command_execution",
                                              "command": "false", "aggregated_output": "",
                                              "exit_code": 1, "status": "failed"}}
    (result,) = codex.normalise(raw)
    assert result["kind"] == "tool_result" and result["payload"]["is_error"]


def test_the_command_runs_on_the_chatgpt_login_in_the_sandbox(config, monkeypatch) -> None:
    monkeypatch.setenv(codex.BINARY_ENV_VAR, "/bin/codex")
    argv = codex.command(config, None)
    assert argv[:2] == ["/bin/codex", "exec"] and argv[-1] == "-"
    assert 'forced_login_method="chatgpt"' in argv
    assert 'sandbox_mode="workspace-write"' in argv
    assert 'approval_policy="never"' in argv

    resumed = codex.command(config, "thread-1")
    assert resumed[2] == "resume" and resumed[-2:] == ["thread-1", "-"]

    full = replace(config, agent=replace(config.agent, shell="full"))
    assert 'sandbox_mode="danger-full-access"' in codex.command(full, None)


def test_writable_directories_are_the_sandboxs_writable_roots(config, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(codex.BINARY_ENV_VAR, "/bin/codex")
    runs = tmp_path / "runs"
    with_runs = replace(config, paths=replace(config.paths, writable=(runs,)))
    assert f"sandbox_workspace_write.writable_roots={json.dumps([str(runs)])}" in codex.command(
        with_runs, None
    )


def test_codex_is_refused_without_a_shell(config, monkeypatch) -> None:
    monkeypatch.setenv(codex.BINARY_ENV_VAR, "/bin/codex")
    off = replace(config, agent=replace(config.agent, shell="off"))
    agents = AgentService(off, Database(off.db_path), EventBus())
    with pytest.raises(UnknownProvider, match="shell"):
        agents.create("needs a shell", provider="codex")


async def test_a_whole_turn_commits_on_a_codex_branch(codex_agents, tmp_path, monkeypatch) -> None:
    agents, log = codex_agents
    row = agents.create("tighten the claim", provider="codex")
    assert row["branch"].startswith("codex/") and row["provider"] == "codex"
    tree = Path(row["worktree_path"])
    monkeypatch.setenv(codex.BINARY_ENV_VAR, str(_fake_codex(tmp_path, REAL_TURN, str(tree / "main.tex"))))

    agents.start(row["id"])
    await asyncio.wait_for(agents._tasks[row["id"]], 10)

    after = agents.db.get_session(row["id"])
    assert after["status"] == "idle"
    assert after["claude_session_id"] == REAL_TURN[0]["thread_id"]
    assert git.is_clean(tree)
    assert git.log(tree, 1)[0]["subject"] == "Codex: proposed changes"
    assert git.log(tree, 1)[0]["author"] == "Codex (galley)"

    sent = json.loads((log / "argv.json").read_text())
    assert Path(sent["cwd"]).resolve() == tree.resolve()
    assert "You never publish" in sent["prompt"], "the rules travel with the first prompt"
    assert sent["prompt"].endswith("tighten the claim")

    # The second turn resumes the thread and does not repeat the rules.
    agents.start(row["id"], "and the next one")
    await asyncio.wait_for(agents._tasks[row["id"]], 10)
    sent = json.loads((log / "argv.json").read_text())
    assert "resume" in sent["argv"] and REAL_TURN[0]["thread_id"] in sent["argv"]
    assert sent["prompt"] == "and the next one"


async def test_a_failed_codex_turn_says_why_and_keeps_its_work(codex_agents, tmp_path, monkeypatch) -> None:
    agents, _ = codex_agents
    row = agents.create("breaks", provider="codex")
    tree = Path(row["worktree_path"])
    events = [REAL_TURN[0], {"type": "turn.failed", "error": {"message": "usage limit reached"}}]
    monkeypatch.setenv(
        codex.BINARY_ENV_VAR, str(_fake_codex(tmp_path, events, str(tree / "main.tex"), code=1))
    )
    agents.start(row["id"])
    await asyncio.wait_for(agents._tasks[row["id"]], 10)

    after = agents.db.get_session(row["id"])
    assert after["status"] == "error" and "usage limit reached" in after["error"]
    assert git.is_clean(tree), "what it wrote before failing is committed"


async def test_stop_ends_the_codex_process(codex_agents, tmp_path, monkeypatch) -> None:
    agents, log = codex_agents
    row = agents.create("runs long", provider="codex")
    script = tmp_path / "codex"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, time, json\n"
        "sys.stdin.read()\n"
        "open(os.path.join(os.environ['FAKE_LOG'], 'pid'), 'w').write(str(os.getpid()))\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 't'}), flush=True)\n"
        "time.sleep(60)\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv(codex.BINARY_ENV_VAR, str(script))

    agents.start(row["id"])
    for _ in range(100):
        if (log / "pid").exists():
            break
        await asyncio.sleep(0.05)
    pid = int((log / "pid").read_text())
    await agents.stop(row["id"])

    assert agents.db.get_session(row["id"])["status"] == "stopped"
    with pytest.raises(ProcessLookupError):
        for _ in range(50):
            os.kill(pid, 0)
            await asyncio.sleep(0.05)
