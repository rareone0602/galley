"""A thin, honest wrapper around the real `git` binary.

No GitPython, no pygit2. Git's porcelain is stable, its plumbing
(`--porcelain=v2`, `--numstat`) exists for exactly this, and shelling out means
what Galley sees is what your terminal sees.
"""

from __future__ import annotations

import subprocess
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
}


def verify_checkout(repo: Path) -> None:
    """Never let Git discover a parent checkout or use a displaced gitfile."""
    root = repo.resolve()
    meta = root / ".git"
    identity = run(repo, "rev-parse", "--show-toplevel", "--absolute-git-dir").splitlines()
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
) -> str:
    command = args[2:] if args[:1] == ("-c",) else args
    if command and command[0] in _MUTATING and command[:2] != ("worktree", "list"):
        verify_checkout(repo)
    # check-ignore accepts literal pathnames only and rejects the 'literal'
    # magic bit. Prefix a leading colon there so it cannot introduce magic.
    options = ["--literal-pathspecs"]
    if command[:1] == ("check-ignore",):
        options = []
        args = tuple("./" + arg if arg.startswith(":") else arg for arg in args)
    try:
        proc = run_child(
            ["git", *options, "-C", str(repo), *args], timeout=timeout, env_extra=env_extra,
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
    return _numstat(run(repo, "diff", "--numstat", "-z", f"{base}...{head}"))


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
    files = _numstat(run(tree, "diff", "--numstat", "-z", base))
    known = {entry["path"] for entry in files}
    for rel in run(tree, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        # A directory git has no opinion about can hold another checkout
        # entirely; `seed_working_copy` skips the same two names.
        if not rel or rel in known or rel.split("/")[0] in (".worktrees", ".galley"):
            continue
        try:
            path = (tree / rel).resolve()
            if PROJECT_INTERNAL.intersection(path.relative_to(tree.resolve()).parts):
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        if path.is_file():
            files.append({"path": rel, **_new_file(path)})
    return sorted(files, key=lambda entry: entry["path"])


def _new_file(path: Path) -> ChangeCounts:
    """A wholly new file, counted the way numstat would have counted it."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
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


def _numstat(out: str) -> list[FileChange]:
    files: list[FileChange] = []
    fields = [f for f in out.split("\0") if f]
    i = 0
    while i < len(fields):
        parts = fields[i].split("\t")
        if len(parts) < 3:
            i += 1
            continue
        added, removed, path = parts[0], parts[1], parts[2]
        if path == "":  # rename: the two paths follow as separate records
            i += 1
            path = fields[i + 1] if i + 1 < len(fields) else ""
            i += 1
        files.append(
            {
                "path": path,
                "added": None if added == "-" else int(added),
                "removed": None if removed == "-" else int(removed),
                "binary": added == "-",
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


def commit(repo: Path, message: str, paths: list[str]) -> str:
    """Stage exactly these paths and commit them. Never `git add -A`."""
    if not paths:
        raise GitError(["commit"], 1, "no paths given; galley never stages everything")
    run(repo, "add", "--", *paths)
    run(repo, "commit", "-m", message, "--", *paths)
    return head_sha(repo)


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
