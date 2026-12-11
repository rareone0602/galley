"""Content revisions for build inputs in a paper checkout."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from . import git

_INPUT_SUFFIXES = {".tex", ".bib", ".sty", ".cls", ".bst", ".bbx", ".cbx", ".def", ".cfg"}
_INTERNAL_DIRECTORIES = {".git", ".galley", ".worktrees"}


def contained_path(root: Path, path: Path) -> Path | None:
    try:
        resolved = path.resolve()
    except RuntimeError:  # Symlink loop.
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
            if name not in _INTERNAL_DIRECTORIES and not (root / name / ".git").exists()
        ]
        paths.extend(
            root / name for name in names
            if Path(name).suffix.lower() in _INPUT_SUFFIXES
            and contained_path(repo, root / name) is not None
            and (root / name).is_file()
        )
    return sorted(paths)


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
