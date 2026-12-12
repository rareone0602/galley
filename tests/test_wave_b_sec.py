"""Regression tests for checkout, build, subprocess and browser boundaries."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from galley import config as settings, hub, loopback
from galley.__main__ import _stop_hub
from galley.app import create_app
from galley.services import files, git, latex, project, worktree


@pytest.mark.parametrize("options", [
    ("--literal-pathspecs",), ("-c", "color.ui=false", "--literal-pathspecs", "-C", "."),
    ("--no-pager", "--namespace=testing", "-c", "color.ui=false", "--literal-pathspecs"),
])
def test_global_options_cannot_skip_checkout_verification(paper_repo, options):
    nested = paper_repo / "nested"
    nested.mkdir()
    (nested / "note").write_text("private")
    with pytest.raises(git.GitError, match="expected Git worktree"):
        git.run(nested, *options, "add", "--", "note")
    assert not git.run(paper_repo, "diff", "--cached", "--name-only")


def test_git_verifies_effective_checkout_after_global_C(paper_repo, code_mirror):
    (code_mirror / "note").write_text("private")
    with pytest.raises(git.GitError, match="expected Git worktree"):
        git.run(paper_repo, "-C", str(code_mirror), "add", "--", "note")
    assert not git.run(code_mirror, "diff", "--cached", "--name-only")


@pytest.mark.parametrize("rel", [".", "./main.tex", "main.tex/", "other/../main.tex", "other//new",
                                 "/main.tex", "main.tex", "other", "absent"])
def test_commit_rejects_non_files_before_staging_any_selection(client, paper_repo, rel):
    (paper_repo / "main.tex").unlink()
    for directory in ("other", "main.tex"):
        (paper_repo / directory).mkdir()
        (paper_repo / directory / "new").write_text("private")
    (paper_repo / "valid").write_text("yes")
    head = git.head_sha(paper_repo)
    res = client.post("/api/git/commit", json={"message": "explicit", "paths": ["valid", rel]})
    assert res.status_code == 400
    assert git.head_sha(paper_repo) == head
    assert not git.run(paper_repo, "diff", "--cached", "--name-only")


def test_missing_index_prefix_cannot_select_deletions(paper_repo):
    (paper_repo / "sub").mkdir()
    (paper_repo / "sub/doc").write_text("keep")
    git.commit(paper_repo, "doc", ["sub/doc"])
    shutil.rmtree(paper_repo / "sub")
    with pytest.raises(git.GitError):
        git.commit(paper_repo, "delete", ["sub"])
    assert not git.run(paper_repo, "diff", "--cached", "--name-only")


@pytest.mark.parametrize("staged", [False, True])
def test_commit_allows_an_exact_tracked_deletion(client, paper_repo, staged):
    (paper_repo / "main.tex").unlink()
    if staged:
        git.run(paper_repo, "add", "--", "main.tex")
    res = client.post("/api/git/commit", json={"message": "deleted", "paths": ["main.tex"]})
    assert res.status_code == 200, res.text
    assert git.show(paper_repo, "HEAD", "main.tex") == ""


@pytest.mark.parametrize("when", ["validated", "hashed", "staged"])
def test_staging_a_replaced_file_never_enters_its_directory(paper_repo, monkeypatch, when):
    selected = paper_repo / "main.tex"
    selected.write_text("selected")
    (paper_repo / "other").write_text("already staged")
    git.run(paper_repo, "add", "other")
    original = git.head_sha(paper_repo)
    validate, run = git._stage_paths, git.run

    def swap():
        selected.unlink()
        selected.mkdir()
        (selected / "private").write_text("unselected")

    def after_validation(*args):
        result = validate(*args)
        if when == "validated":
            swap()
        return result

    def race(repo, *args, **kwargs):
        if when == "staged" and args[0] == "commit-tree":
            swap()
        result = run(repo, *args, **kwargs)
        if when == "hashed" and args[0] == "hash-object":
            swap()
        return result

    monkeypatch.setattr(git, "_stage_paths", after_validation)
    monkeypatch.setattr(git, "run", race)
    if when == "validated":
        with pytest.raises(git.GitError):
            git.commit(paper_repo, "selected", ["main.tex"])
        assert git.head_sha(paper_repo) == original
    else:
        git.commit(paper_repo, "selected", ["main.tex"])
        assert git.show(paper_repo, "HEAD", "main.tex") == "selected"
    assert (selected / "private").is_file()
    assert git.run(paper_repo, "ls-tree", "-r", "--name-only", "HEAD") == "main.tex\n"
    assert git.run(paper_repo, "diff", "--cached", "--name-only") == "other\n"


def test_commit_verifies_private_index_before_touching_real_index(paper_repo, monkeypatch):
    (paper_repo / "main.tex").write_text("changed")
    head = git.head_sha(paper_repo)
    run = git.run

    def inject(repo, *args, **kwargs):
        if args[0] == "write-tree":
            oid = run(repo, "rev-parse", "HEAD:main.tex").strip()
            run(repo, "update-index", "--add", "--cacheinfo", f"100644,{oid},other", **kwargs)
        return run(repo, *args, **kwargs)

    monkeypatch.setattr(git, "run", inject)
    with pytest.raises(git.GitError, match="do not match"):
        git.commit(paper_repo, "one", ["main.tex"])
    assert git.head_sha(paper_repo) == head and not git.run(paper_repo, "diff", "--cached")


@pytest.mark.parametrize("case", ["pre-commit", "commit-msg", "extra-path", "rewrite", "empty-message"])
def test_selected_commit_enforces_hooks_on_private_index(paper_repo, git_helper, case):
    hooks = paper_repo / "hooks"
    hooks.mkdir()
    git_helper(paper_repo, "config", "core.hooksPath", "hooks")
    (paper_repo / "notes").write_text("already staged")
    git_helper(paper_repo, "add", "notes")
    (paper_repo / "notes").write_text("private")
    (paper_repo / "main.tex").write_text("selected")
    head = git.head_sha(paper_repo)
    index = paper_repo / ".git/index"
    before = index.read_bytes()
    for name in ("pre-commit", "commit-msg"):
        script = [
            "#!/bin/sh", "set -eu", 'test -n "$GIT_INDEX_FILE"',
            'test "$(git diff --cached --name-only)" = main.tex', f"echo {name} >> hooks/log",
        ]
        if name == case:
            script.append("exit 1")
        elif name == "pre-commit" and case == "extra-path":
            script.append("git add notes")
        elif name == "pre-commit" and case == "rewrite":
            script.extend(["echo formatted > main.tex", "git add main.tex"])
        elif name == "commit-msg":
            script.append(': > "$1"' if case == "empty-message" else 'echo rewritten > "$1"')
        hook = hooks / name
        hook.write_text("\n".join(script) + "\n")
        hook.chmod(0o755)
    if case == "rewrite":
        oid = git.commit(paper_repo, "mine", ["main.tex"])
        assert git.head_sha(paper_repo) == oid and git.head_sha(paper_repo, "HEAD^") == head
        assert git_helper(paper_repo, "log", "-1", "--format=%s").strip() == "rewritten"
        assert git.show(paper_repo, oid, "main.tex") == "formatted\n"
        assert git_helper(paper_repo, "diff", "--cached", "--name-only") == "notes\n"
        assert git_helper(paper_repo, "show", ":notes") == "already staged"
    else:
        with pytest.raises(git.GitError):
            git.commit(paper_repo, "mine", ["main.tex"])
        assert git.head_sha(paper_repo) == head and index.read_bytes() == before
        assert not (paper_repo / ".git/index.lock").exists()
    expected = ["pre-commit"] if case in ("pre-commit", "extra-path") else ["pre-commit", "commit-msg"]
    assert (hooks / "log").read_text().splitlines() == expected


def test_passing_hook_cannot_bypass_ref_compare_and_swap(paper_repo, git_helper):
    head = git.head_sha(paper_repo)
    other = git_helper(paper_repo, "commit-tree", "HEAD^{tree}", "-p", head, "-m", "another writer").strip()
    hook = paper_repo / ".git/hooks/commit-msg"
    hook.write_text(f"#!/bin/sh\ngit update-ref HEAD {other} {head}\n")
    hook.chmod(0o755)
    index = paper_repo / ".git/index"
    before = index.read_bytes()
    (paper_repo / "main.tex").write_text("selected")
    with pytest.raises(git.GitError, match="HEAD changed"):
        git.commit(paper_repo, "mine", ["main.tex"])
    assert git.head_sha(paper_repo) == other and index.read_bytes() == before


@pytest.mark.parametrize("overlap", [False, True])
def test_selected_commit_loses_ref_race_without_touching_index_or_files(
    paper_repo, git_helper, monkeypatch, overlap,
):
    # Two siblings from the same parent. A separate writer can publish via
    # update-ref even while another process holds this checkout's index lock.
    base = git.head_sha(paper_repo)
    git_helper(paper_repo, "checkout", "-qb", "sibling")
    other = "main.tex" if overlap else "unrelated.tex"
    (paper_repo / other).write_text("other commit")
    git_helper(paper_repo, "add", other)
    git_helper(paper_repo, "commit", "-qm", "other author")
    sibling = git.head_sha(paper_repo)
    git_helper(paper_repo, "checkout", "-q", "main")
    (paper_repo / "main.tex").write_text("selected work")
    (paper_repo / "notes").write_text("staged")
    git_helper(paper_repo, "add", "notes")
    (paper_repo / "notes").write_text("unstaged")
    index = paper_repo / ".git/index"
    before = index.read_bytes()
    run = git.run
    advanced = False

    def race(repo, *args, **kwargs):
        nonlocal advanced
        if args[0] in ("commit", "update-ref"):
            assert not advanced
            git_helper(repo, "update-ref", "refs/heads/main", sibling, base)
            advanced = True
        return run(repo, *args, **kwargs)

    monkeypatch.setattr(git, "run", race)
    with pytest.raises(git.GitError, match="HEAD changed"):
        git.commit(paper_repo, "mine", ["main.tex"])
    assert advanced and git.head_sha(paper_repo) == sibling
    assert git.show(paper_repo, "HEAD", other) == "other commit"
    assert index.read_bytes() == before and not index.with_suffix(".lock").exists()
    assert (paper_repo / "main.tex").read_text() == "selected work"
    assert (paper_repo / "notes").read_text() == "unstaged"
    assert not (paper_repo / "unrelated.tex").exists()


def test_real_external_commit_after_tree_validation_keeps_its_index(paper_repo, git_helper, monkeypatch):
    (paper_repo / "main.tex").write_text("my selection")
    (paper_repo / "topic.tex").write_text("other writer")
    git_helper(paper_repo, "add", "topic.tex")
    run = git.run
    writer = {}

    def race(repo, *args, **kwargs):
        if args[0] in ("commit-tree", "commit"):
            git_helper(repo, "commit", "-qm", "external", "--", "topic.tex")
            writer["index"] = (repo / ".git/index").read_bytes()
            writer["head"] = git_helper(repo, "rev-parse", "HEAD").strip()
        return run(repo, *args, **kwargs)

    monkeypatch.setattr(git, "run", race)
    with pytest.raises(git.GitError, match="HEAD changed"):
        git.commit(paper_repo, "mine", ["main.tex"])
    assert git.head_sha(paper_repo) == writer["head"]
    assert (paper_repo / ".git/index").read_bytes() == writer["index"]
    assert git_helper(paper_repo, "status", "--porcelain") == " M main.tex\n"
    assert git.show(paper_repo, "HEAD", "topic.tex") == "other writer"


@pytest.mark.parametrize("state", ["branch", "detached", "unborn"])
def test_selected_commit_syncs_only_committed_entries(paper_repo, git_helper, state):
    if state == "unborn":
        git_helper(paper_repo, "checkout", "--orphan", "new")
    elif state == "detached":
        git_helper(paper_repo, "checkout", "--detach")
    parent = git.head_sha(paper_repo) if state != "unborn" else None
    (paper_repo / "notes").write_text("staged")
    (paper_repo / "main.tex").write_text("earlier draft")
    git_helper(paper_repo, "add", "notes", "main.tex")
    (paper_repo / "notes").write_text("unstaged")
    (paper_repo / "main.tex").write_text("selected")
    result = git.commit(paper_repo, "mine", ["main.tex"])
    assert git.head_sha(paper_repo) == result
    assert git_helper(paper_repo, "log", "-1", "--format=%P").strip() == (parent or "")
    assert git_helper(paper_repo, "status", "--porcelain") == "AM notes\n"
    assert git_helper(paper_repo, "show", ":notes") == "staged"
    assert git.show(paper_repo, result, "main.tex") == "selected"
    assert not git.show(paper_repo, result, "notes")


def test_exact_index_handles_modes_links_ignored_files_and_deletions(paper_repo):
    (paper_repo / ".gitignore").write_text("ignored\n")
    (paper_repo / "ignored").write_text("private")
    with pytest.raises(git.GitError, match="ignored"):
        git.commit(paper_repo, "ignored", ["ignored"])
    script = paper_repo / "-run,me"
    script.write_bytes(b"\xff\x00")
    script.chmod(0o755)
    (paper_repo / "link").symlink_to(script.name)
    (paper_repo / "main.tex").unlink()
    git.commit(paper_repo, "mixed", ["main.tex", script.name, "link"])
    tree = git.run(paper_repo, "ls-tree", "HEAD")
    assert tree.startswith("100755 ") and "120000 " in tree
    assert git.show(paper_repo, "HEAD", "link") == script.name
    assert git.run(paper_repo, "ls-files") == "-run,me\nlink\n"
    assert not git.run(paper_repo, "diff", "--cached")


@pytest.mark.parametrize("operation", ["index", "count"])
@pytest.mark.parametrize("swap", ["parent", "leaf"])
def test_pinned_read_rejects_symlink_swap_after_validation(paper_repo, tmp_path, monkeypatch, operation, swap):
    section = paper_repo / "section"
    section.mkdir()
    (section / "new.tex").write_text("ordinary")
    (tmp_path / "new.tex").write_text("\\label{private}\n" * 5)
    original = files.editable_path
    swapped = False

    def race(repo, rel):
        nonlocal swapped
        path = original(repo, rel)
        if rel == "section/new.tex" and not swapped:
            swapped = True
            if swap == "parent":
                section.rename(tmp_path / "moved")
                section.symlink_to(tmp_path)
            else:
                path.unlink()
                path.symlink_to(tmp_path / "new.tex")
        return path

    monkeypatch.setattr(files, "editable_path", race)
    if operation == "index":
        assert not project._build(paper_repo, ["section/new.tex"]).labels
    else:
        assert git.changed_against(paper_repo, "HEAD") == []
    assert swapped


@pytest.mark.parametrize("seen,changed", [("a\n", b"a\r\n"), ("\ufffd", b"\xff")])
def test_if_match_rejects_lossy_byte_equivalence(client, paper_repo, seen, changed):
    path = paper_repo / "main.tex"
    path.write_bytes(seen.encode())
    fingerprint = client.get("/api/file?path=main.tex").json()["fingerprint"]
    path.write_bytes(changed)
    result = client.put("/api/files/main.tex", json={"content": "replacement", "if_match": fingerprint})
    assert result.status_code == 409
    assert path.read_bytes() == changed


def test_numstat_preserves_tabs_and_carriage_returns_in_committed_names(paper_repo, git_helper):
    name = "one\ttwo\rthree.tex"
    (paper_repo / name).write_text("a\nb\n")
    git_helper(paper_repo, "add", "--", name)
    git_helper(paper_repo, "commit", "-qm", "new")
    expected = [{"path": name, "added": 2, "removed": 0, "binary": False}]
    assert git.changed_files(paper_repo, "HEAD~", "HEAD") == expected
    assert git.changed_against(paper_repo, "HEAD~") == expected
    renamed = "a\tb.tex"
    git_helper(paper_repo, "mv", name, renamed)
    assert git.changed_against(paper_repo, "HEAD")[0]["path"] == renamed


def test_index_and_untracked_counts_do_not_follow_external_links(tmp_path, paper_repo):
    external = tmp_path / "elsewhere.tex"
    external.write_text(r"\label{private}")
    (paper_repo / "outside.tex").symlink_to(external)
    (paper_repo / "inside.tex").symlink_to("main.tex")
    assert project.index(paper_repo).files == 2
    assert not project.index(paper_repo).labels
    changes = git.changed_against(paper_repo, "HEAD")
    assert [change["path"] for change in changes] == ["inside.tex"]


@pytest.mark.parametrize("protected", [".git", ".galley", ".worktrees", "nested/.git"])
def test_file_operations_check_real_parent(paper_repo, protected):
    target = paper_repo / protected
    target.mkdir(parents=True, exist_ok=True)
    (paper_repo / "alias").symlink_to(target)
    (target / "existing").write_bytes(b"keep")
    (target / "back").symlink_to(paper_repo / "main.tex")
    with pytest.raises(files.Refused):
        files.create(paper_repo, "alias", "new")
    with pytest.raises(files.Refused):
        files.upload(paper_repo, "alias", "existing", b"x", replace=True)
    with pytest.raises(files.Refused):
        files.write_file(paper_repo, "alias/existing", b"x", if_match=None)
    with pytest.raises(files.Refused):
        files.write_file(paper_repo, "alias/back", b"x", if_match=None)
    with pytest.raises(files.Refused):
        files.rename(paper_repo, "main.tex", "alias/new", main_tex="other.tex")
    with pytest.raises(files.Refused):
        files.delete(paper_repo, "alias/existing", main_tex="main.tex")
    assert (target / "existing").read_bytes() == b"keep"
    assert not (target / "new").exists()


@pytest.mark.parametrize("parent", ["./sections", "sections/../sections", "sections/", "sections//sub"])
def test_noncanonical_parent_is_rejected(paper_repo, parent):
    (paper_repo / "sections/sub").mkdir(parents=True)
    with pytest.raises(ValueError):
        files.create(paper_repo, parent, "new")
    with pytest.raises(ValueError):
        files.upload(paper_repo, parent, "existing", b"x")
    with pytest.raises(ValueError):
        files.write_file(paper_repo, parent + "/existing", b"x", if_match=None)


@pytest.mark.parametrize("name", ["../main.tex", "/absolute/main.tex", "escape/main.tex", ".git/main.tex", "-e", ""])
def test_main_tex_validated_at_load_and_compile(paper_repo, tmp_path, name):
    (paper_repo / "escape").symlink_to(tmp_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[paths]\npaper_repo="{paper_repo}"\n[paper]\nmain_tex={json.dumps(name)}\n')
    with pytest.raises(settings.ConfigError, match="main_tex"):
        settings.load(cfg)
    with pytest.raises(settings.ConfigError, match="main_tex"):
        latex.compile_pdf(paper_repo, name, tmp_path / "build")


def test_pdf_destination_rechecked_after_startup(paper_repo, tmp_path):
    pdf = tmp_path / "new.pdf"
    pdf.write_bytes(b"new")
    external = tmp_path / "main.pdf"
    external.write_bytes(b"keep")
    (paper_repo / "main.pdf").symlink_to(external)
    with pytest.raises(ValueError):
        latex.place_beside(pdf, paper_repo, "main.tex")
    assert external.read_bytes() == b"keep"


@pytest.mark.parametrize("literal,other", [("draft[1].tex", "draft1.tex"), ("*.md", "other.md")])
def test_filename_pathspecs_are_literal(paper_repo, git_helper, literal, other):
    (paper_repo / other).write_text("original")
    git_helper(paper_repo, "add", "--", other)
    git_helper(paper_repo, "commit", "-qm", "other")
    (paper_repo / other).write_text("author edit")
    (paper_repo / literal).write_text("new")
    assert not files._is_tracked(paper_repo, literal)
    git.commit(paper_repo, "one name", [literal])
    assert git.show(paper_repo, "HEAD", other) == "original"
    assert git.show(paper_repo, "HEAD", literal) == "new"
    assert git.run(paper_repo, "diff", "--", literal) == ""
    files.delete(paper_repo, literal, main_tex="main.tex")
    assert not (paper_repo / literal).exists()
    assert (paper_repo / other).read_text() == "author edit"


@pytest.mark.parametrize("reason", ["dirty", "locked", "git-refusal"])
def test_failed_worktree_removal_preserves_files_and_branch(paper_repo, monkeypatch, reason):
    tree = worktree.create(paper_repo, "keep", "main")
    if reason == "dirty":
        (tree.path / "uncommitted").write_text("keep")
    elif reason == "locked":
        git.run(paper_repo, "worktree", "lock", str(tree.path))
    else:
        run = git.run

        def refuse(repo, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                assert "--force" not in args and kwargs.get("check", True)
                raise git.GitError(list(args), 1, "injected refusal")
            return run(repo, *args, **kwargs)

        monkeypatch.setattr(git, "run", refuse)
    with pytest.raises(git.GitError):
        worktree.remove(paper_repo, tree.slug, keep_branch=False)
    assert (tree.path / "main.tex").is_file()
    assert git.branch_exists(paper_repo, tree.branch)


def test_git_environment_and_checkout_identity(paper_repo, code_mirror, git_helper, monkeypatch):
    before = git_helper(code_mirror, "rev-parse", "HEAD").strip()
    for name, target in {
        "GIT_DIR": ".git", "GIT_WORK_TREE": ".", "GIT_COMMON_DIR": ".git",
        "GIT_INDEX_FILE": ".git/index", "GIT_OBJECT_DIRECTORY": ".git/objects",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": ".git/objects",
    }.items():
        monkeypatch.setenv(name, str(code_mirror / target))
        assert name not in settings.child_env()
    (paper_repo / "only.txt").write_text("local")
    git.commit(paper_repo, "local", ["only.txt"])
    assert git.head_sha(code_mirror) == before
    assert git.show(paper_repo, "HEAD", "only.txt") == "local"
    nested = paper_repo / "nested"
    nested.mkdir()
    with pytest.raises(git.GitError, match="expected Git worktree"):
        git.run(nested, "clean", "-fdx")
    (nested / ".git").write_text(f"gitdir: {code_mirror / '.git'}\n")
    with pytest.raises(git.GitError):
        git.run(nested, "clean", "-fdx")


def test_worktree_replaced_by_another_repository_is_never_removed(paper_repo, code_mirror, tmp_path):
    tree = worktree.create(paper_repo, "displaced", "main")
    tree.path.rename(tmp_path / "moved")
    code_mirror.rename(tree.path)
    with pytest.raises(git.GitError, match="another repository"):
        worktree.remove(paper_repo, tree.slug, keep_branch=False)
    assert (tree.path / "train.py").is_file()
    assert git.branch_exists(paper_repo, tree.branch)


def test_git_read_distinguishes_absence_from_failure(paper_repo, monkeypatch):
    assert git.show(paper_repo, "HEAD", "missing.tex") == ""
    with pytest.raises(git.GitReadError):
        git.show(paper_repo, "no-such-commit", "main.tex")
    run = git.run

    def timeout(repo, *args, **kwargs):
        if args[0] == "cat-file":
            raise git.GitError(list(args), -1, "timeout")
        return run(repo, *args, **kwargs)

    monkeypatch.setattr(git, "run", timeout)
    with pytest.raises(git.GitReadError, match="timeout"):
        git.show(paper_repo, "HEAD", "main.tex")


@pytest.mark.parametrize("case", ["absolute", "traversal", "wrong-name", "wrong-dir", "symlink", "linked-dir"])
def test_pdf_endpoint_distrusts_manifest_paths(client, config, tmp_path, case):
    base = config.paths.state_dir / "build"
    generation = base / "generations/build-12345678"
    generation.mkdir(parents=True)
    outside = tmp_path / "main.pdf"
    outside.write_bytes(b"private")
    pdf = generation / "main.pdf"
    if case == "symlink":
        pdf.symlink_to(outside)
    elif case == "linked-dir":
        generation.rmdir()
        generation.symlink_to(tmp_path)
    elif case == "wrong-name":
        pdf = generation / "other.pdf"
        pdf.write_bytes(b"private")
    elif case == "wrong-dir":
        pdf = base / "main.pdf"
        pdf.write_bytes(b"private")
    name = str(pdf.relative_to(base))
    if case == "absolute":
        name = str(outside)
    elif case == "traversal":
        name = "../../main.pdf"
    (base / "last-build.json").write_text(json.dumps({"pdf": name, "ok": True, "pdf_rev": "bad"}))
    assert client.get("/api/pdf").status_code == 404
    status = client.get("/api/build/status").json()
    assert status["pdf"] is status["pdf_rev"] is None and status["stale"]


def test_partial_review_fails_and_scratch_is_an_independent_copy(paper_repo, tmp_path, monkeypatch):
    (paper_repo / "figure.png").write_bytes(b"original")
    (paper_repo / "failed.tex").write_text("other")
    proposed = tmp_path / "branch"
    shutil.copytree(paper_repo, proposed)
    monkeypatch.setattr(latex, "latexdiff_available", lambda: True)

    def diff(argv, **kwargs):
        if argv[-1].endswith("failed.tex"):
            return subprocess.CompletedProcess(argv, 1, "partial output")
        return subprocess.CompletedProcess(argv, 0, latex.DIF_PREAMBLE_MARK + "\n" + Path(argv[-1]).read_text())

    monkeypatch.setattr(latex, "run_child", diff)
    monkeypatch.setattr(latex, "compile_pdf", lambda *a, **kw: pytest.fail("partial review must not compile"))
    out = tmp_path / "output"
    result = latex.latexdiff_pdf(
        paper_repo, proposed, "main.tex", out, ["main.tex", "failed.tex", "absent.tex"],
    )
    assert not result.ok and result.pdf is None
    assert {p.path for p in result.problems} == {"failed.tex", "absent.tex"}
    scratch = out / "tree/figure.png"
    assert not scratch.samefile(paper_repo / "figure.png")
    scratch.write_bytes(b"tool rewrote the figure")
    assert (paper_repo / "figure.png").read_bytes() == b"original"


@pytest.mark.parametrize("swap", ["scratch", "tree", "occupied"])
def test_review_never_reuses_or_removes_an_existing_tree(
    config, paper_repo, tmp_path, monkeypatch, swap,
):
    state = config.paths.state_dir
    store = latex.BuildStore(state / "review/latexdiff.pdf", state_dir=state)
    external = tmp_path / "external"
    (external / "tree").mkdir(parents=True)
    sentinel = external / "tree/sentinel"
    sentinel.write_bytes(b"keep")
    monkeypatch.setattr(latex, "latexdiff_available", lambda: True)
    calls = []

    def unexpected(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, "")

    def compile(directory):
        proposed = latex.snapshot_source(paper_repo, directory, state)
        scratch = directory / ".galley"
        if swap == "scratch":
            scratch.rename(directory / "saved")
            scratch.symlink_to(external)
        elif swap == "tree":
            (scratch / "tree").symlink_to(external / "tree")
        else:
            (scratch / "tree").mkdir()
        return latex.latexdiff_pdf(paper_repo, proposed, "main.tex", scratch, ["main.tex"])

    monkeypatch.setattr(latex, "run_child", unexpected)
    result = store.run("v", compile, lambda: "v", list, dependency_roots=(paper_repo, paper_repo))
    assert not result.ok and not result.pdf
    assert sentinel.read_bytes() == b"keep" and list(external.iterdir()) == [sentinel.parent]
    assert not calls and not list(store.generations.iterdir())


def test_review_preamble_cleanup_uses_original_directory_after_swap(tmp_path, monkeypatch):
    scratch = tmp_path / ".galley"
    original = tmp_path / "original"
    tree = scratch / "tree"
    tree.mkdir(parents=True)
    external = tmp_path / "external"
    external.mkdir()
    sentinels = []

    def swap(argv, **kwargs):
        scratch.rename(original)
        scratch.symlink_to(external)
        # Even an identically named temporary directory belongs to someone else.
        sentinel = Path(argv[1]).parent / "private"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"keep")
        sentinels.append(sentinel)
        return subprocess.CompletedProcess(argv, 1, "")

    monkeypatch.setattr(latex, "run_child", swap)
    with pytest.raises(RuntimeError, match="preamble"):
        latex._dif_preamble(tree)
    assert sentinels[0].read_bytes() == b"keep"
    assert not list((original / "tree").iterdir())


@pytest.mark.parametrize("review", [False, True])
def test_link_cleanup_cannot_follow_a_replaced_scratch_tree(paper_repo, tmp_path, monkeypatch, review):
    out = tmp_path / "scratch"
    tree = out / ("tree" if review else ".galley/source")
    external = tmp_path / "outside"
    (external / "nested").mkdir(parents=True)
    links = {external / "alias": paper_repo / "main.tex", external / "nested/link": tmp_path / "other"}
    for link, target in links.items():
        link.symlink_to(target)
        copied = paper_repo / link.relative_to(external)
        copied.parent.mkdir(exist_ok=True)
        copied.symlink_to(target)
    before = {link: link.lstat().st_ino for link in links}
    confine = latex.revision.confine_source_links

    def swap(*args, **kwargs):
        # _scratch_copy has just checked the directory it handed to the build.
        tree.rename(out / "original")
        tree.symlink_to(external, target_is_directory=True)
        confine(*args, **kwargs)

    monkeypatch.setattr(latex, "latexdiff_available", lambda: True)
    monkeypatch.setattr(latex.revision, "confine_source_links", swap)
    monkeypatch.setattr(latex, "run_child", lambda *a, **kw: pytest.fail("must stop before latexdiff"))
    monkeypatch.setattr(latex, "compile_pdf", lambda *a, **kw: pytest.fail("swapped tree must not compile"))
    with pytest.raises((ValueError, OSError)):
        if review:
            latex.latexdiff_pdf(paper_repo, paper_repo, "main.tex", out, ["main.tex"])
        else:
            latex.snapshot_source(paper_repo, out, tmp_path / "state")
    assert tree.is_symlink()
    assert {link: link.readlink() for link in links} == links
    assert {link: link.lstat().st_ino for link in links} == before


def test_scratch_links_expand_aliases_before_parent_components(paper_repo, tmp_path):
    (paper_repo / "data/sub").mkdir(parents=True)
    (paper_repo / "data/numbers.csv").write_text("copied")
    (paper_repo / "alias").symlink_to(paper_repo / "data/sub")
    (paper_repo / "data/latest").symlink_to(paper_repo / "alias/../numbers.csv")
    (paper_repo / "data/sub/up").symlink_to("..")
    (paper_repo / "escape").symlink_to("data/sub/up/../../outside")
    tree = latex.snapshot_source(paper_repo, tmp_path / "scratch", tmp_path / "state")
    assert (tree / "data/latest").resolve() == tree / "data/numbers.csv"
    assert not (tree / "escape").is_symlink()


@pytest.mark.parametrize("existing", [False, True])
def test_review_tree_swap_after_check_cannot_redirect_markup(paper_repo, tmp_path, monkeypatch, existing):
    out = tmp_path / "scratch"
    tree = out / "tree"
    external = tmp_path / "outside"
    external.mkdir()
    target = external / "main.tex"
    if existing:
        target.write_bytes(b"keep")
    editable = latex.editable_path
    swapped = False

    def swap_after_check(repo, rel):
        nonlocal swapped
        if not swapped:
            tree.rename(out / "original")
            tree.symlink_to(external, target_is_directory=True)
            swapped = True
        return editable(repo, rel)

    monkeypatch.setattr(latex, "latexdiff_available", lambda: True)
    monkeypatch.setattr(latex, "editable_path", swap_after_check)
    monkeypatch.setattr(latex, "run_child", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "markup"))
    monkeypatch.setattr(latex, "compile_pdf", lambda *a, **kw: pytest.fail("swapped tree must not compile"))
    with pytest.raises((ValueError, OSError)):
        latex.latexdiff_pdf(paper_repo, paper_repo, "main.tex", out, ["main.tex"])
    assert swapped and list(external.iterdir()) == ([target] if existing else [])
    if existing:
        assert target.read_bytes() == b"keep"
    assert (out / "original/main.tex").read_bytes() == (paper_repo / "main.tex").read_bytes()


def _compile(client, branch=None):
    assert client.post("/api/compile", json={"branch": branch}).status_code == 200
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = client.get("/api/build/status", params={"branch": branch} if branch else {}).json()
        if status["state"] != "running":
            return status
        time.sleep(0.02)
    pytest.fail("the build did not settle")


@pytest.mark.parametrize("route", ["/api/build/pdf", "/api/pdf"])
def test_viewer_ranges_are_bound_to_a_published_generation(client, paper_repo, monkeypatch, route):
    outputs = iter((b"%PDF-AAA", b"%PDF-BBB", b"%PDF-CCC"))

    def compile(tree, main, out):
        (out / "main.fls").write_text("INPUT main.tex\n")
        pdf = out / "main.pdf"
        pdf.write_bytes(next(outputs))
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    first = _compile(client)
    assert first["generation"] and first["ok"]
    viewer = route + "?gen=" + first["generation"]
    start = client.get(viewer, headers={"Range": "bytes=0-5"})
    assert start.status_code == 206 and start.content == b"%PDF-A"
    (paper_repo / "main.tex").write_text("second version")
    second = _compile(client)
    assert second["generation"] != first["generation"] and second["pdf_rev"] != first["pdf_rev"]
    end = client.get(viewer, headers={"Range": "bytes=6-7"})
    assert end.status_code == 206 and end.content == b"AA"
    assert end.headers["x-galley-pdf-rev"] == first["pdf_rev"]
    assert client.get(route, params={"gen": second["generation"]}).content == b"%PDF-BBB"
    third = _compile(client)
    assert third["generation"] != second["generation"] and third["pdf_rev"] == second["pdf_rev"]
    assert client.get(viewer).status_code == 404
    assert client.get(viewer, headers={"Range": "bytes=6-7"}).status_code == 404
    assert client.get(route, params={"gen": "../../main.pdf"}).status_code == 404


@pytest.mark.parametrize("review", [False, True])
def test_build_store_refuses_symlink_above_branch_directory(
    client, config, paper_repo, tmp_path, git_helper, review,
):
    git_helper(paper_repo, "branch", "draft")
    deps = client.app.state.deps
    store = deps.build_store(deps.source_for("draft"), review)
    outside = tmp_path / "outside"
    outside.mkdir()
    store.directory.parent.symlink_to(outside)
    pdf = store.generations / "build-12345678" / store.legacy_pdf.name
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"private")
    store.manifest.write_text(json.dumps({"pdf": str(pdf.relative_to(store.directory)), "ok": True}))
    assert client.get("/api/pdf", params={"branch": "draft", "review": review}).status_code == 404
    assert store.read().pdf is None
    if not review:
        assert _compile(client, "draft")["state"] == "failed"
        assert list(store.generations.iterdir()) == [pdf.parent]


def test_pdf_response_pins_file_after_manifest_validation(client, config, tmp_path, monkeypatch):
    import galley.routes.build as routes

    build = config.paths.state_dir / "build"
    name = "generations/build-12345678/main.pdf"
    pdf = build / name
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"real PDF")
    (build / "last-build.json").write_text(json.dumps({"pdf": name, "ok": True}))
    partial = client.get("/api/pdf", headers={"Range": "bytes=0-3"})
    assert partial.status_code == 206 and partial.content == b"real"
    outside = tmp_path / "other"
    (outside / name).parent.mkdir(parents=True)
    (outside / name).write_bytes(b"private")

    def swap(path):
        build.rename(tmp_path / "old")
        build.symlink_to(outside)
        return files.open_regular(path)

    monkeypatch.setattr(routes, "open_regular", swap)
    assert client.get("/api/pdf").status_code == 404
    assert build.is_symlink()


@pytest.mark.parametrize("case", ["legacy", "old-version", "no-recorder", "empty-recorder"])
def test_build_without_current_dependency_metadata_is_stale(client, config, monkeypatch, case):
    def compile(tree, main, outdir):
        pdf = outdir / "main.pdf"
        pdf.write_bytes(b"last good")
        if case != "no-recorder":
            (outdir / "main.fls").write_text("" if case == "empty-recorder" else "INPUT main.tex\n")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    status = _compile(client)
    assert status["ok"]
    if case in ("legacy", "old-version"):
        assert not status["stale"]
        manifest = config.paths.state_dir / "build/last-build.json"
        data = json.loads(manifest.read_text())
        if case == "legacy":
            del data["dependencies"]
            data["inputs"] = {}
        else:
            data["dependencies"]["version"] = 0
        manifest.write_text(json.dumps(data))
    assert client.get("/api/build/status").json()["stale"]
    pdf = client.get("/api/pdf")
    assert pdf.content == b"last good" and pdf.headers["x-galley-pdf-stale"] == "true"


def test_detached_generation_rechecks_snapshot_and_absolute_paper_inputs(
    client, config, paper_repo, git_helper, monkeypatch,
):
    data = paper_repo / "results.csv"
    data.write_text("proposal")
    git_helper(paper_repo, "add", "results.csv")
    git_helper(paper_repo, "commit", "-qm", "branch data")
    git_helper(paper_repo, "branch", "draft")
    data.write_text("accepted")

    def compile(tree, main, outdir):
        assert (tree / data.name).read_text() == "proposal"
        (outdir / "main.fls").write_text(f"INPUT main.tex\nINPUT results.csv\nINPUT {data}\n")
        pdf = outdir / "main.pdf"
        pdf.write_bytes(b"good")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    status = _compile(client, "draft")
    assert status["ok"] and not status["stale"]
    root = next((config.paths.state_dir / "checkouts").iterdir())
    with TestClient(create_app(config), base_url="http://127.0.0.1") as again:
        for path in (root / data.name, data):
            original = path.read_bytes()
            assert not again.get("/api/build/status?branch=draft").json()["stale"]
            path.write_text("edited")
            stale = again.get("/api/build/status?branch=draft").json()
            assert stale["stale"] and stale["source_rev"] != status["pdf_rev"]
            path.write_bytes(original)


@pytest.mark.parametrize("case", ["local", "external", "mid-build"])
def test_absolute_input_must_be_a_checkout_dependency(client, paper_repo, tmp_path, monkeypatch, case):
    data = (tmp_path if case == "external" else paper_repo) / "numbers.csv"
    data.write_text("one")

    def compile(tree, main, outdir):
        (outdir / "main.fls").write_text(f"INPUT main.tex\nINPUT {data}\n")
        if case == "mid-build":
            data.write_text("changed")
        pdf = outdir / "main.pdf"
        pdf.write_bytes(b"paper")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    status = _compile(client)
    if case == "mid-build":
        assert status["stale"] and not status["ok"] and status["pdf"] is None
        assert status["problems"][0]["kind"] == "source_changed"
    elif case == "external":
        assert status["stale"] and not status["ok"] and status["pdf"] is None
        assert "outside" in status["error"]
    else:
        assert status["ok"] and not status["stale"]
        data.write_text("two")
        assert client.get("/api/pdf").headers["x-galley-pdf-stale"] == "true"


@pytest.mark.parametrize("branch", [None, "draft"])
def test_recorded_inputs_checked_before_publication_and_after_restart(
    config, client, paper_repo, tmp_path, monkeypatch, git_helper, branch,
):
    root = paper_repo
    if branch:
        root = tmp_path / branch
        git_helper(paper_repo, "worktree", "add", "-qb", branch, str(root))
    (root / ".gitignore").write_text("*.png\n")
    names = ["chart one.pdf", "chart.png", "results.csv", "data.custom"]
    for name in names:
        (root / name).write_bytes(b"old")
    (root / "unrelated.pdf").write_bytes(b"not an input")
    edit = False

    def compile(tree, main, outdir):
        assert (tree / "chart.png").read_bytes() == b"old"
        (outdir / "main.fls").write_text(
            f"PWD {tree}\nINPUT ./main.tex\nINPUT {tree / names[0]}\n"
            + "".join(f"INPUT ./{name}\n" for name in names[1:])
        )
        if edit:
            (root / "chart.png").write_bytes(b"new")
        pdf = outdir / "main.pdf"
        pdf.write_bytes(b"bad" if edit else b"good")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    good = _compile(client, branch)
    assert good["ok"] and not good["stale"]
    params = {"branch": branch} if branch else {}
    (root / "unrelated.pdf").write_bytes(b"new")
    with TestClient(create_app(config), base_url="http://127.0.0.1") as again:
        assert not again.get("/api/build/status", params=params).json()["stale"]
        for name in names:
            (root / name).write_bytes(b"new")
            status = again.get("/api/build/status", params=params).json()
            assert status["stale"] and status["source_rev"] != good["pdf_rev"]
            (root / name).write_bytes(b"old")
    edit = True
    rejected = _compile(client, branch)
    assert rejected["problems"][0]["kind"] == "source_changed"
    assert rejected["pdf_rev"] == good["pdf_rev"] and not rejected["ok"]
    assert client.get("/api/pdf", params=params).content == b"good"


@pytest.mark.skipif(not shutil.which("latexmk"), reason="requires latexmk")
def test_real_tex_build_with_contained_parent_path_and_internal_link(client, paper_repo):
    (paper_repo / "sections").mkdir()
    (paper_repo / "numbers.csv").write_text("one,two")
    (paper_repo / "latest.csv").symlink_to("numbers.csv")
    (paper_repo / "main.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        "\\input{./sections/../numbers.csv}\n\\input{latest.csv}\n\\end{document}\n"
    )
    status = _compile(client)
    assert status["ok"] and not status["stale"], status
    assert client.get("/api/build/pdf", params={"gen": status["generation"]}).content.startswith(b"%PDF")


@pytest.mark.skipif(not shutil.which("latexmk"), reason="requires latexmk")
def test_real_tex_recorder_detects_data_change(client, paper_repo):
    (paper_repo / "main.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\\input{results.csv}\n\\end{document}\n"
    )
    data = paper_repo / "results.csv"
    data.write_text("one,two")
    status = _compile(client)
    assert status["ok"] and not status["stale"]
    data.write_text("six,two")
    assert client.get("/api/pdf").headers["x-galley-pdf-stale"] == "true"


def test_browser_requires_matching_origin_session_and_csrf_header(config, paper_repo):
    base = "http://127.0.0.1:8124"
    app = create_app(config)
    with TestClient(app, base_url=base) as first, TestClient(app, base_url=base) as second:
        response = first.get("/api/csrf")
        assert response.headers["cache-control"] == "no-store"
        token = response.json()["token"]
        assert second.get("/api/csrf").json()["token"] != token
        headers = {"Origin": base, "X-Galley-CSRF": token}
        url = "/api/files/upload?name=test.csv"
        data = b"one,two"
        assert first.post(url, content=data, headers={"Origin": base}).status_code == 403
        assert second.post(url, content=data, headers=headers).status_code == 403
        assert first.post(url, content=data, headers={"Sec-Fetch-Mode": "no-cors"}).status_code == 403
        for origin in ("http://127.0.0.1:8000", "http://localhost:8124", "https://127.0.0.1:8124",
                       "http://user@127.0.0.1:8124", "null", base + "/"):
            bad = {**headers, "Origin": origin}
            assert first.post(url, content=data, headers=bad).status_code == 403
            with pytest.raises(WebSocketDisconnect):
                with first.websocket_connect("/api/terminal", headers=bad):
                    pytest.fail("untrusted origin opened a terminal")
        assert not (paper_repo / "test.csv").exists()
        assert first.post(url, content=data, headers=headers).status_code == 200
        assert (paper_repo / "test.csv").read_bytes() == data
        dev = {**headers, "Origin": "http://localhost:5173"}
        assert first.delete("/api/files/test.csv", headers=dev).status_code == 403
    with TestClient(create_app(config, dev_mode=True), base_url=base) as development:
        dev["X-Galley-CSRF"] = development.get("/api/csrf").json()["token"]
        assert development.delete("/api/files/test.csv", headers=dev).status_code == 200


@pytest.mark.parametrize("proxy", [False, True])
def test_terminal_requires_single_use_session_ticket_before_opening(
    config, tmp_path, paper_repo, monkeypatch, proxy,
):
    monkeypatch.setenv("SHELL", "/bin/sh")
    server = hub.Hub([], data=tmp_path / "data")
    project = server._project(paper_repo)
    prefix = f"/p/{project.slug}" if proxy else ""
    app = hub.create_app(server) if proxy else create_app(config)
    base = "http://127.0.0.1:8124"
    path = prefix + "/api/terminal"
    url = "ws://127.0.0.1:8124" + path + "?id=session"
    origin = {"origin": base}

    def refused(client, ticket=None, target=url):
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(target, headers=origin.copy(), subprotocols=[ticket] if ticket else []):
                pytest.fail("unauthorized terminal")
        assert closed.value.code == 1008

    with TestClient(app, base_url=base) as client:
        assert client.post(path + "/ticket").status_code == 403
        token = client.get(prefix + "/api/csrf").json()["token"]
        assert client.post(path + "/ticket", headers=origin).status_code == 403
        headers = {**origin, "X-Galley-CSRF": token}
        assert client.post(path + "/ticket", headers={**headers, "origin": "http://localhost:5173"}).status_code == 403

        def issue():
            response = client.post(path + "/ticket", headers=headers)
            assert response.headers["cache-control"] == "no-store"
            return response.json()["ticket"]

        refused(client)
        refused(client, "made-up")
        with monkeypatch.context() as scoped:
            scoped.setattr(loopback, "TICKET_LIFETIME", -1)
            refused(client, issue())
        other = TestClient(app, base_url=base)
        other.get(prefix + "/api/csrf")
        refused(other, issue())
        if proxy:
            refused(client, issue(), url.replace(project.slug, "other"))
            assert project.pid is None
        else:
            assert not app.state.deps.terminals.listing()
        ticket = issue()
        with client.websocket_connect(url, headers=origin.copy(), subprotocols=[ticket]) as ws:
            assert ws.accepted_subprotocol == ticket
            refused(client, ticket)
            ws.send_text(json.dumps({"end": True}))
        refused(client, ticket)


def test_hub_checks_origin_before_start_and_forwards_raw_path_once(tmp_path, paper_repo):
    server = hub.Hub([], data=tmp_path / "data")
    project = server._project(paper_repo)
    origin = "http://127.0.0.1:8231"
    prefix = f"/p/{project.slug}/api"
    with TestClient(hub.create_app(server), base_url=origin) as client:
        token = client.get(prefix + "/csrf").json()["token"]
        good = {"origin": origin, "X-Galley-CSRF": token}
        bad = {**good, "origin": "http://127.0.0.1:8120"}
        go = "/hub/go?path=" + str(paper_repo)
        assert client.get(go, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
        landing = client.get(go, headers={"Sec-Fetch-Site": "same-origin"})
        assert "X-Galley-CSRF" in landing.text and "POST" in landing.text
        assert client.post("/hub/open", headers=bad, json={"path": str(paper_repo)}).status_code == 403
        assert client.post("/hub/open", headers={"origin": origin}, json={}).status_code == 403
        assert client.delete(prefix + "/files/file", headers=bad).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(prefix + "/terminal", headers=bad):
                pytest.fail("untrusted origin opened a terminal")
        assert project.pid is None
        assert client.post("/hub/open", headers=good, json={"path": str(paper_repo)}).status_code == 200
        (paper_repo / "plot A.pdf").write_bytes(b"space")
        path = prefix + "/files/plot%2520A.pdf"
        wrote = client.put(path, headers=good, json={"content": "literal"})
        assert wrote.status_code == 200, wrote.text
        assert (paper_repo / "plot%20A.pdf").read_bytes() == b"literal"
        assert client.get(prefix + "/blob", params={"path": "plot%20A.pdf"}).content == b"literal"
        assert client.get(prefix + "/blob", params={"path": "plot A.pdf"}).content == b"space"
        assert client.delete(path, headers=good).status_code == 200
        assert not (paper_repo / "plot%20A.pdf").exists()
        assert (paper_repo / "plot A.pdf").read_bytes() == b"space"


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
def test_reloaded_hub_refuses_stale_or_missing_identity(tmp_path, paper_repo, monkeypatch):
    server = hub.Hub([], data=tmp_path / "data")
    project = server.open(str(paper_repo))
    try:
        assert project.start_ticks and project.executable and project.process
        reloaded = hub.Hub([], data=server.data)
        entry = reloaded.by_slug(project.slug)
        assert entry.process is None and entry.start_ticks == project.start_ticks
        assert entry.executable == project.executable
        called = []
        monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: called.append(args))
        monkeypatch.setattr(os, "killpg", lambda *args: called.append(args))
        for field, bad in [
            ("start_ticks", project.start_ticks + 1), ("executable", "/unexpected"),
            ("socket", tmp_path / "different.sock"), ("start_ticks", None),
        ]:
            other = hub.Hub([], data=server.data)
            setattr(other.by_slug(project.slug), field, bad)
            other._kill(other.by_slug(project.slug))
        assert not called and hub.answers(project.socket)
        # A matching TERM must not authorize a KILL after identity changes.
        identity = (project.start_ticks, project.executable)
        monkeypatch.setattr(hub, "_identity", lambda *a: identity if not called else None)
        reloaded.shutdown()
        assert [call[1] for call in called] == [signal.SIGTERM]
    finally:
        server.stop(str(paper_repo))


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
def test_hub_stop_checks_full_identity_after_pinning_pid(tmp_path, monkeypatch):
    pidfile = tmp_path / "hub.pid"
    argv = [sys.executable, "-m", "galley", "hub", "--socket", "/tmp/test.sock"]
    expected = hub.ProcessIdentity(pid=123, start_ticks=456, executable=sys.executable, argv=argv)
    pidfile.write_text(expected.model_dump_json())
    events = []
    monkeypatch.setattr(os, "pidfd_open", lambda pid: events.append(("pin", pid)) or 987)
    original_close = os.close
    monkeypatch.setattr(os, "close", lambda fd: events.append(("close", fd)) if fd == 987 else original_close(fd))
    monkeypatch.setattr(os, "kill", lambda *args: pytest.fail("must use the pinned descriptor"))
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: events.append(("signal", *args)))
    for change in ({"start_ticks": 457}, {"executable": "/other"}, {"argv": argv + ["--port", "9999"]}):
        monkeypatch.setattr(hub, "process_identity", lambda pid: expected.model_copy(update=change))
        assert _stop_hub(pidfile) is None
        assert events == [("pin", 123), ("close", 987)]
        events.clear()
    monkeypatch.setattr(hub, "process_identity", lambda pid: events.append(("inspect", pid)) or expected)
    assert _stop_hub(pidfile) == 123
    assert events == [("pin", 123), ("inspect", 123), ("signal", 987, signal.SIGTERM), ("close", 987)]
    events.clear()
    pidfile.write_text("123")
    assert _stop_hub(pidfile) is None
    impostor = expected.model_copy(update={"argv": [sys.executable, "-c", "print('galley hub')"]})
    pidfile.write_text(impostor.model_dump_json())
    monkeypatch.setattr(hub, "process_identity", lambda pid: impostor)
    assert _stop_hub(pidfile) is None and not events


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
def test_private_hub_records_its_own_identity_and_stops(tmp_path):
    data = tmp_path / "data"
    sock = tmp_path / "hub.sock"
    env = {**settings.child_env(), hub.HOME_ENV_VAR: str(data)}
    argv = [sys.executable, "-m", "galley", "hub", "--socket", str(sock), "--root", str(tmp_path)]
    proc = subprocess.Popen(argv, env=env)
    try:
        deadline = time.monotonic() + 10
        while not hub.answers(sock, "/hub/repos"):
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        pidfile = data / "hub.pid"
        record = hub.ProcessIdentity.model_validate_json(pidfile.read_bytes())
        assert record.pid == proc.pid and record.argv == argv and record == hub.process_identity(proc.pid)
        stopped = subprocess.run([*argv[:4], "--stop"], env=env, check=True, capture_output=True, text=True)
        assert f"stopped {proc.pid}" in stopped.stdout
        proc.wait(timeout=5)
        assert not pidfile.exists()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def _sleeping_tool(tmp_path, monkeypatch, name):
    """A leader that exits on TERM and a descendant that needs KILL."""
    tool = tmp_path / name
    stamp = tmp_path / "processes"
    tool.write_text(f"""#!{sys.executable}
import os, signal, time
from pathlib import Path
if os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path({str(stamp)!r}).write_text(f"{{os.getppid()}} {{os.getpgrp()}} {{os.getpid()}}")
time.sleep(10)
""")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return stamp


def _assert_group_stopped(stamp):
    leader, group, helper = map(int, stamp.read_text().split())
    assert leader == group and group != os.getpgrp()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        leader_gone = not Path(f"/proc/{leader}").exists()
        try:
            # An orphan may be waiting for init to collect its exit status.
            helper_exited = Path(f"/proc/{helper}/stat").read_text().split(") ")[1].startswith("Z ")
        except FileNotFoundError:
            helper_exited = True
        if leader_gone and helper_exited:
            return
        time.sleep(0.02)
    pytest.fail("the tool or its helper survived")


@pytest.mark.parametrize("name", ["latexmk", "latexdiff", "git"])
def test_timeout_terminates_tool_and_term_resistant_helper(tmp_path, paper_repo, monkeypatch, name):
    stamp = _sleeping_tool(tmp_path, monkeypatch, name)
    out = tmp_path / "out"
    if name == "latexmk":
        with pytest.raises(subprocess.TimeoutExpired):
            latex.compile_pdf(paper_repo, "main.tex", out, timeout=0.5)
    elif name == "latexdiff":
        result = latex.latexdiff_pdf(paper_repo, paper_repo, "main.tex", out, ["main.tex"], timeout=0.5)
        assert not result.ok and result.problems[0].path == "main.tex"
    else:
        with pytest.raises(git.GitError, match="gave up"):
            git.run(paper_repo, "status", timeout=0.5)
    _assert_group_stopped(stamp)


@pytest.mark.skipif(sys.platform != "linux", reason="requires the Linux compiler supervisor")
def test_timeout_directly_kills_compiler_when_supervisor_is_stopped(tmp_path, monkeypatch):
    tool = tmp_path / "latexmk"
    stamp = tmp_path / "pids"
    tool.write_text(f"""#!{sys.executable}
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
supervisor = os.getppid()
os.kill(supervisor, signal.SIGSTOP)
Path({str(stamp)!r}).write_text(f"{{supervisor}} {{os.getpid()}}")
time.sleep(12)
""")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    killpg = os.killpg
    signals = []

    def signal_group(pid, sig):
        signals.append((pid, sig))
        killpg(pid, sig)

    monkeypatch.setattr(os, "killpg", signal_group)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            settings.run_child(["latexmk"], timeout=0.6)
        supervisor, compiler = map(int, stamp.read_text().split())
        assert (compiler, signal.SIGKILL) in signals
        assert not Path(f"/proc/{supervisor}").exists()
        assert not Path(f"/proc/{compiler}").exists()
        with pytest.raises(ProcessLookupError):
            os.killpg(compiler, 0)
    finally:
        # Even the unfixed implementation must not leave a test tool running.
        if stamp.exists():
            supervisor, compiler = map(int, stamp.read_text().split())
            for pid, sig in ((compiler, signal.SIGKILL), (supervisor, signal.SIGCONT)):
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass


def test_compiler_fallback_does_not_signal_a_reused_group(monkeypatch):
    group = settings._CompilerGroup(88888, 123)
    monkeypatch.setattr(settings._CompilerGroup, "identify", staticmethod(lambda pid: settings._CompilerGroup(pid, 124)))
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("stale start token"))
    group.kill()


@pytest.mark.skipif(sys.platform != "linux", reason="requires the Linux compiler supervisor")
@pytest.mark.parametrize("case", ["closed-pipes", "helper-holds-pipes", "orphan-helper"])
def test_compiler_group_is_gone_before_return_after_unexpected_exit(tmp_path, monkeypatch, case):
    tool = tmp_path / "latexmk"
    stamp = tmp_path / "pids"
    tool.write_text(f"""#!{sys.executable}
import os, signal, time
from pathlib import Path
case = {case!r}
supervisor, leader = os.getppid(), os.getpid()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
if case == "closed-pipes":
    Path({str(stamp)!r}).write_text(f"{{leader}} {{leader}}")
    os.close(1)
    os.close(2)
    os.kill(supervisor, signal.SIGKILL)
else:
    if case == "orphan-helper":
        os.kill(supervisor, signal.SIGKILL)
    helper = os.fork()
    if helper:
        Path({str(stamp)!r}).write_text(f"{{leader}} {{helper}}")
        os._exit(0)
time.sleep(15)
""")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    try:
        result = settings.run_child(["latexmk"], timeout=5)
        assert result.returncode == (0 if case == "helper-holds-pipes" else -signal.SIGKILL)
        leader, member = map(int, stamp.read_text().split())
        assert not Path(f"/proc/{leader}").exists()
        assert not Path(f"/proc/{member}").exists()
        with pytest.raises(ProcessLookupError):
            os.killpg(leader, 0)
    finally:
        if stamp.exists():
            for pid in set(map(int, stamp.read_text().split())):
                try:
                    if os.getpgid(pid) == int(stamp.read_text().split()[0]):
                        os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def test_cancelling_background_compile_reaps_group_before_discarding_generation(
    client, config, tmp_path, monkeypatch,
):
    stamp = _sleeping_tool(tmp_path, monkeypatch, "latexmk")
    assert client.post("/api/compile", json={}).status_code == 200
    deadline = time.monotonic() + 5
    while not stamp.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert stamp.is_file()
    slot = client.app.state.work.state("compile:accepted")
    client.portal.call(slot.task.cancel)
    _assert_group_stopped(stamp)
    generations = config.paths.state_dir / "build/generations"
    while list(generations.iterdir()) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not list(generations.iterdir())
    assert slot.state == "failed" and slot.error == "build cancelled"


def _start_sleeping_build(client, stamp):
    assert client.post("/api/compile", json={}).status_code == 200
    deadline = time.monotonic() + 5
    while not stamp.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert stamp.is_file()


def _assert_reaped_at_shutdown(stamp):
    leader, group, helper = map(int, stamp.read_text().split())
    assert group == leader
    assert not Path(f"/proc/{leader}").exists() and not Path(f"/proc/{helper}").exists()
    with pytest.raises(ProcessLookupError):
        os.killpg(group, 0)


def test_server_shutdown_joins_build_worker_before_lifespan_returns(config, tmp_path, monkeypatch):
    stamp = _sleeping_tool(tmp_path, monkeypatch, "latexmk")
    with TestClient(create_app(config), base_url="http://127.0.0.1") as client:
        _start_sleeping_build(client, stamp)
        slot = client.app.state.work.state("compile:accepted")
    assert slot.state == "failed" and slot.error == "build cancelled" and slot.task.done()
    _assert_reaped_at_shutdown(stamp)
    assert not list((config.paths.state_dir / "build/generations").iterdir())


@pytest.mark.parametrize("reload_registry", [False, True])
def test_hub_project_stop_waits_for_isolated_compiler_group(
    paper_repo, tmp_path, monkeypatch, reload_registry,
):
    stamp = _sleeping_tool(tmp_path, monkeypatch, "latexmk")
    server = hub.Hub([], data=tmp_path / "hub")
    try:
        project = server.open(str(paper_repo))
        proc = project.process
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(project.socket)), base_url="http://localhost") as client:
            _start_sleeping_build(client, stamp)
        owner = hub.Hub([], data=server.data) if reload_registry else server
        owner.stop(str(paper_repo))
        _assert_reaped_at_shutdown(stamp)
        assert proc.wait(timeout=2) != -signal.SIGKILL
    finally:
        server.shutdown()


@pytest.mark.skipif(not all(map(shutil.which, ("latexmk", "latexdiff"))), reason="requires latexmk and latexdiff")
def test_marked_generation_records_accepted_data(client, paper_repo, git_helper):
    main = paper_repo / "main.tex"
    main.write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        "\\input{body}\n\\input{numbers.csv}\n\\end{document}\n"
    )
    body = paper_repo / "body.tex"
    data = paper_repo / "numbers.csv"
    body.write_text("A small result.\n")
    data.write_text("one,two\n")
    git_helper(paper_repo, "add", "main.tex", "body.tex", "numbers.csv")
    git_helper(paper_repo, "commit", "-qm", "accepted")
    git_helper(paper_repo, "checkout", "-qb", "proposal")
    body.write_text("A large result.\n")
    git_helper(paper_repo, "commit", "-qam", "proposed")
    git_helper(paper_repo, "checkout", "-q", "main")

    query = {"branch": "proposal"}
    assert client.post("/api/review", json=query).status_code == 200
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status = client.get("/api/review", params=query).json()
        if status["state"] != "running":
            break
        time.sleep(0.05)
    assert status["ok"] and not status["stale"], status["problems"]
    data.write_text("one,six\n")
    pdf = client.get("/api/pdf", params={**query, "review": True})
    assert pdf.content.startswith(b"%PDF") and pdf.headers["x-galley-pdf-stale"] == "true"


@pytest.mark.parametrize("name", [".galley", ".galley/subdir"])
@pytest.mark.parametrize("create", [False, True])
def test_relative_state_symlink_is_rejected_before_resolution(tmp_path, paper_repo, name, create):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / ".galley").symlink_to(outside)
    cfg = tmp_path / "galley.local.toml"
    cfg.write_text(f'[paths]\npaper_repo="{paper_repo}"\nstate_dir="{name}"\n')
    with pytest.raises(settings.ConfigError, match="state_dir"):
        settings.load(cfg, create_state=create)
    state = tmp_path / name
    with pytest.raises(settings.ConfigError, match="state_dir"):
        latex.BuildStore(state / "build/main.pdf", state_dir=state)
    assert not list(outside.iterdir())


@pytest.mark.parametrize("when", ["creation", "failure", "published"])
def test_generation_operations_stay_with_pinned_parent(config, tmp_path, monkeypatch, when):
    state = config.paths.state_dir
    store = latex.BuildStore(state / "build/main.pdf", state_dir=state)
    old = Path("build-11111111/nested")
    (store.generations / old).mkdir(parents=True)
    external = tmp_path / "other"
    (external / "generations" / old).mkdir(parents=True)
    keep = external / "generations" / old / "private"
    keep.write_bytes(b"keep")
    (store.generations / old / "link").symlink_to(keep.parent)
    moved = tmp_path / "moved"
    mkdir, publish = os.mkdir, latex.atomic_write

    def swap():
        store.directory.rename(moved)
        store.directory.symlink_to(external)

    def race_create(path, *args, **kwargs):
        if when == "creation" and Path(path).name.startswith("build-"):
            swap()
        return mkdir(path, *args, **kwargs)

    def race_publish(*args):
        publish(*args)
        if when == "published":
            swap()

    def compile(directory):
        if when == "failure":
            # A matching generation name outside the store must survive
            # even when the failed generation is discarded in finally.
            (external / "generations" / directory.name).mkdir()
            swap()
            raise ValueError("compiler failed")
        assert when == "published"
        pdf = directory / "main.pdf"
        pdf.write_bytes(b"ok")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(os, "mkdir", race_create)
    monkeypatch.setattr(latex, "atomic_write", race_publish)
    if when == "published":
        assert store.run("v", compile, lambda: "v", list, dependency_roots=(state, state)).ok
        assert not (moved / "generations" / old).exists()
    else:
        with pytest.raises((OSError, ValueError)):
            store.run("v", compile, lambda: "v", list, dependency_roots=(state, state))
        assert [p.name for p in (moved / "generations").iterdir()] == [old.parts[0]]
    assert len(list((external / "generations").iterdir())) == (2 if when == "failure" else 1)
    assert keep.read_bytes() == b"keep"


@pytest.mark.parametrize("when", ["queued", "before-snapshot", "before-publication"])
@pytest.mark.parametrize("change", ["branch", "tip"])
def test_branch_worker_rechecks_pinned_checkout(
    client, paper_repo, tmp_path, git_helper, monkeypatch, when, change,
):
    live = tmp_path / "draft"
    git_helper(paper_repo, "worktree", "add", "-qb", "draft", str(live))
    work = client.app.state.work
    start = work.start
    actions = []

    def switch():
        if change == "branch":
            # Same HEAD and bytes. Comparing only revision.stamp cannot detect it.
            git_helper(live, "checkout", "-qb", "replacement")
        else:
            git_helper(live, "commit", "--allow-empty", "-qm", "advance")
        actions.append("switch")

    def queue(key, fn):
        if when == "queued":
            switch()
        start(key, fn)

    run = latex.BuildStore.run

    def before_snapshot(*args, **kwargs):
        if when == "before-snapshot":
            switch()
        return run(*args, **kwargs)

    def compile(tree, main_tex, out):
        actions.append("compile")
        if when == "before-publication":
            switch()
        (out / "main.fls").write_text("INPUT main.tex\n")
        pdf = out / "main.pdf"
        pdf.write_bytes(b"wrong branch")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(work, "start", queue)
    monkeypatch.setattr(latex.BuildStore, "run", before_snapshot)
    monkeypatch.setattr(latex, "compile_pdf", compile)
    assert client.post("/api/compile", json={"branch": "draft"}).status_code == 200
    # Wait on the queued slot. A lookup during the switch can legitimately
    # encounter two different HEADs within one registration check.
    from galley.services.source import slug
    client.portal.call(asyncio.wait_for, work.state(f"compile:{slug('draft')}").task, 10)
    status = client.get("/api/build/status?branch=draft").json()
    assert actions == (["compile", "switch"] if when == "before-publication" else ["switch"])
    assert status["stale"] and not status["ok"] and status["pdf"] is None
    assert client.get("/api/pdf?branch=draft").status_code == 404


@pytest.mark.parametrize("change", ["modified", "created", "deleted", "root-entry", "unrelated"])
def test_detached_build_uses_precompile_accepted_baseline(client, paper_repo, git_helper, monkeypatch, change):
    git_helper(paper_repo, "branch", "draft")
    data = paper_repo / "results.unusual"
    (paper_repo / ".gitignore").write_text("*.unusual\n")
    (paper_repo / "other").mkdir()
    data.write_bytes(b"old")
    first = True

    def compile(tree, main, out):
        if not first and change == "created":
            data.write_bytes(b"new")
        pdf = out / "main.pdf"
        pdf.write_bytes(b"good" if first else data.read_bytes())
        if not first:
            if change == "modified":
                data.write_bytes(b"new")
            elif change == "deleted":
                data.unlink()
            elif change == "root-entry":
                (paper_repo / "other.unusual").write_text("unrelated")
            elif change == "unrelated":
                (paper_repo / "other/new.unusual").write_text("unrelated")
        (out / "main.fls").write_text(f"INPUT main.tex\nINPUT {data}\n")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    good = _compile(client, "draft")
    assert good["ok"] and not good["stale"]
    first = False
    if change == "created":
        data.unlink()
    status = _compile(client, "draft")
    if change == "unrelated":
        assert status["ok"] and not status["stale"]
    else:
        assert not status["ok"] and status["stale"]
        assert status["pdf_rev"] == good["pdf_rev"]
        assert client.get("/api/pdf?branch=draft").content == b"good"


@pytest.mark.parametrize("change", ["branch-and-bytes", "tip", "backlink", "during-copy", "bytes-only"])
def test_disposable_checkout_and_snapshot_must_both_match_the_pinned_commit(
    client, paper_repo, git_helper, monkeypatch, change,
):
    from galley.routes import build

    git_helper(paper_repo, "branch", "draft")
    build_tree, snapshot = build.build_tree, latex.snapshot_source
    actions = []

    def create(*args, **kwargs):
        path = build_tree(*args, **kwargs)
        actions.append("checkout")
        if change == "branch-and-bytes":
            git_helper(path, "checkout", "-qb", "different")
            (path / "main.tex").write_text("wrong document")
        elif change == "tip":
            git_helper(path, "commit", "--allow-empty", "-qm", "different tip")
        elif change == "backlink":
            admin = Path(git_helper(path, "rev-parse", "--absolute-git-dir").strip())
            (admin / "gitdir").write_text(str(path.parent / "other/.git") + "\n")
        return path

    def copy(path, *args, **kwargs):
        actions.append("copy")
        if change == "during-copy":
            git_helper(path, "checkout", "-qb", "different")
        if change == "bytes-only":
            (path / "main.tex").write_text("wrong document")
        tree = snapshot(path, *args, **kwargs)
        if change == "bytes-only":
            # Rechecking the checkout after copying cannot see these bytes.
            git_helper(path, "restore", "main.tex")
        return tree

    def compile(tree, main, out):
        actions.append("compile")
        (out / "main.fls").write_text("INPUT main.tex\n")
        pdf = out / "main.pdf"
        pdf.write_bytes((tree / main).read_bytes())
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(build, "build_tree", create)
    monkeypatch.setattr(latex, "snapshot_source", copy)
    monkeypatch.setattr(latex, "compile_pdf", compile)
    status = _compile(client, "draft")
    assert not status["ok"] and status["stale"] and status["pdf"] is None
    assert actions == (["checkout", "copy"] if change in ("during-copy", "bytes-only") else ["checkout"])


@pytest.mark.parametrize("absolute", [False, True])
def test_stable_recorded_parent_paths_and_internal_links_are_fresh(client, paper_repo, monkeypatch, absolute):
    sections = paper_repo / "sections"
    sections.mkdir()
    (paper_repo / "numbers.csv").write_text("one,two")
    (sections / "latest.csv").symlink_to("../numbers.csv")
    (paper_repo / "alias").symlink_to(sections, target_is_directory=True)

    def compile(tree, main, out):
        paths = ["./sections/../numbers.csv", "./sections/latest.csv", "alias/latest.csv"]
        if absolute:
            paths = [str(paper_repo / path) for path in paths]
        assert all((tree / path).read_text() == "one,two" for path in paths)
        (out / "main.fls").write_text("INPUT main.tex\n" + "".join(f"INPUT {name}\n" for name in paths))
        pdf = out / "main.pdf"
        pdf.write_bytes(b"fresh")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    status = _compile(client)
    assert status["ok"] and not status["stale"], status
    # The same target via a different hop must invalidate the saved identity.
    (paper_repo / "alias").unlink()
    (paper_repo / "alias").symlink_to("sections")
    assert client.get("/api/build/status").json()["stale"]


@pytest.mark.parametrize("name", ["../paper/numbers.csv", "outside/back.csv", ".git/../numbers.csv"])
def test_input_cannot_leave_checkout_and_reenter(client, paper_repo, tmp_path, monkeypatch, name):
    (paper_repo / "numbers.csv").write_text("data")
    (paper_repo / "outside").symlink_to(tmp_path)
    (tmp_path / "back.csv").symlink_to(paper_repo / "numbers.csv")

    def compile(tree, main, out):
        (out / "main.fls").write_text(f"INPUT main.tex\nINPUT {paper_repo / name}\n")
        pdf = out / "main.pdf"
        pdf.write_bytes(b"unverified")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    status = _compile(client)
    assert status["stale"] and not status["ok"] and status["pdf"] is None


@pytest.mark.parametrize("when", ["compiling", "publishing"])
@pytest.mark.parametrize("change", ["swap", "parent-entry", "root-entry"])
def test_absolute_directory_swap_cannot_publish_a_fresh_pdf(
    client, paper_repo, tmp_path, monkeypatch, change, when,
):
    data = paper_repo / "data"
    data.mkdir()
    source = data / "numbers.csv"
    source.write_bytes(b"A")
    other, saved = tmp_path / "other", tmp_path / "saved"
    other.mkdir()
    (other / source.name).write_bytes(b"B")
    observed = []

    def transient():
        before = source.stat()
        time.sleep(0.01)
        if change != "swap":
            # Exercise each ancestor in isolation, leaving the other untouched.
            sibling = (paper_repo if change == "root-entry" else data) / "transient"
            sibling.mkdir()
            sibling.rmdir()
        else:
            data.rename(saved)
            other.rename(data)
            observed.append(source.read_bytes())
            data.rename(other)
            saved.rename(data)
        assert source.read_bytes() == b"A" and source.stat().st_ctime_ns == before.st_ctime_ns

    def compile(tree, main, out):
        if when == "compiling":
            transient()
        pdf = out / "main.pdf"
        pdf.write_bytes(observed[0] if observed else source.read_bytes())
        (out / "main.fls").write_text(f"INPUT main.tex\nINPUT {source}\n")
        return latex.CompileResult(True, pdf, [], "")

    record = latex.revision.recorded_inputs

    def recorded(*args, **kwargs):
        result = record(*args, **kwargs)
        if when == "publishing":
            transient()
        return result

    monkeypatch.setattr(latex, "compile_pdf", compile)
    monkeypatch.setattr(latex.revision, "recorded_inputs", recorded)
    status = _compile(client)
    assert observed == ([b"B"] if change == "swap" else [])
    assert status["stale"] and not status["ok"] and status["pdf"] is None
    assert status["problems"][0]["kind"] == "source_changed"


@pytest.mark.parametrize("swap", ["overwrite", "rename", "link", "directory-link", "scratch-link"])
@pytest.mark.parametrize("when", ["compiling", "publishing"])
def test_transient_input_swap_cannot_publish_a_fresh_pdf(client, paper_repo, monkeypatch, swap, when):
    a = paper_repo / "a"
    b = paper_repo / "b"
    a.mkdir()
    b.mkdir()
    (a / "numbers.csv").write_bytes(b"A")
    (b / "numbers.csv").write_bytes(b"B")
    (paper_repo / "data").symlink_to("a")
    source = paper_repo / "latest.csv"
    source.symlink_to("data/numbers.csv")
    if swap in ("overwrite", "rename"):
        source = a / "numbers.csv"
    target = {"link": source, "directory-link": paper_repo / "data"}.get(swap, a / "numbers.csv")
    saved = paper_repo / "saved"
    observed = []

    def transient():
        info = target.lstat()
        time.sleep(0.01)
        if swap == "overwrite":
            target.write_bytes(b"B")
        else:
            target.rename(saved)
            if swap == "rename":
                target.write_bytes(b"B")
            else:
                target.symlink_to("b" if swap == "directory-link" else "b/numbers.csv")
        observed.append(source.read_bytes())
        if swap == "overwrite":
            target.write_bytes(b"A")
            os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        else:
            saved.replace(target)
        restored = target.lstat()
        assert (restored.st_ino, restored.st_mtime_ns) == (info.st_ino, info.st_mtime_ns)
        assert source.read_bytes() == b"A"

    def compile(tree, main, out):
        nonlocal source, target
        if swap == "scratch-link":
            source = target = tree / "latest.csv"
        if when == "compiling":
            transient()
        pdf = out / "main.pdf"
        pdf.write_bytes(source.read_bytes() if not observed else observed[0])
        (out / "main.fls").write_text(f"INPUT main.tex\nINPUT {source}\n")
        return latex.CompileResult(True, pdf, [], "")

    record = latex.revision.recorded_inputs

    def recorded(*args, **kwargs):
        result = record(*args, **kwargs)
        if when == "publishing":
            transient()
        return result

    monkeypatch.setattr(latex, "compile_pdf", compile)
    monkeypatch.setattr(latex.revision, "recorded_inputs", recorded)
    status = _compile(client)
    assert observed == [b"B"]
    assert status["stale"] and not status["ok"] and status["pdf"] is None
    assert status["problems"][0]["kind"] == "source_changed"


@pytest.mark.parametrize("change", [
    "retarget", "replace-inode", "link-to-system", "restore-after-recorder", "at-publication", "after-build",
])
def test_absolute_dependency_keeps_original_file_identity(
    client, paper_repo, git_helper, monkeypatch, change,
):
    git_helper(paper_repo, "branch", "draft")
    (paper_repo / "sections").mkdir()
    (paper_repo / "old.csv").write_text("old")
    (paper_repo / "new.csv").write_text("new")
    latest = paper_repo / "latest.csv"
    if change == "retarget":
        latest.symlink_to("old.csv")
    else:
        latest.write_text("old")

    def replace():
        replacement = paper_repo / "replacement"
        replacement.write_text("old")
        replacement.replace(latest)

    recorded_inputs = latex.revision.recorded_inputs
    saved = paper_repo / "saved"

    def record(*args, **kwargs):
        try:
            deps = recorded_inputs(*args, **kwargs)
            if change == "at-publication":
                replace()
            return deps
        finally:
            if change == "restore-after-recorder":
                saved.rename(latest)

    def compile(tree, main, out):
        path = paper_repo / "sections/../latest.csv" if change == "retarget" else latest
        pdf = out / "main.pdf"
        pdf.write_bytes(path.read_bytes())
        if change == "retarget":
            latest.unlink()
            latest.symlink_to("new.csv")
        elif change == "link-to-system":
            latest.unlink()
            latest.symlink_to("/usr/share/texlive/texmf-dist/tex/latex/base/article.cls")
        elif change == "replace-inode":
            replace()
        elif change == "restore-after-recorder":
            latest.rename(saved)
            replace()
        (out / "main.fls").write_text(f"INPUT main.tex\nINPUT {path}\n")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile)
    monkeypatch.setattr(latex.revision, "recorded_inputs", record)
    status = _compile(client, "draft")
    if change == "after-build":
        assert status["ok"] and not status["stale"]
        replace()
        assert client.get("/api/build/status?branch=draft").json()["stale"]
    else:
        assert not status["ok"] and status["stale"] and status["pdf"] is None


def test_stuck_child_stop_leaves_other_projects_free_and_preserves_retry(
    tmp_path, paper_repo, code_mirror, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor

    server = hub.Hub([], data=tmp_path / "hub")
    project = server._project(paper_repo)
    other = server._project(code_mirror)
    waiting, release = threading.Event(), threading.Event()
    calls = []

    class Stuck:
        pid = 99999999

        def poll(self):
            return None

        def terminate(self):
            calls.append("TERM")

        def kill(self):
            calls.append("KILL")

        def wait(self, timeout):
            calls.append(timeout)
            waiting.set()
            assert release.wait(timeout=3)
            raise subprocess.TimeoutExpired("galley", timeout)

    project.process = proc = Stuck()
    project.pid, project.start_ticks, project.executable = proc.pid, 123, sys.executable
    server._save()
    monkeypatch.setattr(hub, "answers", lambda sock: sock == other.socket)
    with ThreadPoolExecutor(max_workers=2) as workers:
        stop = workers.submit(server.stop, str(paper_repo))
        try:
            assert waiting.wait(timeout=1)
            assert workers.submit(server.open, str(code_mirror)).result(timeout=1) is other
            workers.submit(server.stop, str(code_mirror)).result(timeout=1)
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="Retry"):
            stop.result(timeout=1)
    assert calls == ["TERM", hub.STOP_TIMEOUT_SECONDS, "KILL", hub.KILL_TIMEOUT_SECONDS]
    assert project.process is proc and project.pid == proc.pid
    assert hub.Hub([], data=server.data).by_slug(project.slug).as_dict() == project.as_dict()
    with pytest.raises(RuntimeError, match="unresponsive"):
        server.open(str(paper_repo))
    monkeypatch.setattr(proc, "poll", lambda: -signal.SIGKILL)
    server.stop(str(paper_repo))
    assert project.pid is project.process is None


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
def test_registered_stop_timeout_escalates_and_keeps_identity_for_retry(tmp_path, paper_repo, monkeypatch):
    server = hub.Hub([], data=tmp_path / "hub")
    project = server._project(paper_repo)
    project.pid, project.start_ticks, project.executable = 99999999, 123, sys.executable
    server._save()
    calls = []
    monkeypatch.setattr(hub, "_identity", lambda *_: (123, sys.executable))
    monkeypatch.setattr(os, "pidfd_open", lambda _: os.open(os.devnull, os.O_RDONLY))
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda fd, sig: calls.append(sig))
    monkeypatch.setattr(hub, "STOP_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(hub, "KILL_TIMEOUT_SECONDS", 0.02)
    start = time.monotonic()
    with pytest.raises(RuntimeError, match="Timed out"):
        server.stop(str(paper_repo))
    assert time.monotonic() - start < 1
    assert calls == [signal.SIGTERM, signal.SIGKILL]
    assert (project.pid, project.start_ticks, project.executable) == (99999999, 123, sys.executable)
    assert hub.Hub([], data=server.data).by_slug(project.slug).as_dict() == project.as_dict()
    monkeypatch.setattr(hub, "_identity", lambda *_: None)
    server.stop(str(paper_repo))
    assert project.pid is None


def test_orphan_that_never_disappears_cannot_block_reaping(monkeypatch):
    calls = []

    class Gone:
        pid = 99999999

        def wait(self, timeout):
            assert 0 < timeout <= 1

    def no_children(pid, flags):
        assert pid == -Gone.pid and flags == os.WNOHANG
        raise ChildProcessError

    monkeypatch.setattr(settings, "_REAP_SECONDS", 0.03)
    monkeypatch.setattr(os, "waitpid", no_children)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: calls.append(sig))
    start = time.monotonic()
    settings._stop_group(Gone())
    assert time.monotonic() - start < 1
    assert calls[:3] == [signal.SIGTERM, signal.SIGKILL, 0]


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfds")
@pytest.mark.parametrize("reloaded", [False, True])
def test_hung_project_reaps_compiler_before_forced_stop(tmp_path, paper_repo, monkeypatch, reloaded):
    stamp = _sleeping_tool(tmp_path, monkeypatch, "latexmk")
    server = hub.Hub([], data=tmp_path / "hub")
    project = server.open(str(paper_repo))
    proc = project.process
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(project.socket)), base_url="http://localhost") as client:
            _start_sleeping_build(client, stamp)
        proc.send_signal(signal.SIGSTOP)
        owner = hub.Hub([], data=server.data) if reloaded else server
        monkeypatch.setattr(hub, "STOP_TIMEOUT_SECONDS", 0.15)
        stop_compilers = hub._stop_compilers
        checked = []

        def before_kill(pid):
            assert pid == proc.pid
            stop_compilers(pid)
            _assert_reaped_at_shutdown(stamp)
            checked.append(pid)

        monkeypatch.setattr(hub, "_stop_compilers", before_kill)
        owner.stop(str(paper_repo))
        assert checked == [proc.pid]
        assert proc.wait(timeout=2) == -signal.SIGKILL
        assert owner.by_slug(project.slug).pid is None
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGCONT)
        server.shutdown()


def test_private_index_cannot_finalize_an_unrelated_merge(paper_repo, git_helper):
    git_helper(paper_repo, "checkout", "-qb", "topic")
    (paper_repo / "merged").write_text("other work")
    git_helper(paper_repo, "add", "merged")
    git_helper(paper_repo, "commit", "-qm", "topic")
    git_helper(paper_repo, "checkout", "-q", "main")
    git_helper(paper_repo, "merge", "--no-ff", "--no-commit", "topic")
    original = git.head_sha(paper_repo)
    (paper_repo / "main.tex").write_text("selected")
    with pytest.raises(git.GitError, match="finish the current Git operation"):
        git.commit(paper_repo, "one file", ["main.tex"])
    assert git.head_sha(paper_repo) == original
    assert git.run(paper_repo, "diff", "--cached", "--name-only") == "merged\n"
    assert (paper_repo / ".git/MERGE_HEAD").exists()


@pytest.mark.parametrize("change", ["foreign", "backlink", "symlink"])
def test_queued_build_fails_if_registration_breaks_even_with_matching_tip(
    client, tmp_path, paper_repo, git_helper, monkeypatch, change,
):
    live = tmp_path / "draft"
    git_helper(paper_repo, "worktree", "add", "-qb", "draft", str(live))
    deps = client.app.state.deps
    src = deps.source_for("draft")
    store = deps.build_store(src, False)
    start = deps.work.start

    def queue(key, fn):
        if change == "foreign":
            live.rename(tmp_path / "moved")
            git_helper(paper_repo, "clone", "-q", "-b", "draft", str(paper_repo), str(live))
        else:
            admin = Path(git_helper(live, "rev-parse", "--absolute-git-dir").strip())
            backlink = admin / "gitdir"
            if change == "backlink":
                backlink.write_text(str(tmp_path / "other/.git") + "\n")
            else:
                backlink.rename(admin / "saved")
                backlink.symlink_to("saved")
        assert git.current_branch(live) == src.branch and git.head_sha(live) == src.tip
        start(key, fn)

    monkeypatch.setattr(deps.work, "start", queue)
    monkeypatch.setattr(latex, "snapshot_source", lambda *a, **kw: pytest.fail("unverified source"))
    assert client.post("/api/compile", json={"branch": src.branch}).status_code == 200
    slot = deps.work.state(f"compile:{src.slug}")
    client.portal.call(asyncio.wait_for, slot.task, 10)
    assert slot.state == "failed" and store.read().pdf is None
    response = client.get("/api/build/status?branch=draft")
    if change == "backlink":
        # Git now lists only a missing location for draft. A new lookup
        # sees a detached source, while the queued live job remains failed.
        assert response.status_code == 200 and response.json()["stale"]
    else:
        assert response.status_code == 409
