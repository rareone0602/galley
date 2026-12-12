"""The merge pane: your text against a branch's, a sentence at a time."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from ..segment.diff import OpType, WordSpan, diff_text
from ..services import files, git
from ..services.source import ReadOnly
from .deps import Deps

MID_MERGE = (
    "{branch} is in the middle of a merge — {files} still have conflict markers "
    "in them. Finish or abort the merge in that checkout and this review will "
    "read it. Galley will not write there itself."
)


class DiffOperation(BaseModel):
    id: int
    type: OpType
    old: str
    new: str
    old_words: list[WordSpan]
    new_words: list[WordSpan]
    kinds: list[str]


class FileDiff(BaseModel):
    path: str
    ops: list[DiffOperation]
    changes: int
    added: int | None
    removed: int | None
    deleted: bool
    editable: bool
    read_only_reason: str | None = None
    yours_moved: bool
    sha: str


class DiffResponse(BaseModel):
    branch: str
    kind: str
    label: str
    base: str
    state: str
    files: list[FileDiff]


def register(app: FastAPI, d: Deps) -> None:
    @app.get("/api/diff", response_model=DiffResponse)
    def read_diff(branch: str = Query(...), path: str | None = Query(None)) -> DiffResponse:
        try:
            return compare(branch, path)
        except (git.GitError, OSError, UnicodeError) as exc:
            raise HTTPException(500, "Could not read the complete review. Refresh and try again.") from exc

    def compare(branch: str, path: str | None) -> DiffResponse:
        source = d.source_for(branch)
        if source is None:  # pragma: no cover - `branch` is a required query
            raise HTTPException(400, "a review needs a branch")

        # Conflict markers are not sentences, and the segmenter would happily
        # turn them into some. Say what is wrong with the checkout instead.
        conflicts = source.conflicts()
        if conflicts:
            raise HTTPException(
                409, MID_MERGE.format(branch=branch, files=", ".join(conflicts[:3]))
            )

        changed = source.changed()
        wanted = [f for f in changed if path is None or f["path"] == path]
        if path is not None and not wanted:
            raise HTTPException(404, f"{path} did not change on {branch}")

        out: list[FileDiff] = []
        for entry in wanted:
            rel = entry["path"]
            # A file the branch deleted, or one that is not text, is named and
            # not offered. Diffing a deletion gives "every sentence replaced by
            # nothing", and taking that would write an empty file over your
            # paper — which is not what deleting a file means.
            yours = ""
            moved = False
            ops = []
            reason = None
            if entry["editable"]:
                try:
                    yours = d.read_working(rel)
                    proposed = source.read(rel)
                    moved = yours != source.at_base(rel)
                    ops = diff_text(yours, proposed)
                except ReadOnly as exc:
                    reason = f"{rel} is read-only. {exc}"
                except HTTPException as exc:
                    if exc.status_code != 400:
                        raise
                    reason = str(exc.detail)
            elif not entry["gone"]:
                reason = f"{rel} is read-only. Binary file or unsafe path."
            usable = entry["editable"] and reason is None
            out.append(FileDiff(
                path=rel, ops=[DiffOperation.model_validate(op.as_dict()) for op in ops],
                changes=sum(1 for op in ops if op.type == "change"),
                added=entry["added"], removed=entry["removed"], deleted=entry["gone"],
                editable=usable, read_only_reason=reason, yours_moved=moved,
                sha=files.digest(yours) if usable else "",
            ))
        return DiffResponse(
            branch=branch, kind="branch", label=source.label, base=source.base,
            state=source.state(), files=out,
        )
