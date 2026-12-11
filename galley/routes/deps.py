"""Dependencies shared by the paper workbench routes."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from fastapi import HTTPException

from ..config import Config
from ..db import Database
from ..services import files, latex, source, usage
from ..services.evidence import EvidenceLedger
from ..services.quick import Quick
from ..services.source import Source
from ..services.terminal import Terminals
from ..services.work import WorkTable


@dataclass
class Deps:
    cfg: Config
    work: WorkTable
    quick: Quick
    evidence: EvidenceLedger
    terminals: Terminals = field(default_factory=Terminals)
    db: Database | None = None

    def sources(self) -> list[Source]:
        return source.listing(self.cfg, self.db.legacy_branches() if self.db else {})

    def source_for(self, branch: str | None) -> Source | None:
        if not branch:
            return None
        try:
            return source.find(self.cfg, self.db.legacy_branches() if self.db else {}, branch)
        except source.UnknownBranch as exc:
            raise HTTPException(404, str(exc)) from exc

    def tree_for(self, src: Source | None, review: bool) -> Path:
        """The tree TeX ran in for a build. Named, never made.

        Every path inside a SyncTeX file is written relative to it, and it is
        not always the paper: a branch builds in a checkout of Galley's own, and
        the marked-up review builds in a scratch copy beside its PDF.
        """
        if review and src is not None:
            return self.pdf_path(src, review).parent / "tree"
        if src is not None:
            return source.built_in(self.cfg, src)
        snapshot = self.pdf_path(src, review).parent / ".galley" / "source"
        return snapshot if snapshot.is_dir() else self.cfg.paths.paper_repo

    def pdf_path(self, src: Source | None, review: bool) -> Path:
        store = self.build_store(src, review)
        return store.path(store.read())

    def build_store(self, src: Source | None, review: bool) -> latex.BuildStore:
        return latex.BuildStore(self._legacy_pdf(src, review))

    def _legacy_pdf(self, src: Source | None, review: bool) -> Path:
        """Where a build of this source lands.

        Keyed by the branch rather than by a session, so a branch's PDF outlives
        the conversation that made it. Old `build/<session id>/` directories are
        orphaned by that change and can stay orphaned: `state_dir/build` is
        throwaway output, never cached and never read back, so there is nothing
        to migrate and nobody should write a migration.
        """
        stem = Path(self.cfg.paper.main_tex).stem
        if review and src is not None:
            return self.cfg.paths.state_dir / "review" / src.slug / "latexdiff.pdf"
        if src is not None:
            return self.cfg.paths.state_dir / "build" / src.slug / f"{stem}.pdf"
        return self.cfg.paths.state_dir / "build" / f"{stem}.pdf"

    def note(self, kind: str, detail: dict[str, object] | None = None) -> None:
        """Record something the *server* is the authority on.

        The browser records what you did with the UI; this records what
        actually happened — a build's real duration, a sync's real outcome —
        so the log stays true when the tab is closed or the page is reloaded
        mid-build. Switched off with the rest of it.
        """
        if self.cfg.usage.enabled and self.db is not None:
            usage.record(self.db, kind, detail)

    def read_working(self, rel: str) -> str:
        """A file as it is on disk right now, empty if it is not there.

        The encoding is named rather than left to the process locale: a paper
        is full of non-ASCII, and a server started from a different shell must
        not read the same file differently.

        Through `files.resolve`, like every other route that names a file: a
        `../` here read anything on the machine into a segmentation.
        """
        try:
            path = files.editable_path(self.cfg.paths.paper_repo, rel)
        except ValueError as exc:
            raise HTTPException(400, "path escapes the project") from exc
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
