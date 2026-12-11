"""Git and publishing to the configured remote."""

from __future__ import annotations

from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from ..services import files, git, publish, worktree
from .deps import Deps


class PublishStatus(BaseModel):
    branch: str
    on_main: bool
    clean: bool
    remote: str
    remote_branch: str
    state: Literal["no_remote", "ready", "unpushed"]
    blocked: str | None
    ahead: int | None
    behind: int | None
    conflicts: list[str]


class GitStatusResponse(BaseModel):
    branch: str
    head: str | None
    clean: bool
    files: list[git.FileStatus]
    worktrees: list[worktree.Checkout]
    log: list[git.CommitEntry]
    publish: PublishStatus


class GitCommitRequest(BaseModel):
    message: str = ""
    paths: list[str] | None = None


class GitCommitResponse(BaseModel):
    ok: Literal[True] = True
    sha: str


class GitSyncRequest(BaseModel):
    push: bool = True


class GitSyncResponse(BaseModel):
    ok: bool
    step: str
    message: str
    conflicts: list[str]
    pushed: bool


def register(app: FastAPI, d: Deps) -> None:
    repo = d.cfg.paths.paper_repo

    @app.get("/api/git/status", response_model=GitStatusResponse)
    def git_status() -> GitStatusResponse:
        born = git.has_commits(repo)
        return GitStatusResponse(
            branch=git.current_branch(repo), head=git.head_sha(repo)[:10] if born else None,
            clean=git.is_clean(repo), files=git.status(repo), worktrees=worktree.listing(repo),
            log=git.log(repo, 10) if born else [],
            publish=PublishStatus.model_validate(publish.status(d.cfg)),
        )

    @app.post("/api/git/commit", response_model=GitCommitResponse)
    def git_commit(body: GitCommitRequest) -> GitCommitResponse:
        message = body.message.strip()
        if not message:
            raise HTTPException(400, "a commit needs a message")
        if not body.paths:
            raise HTTPException(400, "galley stages explicit paths, never everything")
        try:
            with files.edit_lock(repo):
                sha = git.commit(repo, message, body.paths)
        except git.GitError as exc:
            d.note("git.commit", {"ok": False, "paths": len(body.paths)})
            raise HTTPException(400, str(exc)) from exc
        d.note("git.commit", {"ok": True, "paths": len(body.paths)})
        return GitCommitResponse(sha=sha)

    @app.post("/api/git/sync", response_model=GitSyncResponse)
    def git_sync(body: GitSyncRequest = GitSyncRequest()) -> GitSyncResponse:
        with files.edit_lock(repo):
            outcome = publish.sync(d.cfg, allow_push=body.push)
        d.note("git.sync", {"ok": outcome.ok, "step": outcome.step, "pushed": outcome.pushed})
        return GitSyncResponse.model_validate(outcome.as_dict())

    @app.post("/api/git/rebase/{action}", response_model=GitSyncResponse)
    def git_rebase(action: Literal["continue", "abort"]) -> GitSyncResponse:
        with files.edit_lock(repo):
            outcome = publish.continue_rebase(d.cfg) if action == "continue" else publish.abort_rebase(d.cfg)
        return GitSyncResponse.model_validate(outcome.as_dict())
