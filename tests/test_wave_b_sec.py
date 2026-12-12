"""Regression tests for checkout, build, subprocess and browser boundaries."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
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


def _compile(client, branch=None):
    assert client.post("/api/compile", json={"branch": branch}).status_code == 200
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = client.get("/api/build/status", params={"branch": branch} if branch else {}).json()
        if status["state"] != "running":
            return status
        time.sleep(0.02)
    pytest.fail("the build did not settle")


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
