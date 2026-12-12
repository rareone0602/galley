"""The project file tree, the way Overleaf's left rail shows it, and the four
things that rail can do to it: create, rename, delete, and take an upload.

Git decides which paths belong to the project. The tree shows tracked and
untracked-but-not-ignored files that still exist in the working copy, so a
pending deletion does not leave a file that cannot be opened on the rail.
Build artifacts, `.worktrees/`, and ignored files never appear.

The same rule decides what may be written. A path `.gitignore` covers is
refused rather than created, because a file that cannot reach Overleaf cannot
be part of the paper, and a silent success there looks exactly like a bug.
Reads resolve paths inside the project. Content writes also pin their parent
directories before creating files.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from collections.abc import Callable, Generator
from contextlib import contextmanager
import fcntl
import stat
from typing import BinaryIO, Literal, Self

from pydantic import BaseModel, Field, model_validator

from ..config import PROJECT_INTERNAL, project_relative
from . import git, revision


def digest(text: str) -> str:
    """A fingerprint of a file's text, for "has this changed under me?".

    A review is a long sitting. The merge pane holds each file as it was when
    the diff was read, and Save writes that whole buffer back — so a sentence
    you typed in the editor meanwhile would be overwritten with no word said.
    The pane hands back the fingerprint it was given, and a write that no longer
    matches is refused instead of silently winning.
    """
    return _byte_digest(text.encode("utf-8"))


def _byte_digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()[:16]


IMAGE_SUFFIXES = frozenset(".png .jpg .jpeg .gif .svg .webp".split())
# Not text, but the browser can draw them, so they open in their own view.
FIGURE_SUFFIXES = frozenset(".pdf .eps .ps".split())
# Bytes that are not text and never will be. Everything not named here is
# assumed to be readable, and `read()` settles it by looking at the file.
OPAQUE_SUFFIXES = frozenset(
    ".zip .gz .bz2 .xz .zst .7z .tar .tgz .rar "
    ".woff .woff2 .ttf .otf .eot "
    ".so .o .a .dylib .dll .exe .pyc .pyo .bin .dat "
    ".db .sqlite .sqlite3 .npy .npz .pt .pth .ckpt .safetensors .h5 .parquet "
    ".mp4 .mov .avi .mkv .webm .mp3 .wav .flac .ogg .ico".split()
)

# Enough of the front of a file to tell prose from a payload. Git uses the
# same trick and the same reasoning: a byte that cannot appear in text is
# conclusive, and reading the whole file to find one is not worth it. A NUL
# further in than this reads as text and arrives in the editor as U+FFFD.
SNIFF_BYTES = 8192
# What the editor will take responsibility for. Past this the browser tab
# stops being usable, and a file this size in a paper is a log rather than
# something you are about to edit.
MAX_TEXT_BYTES = 2 * 1024 * 1024
# So one is still readable: the front of it, read-only, and the bar says so.
PREVIEW_BYTES = 512 * 1024

HIDDEN = PROJECT_INTERNAL

# A new name has to survive three readers: LaTeX, which cannot `\input` a name
# containing a space or any of # % $ & { } ~ ^ \ ; git; and whatever filesystem
# Overleaf runs on. An allowlist is the honest intersection. A leading dot is
# out because a dotfile is plumbing rather than paper — and because it is how
# `..` would get in.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\Z")

# A figure is a few megabytes. The whole body is held in memory while it is
# written, and anything past this is a slip rather than a plot.
MAX_UPLOAD_BYTES = 32 * 1024 * 1024


class InvalidName(ValueError):
    """A name Galley will not put in a paper. The message says which rule."""


class Refused(ValueError):
    """The name is fine; the project is not in a state where this can happen.

    Something is already there, the folder is not empty, the file is the one
    the build compiles. Distinct from `InvalidName` because the caller can fix
    an invalid name by retyping it, and one of these by doing something else
    first.
    """


class _UnsafeWritePath(Refused):
    """A directory or file changed into an unsafe write target."""


class _ConcurrentEdit(RuntimeError):
    """The open file no longer matches its pathname or original contents."""

    def __init__(self, conflict_name: str | None = None) -> None:
        self.recovery_hint = f" A copy is preserved beside the file as {conflict_name}." if conflict_name else ""


def kind_of(rel: str) -> str:
    """What the name suggests the file is, for the rail's icon.

    A guess, and deliberately a generous one: anything not known to be a
    picture, a figure or a payload is called text. The old rule was the other
    way round — an allowlist of extensions, everything else binary — and it
    was wrong twice over. A `.ts` or a `.lean` refused to open although the
    editor has a mode for it, and a project that was not this paper had a rail
    of files it could not read. `read()` is the one that decides for real, by
    looking at the bytes, so a wrong guess here costs an icon and nothing else.
    """
    name = Path(rel).name
    suffix = Path(rel).suffix.lower()
    # `.gitignore`, `Makefile`: no suffix, plainly editable text.
    if not suffix or name.startswith("."):
        return "text"
    if suffix in IMAGE_SUFFIXES:
        return "image"
    if suffix in FIGURE_SUFFIXES:
        return "figure"
    if suffix in OPAQUE_SUFFIXES:
        return "binary"
    return "tex" if suffix == ".tex" else "text"


def is_text(rel: str) -> bool:
    """Whether the name suggests text. The guess, not the answer."""
    return kind_of(rel) in ("tex", "text")


def listing(repo: Path) -> list[str]:
    """Every file in the project, sorted, as forward-slash relatives."""
    tracked = git.run(repo, "ls-files", "-z").split("\0")
    untracked = git.run(
        repo, "ls-files", "--others", "--exclude-standard", "-z"
    ).split("\0")
    paths = {p for p in (*tracked, *untracked) if p}
    return sorted(
        p for p in paths
        if p.split("/")[0] not in HIDDEN and (repo / p).is_file()
    )


def empty_folders(repo: Path, files: list[str]) -> list[str]:
    """Folders you have made but not yet filled.

    Git does not track a directory, so a folder you have just created has no
    file in `listing()` to hang it on and the rail would look as though New
    folder had done nothing. `--directory` reports exactly the untracked
    folders git can see, and `--exclude-standard` has already dropped the ones
    `.gitignore` covers, so the rule of the module still holds.
    """
    out = git.run(repo, "ls-files", "--others", "--exclude-standard", "--directory", "-z")
    folders = [entry.rstrip("/") for entry in out.split("\0") if entry.endswith("/")]
    return [
        folder
        for folder in folders
        if folder.split("/")[0] not in HIDDEN
        and not any(f.startswith(folder + "/") for f in files)
    ]


@dataclass
class Node:
    name: str
    path: str
    type: str  # "dir" or the file kind
    children: list["Node"] = field(default_factory=lambda: [])

    def as_dict(self) -> dict[str, object]:
        out: dict[str, object] = {"name": self.name, "path": self.path, "type": self.type}
        if self.type == "dir":
            out["children"] = [c.as_dict() for c in self.children]
        return out


def tree(repo: Path) -> list[dict[str, object]]:
    """Nest the flat listing into folders, directories first then files.

    Sorting happens once here rather than in the client, so the rail's order is
    the same whoever renders it.
    """
    root = Node("", "", "dir")
    index: dict[str, Node] = {"": root}

    def folder(prefix: str) -> Node:
        """The node for a folder, making the chain above it if need be."""
        if prefix not in index:
            head, _, name = prefix.rpartition("/")
            node = Node(name, prefix, "dir")
            folder(head).children.append(node)
            index[prefix] = node
        return index[prefix]

    files = listing(repo)
    for rel in files:
        head, _, name = rel.rpartition("/")
        folder(head).children.append(Node(name, rel, kind_of(rel)))
    for rel in empty_folders(repo, files):
        folder(rel)

    def order(node: Node) -> None:
        node.children.sort(key=lambda c: (c.type != "dir", c.name.lower()))
        for child in node.children:
            if child.type == "dir":
                order(child)

    order(root)
    return [c.as_dict() for c in root.children]


def resolve(repo: Path, rel: str) -> Path:
    """A path inside `repo`, or ValueError.

    One owner for the containment check: every route that names a file goes
    through here, so there is no second copy to forget to fix. Because it
    resolves symlinks first, a link inside the project that points out of it
    escapes exactly like `../` does.
    """
    project_relative(rel)
    try:
        target = (repo / rel).resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("cannot resolve project path") from exc
    target.relative_to(repo.resolve())  # raises ValueError if it escapes
    return target


def read(repo: Path, rel: str) -> dict[str, object]:
    """A file as the editor gets it, and whether it may be written back.

    Four answers, and the file's own bytes decide between them rather than its
    name: a picture, a payload with nothing to show, text, or the front of
    something too big to edit. `editable` is the one the editor obeys — the
    two ways a file can be readable but not writable are both ways of losing
    work silently, so neither is left to the caller to notice.
    """
    path = resolve(repo, rel)
    if not path.is_file():
        raise FileNotFoundError(rel)
    size = path.stat().st_size
    kind = kind_of(rel)
    if kind in ("image", "figure"):
        return _unreadable(rel, kind, size)

    with path.open("rb") as handle:
        head = handle.read(SNIFF_BYTES)
        if b"\0" in head:
            return _unreadable(rel, "binary", size)
        truncated = size > MAX_TEXT_BYTES
        limit = PREVIEW_BYTES if truncated else MAX_TEXT_BYTES
        data = head + handle.read(max(0, limit - len(head)))

    if truncated:
        data = _whole_lines(data)
    try:
        text, encoding = data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        # Something in the file is not UTF-8 — a Latin-1 accent in an old
        # `.bib`, usually. It is still worth reading, so it is shown with the
        # bad bytes replaced; what it must not be is writable, because saving
        # would put those replacements on disk over the real ones.
        text, encoding = data.decode("utf-8", errors="replace"), "unknown"

    return {
        "path": rel,
        "type": "tex" if kind == "tex" else "text",
        "content": text,
        "bytes": size,
        "truncated": truncated,
        "encoding": encoding,
        "editable": not truncated and encoding == "utf-8",
    }


def _unreadable(rel: str, kind: str, size: int) -> dict[str, object]:
    """A file with no text in it. The editor shows it, or says it cannot."""
    return {
        "path": rel,
        "type": kind,
        "content": None,
        "bytes": size,
        "truncated": False,
        "encoding": None,
        "editable": False,
    }


def _whole_lines(data: bytes) -> bytes:
    """Cut the preview back to the last complete line.

    The cap falls at a byte, which is halfway through a line and can be
    halfway through a character — and half a character decodes as U+FFFD,
    which would make a perfectly good UTF-8 file report itself as some other
    encoding. Cutting at the last newline settles both at once. A file with no
    newline in the first half-megabyte gets whole characters instead.
    """
    end = data.rfind(b"\n")
    if end != -1:
        return data[: end + 1]
    for trim in range(1, 4):
        try:
            data[:-trim].decode("utf-8")
        except UnicodeDecodeError:
            continue
        return data[:-trim]
    return data


# -- what a name may be -------------------------------------------------------


def check_name(name: str) -> str:
    """One segment of a path, as somebody typed it into the rail."""
    if not name:
        raise InvalidName("a name cannot be empty")
    if "/" in name or "\\" in name:
        raise InvalidName(
            f"{name!r}: a name cannot contain a path separator — "
            "make the folder first, then create the file inside it"
        )
    if name.startswith("."):
        raise InvalidName(f"{name!r}: a name cannot start with a dot")
    if not NAME.match(name):
        raise InvalidName(
            f"{name!r}: use letters, digits and . _ + - only. "
            "LaTeX cannot \\input a name with anything else in it."
        )
    return name


def check_path(rel: str) -> str:
    """Every segment of a new relative path, by the rule for a single name.

    Rename is also move, so its destination is a path rather than a name; each
    part of it still has to be a name a person could have typed.
    """
    if not rel:
        raise InvalidName("a path cannot be empty")
    for part in rel.split("/"):
        check_name(part)
    return rel


def is_ignored(repo: Path, rel: str) -> bool:
    """Would `.gitignore` hide this path from the project?

    Asked before writing rather than after: a plot dropped into a repository
    that ignores `*.pdf` would never reach Overleaf, and the useful answer is
    to say so, not to leave a file the rail cannot show.
    """
    return bool(git.run(repo, "check-ignore", "--", rel, check=False).strip())


def refuse_plumbing(rel: str) -> None:
    """`.git`, `.worktrees` and `.galley` are not part of the paper.

    The rail never shows them, so nothing in the UI can ask for this — but the
    routes are reachable by hand, and `git rm -f .git` is not recoverable.
    """
    project_relative(rel)
    if HIDDEN.intersection(rel.split("/")):
        raise Refused(f"{rel} is Galley's own plumbing, not part of the paper")


def _refuse_the_main_file(rel: str, main_tex: str, verb: str) -> None:
    """The build compiles one document by name; losing it breaks every build."""
    if rel == main_tex or main_tex.startswith(rel + "/"):
        raise Refused(
            f"{main_tex} is the document the build compiles, so it cannot be "
            f"{verb}. Change main_tex in galley.local.toml first."
        )


def _folder(repo: Path, parent: str) -> Path:
    """The folder something is about to go into. `""` is the project root."""
    if not parent:
        return repo.resolve()
    target = editable_path(repo, parent)
    if not target.is_dir():
        raise Refused(f"there is no folder {parent} — create it first")
    return target


def _joined(parent: str, name: str) -> str:
    return f"{parent}/{name}" if parent else name


def _entry(repo: Path, rel: str) -> Path:
    """The entry itself, having gone through the containment check.

    `resolve()` follows symlinks. That is what a read wants, and it is what
    makes the containment check honest — a link out of the project escapes
    exactly like `../` does. It is not what a write wants: deleting a link
    should remove the link, not the file at the far end of it.
    """
    editable_path(repo, rel)
    parent, _, name = rel.rpartition("/")
    return _folder(repo, parent) / name


def _is_there(path: Path) -> bool:
    """A dangling symlink is still something in the way."""
    return path.exists() or path.is_symlink()


def _is_tracked(repo: Path, rel: str) -> bool:
    """Does git know this path? A folder counts if anything under it is tracked."""
    return bool(git.run(repo, "ls-files", "-z", "--", rel))


# -- changing the project -----------------------------------------------------


def create(repo: Path, parent: str, name: str, *, folder: bool = False) -> str:
    """A new empty file, or a new folder, inside `parent`. Returns its path.

    Nothing is staged. An untracked file is already part of the project as far
    as the rail is concerned, and Galley never adds a path you did not tick.
    """
    check_name(name)
    directory = _folder(repo, parent)
    rel = _joined(parent, name)
    target = _entry(repo, rel)
    if _is_there(target):
        raise Refused(f"{rel} is already there")
    if is_ignored(repo, rel):
        raise Refused(
            f".gitignore covers {rel}, so it would never reach Overleaf. "
            "Pick another name, or take the pattern out of .gitignore."
        )
    try:
        with pinned_parent(directory / name) as parent_fd:
            if folder:
                os.mkdir(name, dir_fd=parent_fd)
            else:
                os.close(os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666, dir_fd=parent_fd))
    except FileExistsError as exc:
        raise Refused(f"{rel} is already there") from exc
    return rel


def rename(repo: Path, rel: str, new_rel: str, *, main_tex: str) -> str:
    """Rename a file or folder — which is also how you move one.

    `git mv` for anything tracked, so the history follows the file instead of
    showing a delete and an add. It is one operation: either it moves the file
    and updates the index, or it does neither, so a git failure cannot leave
    the working tree half-renamed.
    """
    refuse_plumbing(rel)
    source = _entry(repo, rel)
    if not _is_there(source):
        raise FileNotFoundError(rel)
    _refuse_the_main_file(rel, main_tex, "renamed")

    check_path(new_rel)
    target = _entry(repo, new_rel)
    if target == source:
        return new_rel
    if _is_there(target):
        raise Refused(f"{new_rel} is already there")
    if not target.parent.is_dir():
        raise Refused(
            f"there is no folder {new_rel.rpartition('/')[0]} — create it first"
        )
    if is_ignored(repo, new_rel):
        raise Refused(
            f".gitignore covers {new_rel}, so the file would drop out of the "
            "project. Pick another name, or take the pattern out of .gitignore."
        )

    if _is_tracked(repo, rel):
        git.run(repo, "mv", "--", rel, new_rel)
    else:
        source.rename(target)
    return new_rel


def delete(repo: Path, rel: str, *, main_tex: str) -> None:
    """Remove a file, or an empty folder.

    A folder with anything in it is refused rather than emptied: one click
    should not be able to take a whole section of the paper with it, and the
    rail can always delete the contents first.
    """
    refuse_plumbing(rel)
    target = _entry(repo, rel)
    if not _is_there(target):
        raise FileNotFoundError(rel)
    _refuse_the_main_file(rel, main_tex, "deleted")

    if target.is_dir() and not target.is_symlink():
        if any(target.iterdir()):
            raise Refused(f"{rel} is not empty — delete what is in it first")
        target.rmdir()
        return
    if _is_tracked(repo, rel):
        git.run(repo, "rm", "-f", "-q", "--", rel)
    else:
        target.unlink()


def upload(
    repo: Path, parent: str, name: str, data: bytes, *, replace: bool = False
) -> str:
    """Take an uploaded file — a figure, usually — into `parent`.

    Replacing is opt-in so that a dropped file cannot quietly overwrite a plot
    that took an afternoon to make.
    """
    check_name(name)
    directory = _folder(repo, parent)
    rel = _joined(parent, name)
    if len(data) > MAX_UPLOAD_BYTES:
        raise Refused(
            f"{rel} is {len(data) // (1024 * 1024)} MB; Galley takes up to "
            f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB"
        )
    target = _entry(repo, rel)
    if target.is_dir():
        raise Refused(f"{rel} is a folder")
    if _is_there(target) and not replace:
        raise Refused(f"{rel} is already there")
    if is_ignored(repo, rel):
        raise Refused(
            f".gitignore covers {rel}, so it would never reach Overleaf. "
            "Rename it, or take the pattern out of .gitignore."
        )
    try:
        with pinned_parent(directory / name) as parent_fd:
            _replace_at(parent_fd, name, data, 0o644, exclusive=not replace)
    except FileExistsError as exc:
        raise Refused(f"{rel} is already there") from exc
    return rel


@contextmanager
def pinned_parent(
    target: Path, *, create: bool = False, root_fd: int | None = None,
) -> Generator[int, None, None]:
    """Pin each directory component without following a replaced symlink."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if root_fd is None:
        parts = target.absolute().parts
        if len(parts) < 2 or ".." in parts:
            raise _UnsafeWritePath("invalid write path")
        descriptor = os.open(parts[0], flags)
        parts = parts[1:]
    else:
        refuse_plumbing(target.as_posix())
        parts = target.parts
        descriptor = os.dup(root_fd)
    try:
        for name in parts[:-1]:
            try:
                child = os.open(name, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(name, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = os.open(name, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise _UnsafeWritePath("a component of the write path is no longer a directory") from exc
        raise
    finally:
        os.close(descriptor)


_LIBC = ctypes.CDLL(None, use_errno=True)
_RENAME_EXCHANGE = 2


def _exchange_at(directory: int, first: str, second: str) -> None:
    """Exchange two names within a pinned directory without following links."""
    unsupported = "This filesystem does not support atomic file exchange."
    try:
        renameat2 = _LIBC.renameat2
    except AttributeError as exc:
        raise Refused(unsupported) from exc
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if renameat2(directory, os.fsencode(first), directory, os.fsencode(second), _RENAME_EXCHANGE) != 0:
        error = ctypes.get_errno()
        if error in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise Refused(unsupported)
        raise OSError(error, os.strerror(error), second)


@dataclass(frozen=True)
class _FileVersion:
    descriptor: int
    info: os.stat_result
    data: bytes

    def matching_stat(
        self, directory: int, name: str, *, expected: os.stat_result | None = None,
    ) -> os.stat_result | None:
        # The first check accepts the ctime change from exchange. Later checks
        # also compare ctime against the stat observed after exchange.
        baseline = self.info if expected is None else expected
        include_ctime = expected is not None
        try:
            named = os.stat(name, dir_fd=directory, follow_symlinks=False)
            signature = _file_signature(baseline, include_ctime=include_ctime)
            if _file_signature(named, include_ctime=include_ctime) != signature:
                return None
            if (
                os.pread(self.descriptor, len(self.data) + 1, 0) == self.data
                and _file_signature(os.fstat(self.descriptor)) == _file_signature(named)
                and _file_signature(os.stat(name, dir_fd=directory, follow_symlinks=False)) == _file_signature(named)
            ):
                return named
        except OSError:
            return None
        return None


def _restore_exchange(directory: int, name: str, temporary: str, staged: _FileVersion) -> bool:
    if staged.matching_stat(directory, name) is None:
        return False
    try:
        _exchange_at(directory, temporary, name)
    except (OSError, Refused):
        return False
    # An editor may have saved after the check above. Keep that copy as well.
    if staged.matching_stat(directory, temporary) is None:
        return False
    try:
        os.unlink(temporary, dir_fd=directory)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


def _replace_at(
    directory: int, name: str, data: bytes, mode: int, *,
    check: Callable[[], None] | None = None, check_published: Callable[[_FileVersion], None] | None = None,
    exclusive: bool = False, original: _FileVersion | None = None,
) -> None:
    temporary = f".galley-upload-{uuid.uuid4().hex}"
    if original is not None:
        temporary += ".conflict"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=directory)
    discard = True
    try:
        with os.fdopen(fd, "w+b") as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            if check is not None:
                check()
            if original is not None:
                staged = _FileVersion(fd, os.fstat(fd), data)
                discard = False
                try:
                    _exchange_at(directory, temporary, name)
                except (OSError, Refused):
                    discard = True
                    raise
                try:
                    displaced = original.matching_stat(directory, temporary)
                    if displaced is None:
                        raise _ConcurrentEdit
                    if check_published is not None:
                        check_published(staged)
                    if original.matching_stat(directory, temporary, expected=displaced) is None:
                        raise _ConcurrentEdit
                    os.unlink(temporary, dir_fd=directory)
                except BaseException as exc:
                    restored = _restore_exchange(directory, name, temporary, staged)
                    if isinstance(exc, (_ConcurrentEdit, OSError)):
                        raise _ConcurrentEdit(None if restored else temporary) from exc
                    raise
            elif exclusive:
                os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            else:
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        if discard:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def atomic_write(target: Path, data: bytes, *, mode: int = 0o644) -> None:
    """Publish a complete file with one rename inside its pinned directory."""
    with pinned_parent(target) as directory:
        _replace_at(directory, target.name, data, mode)


def replace_scratch_file(root_fd: int, rel: str, data: bytes, check: Callable[[], None]) -> None:
    """Replace a copied file without resolving the scratch root by name again."""
    refuse_plumbing(rel)
    target = Path(rel)
    with pinned_parent(target, root_fd=root_fd) as directory:
        if not stat.S_ISREG(os.stat(target.name, dir_fd=directory, follow_symlinks=False).st_mode):
            raise Refused("expected a regular scratch file")
        _replace_at(directory, target.name, data, 0o644, check=check)


class LineRange(BaseModel):
    line_start: int = Field(ge=1)
    line_end: int = Field(ge=1)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.line_end < self.line_start:
            raise ValueError("line_end must be at least line_start")
        return self


class PatchApplyRequest(LineRange):
    path: str = Field(min_length=1)
    base_rev: str = Field(min_length=1)
    base_fingerprint: str = Field(min_length=1)
    expected_original: str
    replacement: str


class PatchApplyResponse(BaseModel):
    ok: Literal[True] = True
    new_rev: str
    new_fingerprint: str


class StalePatchError(BaseModel):
    detail: str
    current_rev: str
    current_fingerprint: str


class StalePatch(RuntimeError):
    def __init__(self, current_rev: str, current_fingerprint: str, recovery_hint: str = "") -> None:
        self.response = StalePatchError(
            detail="The revision, file, or selected lines changed. Reload before applying." + recovery_hint,
            current_rev=current_rev,
            current_fingerprint=current_fingerprint,
        )
        super().__init__(self.response.detail)


@contextmanager
def edit_lock(repo: Path) -> Generator[None, None, None]:
    """Serialize Galley edits across requests and processes for this checkout."""
    descriptor = os.open(repo, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def editable_path(repo: Path, rel: str) -> Path:
    refuse_plumbing(rel)
    parent, _, _ = rel.rpartition("/")
    if parent:
        refuse_plumbing(resolve(repo, parent).relative_to(repo.resolve()).as_posix())
    target = resolve(repo, rel)
    refuse_plumbing(target.relative_to(repo.resolve()).as_posix())
    return target


def _write_path(repo: Path, rel: str) -> Path:
    target = editable_path(repo, rel)
    if not target.is_relative_to(repo.absolute()):
        raise _UnsafeWritePath("the paper checkout moved")
    return target


def _file_signature(info: os.stat_result | None, *, include_ctime: bool = True) -> tuple[int, ...] | None:
    if info is None:
        return None
    signature = (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_mtime_ns, info.st_size)
    return (*signature, info.st_ctime_ns) if include_ctime else signature


def _read_open_file(handle: BinaryIO | None, limit: int | None) -> tuple[os.stat_result | None, bytes]:
    if handle is None:
        return None, b""
    info = os.fstat(handle.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise Refused("this path is not a regular file")
    if limit is not None and info.st_size > limit:
        raise Refused("this file is too large to edit")
    handle.seek(0)
    data = handle.read() if limit is None else handle.read(limit + 1)
    if len(data) != info.st_size or _file_signature(os.fstat(handle.fileno())) != _file_signature(info):
        raise _ConcurrentEdit
    return info, data


@dataclass
class _EditTarget:
    path: Path
    parent: int
    handle: BinaryIO | None
    info: os.stat_result | None
    original: bytes
    limit: int | None

    def replace(
        self, data: bytes, resolve_again: Callable[[], Path], *, read_revision: Callable[[], str] | None = None,
    ) -> str | None:
        new_rev: str | None = None

        def check_path(expected: os.stat_result | None, *, include_ctime: bool = True) -> None:
            try:
                with pinned_parent(self.path) as fresh:
                    try:
                        named = os.stat(self.path.name, dir_fd=fresh, follow_symlinks=False)
                    except FileNotFoundError:
                        named = None
                    signature = _file_signature(expected, include_ctime=include_ctime)
                    if _file_signature(named, include_ctime=include_ctime) != signature:
                        raise _ConcurrentEdit
                    pinned = os.fstat(self.parent)
                    if not os.path.samestat(os.fstat(fresh), pinned):
                        raise _ConcurrentEdit
                    # The parent may also have moved after opening the fresh FD.
                    if not os.path.samestat(self.path.parent.stat(follow_symlinks=False), pinned):
                        raise _ConcurrentEdit
                if resolve_again() != self.path:
                    raise _ConcurrentEdit
            except (ValueError, FileNotFoundError) as exc:
                raise _ConcurrentEdit from exc

        def check() -> None:
            try:
                info, current = _read_open_file(self.handle, self.limit)
            except (ValueError, FileNotFoundError) as exc:
                raise _ConcurrentEdit from exc
            if _file_signature(info) != _file_signature(self.info) or current != self.original:
                raise _ConcurrentEdit
            check_path(self.info)

        def check_published(staged: _FileVersion) -> None:
            nonlocal new_rev
            # Keep the original file available until the result revision is readable.
            if read_revision is not None:
                new_rev = read_revision()
            # The exchange can succeed through a directory FD after its path moves.
            check_path(staged.info, include_ctime=False)

        mode = stat.S_IMODE(self.info.st_mode) if self.info is not None else 0o644
        original = (
            _FileVersion(self.handle.fileno(), self.info, self.original)
            if self.handle is not None and self.info is not None else None
        )
        _replace_at(
            self.parent, self.path.name, data, mode, check=check, check_published=check_published,
            exclusive=self.info is None, original=original,
        )
        return new_rev


def _regular_fd(parent: int, name: str) -> int:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise Refused("this path is not a regular file")
    return fd


@contextmanager
def open_regular(path: Path) -> Generator[BinaryIO, None, None]:
    """Open a regular file without following a link in any component."""
    with pinned_parent(path) as parent:
        fd = _regular_fd(parent, path.name)
    with os.fdopen(fd, "rb") as handle:
        yield handle


@contextmanager
def _edit_target(
    target: Path, *, create: bool = False, limit: int | None = None,
) -> Generator[_EditTarget, None, None]:
    with pinned_parent(target, create=create) as parent:
        try:
            fd = _regular_fd(parent, target.name)
        except FileNotFoundError:
            yield _EditTarget(target, parent, None, None, b"", limit)
            return
        with os.fdopen(fd, "rb", buffering=0) as handle:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as exc:
                if exc.errno not in (errno.ENOSYS, errno.ENOTSUP):
                    raise
            info, original = _read_open_file(handle, limit)
            yield _EditTarget(target, parent, handle, info, original, limit)


def write_file(repo: Path, rel: str, data: bytes, *, if_match: str | None) -> None:
    target = _write_path(repo, rel)
    try:
        with _edit_target(target, create=if_match in (None, digest(""))) as edit:
            if if_match is not None and if_match != _byte_digest(edit.original):
                raise _ConcurrentEdit
            edit.replace(data, lambda: _write_path(repo, rel))
    except (_ConcurrentEdit, _UnsafeWritePath, FileExistsError, FileNotFoundError) as exc:
        hint = exc.recovery_hint if isinstance(exc, _ConcurrentEdit) else ""
        raise Refused(f"{rel} changed on disk. Reload before saving.{hint}") from exc


def line_span(text: str, start: int, end: int) -> tuple[str, str, str]:
    """Split around inclusive one-based lines, leaving their final EOL outside."""
    lines = re.findall(r"[^\r\n]+(?:\r\n|\r|\n|$)|\r\n|\r|\n", text)
    if not text or text.endswith(("\r", "\n")):
        lines.append("")
    if end > len(lines):
        raise IndexError("selection extends beyond the file")
    middle = "".join(lines[start - 1:end])
    body = middle.removesuffix("\r\n") if middle.endswith("\r\n") else middle[:-1] if middle.endswith(("\r", "\n")) else middle
    return "".join(lines[:start - 1]), body, middle[len(body):] + "".join(lines[end:])


def normalize_lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def patch_buffer(target: Path) -> str:
    if target.stat().st_size > MAX_TEXT_BYTES:
        raise Refused("this file is too large to edit")
    return _decode_patch(target.read_bytes())


def _decode_patch(raw: bytes) -> str:
    if b"\0" in raw:
        raise Refused("this file is binary")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Refused("this file is not UTF-8") from exc


def apply_patch(repo: Path, request: PatchApplyRequest) -> PatchApplyResponse:
    with edit_lock(repo):
        target = _write_path(repo, request.path)
        try:
            with _edit_target(target, limit=MAX_TEXT_BYTES) as edit:
                if edit.info is None:
                    raise _ConcurrentEdit
                raw = _decode_patch(edit.original)
                if request.base_rev != revision.stamp(repo) or request.base_fingerprint != digest(raw):
                    raise _ConcurrentEdit
                before, original, after = line_span(raw, request.line_start, request.line_end)
                if normalize_lines(original) != normalize_lines(request.expected_original):
                    raise _ConcurrentEdit
                if "\0" in request.replacement:
                    raise Refused("replacement contains a NUL byte")
                ending = re.search(r"\r\n|\r|\n", original + after + before)
                replacement = normalize_lines(request.replacement).replace("\n", ending[0] if ending else "\n")
                result = before + replacement + after
                new_rev = edit.replace(
                    result.encode(), lambda: _write_path(repo, request.path), read_revision=lambda: revision.stamp(repo),
                )
                assert new_rev is not None
        except (_ConcurrentEdit, _UnsafeWritePath, FileNotFoundError, IndexError) as exc:
            current = ""
            try:
                with _edit_target(_write_path(repo, request.path), limit=MAX_TEXT_BYTES) as latest:
                    current = _decode_patch(latest.original)
            except (_ConcurrentEdit, ValueError, OSError):
                pass
            try:
                current_rev = revision.stamp(repo)
            except OSError:
                current_rev = ""
            hint = exc.recovery_hint if isinstance(exc, _ConcurrentEdit) else ""
            raise StalePatch(current_rev, digest(current), hint) from exc
        return PatchApplyResponse(new_rev=new_rev, new_fingerprint=digest(result))
