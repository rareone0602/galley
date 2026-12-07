"""Run one turn of Codex in a session's worktree, and translate what it says.

Codex is driven through `codex exec --json`, which prints one JSON event per
line on stdout. Each turn is a separate process: the first turn starts a
thread, and later turns resume it by id. The CLI runs on the ChatGPT login
(`forced_login_method="chatgpt"`), so a turn spends the subscription rather
than API credits.

Codex has no per-tool hook of the kind Claude's guard uses. What confines it
is its own sandbox: `workspace-write` makes the worktree and the configured
writable directories the only places a command may write. Under
`shell = "full"` the sandbox is off and the agent's instructions are the only
boundary.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ..config import Config, child_env

#: The executable. Overridable for tests and for an install outside PATH.
BINARY_ENV_VAR = "GALLEY_CODEX"

#: How long a stopped turn is given to exit before it is killed.
STOP_GRACE_SECONDS = 5.0

#: How much of stderr is kept to explain a failed turn.
STDERR_TAIL = 4000


def binary() -> str | None:
    """The Codex executable, or None if it is not installed."""
    return os.environ.get(BINARY_ENV_VAR) or shutil.which("codex")


def available() -> bool:
    return binary() is not None


def _toml(value: Any) -> str:
    """A value in TOML syntax for a `-c key=value` override.

    JSON strings, booleans and arrays of strings are valid TOML, so `json.dumps`
    covers every value used here.
    """
    return json.dumps(value)


def command(cfg: Config, thread_id: str | None) -> list[str]:
    """The argument list for one turn. The prompt is sent on stdin."""
    exe = binary()
    if exe is None:
        raise RuntimeError(
            "Codex is not installed, or not on PATH. Install it and run "
            "`codex login`, or set GALLEY_CODEX to the executable."
        )
    agent = cfg.agent
    argv = [exe, "exec"]
    if thread_id:
        argv.append("resume")
    argv += ["--json", "--skip-git-repo-check"]

    sandbox = "danger-full-access" if agent.shell == "full" else "workspace-write"
    overrides: dict[str, Any] = {
        "sandbox_mode": sandbox,
        # A turn runs unattended; nobody is there to approve a command.
        "approval_policy": "never",
        # Run on the ChatGPT subscription and refuse to fall back to an API key.
        "forced_login_method": "chatgpt",
        "sandbox_workspace_write.writable_roots": [str(d) for d in cfg.paths.writable],
        "sandbox_workspace_write.network_access": agent.web,
    }
    if agent.codex_reasoning:
        overrides["model_reasoning_effort"] = agent.codex_reasoning
    for key, value in overrides.items():
        argv += ["-c", f"{key}={_toml(value)}"]
    if agent.codex_model:
        argv += ["-m", agent.codex_model]

    if thread_id:
        argv.append(thread_id)
    argv.append("-")
    return argv


async def run(cfg: Config, cwd: Path, prompt: str, thread_id: str | None) -> AsyncIterator[dict]:
    """Run one turn and yield its events, already in Galley's shape.

    The subprocess is always shut down when this generator is closed, whether
    the turn finished, failed, or was cancelled by Stop. It runs in its own
    process group so that the commands it started are stopped with it.
    """
    proc = await asyncio.create_subprocess_exec(
        *command(cfg, thread_id),
        cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env(),
        start_new_session=True,
        # A single event can carry a whole command's output.
        limit=64 * 1024 * 1024,
    )
    stderr: list[bytes] = []

    async def drain() -> None:
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(65536):
            stderr.append(chunk)

    draining = asyncio.create_task(drain())
    finished = False
    failure: str | None = None
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(prompt.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()

        while line := await proc.stdout.readline():
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            kind = raw.get("type")
            if kind == "turn.completed":
                finished = True
            elif kind in ("turn.failed", "error"):
                failure = _error_text(raw) or failure
            for event in normalise(raw):
                yield event

        code = await proc.wait()
        await draining
        if failure or (code != 0 and not finished):
            tail = b"".join(stderr).decode("utf-8", errors="replace")[-STDERR_TAIL:].strip()
            raise RuntimeError(failure or tail or f"codex exited with status {code}")
    finally:
        await _shut_down(proc)
        draining.cancel()


async def _shut_down(proc: asyncio.subprocess.Process) -> None:
    """Stop the process group if it is still running."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(asyncio.shield(proc.wait()), STOP_GRACE_SECONDS)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(proc.wait()), STOP_GRACE_SECONDS)


def _error_text(raw: dict) -> str | None:
    error = raw.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or "") or None
    message = raw.get("message")
    return str(message) if message else None


def normalise(raw: dict) -> list[dict]:
    """Translate one Codex event into the events the chat log renders.

    The kinds are the ones `agent.normalise` produces for Claude, so the log
    needs no second renderer. A command becomes a `Bash` tool call, a file
    change an `Edit`, and a turn's token counts a `result`.
    """
    kind = raw.get("type")
    if kind == "thread.started":
        return [
            {
                "kind": "session",
                "payload": {
                    "subtype": "init",
                    "claude_session_id": raw.get("thread_id"),
                    "model": None,
                },
            }
        ]
    if kind == "turn.completed":
        usage = raw.get("usage") or {}
        return [
            {
                "kind": "result",
                "payload": {
                    "duration_ms": None,
                    "num_turns": None,
                    "is_error": False,
                    "usage": usage,
                    # The ChatGPT subscription has no per-turn price.
                    "total_cost_usd": None,
                    "result": "",
                    "context_tokens": usage.get("input_tokens"),
                },
            }
        ]
    if kind in ("item.started", "item.completed"):
        return _item(raw.get("item") or {}, done=kind == "item.completed")
    return []


def _item(item: dict, done: bool) -> list[dict]:
    """One item of a turn: a message, a thought, or a tool call and its result."""
    what = item.get("type")
    ident = str(item.get("id", ""))
    if what == "agent_message":
        return [_text(item.get("text", ""))] if done else []
    if what == "reasoning":
        text = item.get("text", "")
        return [{"kind": "thinking", "payload": {"text": text, "agent": None}}] if done and text else []

    call = _call(what, item)
    if call is None:
        return []
    name, given = call
    if not done:
        return [_tool_use(ident, name, given)]
    # A file change and a todo list arrive only completed, with no start.
    events = [] if what in ("command_execution", "mcp_tool_call") else [_tool_use(ident, name, given)]
    events.append(
        {
            "kind": "tool_result",
            "payload": {
                "id": ident,
                "is_error": _failed(item),
                "content": _output(what, item),
                "agent": None,
            },
        }
    )
    return events


def _call(what: str | None, item: dict) -> tuple[str, dict] | None:
    """The tool name and input to show for an item, or None to show nothing."""
    if what == "command_execution":
        return "Bash", {"command": item.get("command", "")}
    if what == "file_change":
        changes = item.get("changes") or []
        return "Edit", {"changes": [f"{c.get('kind', '')} {c.get('path', '')}".strip() for c in changes]}
    if what == "mcp_tool_call":
        return f"mcp:{item.get('server', '')}.{item.get('tool', '')}", {"arguments": item.get("arguments")}
    if what == "web_search":
        return "WebSearch", {"query": item.get("query", "")}
    if what == "todo_list":
        return "TodoWrite", {"items": [i.get("text", "") for i in item.get("items") or []]}
    return None


def _failed(item: dict) -> bool:
    if item.get("status") == "failed":
        return True
    code = item.get("exit_code")
    return isinstance(code, int) and code != 0


def _output(what: str | None, item: dict) -> str:
    if what == "command_execution":
        return str(item.get("aggregated_output") or "")
    if what == "mcp_tool_call":
        result = item.get("result") or item.get("error") or ""
        return result if isinstance(result, str) else json.dumps(result)
    return str(item.get("status") or "")


def _text(text: str) -> dict:
    return {"kind": "text", "payload": {"role": "assistant", "text": text, "agent": None}}


def _tool_use(ident: str, name: str, given: dict) -> dict:
    from .agent import _shorten

    return {
        "kind": "tool_use",
        "payload": {"id": ident, "name": name, "input": _shorten(given), "agent": None},
    }
