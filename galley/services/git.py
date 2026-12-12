"""A thin, honest wrapper around the real `git` binary.

No GitPython, no pygit2. Git's porcelain is stable, its plumbing
(`--porcelain=v2`, `--numstat`) exists for exactly this, and shelling out means
what Galley sees is what your terminal sees.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from ..config import PROJECT_INTERNAL, project_relative, run_child


class FileChange(TypedDict):
    path: str
    added: int | None
    removed: int | None
    binary: bool


class ChangeCounts(TypedDict):
    added: int | None
    removed: int | None
    binary: bool


class BranchTip(TypedDict):
    name: str
    ts: int


class CommitEntry(TypedDict):
    sha: str
    author: str
    ts: int
    subject: str


class GitError(RuntimeError):
    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {stderr.strip()}")
        self.args_ = args
        self.returncode = returncode
        self.stderr = stderr


class GitReadError(GitError):
    """A revision or blob could not be read. Its contents are unknown."""


@dataclass(frozen=True)
class FileStatus:
    path: str
    index: str
    worktree: str

    @property
    def staged(self) -> bool:
        return self.index not in (".", "?")

    @property
    def untracked(self) -> bool:
        return self.index == "?"


_MUTATING = {
    "add", "branch", "checkout", "clean", "commit", "config", "fetch", "merge", "mv",
    "pull", "push", "rebase", "reset", "restore", "rm", "switch", "update-ref", "worktree",
    "hash-object", "read-tree", "update-index", "write-tree", "commit-tree", "hook",
}


def verify_checkout(repo: Path, *options: str) -> None:
    """Never let Git discover a parent checkout or use a displaced gitfile."""
    root = repo.resolve()
    meta = root / ".git"
    identity = run(repo, *options, "rev-parse", "--show-toplevel", "--absolute-git-dir").splitlines()
    if len(identity) == 2 and Path(identity[0]) == root and not meta.is_symlink() and repo.absolute() == root:
        gitdir = Path(identity[1])
        if meta.is_dir() and gitdir == meta:
            return
        # A linked worktree's administrative directory points back to its
        # .git file. Checking only --show-toplevel misses a copied gitfile.
        back = gitdir / "gitdir"
        if meta.is_file() and back.is_file() and Path(back.read_text().rstrip("\n")).resolve() == meta:
            return
    raise GitError(["rev-parse"], 1, f"{repo} is not the expected Git worktree")


def run(
    repo: Path,
    *args: str,
    check: bool = True,
    timeout: float = 120,
    env_extra: dict[str, str] | None = None,
    stdin: int | None = None,
    git_index: Path | None = None,
) -> str:
    # Git accepts repeated global switches, with either separate operands or
    # attached values. Verify the effective checkout, including any -C option.
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in {
            "-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env",
            "--super-prefix", "--shallow-file", "--attr-source",
        } else 1
    command = args[i:]
    if command and command[0] in _MUTATING and command[:2] != ("worktree", "list"):
        verify_checkout(repo, *args[:i])
    # check-ignore accepts literal pathnames only and rejects the 'literal'
    # magic bit. Prefix a leading colon there so it cannot introduce magic.
    options = ["--literal-pathspecs"]
    if command[:1] == ("check-ignore",):
        options = []
        args = tuple("./" + arg if arg.startswith(":") else arg for arg in args)
    try:
        proc = run_child(
            ["git", *options, "-C", str(repo), *args], timeout=timeout, env_extra=env_extra,
            stdin=stdin, git_index=git_index,
        )
    except subprocess.TimeoutExpired as exc:
        # A remote that accepts the connection and then says nothing hangs here
        # for the full timeout. Every caller already handles GitError; letting
        # this one escape as itself turns a slow network into a 500.
        raise GitError(list(args), -1, f"gave up after {timeout:g}s with no answer") from exc
    if check and proc.returncode != 0:
        raise GitError(list(args), proc.returncode, proc.stderr)
    return proc.stdout


def head_sha(repo: Path, rev: str = "HEAD") -> str:
    return run(repo, "rev-parse", rev).strip()


def current_branch(repo: Path) -> str:
    # `symbolic-ref` also answers in a repository with no commits yet, where
    # `rev-parse HEAD` fails; `rev-parse` covers a detached HEAD.
    named = run(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).strip()
    return named or run(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()


def has_commits(repo: Path) -> bool:
    """False in a repository made with `git init` and never committed to."""
    return bool(run(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip())


def toplevel(repo: Path) -> Path:
    return Path(run(repo, "rev-parse", "--show-toplevel").strip())


def is_clean(repo: Path) -> bool:
    return not run(repo, "status", "--porcelain").strip()


def status(repo: Path) -> list[FileStatus]:
    """Working-tree status, parsed from `--porcelain=v2` rather than guessed."""
    out = run(repo, "status", "--porcelain=v2", "-z", "--untracked-files=all")
    entries: list[FileStatus] = []
    fields = out.split("\0")
    i = 0
    while i < len(fields):
        rec = fields[i]
        i += 1
        if not rec:
            continue
        head = rec[0]
        if head == "1":
            parts = rec.split(" ", 8)
            entries.append(FileStatus(parts[8], parts[1][0], parts[1][1]))
        elif head == "2":
            parts = rec.split(" ", 9)
            entries.append(FileStatus(parts[9], parts[1][0], parts[1][1]))
            i += 1  # rename/copy records are followed by the original path
        elif head == "?":
            entries.append(FileStatus(rec[2:], "?", "?"))
        elif head == "u":
            parts = rec.split(" ", 10)
            entries.append(FileStatus(parts[10], "U", "U"))
    return entries


def conflicted(repo: Path) -> list[str]:
    out = run(repo, "diff", "--name-only", "--diff-filter=U")
    return [line for line in out.splitlines() if line]


def changed_files(repo: Path, base: str, head: str) -> list[FileChange]:
    """Files that differ between two revisions, with insert/delete counts."""
    from .source import git_bytes

    return _numstat(git_bytes(repo, "diff", "--numstat", "-z", f"{base}...{head}"))


def changed_against(tree: Path, base: str) -> list[FileChange]:
    """What a checkout holds that `base` does not — committed or not.

    One question with three kinds of answer folded together: commits on the
    branch, edits nobody has committed yet, and files git has never been told
    about. An agent working somewhere else leaves all three, and a review that
    saw only the first would be a review of what it had finished rather than of
    what it has done.

    Untracked files are asked about separately on purpose. `git add -N` would
    make a single `git diff` report them, and it writes to an index that this
    checkout's owner is using. Galley does not write to a checkout it does not
    own, and that includes the index.
    """
    from .source import git_bytes, open_source

    files = _numstat(git_bytes(tree, "diff", "--numstat", "-z", base))
    known = {entry["path"] for entry in files}
    for name in git_bytes(tree, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
        rel = os.fsdecode(name)
        # A directory git has no opinion about can hold another checkout
        # entirely; `seed_working_copy` skips the same two names.
        if not rel or rel in known or rel.split("/")[0] in (".worktrees", ".galley"):
            continue
        try:
            with open_source(tree, rel) as handle:
                files.append({"path": rel, **_new_file(handle.read())})
        except (OSError, RuntimeError, ValueError):
            continue
    return sorted(files, key=lambda entry: entry["path"])


def _new_file(data: bytes) -> ChangeCounts:
    """A wholly new file, counted the way numstat would have counted it."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        # numstat's own word for "I will not count this one".
        return {"added": None, "removed": None, "binary": True}
    return {"added": len(text.splitlines()), "removed": 0, "binary": False}


def local_branches(repo: Path) -> list[BranchTip]:
    """Every branch in this clone, with when its tip was committed.

    Separated by a space, which is safe because git refuses a branch name with
    one in it — and unlike `git log`, `for-each-ref` copies `%x1f` through as
    those four characters rather than as a byte.
    """
    out = run(repo, "for-each-ref", "--format=%(refname:short) %(committerdate:unix)", "refs/heads/")
    entries: list[BranchTip] = []
    for line in out.splitlines():
        name, _, when = line.rpartition(" ")
        if name:
            entries.append({"name": name, "ts": int(when or 0)})
    return entries


def _numstat(out: bytes) -> list[FileChange]:
    files: list[FileChange] = []
    fields = [f for f in out.split(b"\0") if f]
    i = 0
    while i < len(fields):
        parts = fields[i].split(b"\t", 2)
        if len(parts) < 3:
            i += 1
            continue
        added, removed, path = parts[0], parts[1], parts[2]
        if path == b"":  # rename: the two paths follow as separate records
            i += 1
            path = fields[i + 1] if i + 1 < len(fields) else b""
            i += 1
        files.append(
            {
                "path": os.fsdecode(path),
                "added": None if added == b"-" else int(added),
                "removed": None if removed == b"-" else int(removed),
                "binary": added == b"-",
            }
        )
        i += 1
    return files


def show(repo: Path, rev: str, path: str) -> str:
    """Only an empty, successful tree lookup confirms absence.

    Read the exact blob identified by that lookup, even if a branch moves.
    """
    try:
        project_relative(path)
        entry = run(repo, "ls-tree", "-z", "--end-of-options", rev, "--", path)
        if not entry:
            return ""
        info, _, name = entry.partition("\t")
        _, kind, oid = info.split()
        if name != path + "\0" or kind != "blob":
            raise ValueError("expected one file")
        return run(repo, "cat-file", "blob", oid)
    except GitError as exc:
        raise GitReadError(exc.args_, exc.returncode, exc.stderr) from exc
    except (OSError, ValueError) as exc:
        raise GitReadError(["show", f"{rev}:{path}"], -1, str(exc)) from exc


def merge_base(repo: Path, a: str, b: str) -> str:
    return run(repo, "merge-base", a, b).strip()


def branch_exists(repo: Path, name: str) -> bool:
    return bool(run(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}", check=False).strip())


def _stage_paths(repo: Path, paths: list[str]) -> dict[str, int | None]:
    """Reject recursive pathspecs in the working copy, index and HEAD."""
    from .source import git_bytes

    selected = set(paths)
    modes: dict[str, int | None] = {}
    for rel in selected:
        project_relative(rel)
        path = repo / rel
        if PROJECT_INTERNAL.intersection(Path(rel).parts) or path.parent.resolve() != path.parent.absolute():
            raise ValueError("invalid project file")
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            modes[rel] = None
        else:
            if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                raise ValueError("select individual files, not directories")
            modes[rel] = mode

    def matches(*args: str) -> set[str]:
        rows = git_bytes(repo, "--literal-pathspecs", *args, "--", *paths)
        return {os.fsdecode(row) for row in rows.split(b"\0") if row}

    indexed = matches("ls-files", "-z")
    committed: set[str] = matches("ls-tree", "-r", "-z", "--name-only", "HEAD") if has_commits(repo) else set()
    missing = {rel for rel, mode in modes.items() if mode is None}
    if (indexed | committed) - selected or missing - (indexed | committed):
        raise ValueError("select exact file paths or tracked deletions")
    added = selected - indexed - committed
    if added and added - matches("ls-files", "-z", "--others", "--exclude-standard"):
        raise ValueError("cannot stage an ignored file")
    return modes


def _cache_entry(repo: Path, rel: str, mode: int) -> str:
    """Hash one pinned file, or the link text itself, never a directory."""
    from .files import open_regular, pinned_parent

    path = repo / rel
    if stat.S_ISLNK(mode):
        with pinned_parent(path) as parent, tempfile.TemporaryFile() as link:
            link.write(os.fsencode(os.readlink(path.name, dir_fd=parent)))
            link.seek(0)
            oid = run(repo, "hash-object", "-w", "--stdin", stdin=link.fileno())
        kind = "120000"
    else:
        with open_regular(path) as handle:
            kind = "100755" if os.fstat(handle.fileno()).st_mode & stat.S_IXUSR else "100644"
            oid = run(repo, "hash-object", "-w", f"--path={rel}", "--stdin", stdin=handle.fileno())
    return f"{kind},{oid.strip()},{rel}"


def _head_ref(repo: Path) -> str:
    try:
        return run(repo, "symbolic-ref", "--quiet", "HEAD").strip()
    except GitError as exc:
        if exc.returncode != 1:
            raise
        return "HEAD"  # detached


def _check_commit_state(repo: Path, admin: Path) -> None:
    from .source import git_bytes

    if (any((admin / ref).exists() for ref in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"))
            or git_bytes(repo, "ls-files", "-u", "-z")):
        raise ValueError("finish the current Git operation before committing selected files")


def _publish_commit(
    repo: Path, admin: Path, scratch: Path, update: list[str], ref: str, head: str | None, oid: str,
) -> None:
    """Prepare the author's index under Git's lock, installing it only after CAS."""
    from .files import open_regular, pinned_parent

    # Start from the current index, including unrelated partial staging. Hold
    # its normal lock across the ref update so checkout/add cannot interleave.
    index = admin / "index"
    pending = scratch / "pending"
    with pinned_parent(index) as parent:
        lock = os.open("index.lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666, dir_fd=parent)
        try:
            with os.fdopen(lock, "wb") as output:
                _check_commit_state(repo, admin)
                if index.exists():
                    with open_regular(index) as original, pending.open("xb") as copy:
                        shutil.copyfileobj(original, copy)
                run(repo, *update, git_index=pending)
                with pending.open("rb") as ready:
                    shutil.copyfileobj(ready, output)
            if _head_ref(repo) != ref:
                raise ValueError("HEAD changed during staging. Refresh and try again.")
            try:
                run(repo, "update-ref", "--no-deref", ref, oid, head or "0" * len(oid))
            except GitError as exc:
                if run(repo, "rev-parse", "--verify", "--quiet", ref, check=False).strip() != (head or ""):
                    raise ValueError("HEAD changed during staging. Refresh and try again.") from exc
                raise
            os.replace("index.lock", "index", src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            os.unlink("index.lock", dir_fd=parent)
            raise


def _selected_tree(repo: Path, index: Path, head: str | None, paths: list[str]) -> tuple[str, list[str]]:
    """Validate the hook's index and mirror only its exact entries on publication."""
    from .source import git_bytes

    tree = run(repo, "write-tree", git_index=index).strip()
    rows = (
        git_bytes(repo, "diff-tree", "-r", "--no-renames", "--name-only", "-z", head, tree)
        if head else git_bytes(repo, "ls-tree", "-r", "--name-only", "-z", tree)
    )
    removed = set(paths)
    if {os.fsdecode(row) for row in rows.split(b"\0") if row} != removed:
        raise ValueError("staged changes do not match the selected files")
    update = ["update-index", "--add"]
    for row in git_bytes(repo, "--literal-pathspecs", "ls-tree", "-z", tree, "--", *paths).split(b"\0"):
        if not row:
            continue
        info, _, name = row.partition(b"\t")
        mode, kind, oid = info.decode("ascii").split()
        rel = os.fsdecode(name)
        if kind != "blob" or rel not in removed:
            raise ValueError("staged entries do not match the selected files")
        removed.remove(rel)
        update.extend(("--cacheinfo", f"{mode},{oid},{rel}"))
    if removed:
        update.extend(("--force-remove", "--", *removed))
    return tree, update


def commit(repo: Path, message: str, paths: list[str]) -> str:
    """Commit a private index so Git never re-reads a recursive pathspec."""
    from .files import open_regular

    if not paths:
        raise GitError(["commit"], 1, "no paths given; galley never stages everything")
    try:
        verify_checkout(repo)
        # A private index must never hide conflicts or finalize an in-progress
        # merge with just the selected files. The old partial commit refused it.
        admin = Path(run(repo, "rev-parse", "--absolute-git-dir").rstrip("\n"))
        _check_commit_state(repo, admin)
        ref = _head_ref(repo)
        head = run(repo, "rev-parse", "--verify", "--quiet", ref, check=False).strip() or None
        selected = _stage_paths(repo, paths)
        update = ["update-index", "--add"]
        removed: list[str] = []
        for rel, mode in selected.items():
            if mode is None:
                removed.append(rel)
            else:
                update.extend(("--cacheinfo", _cache_entry(repo, rel, mode)))
        if removed:
            update.extend(("--force-remove", "--", *removed))

        with tempfile.TemporaryDirectory() as scratch:
            index = Path(scratch) / "index"
            run(repo, "read-tree", head or "--empty", git_index=index)
            run(repo, *update, git_index=index)
            run(repo, "hook", "run", "--ignore-missing", "pre-commit", git_index=index)
            tree, update = _selected_tree(repo, index, head, list(selected))
            msg = index.with_name("COMMIT_EDITMSG")
            with msg.open("x", encoding="utf-8") as output:
                output.write(message.rstrip("\n") + "\n")
            run(repo, "hook", "run", "--ignore-missing", "commit-msg", "--", str(msg), git_index=index)
            if run(repo, "write-tree", git_index=index).strip() != tree:
                raise ValueError("commit-msg changed the validated index")
            parent = ["-p", head] if head else []
            with open_regular(msg) as handle:
                content = handle.read()
                if not content.strip() or b"\0" in content:
                    raise ValueError("empty or invalid commit message")
                handle.seek(0)
                oid = run(repo, "commit-tree", tree, *parent, "-F", "-", stdin=handle.fileno()).strip()
            _publish_commit(repo, admin, Path(scratch), update, ref, head, oid)
        return oid
    except GitError:
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        raise GitError(["commit"], 1, str(exc)) from exc


def log(repo: Path, limit: int = 20, rev: str = "HEAD") -> list[CommitEntry]:
    out = run(
        repo, "log", f"-{limit}", "--format=%H%x1f%an%x1f%at%x1f%s", rev, check=False
    )
    entries: list[CommitEntry] = []
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 4:
            entries.append(
                {"sha": parts[0], "author": parts[1], "ts": int(parts[2]), "subject": parts[3]}
            )
    return entries
