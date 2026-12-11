"""Labels, bibliography and macros for editor completions."""

from fastapi import FastAPI
from pydantic import BaseModel

from ..services import project
from .deps import Deps


class ProjectIndexResponse(BaseModel):
    labels: list[project.Label]
    citations: list[project.Citation]
    macros: list[project.Macro]
    files: int
    built_ms: float


def register(app: FastAPI, d: Deps) -> None:
    @app.get("/api/project/index", response_model=ProjectIndexResponse)
    def read_project_index() -> ProjectIndexResponse:
        return ProjectIndexResponse.model_validate(project.index(d.cfg.paths.paper_repo).as_dict())
