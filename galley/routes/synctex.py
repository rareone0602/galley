"""SyncTeX: the map between the printed page and the source that made it."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from ..services import synctex
from .deps import Deps

NO_DATA = (
    "no synctex data for this PDF. Compile it again — Galley now asks latexmk "
    "for it, but a build from before that will not have one."
)


class SyncEditResponse(BaseModel):
    path: str
    line: int
    in_project: bool


class SyncViewResponse(BaseModel):
    path: str
    asked_line: int
    line: int
    fell_forward: bool
    areas: list[synctex.Area]


def register(app: FastAPI, d: Deps) -> None:
    def _read(branch: str | None, review: bool) -> tuple[synctex.SyncTeX, Path]:
        """The parsed map for a build, and the tree TeX ran in.

        Every path in the file is written relative to that tree, and the tree is
        not always the paper. `Deps.tree_for` is the one place that knows which
        it was, so the answer here cannot drift from where the build happened.
        """
        src = d.source_for(branch)
        found = synctex.find(d.pdf_path(src, review))
        if found is None:
            raise HTTPException(404, NO_DATA)
        return synctex.SyncTeX.read(found), d.tree_for(src, review)

    @app.get("/api/synctex/edit", response_model=SyncEditResponse)
    def synctex_edit(
        page: int = Query(..., ge=1),
        x: float = Query(...),
        y: float = Query(...),
        branch: str | None = None,
        review: bool = False,
    ) -> SyncEditResponse:
        """Which source line produced what is at (x, y) on this page?

        `x` and `y` are big points from the top-left of the page, which is what
        a PDF viewer measures in. This is what a double-click on the paper
        asks, so the editor can put the cursor where you pointed.
        """
        parsed, tree = _read(branch, review)
        location = parsed.edit(page, x, y)
        if location is None:
            raise HTTPException(404, f"nothing recorded at ({x}, {y}) on page {page}")
        return SyncEditResponse.model_validate(synctex.resolve(location, d.cfg.paths.paper_repo, tree))

    @app.get("/api/synctex/view", response_model=SyncViewResponse)
    def synctex_view(
        path: str = Query(..., description="project-relative, as the file tree names it"),
        line: int = Query(..., ge=1),
        branch: str | None = None,
        review: bool = False,
    ) -> SyncViewResponse:
        """Where on the page did this source line end up?

        The other direction: the cursor is on a line and the PDF should go to
        it. The answer is rectangles in big points from each page's top-left,
        the same measure `edit` takes back. If the line itself printed nothing
        the search falls forward to the next line that did, and says so in
        `fell_forward` rather than passing the neighbour off as your line.
        """
        parsed, tree = _read(branch, review)
        found = parsed.view(path, line, d.cfg.paths.paper_repo, tree)
        if found is None:
            raise HTTPException(404, f"nothing in this build came from line {line} of {path}")
        return SyncViewResponse.model_validate(found.as_dict())
