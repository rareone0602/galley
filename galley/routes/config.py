"""Workstation and paper settings used by the editor."""

from __future__ import annotations

import getpass
import os
import socket
from pathlib import Path

from fastapi import FastAPI
from pydantic import BaseModel

from ..services import latex, revision
from .deps import Deps


class ConfigResponse(BaseModel):
    paper_repo: str
    code_mirror: str | None
    main_branch: str
    main_tex: str
    opens: str | None
    where: str
    builds_pdf: bool
    publish: str
    quick: str | None
    quick_model: str
    latexdiff: bool
    usage: bool
    bind: str
    hub: str | None
    source_rev: str


def first_file(repo: Path) -> str | None:
    """What a project with no paper opens on: its README, if it has one."""
    try:
        names = sorted(entry.name for entry in repo.iterdir() if entry.is_file())
    except OSError:
        return None
    return next((name for name in names if name.lower().startswith("readme")), None)


def register(app: FastAPI, d: Deps) -> None:
    @app.get("/api/config", response_model=ConfigResponse)
    def read_config() -> ConfigResponse:
        cfg = d.cfg
        return ConfigResponse(
            paper_repo=str(cfg.paths.paper_repo),
            code_mirror=str(cfg.paths.code_mirror) if cfg.paths.code_mirror else None,
            main_branch=cfg.paper.main_branch,
            main_tex=cfg.paper.main_tex,
            opens=cfg.paper.main_tex if cfg.builds_a_pdf else first_file(cfg.paths.paper_repo),
            where=f"{getpass.getuser()}@{socket.gethostname()}",
            builds_pdf=cfg.builds_a_pdf,
            publish=f"{cfg.paper.publish_remote}/{cfg.paper.publish_branch}",
            quick=d.quick.unavailable(),
            quick_model=cfg.quick_model,
            latexdiff=latex.latexdiff_available(),
            usage=cfg.usage.enabled,
            bind=f"{cfg.server.bind}:{cfg.server.port}",
            hub=os.environ.get("GALLEY_HUB_URL") or None,
            source_rev=revision.stamp(cfg.paths.paper_repo),
        )
