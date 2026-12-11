"""Start background builds and serve their last successful PDF."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..services import latex, revision
from ..services.source import Source, build_tree
from ..services.work import WorkState
from .deps import Deps

NO_LATEX = "this project has no {main_tex}, so there is nothing to compile. Set [paper] main_tex to the root file."


class CompileRequest(BaseModel):
    branch: str | None = None
    auto: bool = False


class ReviewRequest(BaseModel):
    branch: str | None = None


class BuildStatus(BaseModel):
    state: WorkState
    elapsed_seconds: float | None
    source_rev: str
    pdf_rev: str | None
    stale: bool
    problems: list[latex.BuildProblem] = Field(default_factory=lambda: [])
    ok: bool | None
    pdf: str | None
    log_tail: str | None
    error: str | None


def register(app: FastAPI, d: Deps) -> None:
    repo = d.cfg.paths.paper_repo
    main_tex = d.cfg.paper.main_tex

    def stamp(source: Source | None, review: bool) -> str:
        if source is None:
            return revision.stamp(repo)
        proposed = (
            revision.stamp(source.live)
            if source.live is not None
            else revision.stamp(repo, ref=f"refs/heads/{source.branch}", working=False)
        )
        return f"{proposed}~{revision.stamp(repo)}" if review else proposed

    def key(source: Source | None, review: bool) -> str:
        target = source.slug if source else "accepted"
        return f"{'review' if review else 'compile'}:{target}"

    def status(
        source: Source | None, review: bool, attempt: latex.BuildAttempt | None = None
    ) -> BuildStatus:
        slot = d.work.state(key(source, review))
        state, elapsed, error = slot.state, slot.elapsed_seconds, slot.error
        store = d.build_store(source, review)
        if attempt is None:
            attempt = store.read()
        current = stamp(source, review)
        return BuildStatus(
            state=state, elapsed_seconds=elapsed,
            source_rev=current, pdf_rev=attempt.pdf_rev,
            stale=attempt.ok is False or state == "failed" or current != attempt.pdf_rev,
            problems=attempt.problems, ok=attempt.ok,
            pdf=str(store.path(attempt)) if attempt.pdf else None,
            log_tail=attempt.log_tail,
            error=error or attempt.error,
        )

    def run(source: Source | None, review: bool, auto: bool) -> latex.BuildAttempt:
        start = time.monotonic()
        store = d.build_store(source, review)
        current = stamp(source, review)
        prepared: Path | None = None

        def compile_in(directory: Path) -> latex.CompileResult:
            nonlocal prepared
            branch_rev = current.split("~", 1)[0]
            if source is None:
                prepared = latex.snapshot_source(repo, directory, d.cfg.paths.state_dir)
                prepared_rev = revision.stamp(repo, content_root=prepared)
            else:
                prepared = build_tree(d.cfg, source, review=review)
                prepared_rev = revision.stamp(prepared)
            if prepared_rev != branch_rev:
                return latex.CompileResult(
                    False, None, [latex.Problem("error", "The build checkout changed while preparing it.")], "",
                )
            # Check the actual copy handed to TeX as well as its original checkout.
            if blockers():
                return latex.CompileResult(False, None, [], "")
            if source is not None and review:
                changed = [entry["path"] for entry in source.changed() if entry["editable"]]
                output = directory / ".galley"
                result = latex.latexdiff_pdf(repo, prepared, main_tex, output, changed=changed)
                if result.ok and result.pdf:
                    for suffix in (".synctex.gz", ".synctex"):
                        sidecar = output / (Path(main_tex).stem + suffix)
                        if sidecar.is_file() and sidecar != result.pdf.with_suffix(suffix):
                            sidecar.replace(result.pdf.with_suffix(suffix))
                return result
            return latex.compile_pdf(prepared, main_tex, directory)

        def blockers() -> list[str]:
            # Check both sides of a review because latexdiff builds from the accepted bibliography.
            trees: list[Path] = []
            if source is None or review:
                trees.append(repo)
            if prepared is not None:
                trees.append(prepared)
            elif source is not None and source.live is not None:
                trees.append(source.live)
            return sorted({key for tree in trees for key in d.evidence.draft_blockers(tree)})

        result = store.run(
            current, compile_in, lambda: stamp(source, review), blockers,
            copy_beside=(lambda pdf: latex.place_beside(pdf, repo, main_tex)) if source is None else None,
        )
        d.note("compile.run", {
            "mode": "review" if review else "branch" if source else "accepted",
            "ms": round((time.monotonic() - start) * 1000),
            "ok": result.ok, "problems": len(result.problems), "auto": auto,
        })
        return result

    def require_latex(source: Source | None) -> None:
        exists = d.cfg.builds_a_pdf if source is None else source.has(main_tex)
        if not exists:
            d.note("refused", {"route": "compile", "reason": "no LaTeX root"})
            raise HTTPException(400, NO_LATEX.format(main_tex=main_tex))

    @app.post("/api/compile", response_model=BuildStatus)
    async def compile_paper(body: CompileRequest = CompileRequest()) -> BuildStatus:
        source = await asyncio.to_thread(d.source_for, body.branch)
        require_latex(source)
        d.work.start(key(source, False), lambda: run(source, False, body.auto))
        return await asyncio.to_thread(status, source, False)

    @app.get("/api/build/status", response_model=BuildStatus)
    def build_status(branch: str | None = None) -> BuildStatus:
        return status(d.source_for(branch), False)

    @app.get("/api/compile", response_model=BuildStatus)
    def compile_status(branch: str | None = None) -> BuildStatus:
        return status(d.source_for(branch), False)

    @app.post("/api/review", response_model=BuildStatus)
    async def latexdiff_review(body: ReviewRequest) -> BuildStatus:
        require_latex(None)
        source = await asyncio.to_thread(d.source_for, body.branch)
        if source is None:
            raise HTTPException(400, "a review needs a branch")
        require_latex(source)
        d.work.start(key(source, True), lambda: run(source, True, False))
        return await asyncio.to_thread(status, source, True)

    @app.get("/api/review", response_model=BuildStatus)
    def review_status(branch: str) -> BuildStatus:
        return status(d.source_for(branch), True)

    @app.get(
        "/api/pdf",
        response_class=FileResponse,
        response_model=None,
        responses={200: {
            "description": "Last successful PDF",
            "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}},
            "headers": {
                "X-Galley-Pdf-Rev": {"schema": {"type": "string"}},
                "X-Galley-Pdf-Stale": {"schema": {"type": "boolean"}},
            },
        }},
    )
    def read_pdf(branch: str | None = None, review: bool = False) -> FileResponse:
        source = d.source_for(branch)
        store = d.build_store(source, review)
        attempt = store.read()
        state = status(source, review, attempt)
        if not attempt.pdf:
            raise HTTPException(404, "no PDF yet; compile first")
        return FileResponse(store.path(attempt), media_type="application/pdf", headers={
            "X-Galley-Pdf-Rev": state.pdf_rev or "",
            "X-Galley-Pdf-Stale": str(state.stale).lower(),
            "Cache-Control": "no-cache",
        })
