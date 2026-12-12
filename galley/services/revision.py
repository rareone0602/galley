"""Content revisions for build inputs in a paper checkout."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable
from pathlib import Path

from ..config import PROJECT_INTERNAL, project_relative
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


def recorded_inputs(tree: Path, recorder: Path, main_tex: str) -> dict[str, str]:
    """Fingerprint additional inputs TeX actually opened in the build snapshot.

    The recorder also lists TeX's installation and generated files in the
    output directory. Neither belongs in a working-copy revision. Retain a
    symlink's input name so retargeting it invalidates the PDF.
    """
    tree = tree.resolve()
    paths: set[str] = set()
    if recorder.is_symlink():
        raise ValueError("invalid TeX recorder file")
    if recorder.is_file():
        for line in recorder.read_text(errors="surrogateescape").splitlines():
            if not line.startswith("INPUT "):
                continue
            path = tree / line[6:]
            if ".." in path.parts:
                normalized = contained_path(tree, path)
                if normalized is None:
                    continue
                path = normalized
            if path.is_relative_to(tree):
                rel = path.relative_to(tree)
                if rel.suffix.lower() not in _INPUT_SUFFIXES and not PROJECT_INTERNAL.intersection(rel.parts):
                    paths.add(rel.as_posix())
    else:
        # A compiler without a recorder can only be checked conservatively.
        # Never count the previous PDF that place_beside will replace.
        output = tree / Path(main_tex).with_suffix(".pdf")
        for path in tree.rglob("*"):
            if path != output and path.suffix.lower() in {
                ".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg", ".csv", ".tsv", ".dat",
            }:
                paths.add(path.relative_to(tree).as_posix())
    result = fingerprints(tree, paths)
    if "missing" in result.values():
        raise ValueError("a recorded input is unavailable in the build snapshot")
    return result


def fingerprints(root: Path, paths: Iterable[str]) -> dict[str, str]:
    """Recheck manifest paths against this checkout before opening any file."""
    root = root.resolve()
    result: dict[str, str] = {}
    for rel in paths:
        result[rel] = "missing"
        try:
            project_relative(rel)
            path = contained_path(root, root / rel)
            if path is None or PROJECT_INTERNAL.intersection(Path(rel).parts + path.relative_to(root).parts):
                continue
            if path.is_file():
                with path.open("rb") as handle:
                    result[rel] = hashlib.file_digest(handle, "sha256").hexdigest()
        except (ValueError, OSError):
            continue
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
