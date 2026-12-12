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
        snapshot = self.pdf_path(src, review).parent / ".galley" / "source"
        if snapshot.is_dir():
            return snapshot
        if src is not None:
            return source.built_in(self.cfg, src)
        return self.cfg.paths.paper_repo

    def pdf_path(self, src: Source | None, review: bool) -> Path:
        store = self.build_store(src, review)
        path = store.path(store.read())
        # SyncTeX also supports PDFs compiled directly into the legacy
        # directory. Apply the generation's containment rule to that fallback.
        try:
            with files.open_regular(path):
                return path
        except (OSError, ValueError) as exc:
            raise HTTPException(404, "no PDF available for synctex") from exc

    def build_store(self, src: Source | None, review: bool) -> latex.BuildStore:
        return latex.BuildStore(self._legacy_pdf(src, review), state_dir=self.cfg.paths.state_dir)

    def _legacy_pdf(self, src: Source | None, review: bool) -> Path:
        """Where a build of this source lands."""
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
        """Keep original line endings and reject lossy or partial reads."""
        try:
            return source.read_source(self.cfg.paths.paper_repo, rel)
        except FileNotFoundError:
            return ""
        except source.ReadOnly as exc:
            raise HTTPException(400, f"{rel} is read-only. {exc}") from exc
