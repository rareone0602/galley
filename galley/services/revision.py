"""Content revisions for build inputs in a paper checkout."""

from __future__ import annotations

import hashlib
import os
import stat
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


INPUT_VERSION = 5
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


def _identity(info: os.stat_result) -> str:
    # Restoring the original bytes and mtime cannot restore the kernel ctime.
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def _file_identity(parent: int, name: str, info: os.stat_result) -> tuple[str, str]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as handle:
        before = _identity(info)
        if before != _identity(os.fstat(fd)):
            raise InputChanged("TeX input changed before opening it")
        digest = hashlib.sha256()
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
        if before != _identity(os.fstat(fd)):
            raise InputChanged("TeX input changed while reading it")
        return digest.hexdigest(), before + ":" + digest.hexdigest()


def _link(parent: int, name: str, info: os.stat_result) -> tuple[Path, str]:
    target = os.readlink(name, dir_fd=parent)
    if _identity(info) != _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)):
        raise InputChanged("TeX input link changed while reading it")
    digest = hashlib.sha256(os.fsencode(target)).hexdigest()
    return Path(target), "link:" + _identity(info) + ":" + digest


def _protected(name: str) -> bool:
    return name in PROJECT_INTERNAL or name == ".env" or name.startswith(".env.")


def _directory_identity(info: os.stat_result) -> str:
    return f"dir:{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"


def verify_directories(directories: dict[Path, str]) -> None:
    """Recheck recorded ancestors before publication, while their ctimes still matter."""
    from .files import pinned_parent

    try:
        for path, expected in directories.items():
            with pinned_parent(path / "entry") as directory:
                if _directory_identity(os.fstat(directory)) != expected:
                    raise InputChanged("TeX input directory changed")
    except (OSError, ValueError) as exc:
        raise InputChanged("Paper inputs changed during the build. Compile again.") from exc


def paper_baseline(paper: Path, state: Path) -> dict[str, str]:
    """Record physical directories, files and links without following aliases."""
    from .files import pinned_parent

    result: dict[str, str] = {}
    for directory, children, names in os.walk(paper):
        root = Path(directory)
        with pinned_parent(root / "entry") as parent:
            result[root.relative_to(paper).as_posix()] = _directory_identity(os.fstat(parent))
        names.extend(name for name in children if (root / name).is_symlink())
        children[:] = [
            name for name in children
            if not _protected(name) and root / name != state
            and not (root / name).is_symlink() and not (root / name / ".git").exists()
        ]
        for name in names:
            if _protected(name):
                continue
            path = root / name
            rel = path.relative_to(paper).as_posix()
            try:
                with pinned_parent(path) as parent:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        result[rel] = _link(parent, name, info)[1]
                    elif stat.S_ISREG(info.st_mode):
                        result[rel] = _file_identity(parent, name, info)[1]
            except (ValueError, OSError):
                # Unavailable files matter only if TeX actually records them.
                continue
    return result


def _input(
    root: Path, rel: str, baseline: dict[str, str] | None = None,
    directories: dict[Path, str] | None = None,
) -> tuple[str, str, bool]:
    """Walk links before processing parent components, exactly as a file open does.

    Never let the OS follow an unchecked component. A link can name another
    link or a directory, and even a path ending inside can leave and re-enter.
    """
    from .files import pinned_parent

    path = Path(rel)
    if path.is_absolute():
        raise ValueError("expected a relative TeX input")
    pending = list(reversed(path.parts))
    current = root
    links = 0
    identity = hashlib.sha256()

    def record(name: str, value: str) -> None:
        if baseline is not None and baseline.get(name) != value:
            raise InputChanged("Paper inputs changed during the build. Compile again.")
        identity.update(os.fsencode(name) + b"\0" + value.encode() + b"\0")

    def ancestor(path: Path, info: os.stat_result) -> None:
        value = _directory_identity(info)
        if baseline is not None and baseline.get(path.relative_to(root).as_posix()) != value:
            raise InputChanged("TeX input directory changed")
        if directories is not None:
            directories[path] = value

    while pending:
        name = pending.pop()
        if name == "..":
            if current == root:
                raise ValueError("TeX input leaves its permitted root")
            current = current.parent
            continue
        if _protected(name):
            raise ValueError("protected TeX input")
        candidate = current / name
        physical = candidate.relative_to(root).as_posix()
        with pinned_parent(candidate) as parent:
            if baseline is not None:
                ancestor(current, os.fstat(parent))
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                links += 1
                if links > 40:
                    raise ValueError("too many links in TeX input")
                target, value = _link(parent, name, info)
                record(physical, value)
                if target.is_absolute():
                    target = target.relative_to(root)
                    current = root
                pending.extend(reversed(target.parts))
                continue
            if stat.S_ISDIR(info.st_mode):
                if baseline is not None:
                    ancestor(candidate, info)
                current = candidate
                continue
            if pending or not stat.S_ISREG(info.st_mode):
                raise ValueError("invalid TeX input")
            digest, value = _file_identity(parent, name, info)
        record(physical, value)
        return digest, identity.hexdigest(), bool(links)
    raise ValueError("expected a file for TeX input")


def recorded_inputs(
    tree: Path, recorder: Path, checkout: Path, paper: Path, *, baseline: dict[Path, dict[str, str]],
    snapshot: dict[str, str] | None = None,
    directories: dict[Path, str] | None = None,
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
            names.add(path.relative_to(root).as_posix())
            recorded = True
            break
        else:
            raise ValueError("TeX input outside the build snapshot and paper checkout")
    if not recorded:
        return None

    def verified(root: Path, names: set[str]) -> dict[str, str]:
        return {name: _input(root, name, baseline[root], directories)[1] for name in names}

    inputs: dict[str, str] = {}
    try:
        for name in relative:
            digest, signature, linked = _input(tree, name, baseline[tree], directories)
            if snapshot is not None:
                snapshot[name] = signature
            # Source bytes are covered by revision.stamp. In a marked review
            # these contain generated markup. Aliases still need a checkout
            # identity check because scratch copies have different inodes.
            if Path(name).suffix.lower() not in _INPUT_SUFFIXES:
                inputs[name] = digest
            if linked or ".." in Path(name).parts:
                original.add(name)
        return Dependencies(INPUT_VERSION, inputs, verified(paper, accepted), verified(checkout, original))
    except (ValueError, OSError) as exc:
        raise InputChanged("Paper inputs changed during the build. Compile again.") from exc


def fingerprints(root: Path, paths: Iterable[str], *, identity: bool = False) -> dict[str, str]:
    """Use the same contained walk at publication and on every status read."""
    result: dict[str, str] = {}
    for rel in paths:
        try:
            digest, signature, _ = _input(root, rel)
            result[rel] = signature if identity else digest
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


def confine_source_links(tree_fd: int, original: Path) -> None:
    """Inspect and rewrite copied links without reopening the scratch tree by name."""
    from .files import pinned_parent

    root = original.resolve()
    links: dict[Path, Path] = {}

    def collect(directory: int, relative: Path) -> None:
        for name in os.listdir(directory):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                links[relative / name] = _link(directory, name, info)[0]
            elif stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                try:
                    collect(child, relative / name)
                finally:
                    os.close(child)

    def contained(link: Path) -> bool:
        # Resolve against the copied links only. Expand aliases before ".."
        # and reject the first step outside, even if a later step comes back.
        current = Path()
        pending = list(reversed(link.parts))
        hops = 0
        while pending:
            name = pending.pop()
            if name == "..":
                if current == Path():
                    return False
                current = current.parent
                continue
            target = links.get(current / name)
            if target is None:
                current /= name
                continue
            hops += 1
            if hops > 40:
                return False
            if target.is_absolute():
                if not target.is_relative_to(root):
                    return False
                current = Path()
                target = target.relative_to(root)
            pending.extend(reversed(target.parts))
        return True

    collect(tree_fd, Path())
    for link, target in links.items():
        keep = contained(link)
        with pinned_parent(link, root_fd=tree_fd) as parent:
            if Path(os.readlink(link.name, dir_fd=parent)) != target:
                raise InputChanged("Scratch link changed during preparation")
            if keep and not target.is_absolute():
                continue
            os.unlink(link.name, dir_fd=parent)
            if keep:
                # Do not normalize away parent components in the original target.
                relative = Path("../" * len(link.parent.parts)) / target.relative_to(root)
                os.symlink(relative, link.name, dir_fd=parent)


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
