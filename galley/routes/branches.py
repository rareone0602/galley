"""The work you could review: every branch, whoever wrote it."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from ..services import git, source
from .deps import Deps


def register(app: FastAPI, d: Deps) -> None:
    @app.get("/api/branches")
    def list_branches() -> list[dict]:
        """Every branch with something in it to read, newest first.

        Sessions are in here too, because a session is a branch with a
        conversation attached. The rail shows one list for that reason: what you
        want to find is the work, and which agent wrote it is a property of the
        work rather than a place to go looking for it.

        Counting the changes means a `git diff` per branch. That is a handful of
        milliseconds each on a paper repository, and it is what makes the list
        worth reading — a branch with nothing in it is not work.
        """
        out = []
        for source in d.sources():
            changed = source.changed()
            out.append(
                {
                    **source.as_dict(),
                    "files": len(changed),
                    "added": sum(f["added"] or 0 for f in changed),
                    "removed": sum(f["removed"] or 0 for f in changed),
                }
            )
        return out

    @app.delete("/api/branches")
    def delete_branch(branch: str) -> dict:
        """Delete a branch left behind by a chat that is already gone.

        A chat's own branch goes with the chat, so it is deleted from there. A
        branch Galley did not make is not Galley's to delete: it could be the
        only copy of somebody's work, and `git branch -D` is one command away.
        """
        src = d.source_for(branch)
        if src is None:
            raise HTTPException(400, "name a branch")
        if src.session_id is not None:
            raise HTTPException(409, f"{branch} still has its chat; delete the chat instead")
        if not src.made_here:
            raise HTTPException(
                409, f"Galley did not make {branch}, so it leaves deleting it to you: git branch -D {branch}"
            )
        try:
            source.delete(src)
        except git.GitError as exc:
            raise HTTPException(409, exc.stderr.strip() or str(exc)) from exc
        d.note("branch.remove")
        return {"ok": True}
