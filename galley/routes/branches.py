"""The work you could review: every branch, whoever wrote it."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from ..services import git, source
from .deps import Deps


class BranchSummary(BaseModel):
    branch: str
    kind: str
    label: str
    base: str
    made_here: bool
    uncommitted: int
    updated_at: int
    state: str
    files: int
    added: int
    removed: int


class DeleteBranchResponse(BaseModel):
    ok: bool


def register(app: FastAPI, d: Deps) -> None:
    @app.get("/api/branches", response_model=list[BranchSummary])
    def list_branches() -> list[BranchSummary]:
        """Every reviewable branch, newest first."""
        out: list[BranchSummary] = []
        for source in d.sources():
            changed = source.changed()
            out.append(BranchSummary(
                **source.as_dict(),
                files=len(changed),
                added=sum(f["added"] or 0 for f in changed),
                removed=sum(f["removed"] or 0 for f in changed),
            ))
        return out

    @app.delete("/api/branches", response_model=DeleteBranchResponse)
    def delete_branch(branch: str) -> DeleteBranchResponse:
        """Delete a branch previously created by Galley."""
        src = d.source_for(branch)
        if src is None:
            raise HTTPException(400, "name a branch")
        if not src.made_here:
            raise HTTPException(
                409, f"Galley did not make {branch}, so it leaves deleting it to you: git branch -D {branch}"
            )
        try:
            source.delete(src)
        except git.GitError as exc:
            raise HTTPException(409, exc.stderr.strip() or str(exc)) from exc
        d.note("branch.remove")
        return DeleteBranchResponse(ok=True)
