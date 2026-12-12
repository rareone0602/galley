"""One git worktree per Claude session.

The worktree is disposable; the branch is the record. An agent gets its own
checkout on `claude/<slug>`, so your main working tree is never touched and two
sessions can run at once without seeing each other's edits.
"""

from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing_extensions import NotRequired, TypedDict

from . import git

BRANCH_PREFIX = "claude/"

#: The branch prefix and the commit author for each agent, so that `git log`
#: and the branch list say which agent wrote what.
AUTHORS = {
    "claude": ("claude/", "Claude (galley)"),
    "codex": ("codex/", "Codex (galley)"),
}
_SLUG_OK = re.compile(r"[^a-z0-9]+")


def slugify(text: str, limit: int = 40) -> str:
    slug = _SLUG_OK.sub("-", text.lower()).strip("-")[:limit].strip("-")
    return slug or "session"


def unique_slug(repo: Path, base: str, prefix: str = BRANCH_PREFIX) -> str:
    """A slug free as a branch under `prefix` and as a checkout directory.

    Checkouts of every agent share `.worktrees/`, so a slug taken by one agent's
    session is taken for the others as well.
    """
    slug, n = base, 2
    while git.branch_exists(repo, prefix + slug) or (repo / ".worktrees" / slug).exists():
        slug = f"{base}-{n}"
        n += 1
    return slug


@dataclass(frozen=True)
class Worktree:
    slug: str
    branch: str
    path: Path
    base_sha: str


def ensure_ignored(repo: Path) -> None:
    """Keep Galley state out of git status without editing the paper's .gitignore."""
    git.verify_checkout(repo)
    exclude = Path(git.run(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude").strip())
    current = exclude.read_text() if exclude.exists() else ""
    patterns = (".worktrees/", ".galley/")
    missing = [pattern for pattern in patterns if pattern not in current.splitlines()]
    if missing:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        suffix = "\n" if current and not current.endswith("\n") else ""
        exclude.write_text(current + suffix + "# Galley local state\n" + "\n".join(missing) + "\n")


def create(
    repo: Path, slug: str, base: str, seed: bool = True, provider: str = "claude"
) -> Worktree:
    """Add `.worktrees/<slug>` on a new branch `<agent>/<slug>` off `base`.

    `seed` copies your *uncommitted* work into the new checkout and commits it
    first. Without it the agent forks from the last commit, so a sentence you
    typed a minute ago simply is not in the file it opens — and worse, the merge
    pane would then read your own unsaved paragraph as a change Claude wants to
    make. `base_sha` is the fork point either way, which is what the diff is
    taken against.
    """
    ensure_ignored(repo)
    prefix, author = AUTHORS[provider]
    slug = unique_slug(repo, slugify(slug), prefix)
    branch = prefix + slug
    path = repo / ".worktrees" / slug
    if path.resolve() != path.absolute() or path.exists():
        raise FileExistsError(f"{path} already exists")

    git.run(repo, "worktree", "add", str(path), "-b", branch, base)
    # A commit by the agent must be legible as one in `git log`.
    git.run(path, "config", "user.name", author)
    git.run(path, "config", "user.email", "galley@localhost")

    base_sha = git.head_sha(repo, base)
    if seed:
        base_sha = seed_working_copy(repo, path) or base_sha
    return Worktree(slug=slug, branch=branch, path=path, base_sha=base_sha)


def mirror(repo: Path, tree: Path) -> int:
    """Copy one checkout's uncommitted state onto another, and say how much.

    Untracked files come too: a new section you have not committed yet is part
    of the paper as far as you are concerned. A file that is uncommitted
    *because it was deleted* is deleted in the copy, which is why this cannot be
    a plain directory copy.

    One owner for "carry work in flight from one tree to another". A session
    starts this way, and so does a build of a branch whose own checkout Galley
    is not allowed to write into.
    """
    changed = git.run(repo, "diff", "--name-only", "--no-renames", "-z", "HEAD").split("\0")
    untracked = git.run(repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    carried = 0
    for rel in sorted(set(changed + untracked) - {""}):
        if rel.split("/")[0] in (".worktrees", ".galley"):
            continue
        source, target = repo / rel, tree / rel
        if not target.parent.resolve().is_relative_to(tree.resolve()):
            raise ValueError(f"{rel} is outside the build checkout")
        if source.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            target.symlink_to(source.readlink())
            carried += 1
        elif source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                target.unlink()
            shutil.copyfile(source, target)
            carried += 1
        elif target.exists() or target.is_symlink():
            target.unlink()
            carried += 1
    return carried


def seed_working_copy(repo: Path, tree: Path) -> str | None:
    """Mirror the main worktree's uncommitted state into `tree` and commit it.

    Returns the sha of the seed commit, or None if there was nothing to carry
    over.
    """
    carried = mirror(repo, tree)
    if not carried or git.is_clean(tree):
        return None
    git.run(tree, "add", "-A")
    stamp = time.strftime("%Y-%m-%d %H:%M")
    git.run(
        tree,
        "commit",
        "-m",
        f"Galley: your working copy at {stamp}\n\n"
        f"{carried} uncommitted file(s) carried in so the agent sees the paper "
        "as you do. This commit is the diff base; it is never pushed.",
    )
    return git.head_sha(tree)


class Checkout(TypedDict):
    path: str
    branch: NotRequired[str]
    HEAD: NotRequired[str]
    detached: NotRequired[str | bool]
    bare: NotRequired[str | bool]
    locked: NotRequired[str | bool]


def trees(repo: Path) -> list[Checkout]:
    """Every checkout of this repository, whoever made it.

    A checkout on a detached HEAD has no `branch` key at all — `git worktree
    list` simply does not print one. Anything reading this has to ask rather
    than assume, because a paper repository collects them: three of FLM's
    checkouts are detached scratch trees from pushes to Overleaf.
    """
    out = git.run(repo, "worktree", "list", "--porcelain")
    found: list[Checkout] = []
    current: Checkout | None = None
    for line in out.splitlines():
        if not line:
            if current:
                found.append(current)
                current = None
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current = {"path": value}
        elif current is not None and key == "branch":
            current["branch"] = value.removeprefix("refs/heads/")
        elif current is not None:
            if key == "HEAD":
                current["HEAD"] = value
            elif key == "detached":
                current["detached"] = value or True
            elif key == "bare":
                current["bare"] = value or True
            elif key == "locked":
                current["locked"] = value or True
    if current:
        found.append(current)
    return found


def listing(repo: Path) -> list[Checkout]:
    """The checkouts Galley made for its own sessions.

    Identified by where they live rather than by branch name, which is the same
    rule `source` uses for who owns a checkout.
    """
    mine = (repo / ".worktrees").resolve()
    return [t for t in trees(repo) if Path(t["path"]).resolve().parent == mine]


def remove(repo: Path, slug: str, keep_branch: bool = True, branch: str | None = None) -> None:
    """Drop the checkout. The branch stays as provenance unless asked otherwise."""
    path = repo / ".worktrees" / slug
    if slug in ("", ".", "..") or "/" in slug or path.resolve() != path.absolute():
        raise git.GitError(["worktree", "remove"], 1, "invalid worktree path")
    entry = next((t for t in trees(repo) if Path(t["path"]) == path.absolute()), None)
    if entry is None or entry.get("locked"):
        raise git.GitError(["worktree", "remove"], 1, f"{path} is locked or unregistered")
    expected = branch or BRANCH_PREFIX + slug
    if not keep_branch and entry.get("branch") != expected:
        raise git.GitError(["worktree", "remove"], 1, f"{path} is not on {expected}")
    git.verify_checkout(path)
    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if git.run(repo, *common) != git.run(path, *common):
        raise git.GitError(["worktree", "remove"], 1, f"{path} belongs to another repository")
    if git.run(path, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise git.GitError(["worktree", "remove"], 1, f"{path} has uncommitted changes")
    # Git performs its own final dirtiness and lock checks. Never bypass them.
    git.run(repo, "worktree", "remove", str(path.absolute()))
    if not keep_branch:
        git.run(repo, "branch", "-D", "--", expected)
