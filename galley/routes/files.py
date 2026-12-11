"""Read and edit the paper checkout."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from ..segment.tokenizer import SegmentKind, segment
from ..services import files, revision
from ..services.files import PatchApplyRequest, PatchApplyResponse, StalePatchError
from .deps import Deps

_INLINE_BLOB_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".txt": "text/plain",
    ".tex": "text/plain",
    ".bib": "text/plain",
    ".md": "text/plain",
    ".log": "text/plain",
}


class TreeNode(BaseModel):
    name: str
    path: str
    type: str
    children: list[TreeNode] | None = None


class TreeResponse(BaseModel):
    root: str
    tree: list[TreeNode]


class FileResponseModel(BaseModel):
    path: str
    type: str
    content: str | None
    bytes: int
    truncated: bool
    encoding: str | None
    editable: bool
    source_rev: str
    fingerprint: str | None


class SegmentResponse(BaseModel):
    kind: SegmentKind
    text: str
    start: int
    end: int
    key: str


class SegmentsResponse(BaseModel):
    path: str
    segments: list[SegmentResponse]


class WriteFileRequest(BaseModel):
    content: str
    if_match: str | None = None


class CreateEntryRequest(BaseModel):
    parent: str = ""
    name: str = ""
    folder: bool = False


class RenameEntryRequest(BaseModel):
    path: str = ""
    to: str = ""


class EntryResponse(BaseModel):
    ok: Literal[True] = True
    path: str


class WriteFileResponse(EntryResponse):
    bytes: int
    sha: str


class RenameEntryResponse(EntryResponse):
    was: str


class UploadResponse(EntryResponse):
    bytes: int


@contextmanager
def _refusals() -> Generator[None, None, None]:
    try:
        yield
    except files.InvalidName as exc:
        raise HTTPException(400, str(exc)) from exc
    except files.Refused as exc:
        raise HTTPException(409, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(404, f"no such file: {exc}") from exc
    except ValueError as exc:
        raise HTTPException(400, "path escapes the project") from exc


def register(app: FastAPI, d: Deps) -> None:
    repo = d.cfg.paths.paper_repo.resolve()

    @app.get("/api/tree", response_model=TreeResponse, response_model_exclude_none=True)
    def read_tree() -> TreeResponse:
        return TreeResponse(root=str(repo), tree=[TreeNode.model_validate(node) for node in files.tree(repo)])

    @app.get("/api/file", response_model=FileResponseModel)
    def read_file(path: str = Query(...)) -> FileResponseModel:
        with _refusals(), files.edit_lock(repo):
            files.editable_path(repo, path)
            body = files.read(repo, path)
            content = body["content"]
            return FileResponseModel.model_validate({
                **body, "source_rev": revision.stamp(repo),
                "fingerprint": files.digest(content) if body["editable"] and isinstance(content, str) else None,
            })

    @app.get(
        "/api/blob", response_model=None, response_class=FileResponse,
        responses={200: {"content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    def read_blob(path: str = Query(...)) -> FileResponse:
        with _refusals():
            target = files.editable_path(repo, path)
        if not target.is_file():
            raise HTTPException(404, f"no such file: {path}")
        headers = {"X-Content-Type-Options": "nosniff"}
        media_type = _INLINE_BLOB_TYPES.get(target.suffix.lower())
        if media_type is not None and _INLINE_BLOB_TYPES.get(Path(path).suffix.lower()) == media_type:
            return FileResponse(target, media_type=media_type, headers=headers)
        headers["Content-Security-Policy"] = "sandbox"
        return FileResponse(
            target, media_type="application/octet-stream", filename=target.name, headers=headers,
            content_disposition_type="attachment",
        )

    @app.get("/api/segments", response_model=SegmentsResponse)
    def read_segments(path: str = Query(...)) -> SegmentsResponse:
        text = d.read_working(path)
        return SegmentsResponse(
            path=path, segments=[SegmentResponse.model_validate(s.as_dict()) for s in segment(text)],
        )

    @app.post("/api/files/patch", response_model=PatchApplyResponse, responses={409: {"model": StalePatchError}})
    def apply_patch(body: PatchApplyRequest) -> PatchApplyResponse | JSONResponse:
        try:
            return files.apply_patch(repo, body)
        except (files.Refused, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except files.StalePatch as exc:
            return JSONResponse(status_code=409, content=exc.response.model_dump())

    @app.put("/api/files/{path:path}", response_model=WriteFileResponse)
    def write_file(path: str, body: WriteFileRequest) -> WriteFileResponse:
        with _refusals(), files.edit_lock(repo):
            written = body.content.encode("utf-8")
            files.write_file(repo, path, written, if_match=body.if_match)
        return WriteFileResponse(path=path, bytes=len(written), sha=files.digest(body.content))

    @app.post("/api/files", response_model=EntryResponse)
    def create_entry(body: CreateEntryRequest) -> EntryResponse:
        with _refusals(), files.edit_lock(repo):
            rel = files.create(repo, body.parent.strip(), body.name.strip(), folder=body.folder)
        return EntryResponse(path=rel)

    @app.post("/api/files/rename", response_model=RenameEntryResponse)
    def rename_entry(body: RenameEntryRequest) -> RenameEntryResponse:
        path = body.path.strip()
        with _refusals(), files.edit_lock(repo):
            rel = files.rename(repo, path, body.to.strip(), main_tex=d.cfg.paper.main_tex)
        return RenameEntryResponse(path=rel, was=path)

    @app.post("/api/files/upload", response_model=UploadResponse)
    async def upload_file(
        name: str = Query(...), parent: str = Query(""), replace: bool = Query(False),
        data: bytes = Body(media_type="application/octet-stream"),
    ) -> UploadResponse:
        def write() -> UploadResponse:
            with _refusals(), files.edit_lock(repo):
                rel = files.upload(repo, parent, name, data, replace=replace)
            return UploadResponse(path=rel, bytes=len(data))

        return await run_in_threadpool(write)

    @app.delete("/api/files/{path:path}", response_model=EntryResponse)
    def delete_entry(path: str) -> EntryResponse:
        with _refusals(), files.edit_lock(repo):
            files.delete(repo, path, main_tex=d.cfg.paper.main_tex)
        return EntryResponse(path=path)
