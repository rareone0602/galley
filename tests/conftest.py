from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

# Galley refuses to start with a billing key in the environment. Tests are not
# an exception to that, but they must not depend on the developer's shell.
for _var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
    os.environ.pop(_var, None)

@pytest.fixture(autouse=True)
def _sandbox_is_installed(monkeypatch):
    """Treat Claude Code's sandbox as installed.

    Whether bubblewrap and socat exist depends on the machine, and the tests
    that run a turn replace the CLI anyway. The refusal itself is tested in
    `test_agent.py`, which undoes this.
    """
    monkeypatch.setattr("galley.services.agent.sandbox_problem", lambda: None)


PAPER = """\\documentclass{article}
\\begin{document}
We evaluate on three benchmarks (\\S4.1).
The model improves over the baseline by a large margin across all settings.
We ablate the retrieval component in Table~\\ref{tab:ablation}.
\\end{document}
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def paper_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "paper"
    repo.mkdir(parents=True)
    _git(repo.parent, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "test@localhost")
    _git(repo, "config", "user.name", "Test")
    (repo / "main.tex").write_text(PAPER)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial")
    return repo


@pytest.fixture
def code_mirror(tmp_path: Path) -> Path:
    repo = tmp_path / "code"
    repo.mkdir()
    _git(repo.parent, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "test@localhost")
    _git(repo, "config", "user.name", "Test")
    (repo / "train.py").write_text("print('hello')\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial")
    return repo


@pytest.fixture
def config(tmp_path: Path, paper_repo: Path, code_mirror: Path):
    from galley.config import load

    path = tmp_path / "galley.local.toml"
    path.write_text(
        f"""
[paths]
paper_repo    = "{paper_repo}"
code_mirror   = "{code_mirror}"
state_dir     = "{tmp_path / 'state'}"

[paper]
main_branch    = "main"
publish_remote = "origin"
publish_branch = "master"

[server]
bind = "127.0.0.1"
port = 8124
"""
    )
    return load(path)


@pytest.fixture
def bare_config(tmp_path: Path, paper_repo: Path):
    """A project that has only itself: no codebase, no remote, no LaTeX root.

    The generalised case. Everything Galley can still do here, it must do; and
    everything it cannot, it must say so about rather than fail when pressed.
    """
    from galley.config import load

    path = tmp_path / "bare" / "galley.local.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""
[paths]
paper_repo = "{paper_repo}"
state_dir  = "{tmp_path / 'bare-state'}"

[paper]
main_branch = "main"
main_tex    = "nothing-here.tex"

[server]
bind = "127.0.0.1"
port = 8125
"""
    )
    return load(path)


@pytest.fixture
def client(config):
    from fastapi.testclient import TestClient

    from galley.app import create_app

    with TestClient(create_app(config), base_url="http://127.0.0.1") as c:
        yield c


@pytest.fixture
def git_helper():
    return _git


async def opening(prompt) -> str:
    """The first thing a turn says to the SDK.

    A Claude turn hands the SDK a stream of prompts rather than one string, so
    that a message sent mid-turn can join it. A fake reads the first one.
    """
    if isinstance(prompt, str):
        return prompt
    first = await anext(aiter(prompt))
    return first["message"]["content"]
