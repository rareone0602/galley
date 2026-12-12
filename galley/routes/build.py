"""Start background builds and serve their last successful PDF."""

from __future__ import annotations

import asyncio
import time
from contextlib import ExitStack
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from ..services import git, latex, revision
from ..services.files import open_regular
from ..services.source import Source, UnknownBranch, build_tree, built_in, find
from ..services.work import WorkState
from .deps import Deps

NO_LATEX = "this project has no {main_tex}, so there is nothing to compile. Set [paper] main_tex to the root file."


class _PinnedPDF(FileResponse):
    """Keep range requests on the validated inode through the last byte."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with ExitStack() as stack:
            try:
                handle = stack.enter_context(open_regular(Path(self.path)))
            except (OSError, ValueError) as exc:
                raise HTTPException(404, "build PDF no longer available") from exc
            self.path = f"/dev/fd/{handle.fileno()}"
            await super().__call__(scope, receive, send)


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
    generation: str | None
    stale: bool
    problems: list[latex.BuildProblem] = Field(default_factory=lambda: [])
    ok: bool | None
    pdf: str | None
    log_tail: str | None
    error: str | None


def register(app: FastAPI, d: Deps) -> None:
    repo = d.cfg.paths.paper_repo
    main_tex = d.cfg.paper.main_tex

    def lookup(branch: str | None) -> Source | None:
        try:
            return d.source_for(branch)
        except (git.GitError, OSError) as exc:
            raise HTTPException(409, "Cannot verify the build checkout. Refresh and try again.") from exc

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

    def dependency_roots(source: Source | None, review: bool) -> tuple[Path, Path]:
        # Detached snapshots still have recorder inputs. Marked reviews use
        # accepted graphics, and a branch may also name the paper explicitly.
        checkout = repo if source is None or review else source.live or built_in(d.cfg, source)
        return checkout, repo

    def status(
        source: Source | None, review: bool, attempt: latex.BuildAttempt | None = None
    ) -> BuildStatus:
        slot = d.work.state(key(source, review))
        state, elapsed, error = slot.state, slot.elapsed_seconds, slot.error
        store = d.build_store(source, review)
        if attempt is None:
            attempt = store.read()
        current = stamp(source, review)
        deps = attempt.dependencies
        if deps is not None:
            current = deps.current(*dependency_roots(source, review)).stamp(current)
        return BuildStatus(
            state=state, elapsed_seconds=elapsed,
            source_rev=current, pdf_rev=attempt.pdf_rev, generation=attempt.generation,
            stale=(attempt.ok is False or state == "failed" or current != attempt.pdf_rev
                   or deps is None or deps.version != revision.INPUT_VERSION),
            problems=attempt.problems, ok=attempt.ok,
            pdf=str(store.path(attempt)) if attempt.pdf else None,
            log_tail=attempt.log_tail,
            error=error or attempt.error,
        )

    def run(source: Source | None, review: bool, auto: bool) -> latex.BuildAttempt:
        start = time.monotonic()
        store = d.build_store(source, review)
        roots = dependency_roots(source, review)
        checkout = repo

        def verify_checkout() -> None:
            if source is None:
                return
            # Verify the live checkout directly and re-resolve through find so
            # common dir, registration backlink, symbolic HEAD, and pinned tip
            # all match the queued build identity.
            try:
                fresh = find(d.cfg, {}, source.branch)
                source.verify(disposable=checkout if checkout != repo else None)
            except UnknownBranch as exc:
                raise ValueError("The build branch no longer exists.") from exc
            except git.GitError as exc:
                raise ValueError("The build checkout changed. Compile again.") from exc
            if (fresh.live, fresh.tip) != (source.live, source.tip):
                raise ValueError("The build checkout changed. Compile again.")

        def publication_rev() -> str:
            value = stamp(source, review)
            verify_checkout()
            tree = review_tree or prepared
            if tree is not None and snapshot != revision.fingerprints(tree, snapshot, identity=True):
                raise revision.InputChanged("Build snapshot changed during compilation. Compile again.")
            revision.verify_directories(directories)
            return value

        verify_checkout()
        current = stamp(source, review)
        prepared: Path | None = None
        review_tree: Path | None = None
        baseline: dict[Path, dict[str, str]] = {}
        # Scratch inodes live only for this build. Recheck them at publication,
        # then keep only checkout identities and content in the manifest.
        snapshot: dict[str, str] = {}
        # Publishing the PDF beside its source changes the parent ctime itself.
        # Ancestors guard the compilation window only, never later status reads.
        directories: dict[Path, str] = {}

        def snapshot_inputs(tree: Path) -> None:
            baseline[tree] = revision.paper_baseline(tree, d.cfg.paths.state_dir)

        def allow_review_compile(tree: Path) -> bool:
            nonlocal review_tree
            review_tree = tree
            if blockers():
                return False
            snapshot_inputs(tree)
            return True

        def compile_in(directory: Path) -> latex.CompileResult:
            nonlocal prepared, checkout
            branch_rev = current.split("~", 1)[0]
            if source is not None:
                # Include ignored figures and data in live builds too. Snapshot
                # the checkout directly, without modifying it or its index.
                checkout = source.live or build_tree(d.cfg, source, review=review)
            verify_checkout()
            detached_tip = source.tip if source is not None and source.live is None else None

            def verify_copy(tree: Path) -> None:
                verify_checkout()
                if detached_tip is not None and revision.detached_stamp(repo, detached_tip, tree) != branch_rev:
                    raise ValueError("The build checkout changed while preparing it.")

            prepared = latex.snapshot_source(checkout, directory, d.cfg.paths.state_dir, verify_copy=verify_copy)
            if detached_tip is None and revision.stamp(checkout, content_root=prepared) != branch_rev:
                return latex.CompileResult(
                    False, None, [latex.Problem("error", "The build checkout changed while preparing it.")], "",
                )
            # Check the actual copy handed to TeX as well as its original checkout.
            if blockers():
                return latex.CompileResult(False, None, [], "")
            for root in set(roots):
                snapshot_inputs(root)
            if source is not None and review:
                changed = [entry["path"] for entry in source.changed() if entry["path"].lower().endswith(".tex")]
                output = directory / ".galley"
                result = latex.latexdiff_pdf(
                    repo, prepared, main_tex, output, changed=changed, allow_compile=allow_review_compile,
                )
                if result.ok and result.pdf:
                    for suffix in (".synctex.gz", ".synctex"):
                        sidecar = output / (Path(main_tex).stem + suffix)
                        if sidecar.is_file() and sidecar != result.pdf.with_suffix(suffix):
                            sidecar.replace(result.pdf.with_suffix(suffix))
                tree = review_tree
            else:
                snapshot_inputs(prepared)
                result = latex.compile_pdf(prepared, main_tex, directory)
                tree = prepared
                output = directory
            if result.ok and tree is not None:
                recorder = output / (Path(main_tex).stem + ".fls")
                result.dependencies = revision.recorded_inputs(
                    tree, recorder, *roots, baseline=baseline, snapshot=snapshot, directories=directories,
                )
            return result

        def blockers() -> list[str]:
            # Check both sides of a review because latexdiff builds from the accepted bibliography.
            keys: set[str] = set(d.evidence.draft_blockers(repo)) if source is None or review else set()
            if prepared is not None:
                keys.update(d.evidence.draft_blockers(prepared, ledger_tree=checkout))
            if review_tree is not None:
                keys.update(d.evidence.draft_blockers(review_tree, ledger_tree=repo))
            if source is not None and source.live is not None:
                keys.update(d.evidence.draft_blockers(source.live))
            return sorted(keys)

        result = store.run(
            current, compile_in, publication_rev, blockers,
            copy_beside=(lambda pdf: latex.place_beside(pdf, repo, main_tex)) if source is None else None,
            dependency_roots=roots,
        )
        d.note("compile.run", {
            "mode": "review" if review else "branch" if source else "accepted",
            "ms": round((time.monotonic() - start) * 1000),
            "ok": result.ok, "problems": len(result.problems), "auto": auto,
        })
        return result

    def start(source: Source | None, review: bool, auto: bool) -> None:
        d.work.start(key(source, review), lambda: run(source, review, auto))

    def require_latex(source: Source | None) -> None:
        exists = d.cfg.builds_a_pdf if source is None else source.has(main_tex)
        if not exists:
            d.note("refused", {"route": "compile", "reason": "no LaTeX root"})
            raise HTTPException(400, NO_LATEX.format(main_tex=main_tex))

    @app.post("/api/compile", response_model=BuildStatus)
    async def compile_paper(body: CompileRequest = CompileRequest()) -> BuildStatus:
        source = await asyncio.to_thread(lookup, body.branch)
        require_latex(source)
        start(source, False, body.auto)
        return await asyncio.to_thread(status, source, False)

    @app.get("/api/build/status", response_model=BuildStatus)
    def build_status(branch: str | None = None) -> BuildStatus:
        return status(lookup(branch), False)

    @app.get("/api/compile", response_model=BuildStatus)
    def compile_status(branch: str | None = None) -> BuildStatus:
        return status(lookup(branch), False)

    @app.post("/api/review", response_model=BuildStatus)
    async def latexdiff_review(body: ReviewRequest) -> BuildStatus:
        require_latex(None)
        source = await asyncio.to_thread(lookup, body.branch)
        if source is None:
            raise HTTPException(400, "a review needs a branch")
        require_latex(source)
        start(source, True, False)
        return await asyncio.to_thread(status, source, True)

    @app.get("/api/review", response_model=BuildStatus)
    def review_status(branch: str) -> BuildStatus:
        return status(lookup(branch), True)

    pdf_responses: dict[int | str, dict[str, object]] = {200: {
        "description": "Published PDF",
        "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}},
        "headers": {
            "X-Galley-Pdf-Rev": {"schema": {"type": "string"}},
            "X-Galley-Pdf-Stale": {"schema": {"type": "boolean"}},
        },
    }}

    @app.get("/api/pdf", response_class=FileResponse, response_model=None, responses=pdf_responses)
    def read_pdf(branch: str | None = None, review: bool = False, gen: str | None = None) -> FileResponse:
        source = lookup(branch)
        store = d.build_store(source, review)
        attempt = store.read(gen)
        if not attempt.pdf:
            if gen is not None:
                raise HTTPException(404, "PDF generation no longer available")
            raise HTTPException(404, "no PDF yet; compile first")
        state = status(source, review, attempt)
        return _PinnedPDF(store.path(attempt), media_type="application/pdf", headers={
            "X-Galley-Pdf-Rev": state.pdf_rev or "",
            "X-Galley-Pdf-Stale": str(state.stale).lower(),
            "Cache-Control": "no-cache",
        })

    @app.get("/api/build/pdf", response_class=FileResponse, response_model=None, responses=pdf_responses)
    def read_generation(gen: str, branch: str | None = None, review: bool = False) -> FileResponse:
        return read_pdf(branch, review, gen)
