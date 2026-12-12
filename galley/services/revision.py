"""Content revisions for build inputs in a paper checkout."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ..config import PROJECT_INTERNAL
from . import git

_INPUT_SUFFIXES = {".tex", ".bib", ".sty", ".cls", ".bst", ".bbx", ".cbx", ".def", ".cfg"}


def contained_path(root: Path, path: Path) -> Path | None:
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):  # Includes symlink loops.
        return None
    return resolved if resolved.is_relative_to(root) else None


def input_paths(repo: Path) -> list[Path]:
    """Include ignored source inputs, which TeX can read just like tracked ones."""
    repo = repo.resolve()
    paths: list[Path] = []
    for directory, children, names in os.walk(repo):
        root = Path(directory)
        children[:] = [
            name for name in children
            if name not in PROJECT_INTERNAL and not (root / name / ".git").exists()
        ]
        paths.extend(
            root / name for name in names
            if Path(name).suffix.lower() in _INPUT_SUFFIXES
            and contained_path(repo, root / name) is not None
            and (root / name).is_file()
        )
    return sorted(paths)


INPUT_VERSION = 3
# TeX records its installation and the generated auxiliary files alongside
# document inputs. Only these system trees are installation dependencies.
_TEX_ROOTS = tuple(map(Path, (
    "/usr/share/texlive", "/usr/share/texmf", "/usr/local/texlive",
    "/etc/texmf", "/var/lib/texmf", "/var/cache/texmf", "/usr/share/fonts",
)))


class InputChanged(ValueError):
    """An input bypassed the scratch tree and changed during compilation."""


@dataclass(frozen=True)
class Dependencies:
    version: int
    # Snapshot bytes are compared across copies. Direct reads must also
    # identify the very same file in the original checkout.
    inputs: dict[str, str]
    paper_inputs: dict[str, str]
    direct_inputs: dict[str, str] = field(default_factory=dict[str, str])

    def current(self, checkout: Path, paper: Path) -> Dependencies:
        return Dependencies(
            self.version, fingerprints(checkout, self.inputs),
            fingerprints(paper, self.paper_inputs, identity=True),
            fingerprints(checkout, self.direct_inputs, identity=True),
        )

    def stamp(self, source: str) -> str:
        # Keep two files with the same name in different trees distinct.
        names = {"checkout/" + name: digest for name, digest in self.inputs.items()}
        names.update({"paper/" + name: digest for name, digest in self.paper_inputs.items()})
        names.update({"direct/" + name: digest for name, digest in self.direct_inputs.items()})
        return build_stamp(source, names)


def paper_baseline(paper: Path, state: Path) -> dict[str, str]:
    """Absolute inputs may have any extension, including ignored data files."""
    candidates: list[str] = []
    for directory, children, names in os.walk(paper):
        root = Path(directory)
        children[:] = [
            name for name in children
            if name not in PROJECT_INTERNAL and root / name != state
            and not (root / name).is_symlink() and not (root / name / ".git").exists()
        ]
        for name in names:
            path = root / name
            if path.is_symlink() or not path.is_file():
                continue
            candidates.append(path.relative_to(paper).as_posix())
    return fingerprints(paper, candidates, identity=True)


def recorded_inputs(
    tree: Path, recorder: Path, checkout: Path, paper: Path, *, baseline: dict[Path, dict[str, str]],
) -> Dependencies | None:
    """Keep scratch and original-checkout inputs relative to their own roots."""
    from .files import open_regular

    try:
        with open_regular(recorder) as handle:
            lines = os.fsdecode(handle.read()).splitlines()
    except FileNotFoundError:
        return None

    relative: set[str] = set()
    original: set[str] = set()
    accepted: set[str] = set()
    recorded = False
    outputs = {tree / line[7:] for line in lines if line.startswith("OUTPUT ")}
    for line in lines:
        if not line.startswith("INPUT "):
            continue
        path = tree / line[6:]
        if path.parent == recorder.parent and (
            path in outputs or path.suffix in (".aux", ".bbl", ".toc", ".out", ".lof", ".lot")
        ):
            continue
        # Never substitute a post-build target for the name TeX recorded.
        # In particular a new link into a system tree is still a project input.
        if (any(path.is_relative_to(root) for root in _TEX_ROOTS)
                and any(path.resolve().is_relative_to(root) for root in _TEX_ROOTS)):
            continue
        # The snapshot and detached checkout may themselves be below the
        # paper's .galley directory. Match the most specific root first.
        for root, names in ((tree, relative), (checkout, original), (paper, accepted)):
            if not path.is_relative_to(root):
                continue
            rel = path.relative_to(root)
            if ".." in rel.parts or PROJECT_INTERNAL.intersection(rel.parts) or path.resolve() != path:
                raise ValueError("ambiguous or protected TeX input")
            recorded = True
            # Source files in the snapshot are covered by revision.stamp.
            # In a marked review these contain generated markup.
            if root != tree or rel.suffix.lower() not in _INPUT_SUFFIXES:
                names.add(rel.as_posix())
            break
        else:
            raise ValueError("TeX input outside the build snapshot and paper checkout")
    if not recorded:
        return None
    def verified(root: Path, names: set[str]) -> dict[str, str]:
        # Check the named file here and again at publication. Restoring the
        # original between those checks must not rescue a mismatched build.
        before = {name: baseline[root].get(name, "missing") for name in names}
        if "missing" in before.values() or before != fingerprints(root, names, identity=True):
            raise InputChanged("Paper inputs changed during the build. Compile again.")
        return before

    inputs = fingerprints(tree, relative)
    if "missing" in inputs.values():
        raise ValueError("a recorded input is unavailable")
    return Dependencies(INPUT_VERSION, inputs, verified(paper, accepted), verified(checkout, original))


def fingerprints(root: Path, paths: Iterable[str], *, identity: bool = False) -> dict[str, str]:
    """Read through no-follow descriptors, including on manifest rechecks."""
    from .files import open_regular, refuse_plumbing

    result: dict[str, str] = {}
    for rel in paths:
        try:
            refuse_plumbing(rel)
            if any(p == ".env" or p.startswith(".env.") for p in Path(rel).parts):
                raise ValueError("protected input")
            with open_regular(root / rel) as handle:
                info = os.fstat(handle.fileno())
                digest = hashlib.sha256()
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
                prefix = f"{info.st_dev}:{info.st_ino}:" if identity else ""
                result[rel] = prefix + digest.hexdigest()
        except (ValueError, OSError):
            result[rel] = "missing"
    return result


def build_stamp(source: str, inputs: dict[str, str]) -> str:
    if not inputs:
        return source
    # A review's final component is the accepted tree that supplied its figures.
    prefix, _, digest = source.rpartition("+")
    combined = hashlib.sha256(digest.encode())
    for name, value in sorted(inputs.items()):
        combined.update(os.fsencode(name) + b"\0" + value.encode() + b"\0")
    return f"{prefix}+{combined.hexdigest()}"


def confine_source_links(tree: Path, *originals: Path) -> None:
    """Keep links within the inputs copied into a scratch tree."""
    tree = tree.resolve()
    roots = [original.resolve() for original in originals]
    links: list[Path] = []
    for directory, children, names in os.walk(tree):
        for name in (*children, *names):
            link = Path(directory) / name
            if not link.is_symlink():
                continue
            links.append(link)
            target = link.readlink()
            for root in roots:
                if target.is_relative_to(root):
                    link.unlink()
                    link.symlink_to(tree / target.relative_to(root))
                    break
    # Resolve after rewriting absolute links, including chains of links.
    for link in links:
        if contained_path(tree, link) is None:
            link.unlink()


def head(repo: Path, ref: str = "HEAD") -> str:
    return git.run(repo, "rev-parse", "--verify", "--quiet", ref, check=False).strip()


def detached_stamp(repo: Path, tip: str, tree: Path) -> str:
    """Only give a disposable copy the clean stamp if it contains the pinned blobs.

    Compare before confining links, while their text is still byte-for-byte
    comparable. A clean index or a later checkout read says nothing about the
    bytes already copied, including data and sources with unusual extensions.
    """
    from .files import open_regular
    from .source import git_bytes

    expected: dict[str, tuple[bool, str]] = {}
    for row in git_bytes(repo, "ls-tree", "-r", "-z", tip).split(b"\0"):
        if not row:
            continue
        info, _, name = row.partition(b"\t")
        mode, kind, oid = info.decode("ascii").split()
        rel = os.fsdecode(name)
        parts = Path(rel).parts
        if (kind == "blob" and not PROJECT_INTERNAL.intersection(parts)
                and not any(part == ".env" or part.startswith(".env.") for part in parts)):
            expected[rel] = (mode == "120000", oid)

    algorithm = "sha256" if len(tip) == 64 else "sha1"
    for directory, children, names in os.walk(tree):
        root = Path(directory)
        for name in [*names, *(child for child in children if (root / child).is_symlink())]:
            path = root / name
            rel = path.relative_to(tree).as_posix()
            link = path.is_symlink()
            digest = hashlib.new(algorithm)
            if link:
                data = os.fsencode(os.readlink(path))
                digest.update(f"blob {len(data)}\0".encode() + data)
            else:
                with open_regular(path) as handle:
                    digest.update(f"blob {os.fstat(handle.fileno()).st_size}\0".encode())
                    while chunk := handle.read(1024 * 1024):
                        digest.update(chunk)
            if expected.pop(rel, None) != (link, digest.hexdigest()):
                raise ValueError("The build snapshot differs from the branch commit.")
    if expected:
        raise ValueError("The build snapshot is missing files from the branch commit.")
    return stamp(repo, ref=tip, working=False)


def stamp(
    repo: Path, *, ref: str = "HEAD", working: bool = True, content_root: Path | None = None
) -> str:
    repo = repo.resolve()
    commit = head(repo, ref)
    dirty = hashlib.sha256()
    if working:
        committed: dict[str, str] = {}
        if commit:
            for record in git.run(repo, "ls-tree", "-r", "-z", commit).split("\0"):
                info, _, path = record.partition("\t")
                if Path(path).suffix.lower() in _INPUT_SUFFIXES:
                    committed[path] = info.rsplit(" ", 1)[1]

        changes: dict[str, str] = {}
        algorithm = "sha256" if len(commit) == 64 else "sha1"
        tree = (content_root or repo).resolve()
        for path in input_paths(tree):
            rel = path.relative_to(tree).as_posix()
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                continue
            blob = hashlib.new(algorithm, f"blob {len(data)}\0".encode() + data).hexdigest()
            if committed.pop(rel, None) != blob:
                changes[rel] = blob
        for path in committed:
            changes[path] = "deleted"
        for path, blob in sorted(changes.items()):
            dirty.update(os.fsencode(path) + b"\0" + blob.encode() + b"\0")
    return f"{commit[:12] or 'unborn'}+{dirty.hexdigest()}"
