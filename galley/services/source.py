"""Read branches from their commits or from an external checkout."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TypedDict

from ..config import Config, child_env
from ..db import LegacyBranch
from . import files, git, revision, worktree

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class UnknownBranch(LookupError):
    """Asked to review a branch that is not there."""


class ReadOnly(ValueError):
    """The complete file cannot safely round-trip through the editor."""


class ReviewChanged(OSError):
    """A live checkout changed while a review was being prepared."""


def git_bytes(repo: Path, *args: str) -> bytes:
    """Checked Git output without locale decoding or universal-newline translation."""
    if repo.resolve() != repo.absolute():
        raise git.GitError(list(args), 1, "the checkout moved")
    argv = ["git", "-C", str(repo), *args]
    with subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env(), start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=120)
        except BaseException as exc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0.25)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise git.GitError(list(args), -1, "Git read timed out") from exc
            raise
    if proc.returncode:
        raise git.GitError(list(args), proc.returncode, stderr.decode(errors="backslashreplace"))
    return stdout


@contextmanager
def _parent(path: Path, *, create: bool = False) -> Generator[int, None, None]:
    """Pin the directory without following any links installed since resolution."""
    parts = path.absolute().parts
    if len(parts) < 2 or ".." in parts:
        raise ReadOnly("invalid source path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(parts[0], flags)
    try:
        for name in parts[1:-1]:
            try:
                child = os.open(name, flags, dir_fd=parent)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(name, dir_fd=parent)
                child = os.open(name, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        yield parent
    finally:
        os.close(parent)


@contextmanager
def _open_regular(path: Path) -> Generator[BinaryIO, None, None]:
    with _parent(path) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ReadOnly("source is not a regular file")
    with os.fdopen(fd, "rb") as handle:
        yield handle


@contextmanager
def open_source(root: Path, rel: str) -> Generator[BinaryIO, None, None]:
    try:
        target = files.editable_path(root, rel)
        target.relative_to(root.absolute())
    except (ValueError, RuntimeError) as exc:
        raise ReadOnly("path escapes the project or names a protected file") from exc
    with _open_regular(target) as handle:
        yield handle


def editable_text(rel: str, data: bytes) -> str:
    if files.kind_of(rel) in ("image", "figure") or b"\0" in data:
        raise ReadOnly("binary file or figure")
    if len(data) > files.MAX_TEXT_BYTES:
        raise ReadOnly("file is too large to edit")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReadOnly("file is not UTF-8") from exc


def _read_text(handle: BinaryIO, rel: str, before: os.stat_result) -> str:
    data = handle.read(files.MAX_TEXT_BYTES + 1)
    after = os.fstat(handle.fileno())
    if before.st_ctime_ns != after.st_ctime_ns or len(data) != min(before.st_size, files.MAX_TEXT_BYTES + 1):
        raise ReviewChanged("file changed during review")
    return editable_text(rel, data)


def read_source(root: Path, rel: str) -> str:
    with open_source(root, rel) as handle:
        return _read_text(handle, rel, os.fstat(handle.fileno()))


def _tree_entry(repo: Path, commit: str, rel: str) -> tuple[str, str, str] | None:
    """Only a successful literal lookup with no record establishes absence."""
    record = git_bytes(repo, "--literal-pathspecs", "ls-tree", "-lz", commit, "--", rel)
    if not record:
        return None
    info, _, path = record.partition(b"\t")
    if path != os.fsencode(rel) + b"\0":
        raise git.GitError(["ls-tree"], 1, "unexpected tree entry")
    mode, _, oid, size = info.decode("ascii").split()
    return mode, oid, size


def _committed_text(repo: Path, commit: str, rel: str, *, missing_ok: bool = False) -> str:
    entry = _tree_entry(repo, commit, rel)
    if entry is None:
        if missing_ok:
            return ""
        raise FileNotFoundError(rel)
    mode, oid, size = entry
    if mode not in ("100644", "100755"):
        raise ReadOnly("source is not a regular file")
    if not size.isdecimal():
        raise git.GitError(["ls-tree"], 1, "cannot read blob size")
    if int(size) > files.MAX_TEXT_BYTES:
        raise ReadOnly("file is too large to edit")
    data = git_bytes(repo, "cat-file", "blob", oid)
    if len(data) != int(size):
        raise git.GitError(["cat-file"], 1, "incomplete blob")
    return editable_text(rel, data)


def _numstat(root: Path, *revisions: str) -> list[git.FileChange]:
    """With -z only the two count separators are tabs. Paths are literal bytes."""
    data = git_bytes(root, "diff", "--numstat", "-z", *revisions)
    if data and not data.endswith(b"\0"):
        raise git.GitError(["diff"], 1, "incomplete numstat record")
    records = iter(data.split(b"\0"))
    changes: list[git.FileChange] = []
    try:
        for row in records:
            if not row:
                continue
            added, removed, name = row.split(b"\t", 2)
            if not name:  # Renames and copies carry two separate path records.
                next(records)
                name = next(records)
                if not name:
                    raise ValueError("missing destination")
            changes.append({
                "path": name.decode(), "binary": added == b"-",
                "added": None if added == b"-" else int(added),
                "removed": None if removed == b"-" else int(removed),
            })
    except (ValueError, StopIteration) as exc:
        raise git.GitError(["diff"], 1, "invalid numstat record") from exc
    return changes


def slug(branch: str) -> str:
    """A directory name for a branch's build outputs.

    Hashed as well as flattened, because flattening alone is not injective:
    `codex/pat` and `codex-pat` are different branches that would otherwise
    share a build directory, and one would serve the other's PDF.
    """
    safe = _UNSAFE.sub("-", branch).strip("-")[:48] or "branch"
    return f"{safe}-{hashlib.sha1(branch.encode()).hexdigest()[:8]}"


class SourceChange(git.FileChange):
    gone: bool
    editable: bool
    # Compare identity and change time across enumeration and reading, even
    # when an editor preserves the file size and modification time.
    stamp: tuple[int, ...] | None


def _live_changes(root: Path, base: str) -> list[SourceChange]:
    changes = {entry["path"]: entry for entry in _numstat(root, "--no-renames", base)}
    names = git_bytes(root, "ls-files", "--others", "--exclude-standard", "-z")
    untracked = set(names.decode().split("\0")) - changes.keys() - {""}
    for name in untracked:
        if name.split("/")[0] not in files.HIDDEN:
            changes[name] = {"path": name, "added": None, "removed": 0, "binary": False}

    out: list[SourceChange] = []
    for name, entry in sorted(changes.items()):
        try:
            with open_source(root, name) as handle:
                info = os.fstat(handle.fileno())
                if name in untracked:
                    # Count from the same pinned file whose identity we record.
                    # Let the proposal reader explain any read-only reason.
                    with contextlib.suppress(ReadOnly):
                        entry["added"] = len(_read_text(handle, name, info).splitlines())
        except FileNotFoundError:
            if name in untracked:
                raise ReviewChanged("untracked file disappeared during enumeration") from None
            out.append({**entry, "gone": True, "editable": False, "stamp": None})
        except ReadOnly:
            out.append({**entry, "added": None, "removed": None, "gone": False, "editable": False, "stamp": None})
        else:
            stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            out.append({**entry, "gone": False, "editable": not entry["binary"], "stamp": stamp})
    return out


@dataclass(frozen=True)
class Proposal:
    change: SourceChange
    text: str | None
    reason: str | None


@dataclass(frozen=True)
class Review:
    proposals: list[Proposal]
    state: str


class SourceInfo(TypedDict):
    branch: str
    kind: str
    label: str
    base: str
    made_here: bool
    uncommitted: int
    updated_at: int
    state: str


@dataclass(frozen=True)
class Source:
    """One thing you can review."""

    repo: Path
    branch: str
    label: str
    #: The commit it forked from. Every change is measured from here.
    base: str
    #: Pin enumeration, reads, checkout and the response fingerprint together.
    tip: str
    #: A checkout Galley did not make, read as it stands — work in flight and
    #: all. None when the branch has no checkout, or has one Galley made.
    live: Path | None
    #: Galley made this branch for a chat, whether or not the chat is still
    #: here. Only these are Galley's to delete; anyone else's are yours.
    made_here: bool
    #: Files changed in `live` but not committed. Always 0 without one.
    uncommitted: int
    #: When the branch tip was committed.
    updated_at: int

    @property
    def slug(self) -> str:
        return slug(self.branch)

    def verify(self, *, disposable: Path | None = None) -> None:
        """Recheck the live checkout against the branch and tip pinned at resolution.

        A queued build must check again before copying and before publication.
        A revision digest alone cannot detect switching branches at the same SHA.
        """
        if self.live is not None:
            _require_checkout(self.repo, self.live, branch=self.branch, tip=self.tip)
        elif disposable is not None:
            _require_checkout(self.repo, disposable, tip=self.tip)

    def changed(self) -> list[SourceChange]:
        """What this source holds that its base does not, file by file.

        Two fields determine what the merge pane can offer.

        `gone` — the branch deleted this file. Without it the pane reads the
        deletion as "every sentence replaced by nothing", and taking that writes
        an empty file over your paper. Galley says what happened and leaves the
        deleting to you.

        `editable` — there is text here to compare. A figure that changed is
        worth naming and cannot be reviewed as sentences.
        """
        if self.live is not None:
            self.verify()
            return _live_changes(self.live, self.base)
        out: list[SourceChange] = []
        for entry in _numstat(self.repo, f"{self.base}...{self.tip}"):
            gone = not self.has(entry["path"])
            out.append({**entry, "gone": gone, "editable": not entry["binary"] and not gone, "stamp": None})
        return out

    def has(self, rel: str) -> bool:
        """Does this source have this file at all?"""
        if self.live is not None:
            try:
                with open_source(self.live, rel):
                    return True
            except FileNotFoundError:
                return False
        return _tree_entry(self.repo, self.tip, rel) is not None

    def read(self, rel: str) -> str:
        """A listed proposal must still exist when read."""
        if self.live is not None:
            return read_source(self.live, rel)
        return _committed_text(self.repo, self.tip, rel)

    def at_base(self, rel: str) -> str:
        """The file as it was when this source forked, for telling who moved."""
        return _committed_text(self.repo, self.base, rel, missing_ok=True)

    def conflicts(self) -> list[str]:
        """Files in the middle of a merge, which are not sentences yet."""
        return git.conflicted(self.live) if self.live is not None else []

    def review(self) -> Review:
        """Hash the very strings handed to the diff, including their line endings."""
        proposals: list[Proposal] = []
        digest = hashlib.sha256()
        digest.update(json.dumps([self.base, self.tip]).encode())
        for entry in self.changed():
            rel = entry["path"]
            text = reason = None
            if entry["editable"]:
                try:
                    text = self.read(rel)
                except ReadOnly as exc:
                    reason = f"{rel} is read-only. {exc}"
            elif not entry["gone"]:
                reason = f"{rel} is read-only. Binary file or unsafe path."
            proposals.append(Proposal(entry, text, reason))
            # Opaque files have no positional decisions. Track their presence
            # and metadata without loading arbitrarily large binary contents.
            identity = hashlib.sha256(text.encode()).hexdigest() if text is not None else entry["stamp"]
            digest.update(json.dumps([rel, entry["gone"], reason, identity]).encode())
        return Review(proposals, digest.hexdigest())

    def validate_review(self, review: Review) -> None:
        """Detect replacements, additions and removals through the end of diffing."""
        if self.live is None:
            return
        if self.changed() != [p.change for p in review.proposals] or self.conflicts():
            raise ReviewChanged("proposal changed during review")

    def state(self) -> str:
        review = self.review()
        self.verify()
        return review.state

    def as_dict(self) -> SourceInfo:
        return {
            "branch": self.branch,
            "kind": "branch",
            "label": self.label,
            "base": self.base,
            "made_here": self.made_here,
            "uncommitted": self.uncommitted,
            "updated_at": self.updated_at,
            "state": self.state(),
        }


def listing(cfg: Config, history: dict[str, LegacyBranch]) -> list[Source]:
    """Every branch you could review, newest first.

    Not the branch you are on: reviewing your working copy against itself is a
    comparison with no question in it, and it would come up empty with nothing
    on screen to explain why.

    This reads and never writes. Making a checkout to answer it would mean
    listing seven branches created seven git worktrees.
    """
    repo = cfg.paths.paper_repo
    here = {cfg.paper.main_branch, git.current_branch(repo)}
    found = [
        _build(cfg, repo, entry["name"], history.get(entry["name"]), entry["ts"])
        for entry in git.local_branches(repo)
        if entry["name"] not in here
    ]
    return sorted(found, key=lambda source: source.updated_at, reverse=True)


def find(cfg: Config, history: dict[str, LegacyBranch], branch: str) -> Source:
    """One source by branch name."""
    repo = cfg.paths.paper_repo
    if not git.branch_exists(repo, branch):
        raise UnknownBranch(f"no branch {branch} to review")
    return _build(cfg, repo, branch, history.get(branch), _committed_at(repo, branch))


def built_in(cfg: Config, source: Source) -> Path:
    """Where a build of this source happens. Names it; never makes it.

    Clicking a line in a PDF has to know which tree TeX ran in, and it must not
    perform a checkout to find out.
    """
    return cfg.paths.state_dir / "checkouts" / source.slug


def _require_checkout(
    repo: Path, path: Path, *, branch: str | None = None, tip: str | None = None,
) -> None:
    """Verify both directions of registration. A locked tree can still be read."""
    refusal = git.GitError(["worktree"], 1, "unverified or locked worktree")
    if path.resolve() != path.absolute() or (path / ".git").is_symlink():
        raise refusal
    entry = next((t for t in worktree.trees(repo) if Path(t["path"]) == path), None)
    if not entry or (entry.get("locked") and (branch is None or tip is None)):
        raise refusal
    if branch is None and not entry.get("detached"):
        raise refusal
    if branch is not None and entry.get("branch") != branch:
        raise refusal
    common = Path(git.run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    owner = Path(git.run(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    admin = Path(git.run(path, "rev-parse", "--absolute-git-dir").strip())
    if git.toplevel(path).resolve() != path or owner.resolve() != common.resolve():
        raise refusal
    if tip is not None:
        if entry.get("HEAD") != tip or git.head_sha(path) != tip:
            raise refusal
        if branch is None:
            # The registration and the worktree's own HEAD must both be
            # detached, even when a different branch points at the same tip.
            if git.run(path, "rev-parse", "--abbrev-ref", "HEAD").strip() != "HEAD":
                raise refusal
        elif git.run(path, "symbolic-ref", "HEAD").strip() != f"refs/heads/{branch}":
            raise refusal
        # The primary checkout has an actual .git directory and no backlink.
        if branch is not None and admin == path / ".git" and admin == common and admin.is_dir():
            return
    if admin.resolve().parent != common.resolve() / "worktrees":
        raise refusal
    try:
        with _open_regular(admin / "gitdir") as backlink:
            pointer = os.fsdecode(backlink.read(8192).rstrip(b"\n"))
            if (admin / pointer).resolve() != path / ".git":
                raise refusal
    except (OSError, ReadOnly) as exc:
        raise refusal from exc


def _mirror_live(live: Path, checkout: Path, tip: str) -> None:
    """Carry work in flight and ignored TeX inputs through pinned file descriptors."""
    names = git_bytes(live, "diff", "--name-only", "--no-renames", "-z", tip)
    names += git_bytes(live, "ls-files", "--others", "--exclude-standard", "-z")
    paths = set(names.decode().split("\0")) - {""}
    for item in revision.input_paths(live):
        rel = item.relative_to(live).as_posix()
        if git.run(live, "check-ignore", "--", "./" + rel, check=False):
            paths.add(rel)
    for rel in sorted(paths):
        if rel.split("/")[0] in files.HIDDEN:
            continue
        item, target = live / rel, checkout / rel
        if item.parent.resolve() != item.parent:
            raise ReadOnly("source directory replaced by a link")
        with _parent(target, create=True) as parent:
            # The checkout can itself contain a symlink or a hard link. Drop
            # only this name and create the replacement exclusively.
            try:
                os.unlink(target.name, dir_fd=parent)
            except FileNotFoundError:
                pass
            if item.is_symlink():
                resolved = revision.contained_path(live, item)
                if resolved is not None:
                    destination = checkout / resolved.relative_to(live)
                    os.symlink(os.path.relpath(destination, target.parent), target.name, dir_fd=parent)
            elif item.exists():
                with open_source(live, rel) as src:
                    fd = os.open(target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=parent)
                    with os.fdopen(fd, "wb") as dest:
                        shutil.copyfileobj(src, dest)


def build_tree(cfg: Config, source: Source, *, review: bool = False) -> Path:
    """Materialize the branch in a disposable checkout for TeX."""
    source.verify()
    path = cfg.paths.state_dir / ("review-checkouts" if review else "checkouts") / source.slug
    if path.resolve() != path.absolute():
        raise ValueError("refusing to follow a link to a build checkout")
    if not (path / ".git").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        # A checkout removed from underneath us leaves a registration behind,
        # and `worktree add` then refuses a path git still believes in.
        git.run(source.repo, "worktree", "prune")
        git.run(source.repo, "worktree", "add", "--detach", str(path), source.tip)
    else:
        _require_checkout(source.repo, path)
        git.run(path, "checkout", "--detach", "--force", source.tip)
        _require_checkout(source.repo, path)
        git.run(path, "clean", "-fdx")
    if source.live is not None:
        source.verify()
        _mirror_live(source.live, path, source.tip)
        source.verify()
    return path


def delete(source: Source) -> None:
    """Delete a branch Galley made whose chat is already gone.

    A chat deleted before deleting took its branch with it left the branch
    behind, under "other branches", with nothing on the rail that could remove
    it. This is that remove. A leftover checkout of Galley's own goes first,
    because git will not delete a branch that is checked out; one somebody else
    made is theirs, and git's refusal is passed on rather than forced.
    """
    own = _checkout(source.repo, source.branch, ours=True)
    if own is not None:
        _require_checkout(source.repo, own, branch=source.branch)
        git.run(source.repo, "worktree", "remove", str(own))
    git.run(source.repo, "branch", "-D", "--", source.branch)


def _build(cfg: Config, repo: Path, branch: str, row: LegacyBranch | None, ts: int) -> Source:
    tip = git.head_sha(repo, f"refs/heads/{branch}")
    live = _checkout(repo, branch, ours=False)
    if live is not None:
        _require_checkout(repo, live, branch=branch, tip=tip)
    return Source(
        repo=repo,
        branch=branch,
        label=(row.label if row else branch),
        base=_base_of(cfg, repo, tip, row),
        tip=tip,
        live=live,
        made_here=row is not None or _checkout(repo, branch, ours=True) is not None,
        uncommitted=len(git.status(live)) if live is not None else 0,
        updated_at=ts,
    )


def _base_of(cfg: Config, repo: Path, tip: str, row: LegacyBranch | None) -> str:
    """The commit a source forked from.

    A session's base is the seed commit that carried your uncommitted work into
    its worktree. The fork point rather than the branch name, and this is the
    reason: a session carries your uncommitted work in as its first commit, so
    diffing against the main branch would report your own unsaved paragraphs as
    the agent's work.

    A branch written somewhere else has no such commit, so its honest fork point
    is where it and your main branch last agreed.
    """
    if row and row.base:
        return git.run(repo, "rev-parse", "--verify", "--end-of-options", f"{row.base}^{{commit}}").strip()
    try:
        return git.merge_base(repo, cfg.paper.main_branch, tip)
    except git.GitError as exc:
        if exc.returncode != 1:
            raise
        # Unrelated histories. The whole branch is then the change, which is
        # true and readable, rather than an error where a review should be.
        return git.run(repo, "rev-list", "--max-parents=0", tip).splitlines()[-1].strip()


def _checkout(repo: Path, branch: str, ours: bool) -> Path | None:
    """The checkout of `branch`, if the side asking for it made it.

    Galley's own live under `<repo>/.worktrees/`; that is the structural fact,
    rather than the branch's name, so a branch renamed by hand cannot change who
    owns its files.
    """
    mine = repo / ".worktrees"
    for entry in worktree.trees(repo):
        # A detached checkout has no branch line at all, and a paper repository
        # collects them — FLM has three, left by pushes to Overleaf.
        if entry.get("branch") != branch:
            continue
        path = Path(entry["path"])
        if path.is_dir() and (path.parent == mine) == ours:
            return path
    return None


def _committed_at(repo: Path, branch: str) -> int:
    entries = git.log(repo, 1, branch)
    return entries[0]["ts"] if entries else 0
