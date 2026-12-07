"""What the server was started with."""

from __future__ import annotations

import getpass
import os
import socket
from pathlib import Path

from fastapi import FastAPI

from ..services import latex
from ..services.agent import provider_problem, sandbox_problem
from .deps import Deps


def first_file(repo: Path) -> str | None:
    """What a project with no paper opens on: its README, if it has one."""
    try:
        names = sorted(entry.name for entry in repo.iterdir() if entry.is_file())
    except OSError:
        return None
    return next((name for name in names if name.lower().startswith("readme")), None)


def register(app: FastAPI, d: Deps) -> None:
    @app.get("/api/config")
    def read_config() -> dict:
        cfg = d.cfg
        return {
            "paper_repo": str(cfg.paths.paper_repo),
            # Null rather than absent: the UI has to tell "no codebase" from
            # "the server is an older one that did not say".
            "code_mirror": str(cfg.paths.code_mirror) if cfg.paths.code_mirror else None,
            "main_branch": cfg.paper.main_branch,
            "main_tex": cfg.paper.main_tex,
            # The file the editor starts on: the paper, or in a repository
            # that builds none, something that exists.
            "opens": cfg.paper.main_tex if cfg.builds_a_pdf else first_file(cfg.paths.paper_repo),
            # Which machine this is. With one tab here and one on a server,
            # the two are otherwise the same page.
            "where": f"{getpass.getuser()}@{socket.gethostname()}",
            # Whether the LaTeX half of Galley means anything here. Compiling,
            # SyncTeX and \cite completion all rest on this one file existing,
            # so the UI asks once rather than each of them failing separately.
            "builds_pdf": cfg.builds_a_pdf,
            "publish": f"{cfg.paper.publish_remote}/{cfg.paper.publish_branch}",
            "max_concurrent_sessions": cfg.limits.max_concurrent_sessions,
            # Which Claude answers. Worth showing: it is the one thing about a
            # session you cannot tell from reading what it wrote.
            "agent_model": cfg.agent.model,
            # The agents a session can use, each with the reason it cannot be
            # used here, or null. The UI disables a choice and shows the reason
            # rather than letting the request fail.
            "providers": {
                "claude": provider_problem(cfg, "claude")
                or (sandbox_problem() if cfg.agent.shell == "sandboxed" else None),
                "codex": provider_problem(cfg, "codex"),
            },
            "default_provider": cfg.agent.provider,
            # The three sizes of ask: a suggestion in the editor (`quick` is
            # why it cannot be had here, or null), a light chat, a chat.
            "quick": provider_problem(cfg, "claude"),
            "quick_model": cfg.agent.quick_model,
            "light_model": cfg.agent.light_model,
            "shell": cfg.agent.shell,
            "latexdiff": latex.latexdiff_available(),
            # The browser asks once and then either records or does not; it
            # never posts into a switched-off log.
            "usage": cfg.usage.enabled,
            "bind": f"{cfg.server.bind}:{cfg.server.port}",
            # The hub that started this Galley, if one did, so the toolbar can
            # link back to the list of repositories.
            "hub": os.environ.get("GALLEY_HUB_URL") or None,
        }
