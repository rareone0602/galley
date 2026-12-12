"""Build and patch invariants at the FastAPI boundary."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from galley import hub
from galley.app import create_app
from galley.services import files, latex, revision
from galley.services.evidence import CitationGateRequest, EvidenceLedger, VerifyCitationRequest


def _compile(client, payload=None):
    started = client.post("/api/compile", json=payload or {})
    assert started.status_code == 200, started.text
    assert started.json()["source_rev"]
    deadline = time.monotonic() + 10
    query = {"branch": payload["branch"]} if payload and "branch" in payload else {}
    while time.monotonic() < deadline:
        status = client.get("/api/compile", params=query).json()
        if status["state"] != "running":
            return status
        time.sleep(0.02)
    pytest.fail("build did not finish")


def _good_build(repo, main_tex, outdir):
    pdf = outdir / Path(main_tex).with_suffix(".pdf").name
    pdf.with_suffix(".fls").write_text(f"INPUT {main_tex}\n")
    pdf.write_bytes(b"%PDF known good")
    return latex.CompileResult(True, pdf, [], "")


def test_revision_tracks_contents_not_mtime_or_unrelated_inputs(paper_repo, git_helper):
    initial = revision.stamp(paper_repo)
    (paper_repo / "notes.md").write_text("note")
    assert revision.stamp(paper_repo) == initial
    path = paper_repo / "main.tex"
    path.touch()
    assert revision.stamp(paper_repo) == initial
    bib = paper_repo / "references.bib"
    bib.write_text("@book{one,title={First}}")
    has_bib = revision.stamp(paper_repo)
    assert has_bib != initial
    bib.unlink()
    assert revision.stamp(paper_repo) == initial
    git_helper(paper_repo, "commit", "--allow-empty", "-qm", "next revision")
    assert revision.stamp(paper_repo).split("+")[0] != initial.split("+")[0]


def test_failed_build_keeps_last_good_pdf_and_revision_after_restart(
    client, config, paper_repo, monkeypatch,
):
    monkeypatch.setattr(latex, "compile_pdf", _good_build)
    good = _compile(client)
    assert good["ok"] and not good["stale"] and good["source_rev"] == good["pdf_rev"]
    pdf = client.get("/api/pdf")
    assert pdf.content == b"%PDF known good"
    assert pdf.headers["X-Galley-Pdf-Rev"] == good["pdf_rev"]
    assert pdf.headers["X-Galley-Pdf-Stale"] == "false"

    tex = paper_repo / "main.tex"
    original = tex.read_bytes()
    tex.write_bytes(original + b"\nBroken\n")
    assert client.get("/api/compile").json()["stale"] is True

    def failed(repo, main_tex, outdir):
        result = _good_build(repo, main_tex, outdir)
        result.pdf.write_bytes(b"%PDF incomplete")
        return latex.CompileResult(False, result.pdf, [latex.Problem("error", "Broken TeX")], "log")

    monkeypatch.setattr(latex, "compile_pdf", failed)
    status = _compile(client)
    assert status["ok"] is False and status["stale"] is True
    assert status["source_rev"] != status["pdf_rev"] == good["pdf_rev"]
    assert status["problems"][0]["message"] == "Broken TeX"
    assert client.get("/api/pdf").content == pdf.content

    tex.write_bytes(original)
    with TestClient(create_app(config), base_url="http://127.0.0.1") as restarted:
        response = restarted.get("/api/pdf")
        assert response.content == pdf.content
        assert response.headers["X-Galley-Pdf-Stale"] == "true"
        assert response.headers["X-Galley-Pdf-Rev"] == good["pdf_rev"]


def test_draft_gate_blocks_before_compiler_even_for_unused_ignored_bib(client, paper_repo, monkeypatch):
    monkeypatch.setattr(latex, "compile_pdf", _good_build)
    good = _compile(client)
    (paper_repo / ".gitignore").write_text("local.bib\n")
    (paper_repo / "local.bib").write_text('@article{ai-key, title={Something}, source_origin="AI"}')

    def should_not_compile(*args):
        pytest.fail("the draft gate must stop before invoking TeX")

    monkeypatch.setattr(latex, "compile_pdf", should_not_compile)
    blocked = _compile(client)
    assert blocked["ok"] is False and blocked["stale"] is True
    assert blocked["pdf_rev"] == good["pdf_rev"]
    assert [(p["kind"], p["key"]) for p in blocked["problems"]] == [("unverified_ai_bib", "ai-key")]
    assert client.get("/api/pdf").content == b"%PDF known good"


def test_draft_gate_scans_a_branch_without_a_checkout(client, paper_repo, git_helper, monkeypatch):
    git_helper(paper_repo, "checkout", "-qb", "draft")
    (paper_repo / "refs.bib").write_text("@misc{branch-key,title={Unverified},source_origin={ai}}")
    git_helper(paper_repo, "add", "refs.bib")
    git_helper(paper_repo, "commit", "-qm", "branch bibliography")
    git_helper(paper_repo, "checkout", "-q", "main")
    monkeypatch.setattr(latex, "compile_pdf", lambda *a: pytest.fail("the branch bibliography must be checked"))
    result = _compile(client, {"branch": "draft"})
    assert result["stale"] and result["pdf_rev"] is None
    assert result["problems"][0]["key"] == "branch-key"


@pytest.mark.parametrize("live", [False, True])
def test_draft_gate_reads_the_target_branch_ledger(client, paper_repo, tmp_path, git_helper, monkeypatch, live):
    branch = tmp_path / "draft"
    git_helper(paper_repo, "worktree", "add", "-qb", "draft", str(branch))
    (branch / ".galley").mkdir()
    (branch / ".galley" / "evidence.json").write_text(json.dumps({
        "entries": [{"bib_key": "ledger-only", "source_origin": "ai"}],
    }))
    (branch / "refs.bib").write_text("@misc{ledger-only,title={An unverified item}}")
    if not live:
        git_helper(branch, "add", "-f", ".galley/evidence.json", "refs.bib")
        git_helper(branch, "commit", "-qm", "Register the branch citation")
        git_helper(paper_repo, "worktree", "remove", str(branch))

    monkeypatch.setattr(latex, "compile_pdf", lambda *a: pytest.fail("the branch ledger must be checked"))
    status = _compile(client, {"branch": "draft"})
    assert not status["ok"]
    assert [(p["kind"], p["key"]) for p in status["problems"]] == [("unverified_ai_bib", "ledger-only")]


@pytest.mark.parametrize("live", [False, True])
def test_older_branch_does_not_inherit_accepted_citations(client, paper_repo, tmp_path, git_helper, monkeypatch, live):
    bib = paper_repo / "refs.bib"
    bib.write_text("")
    ledger = paper_repo / ".galley" / "evidence.json"
    ledger.parent.mkdir()
    ledger.write_text('{"entries": []}')
    git_helper(paper_repo, "add", "-f", "refs.bib", ".galley/evidence.json")
    git_helper(paper_repo, "commit", "-qm", "Paper before the citation")
    git_helper(paper_repo, "branch", "older")
    if live:
        branch_tree = tmp_path / "older"
        git_helper(paper_repo, "worktree", "add", str(branch_tree), "older")

    bib.write_text("@misc{recent,title={Accepted citation},doi={10.1234/example},source_origin={ai}}")
    accepted = EvidenceLedger(
        paper_repo, lambda _: "@misc{canonical,title={Accepted citation},doi={10.1234/example}}",
    )
    assert accepted.verify(VerifyCitationRequest(bib_key="recent", source_origin="ai")).record_verified
    assert accepted.listing().entries[0].bib_key == "recent"

    monkeypatch.setattr(latex, "compile_pdf", _good_build)
    status = _compile(client, {"branch": "older"})
    assert status["ok"] and status["problems"] == []
    if live:
        older = EvidenceLedger(branch_tree)
        assert older.listing().entries == []
        assert older.gate(CitationGateRequest()).draft_ok


@pytest.mark.parametrize("checkout", ["accepted", "detached", "live"])
def test_compile_snapshot_strips_external_bibliography_links(
    client, paper_repo, tmp_path, git_helper, monkeypatch, checkout,
):
    external = tmp_path / "bibliography"
    external.mkdir()
    bib = external / "refs.bib"
    bib.write_text("@misc{external,title={Unverified},source_origin={ai}}")
    root = paper_repo
    branch = None
    if checkout != "accepted":
        branch = "draft"
        root = tmp_path / branch
        git_helper(paper_repo, "worktree", "add", "-qb", branch, str(root))
    (root / "external.bib").symlink_to(bib)
    (root / "external-dir").symlink_to("../bibliography", target_is_directory=True)
    (root / "local.bib").write_text("@misc{local,title={An author source}}")
    (root / "internal.bib").symlink_to(root / "local.bib" if checkout != "detached" else "local.bib")
    if checkout == "detached":
        git_helper(root, "add", "-A")
        git_helper(root, "commit", "-qm", "Add the bibliography links")
        git_helper(paper_repo, "worktree", "remove", str(root))

    def compile_snapshot(tree, main_tex, outdir):
        for name in ("external.bib", "external-dir"):
            assert not (tree / name).exists() and not (tree / name).is_symlink()
        assert (tree / "internal.bib").resolve() == tree / "local.bib"
        return _good_build(tree, main_tex, outdir)

    monkeypatch.setattr(latex, "compile_pdf", compile_snapshot)
    status = _compile(client, {"branch": branch} if branch else None)
    assert status["ok"], status["problems"]
    assert bib.is_file()


def _patch(client, path="main.tex", **overrides):
    opened = client.get("/api/file", params={"path": path}).json()
    return {
        "path": path, "base_rev": opened["source_rev"], "base_fingerprint": opened["fingerprint"],
        "line_start": 1, "line_end": 1, "expected_original": opened["content"].splitlines()[0],
        "replacement": "replacement", **overrides,
    }


@pytest.mark.parametrize("conflict", ["file", "line", "revision", "deleted"])
def test_stale_patch_returns_typed_conflict(client, paper_repo, conflict):
    path = paper_repo / "notes.tex"
    path.write_bytes(b"original\r\nkeep\r\n")
    request = _patch(client, "notes.tex")
    if conflict == "line":
        request["expected_original"] = "something else"
    elif conflict == "file":
        path.write_bytes(b"concurrent edit\r\nkeep\r\n")
        request["base_rev"] = revision.stamp(paper_repo)
    elif conflict == "revision":
        (paper_repo / "new.bib").write_text("@book{one,title={First}}")
    else:
        path.unlink()
    before = path.read_bytes() if path.exists() else None
    response = client.post("/api/files/patch", json=request)
    assert response.status_code == 409
    assert response.json() == {
        "detail": "The revision, file, or selected lines changed. Reload before applying.",
        "current_rev": revision.stamp(paper_repo),
        "current_fingerprint": files.digest(before.decode() if before else ""),
    }
    assert (path.read_bytes() if path.exists() else None) == before


def test_patch_preserves_crlf_and_serializes_competing_requests(client, paper_repo):
    path = paper_repo / "notes.tex"
    path.write_bytes(b"original\r\nkeep\r\n")
    path.chmod(0o640)
    request = _patch(client, "notes.tex", replacement="first\nsecond")
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda _: client.post("/api/files/patch", json=request), range(2)))
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    result = b"first\r\nsecond\r\nkeep\r\n"
    assert path.read_bytes() == result
    assert path.stat().st_mode & 0o777 == 0o640
    success, = (reply for reply in replies if reply.status_code == 200)
    assert success.json() == {
        "ok": True, "new_rev": revision.stamp(paper_repo), "new_fingerprint": files.digest(result.decode()),
    }


def _before_final_write_check(monkeypatch, redirect):
    replace_at = files._replace_at

    def replace_with_edit(directory, name, data, mode, *, check=None, **kwargs):
        assert check is not None

        def check_after_edit():
            redirect()
            check()

        replace_at(directory, name, data, mode, check=check_after_edit, **kwargs)

    monkeypatch.setattr(files, "_replace_at", replace_with_edit)


@pytest.mark.parametrize("save", ["replace", "in_place", "same_contents"])
def test_patch_conflicts_with_an_external_save_after_its_temporary_file_is_written(
    client, paper_repo, monkeypatch, save,
):
    path = paper_repo / "notes.tex"
    path.write_text("original\n")
    request = _patch(client, "notes.tex")
    external_text = "original\n" if save == "same_contents" else "external\n"

    def editor_save():
        info = path.stat()
        replacement = path if save == "in_place" else path.with_suffix(".swap")
        replacement.write_text(external_text)
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        if replacement != path:
            replacement.replace(path)

    _before_final_write_check(monkeypatch, editor_save)
    response = client.post("/api/files/patch", json=request)
    assert response.status_code == 409, response.text
    assert response.json()["current_fingerprint"] == files.digest(external_text)
    assert path.read_text() == external_text
    assert not list(paper_repo.glob(".galley-upload-*"))


@pytest.mark.parametrize("save_during_restore", [False, True])
def test_patch_restores_external_saves_that_race_atomic_exchange(client, paper_repo, monkeypatch, save_during_restore):
    path = paper_repo / "notes.tex"
    path.write_text("original\n")
    request = _patch(client, "notes.tex")
    exchange_at = files._exchange_at
    exchanges = 0

    def exchange_with_editor_save(directory, first, second):
        nonlocal exchanges
        exchanges += 1
        if exchanges == 1 or (exchanges == 2 and save_during_restore):
            editor_file = path.with_suffix(".swp")
            editor_file.write_text("first external save\n" if exchanges == 1 else "second external save\n")
            editor_file.replace(path)
        exchange_at(directory, first, second)

    monkeypatch.setattr(files, "_exchange_at", exchange_with_editor_save)
    response = client.post("/api/files/patch", json=request)
    assert exchanges == 2
    assert response.status_code == 409, response.text
    assert path.read_text() == "first external save\n"
    assert response.json()["current_fingerprint"] == files.digest(path.read_text())
    copies = list(paper_repo.glob(".galley-upload-*.conflict"))
    if save_during_restore:
        copy, = copies
        assert copy.read_text() == "second external save\n"
        assert copy.name in response.json()["detail"]
    else:
        assert not copies


@pytest.mark.parametrize("swap_at", ["before_exchange", "after_exchange_check"])
def test_patch_rolls_back_if_the_parent_moves_during_exchange(client, paper_repo, monkeypatch, swap_at):
    parent = paper_repo / "sections"
    parent.mkdir()
    path = parent / "notes.tex"
    original = "original\n"
    live = "new directory contents\n"
    path.write_text(original)
    request = _patch(client, "sections/notes.tex")
    moved = paper_repo / "moved-sections"
    exchange_at = files._exchange_at
    matching_stat = files._FileVersion.matching_stat

    def swap_parent():
        parent.rename(moved)
        parent.mkdir()
        path.write_text(live)

    def exchange_with_parent_swap(directory, first, second):
        if not moved.exists():
            swap_parent()
        exchange_at(directory, first, second)

    def match_with_parent_swap(version, directory, name, **kwargs):
        matched = matching_stat(version, directory, name, **kwargs)
        if not moved.exists():
            swap_parent()
        return matched

    if swap_at == "before_exchange":
        monkeypatch.setattr(files, "_exchange_at", exchange_with_parent_swap)
    else:
        monkeypatch.setattr(files._FileVersion, "matching_stat", match_with_parent_swap)

    response = client.post("/api/files/patch", json=request)
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "The revision, file, or selected lines changed. Reload before applying.",
        "current_rev": revision.stamp(paper_repo),
        "current_fingerprint": files.digest(live),
    }
    assert path.read_text() == live
    assert (moved / path.name).read_text() == original
    assert not list(moved.glob(".galley-upload-*"))


@pytest.mark.parametrize(("error", "persistent"), [
    (PermissionError, False), (PermissionError, True), (OSError, False), (RuntimeError, False),
])
def test_patch_rolls_back_if_destination_verification_raises(client, paper_repo, monkeypatch, error, persistent):
    path = paper_repo / "notes.tex"
    original = "original\n"
    path.write_text(original)
    request = _patch(client, path.name)
    parent_fd = files.pinned_parent
    stamp = revision.stamp
    denied = False

    @contextmanager
    def fail_after_exchange(target, *, create=False):
        nonlocal denied
        if target == path and ((persistent and denied) or path.read_text() == "replacement\n"):
            denied = True
            raise error("destination verification failed")
        with parent_fd(target, create=create) as directory:
            yield directory

    def stamp_if_accessible(repo):
        if persistent and denied:
            raise error("current revision unavailable")
        return stamp(repo)

    monkeypatch.setattr(files, "pinned_parent", fail_after_exchange)
    monkeypatch.setattr(revision, "stamp", stamp_if_accessible)
    if issubclass(error, OSError):
        response = client.post("/api/files/patch", json=request)
        assert response.status_code == 409, response.text
        assert response.json() == {
            "detail": "The revision, file, or selected lines changed. Reload before applying.",
            "current_rev": "" if persistent else request["base_rev"],
            "current_fingerprint": files.digest("" if persistent else original),
        }
    else:
        with pytest.raises(error, match="destination verification failed"):
            client.post("/api/files/patch", json=request)

    assert denied and path.read_text() == original
    assert not list(paper_repo.glob(".galley-upload-*"))


@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_patch_rolls_back_if_result_revision_cannot_be_read(client, paper_repo, monkeypatch, error):
    path = paper_repo / "notes.tex"
    original = "original\n"
    path.write_text(original)
    request = _patch(client, path.name)
    stamp = revision.stamp

    def fail_when_replacement_is_live(repo):
        if path.read_text() == "replacement\n":
            raise error("result revision unavailable")
        return stamp(repo)

    monkeypatch.setattr(revision, "stamp", fail_when_replacement_is_live)
    response = client.post("/api/files/patch", json=request)
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "The revision, file, or selected lines changed. Reload before applying.",
        "current_rev": request["base_rev"],
        "current_fingerprint": files.digest(original),
    }
    assert path.read_text() == original
    assert not list(paper_repo.glob(".galley-upload-*"))


@pytest.mark.parametrize("save", ["content", "metadata", "both_files"])
def test_patch_preserves_editor_writes_to_displaced_fd_during_result_revision(client, paper_repo, monkeypatch, save):
    path = paper_repo / "notes.tex"
    original = b"original\n"
    path.write_bytes(original)
    path.chmod(0o600)
    request = _patch(client, path.name)
    stamp = revision.stamp
    author_text = b"authored\n"
    other_text = b"Another editor's save\n"

    with path.open("r+b", buffering=0) as editor:
        def finish_save_during_revision(repo):
            if path.read_bytes() == b"replacement\n":
                info = os.fstat(editor.fileno())
                assert not os.path.samestat(info, path.stat())
                if save == "metadata":
                    os.fchmod(editor.fileno(), 0o640)
                else:
                    editor.write(author_text)
                    os.utime(editor.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
                if save == "both_files":
                    incoming = path.with_suffix(".swap")
                    incoming.write_bytes(other_text)
                    incoming.replace(path)
            return stamp(repo)

        monkeypatch.setattr(revision, "stamp", finish_save_during_revision)
        response = client.post("/api/files/patch", json=request)

    assert response.status_code == 409, response.text
    assert response.json()["current_fingerprint"] == files.digest(path.read_bytes().decode())
    assert response.json()["current_rev"] == stamp(paper_repo)
    copies = list(paper_repo.glob(".galley-upload-*.conflict"))
    if save == "both_files":
        copy, = copies
        assert path.read_bytes() == other_text and copy.read_bytes() == author_text
        assert copy.name in response.json()["detail"]
    else:
        assert path.read_bytes() == (original if save == "metadata" else author_text)
        assert path.stat().st_mode & 0o777 == (0o640 if save == "metadata" else 0o600)
        assert not copies


@pytest.mark.parametrize("operation", ["patch", "save"])
def test_content_writes_refuse_a_parent_directory_replaced_by_a_link(
    client, paper_repo, tmp_path, monkeypatch, operation,
):
    parent = paper_repo / "sections"
    parent.mkdir()
    (parent / "notes.tex").write_text("original\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.tex").write_text("outside\n")
    rel = "sections/notes.tex"
    request = _patch(client, rel)
    moved = paper_repo / "previous-sections"

    def redirect():
        parent.rename(moved)
        parent.symlink_to(outside, target_is_directory=True)

    _before_final_write_check(monkeypatch, redirect)
    if operation == "patch":
        response = client.post("/api/files/patch", json=request)
        assert "current_fingerprint" in response.json()
    else:
        response = client.put(f"/api/files/{rel}", json={"content": "new", "if_match": request["base_fingerprint"]})
    assert response.status_code == 409, response.text
    assert (outside / "notes.tex").read_text() == "outside\n"
    assert (moved / "notes.tex").read_text() == "original\n"
    assert not list(moved.glob(".galley-upload-*"))


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/sessions"), ("POST", "/api/sessions"),
    ("POST", "/api/sessions/old/message"), ("GET", "/api/sessions/old/events"),
    ("POST", "/api/quick"), ("POST", "/api/quick/warm"),
])
def test_chat_routes_are_gone(client, method, path):
    assert client.request(method, path).status_code == 404


def test_remote_hub_proxy_and_registry_are_gone(tmp_path):
    with TestClient(hub.create_app(hub.Hub([], data=tmp_path)), base_url="http://127.0.0.1") as client:
        for path in ("/m/old", "/m/old/hub/repos", "/hub/reach"):
            assert client.get(path).status_code == 404
        for path in ("/hub/machines", "/hub/forget"):
            assert client.post(path, json={}).status_code == 404
        assert "machines" not in client.get("/hub/repos").json()
        assert "/m/" not in client.get("/").text


def test_openapi_export_is_deterministic_and_does_not_prepare_state(config):
    script = Path(__file__).resolve().parents[1] / "scripts" / "export_openapi.py"
    # Point at a state directory that is absent even though loading the fixture
    # configuration itself created its original state directory.
    absent = config.source.parent / "absent-state"
    config.source.write_text(config.source.read_text().replace(str(config.paths.state_dir), str(absent)))
    args = [sys.executable, str(script), "--config", str(config.source)]
    one = subprocess.check_output(args)
    two = subprocess.check_output(args)
    assert one == two and not absent.exists()
    document = json.loads(one)
    assert document["openapi"].startswith("3.1.")
    paths = document["paths"]
    assert "/api/sessions" not in paths
    assert paths["/api/files/patch"]["post"]["responses"]["409"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/StalePatchError",
    }
    assert paths["/api/pdf"]["get"]["responses"]["200"]["content"]["application/pdf"]["schema"]["format"] == "binary"
    for endpoint in ("quick/action", "files/patch", "evidence/verify", "evidence/passage", "evidence/confirm", "evidence/gate"):
        operation = paths[f"/api/{endpoint}"]["post"]
        assert "$ref" in operation["requestBody"]["content"]["application/json"]["schema"]
        assert "$ref" in operation["responses"]["200"]["content"]["application/json"]["schema"]


def test_edit_during_compile_cannot_publish_a_new_pdf(client, paper_repo, monkeypatch):
    monkeypatch.setattr(latex, "compile_pdf", _good_build)
    original = _compile(client)["pdf_rev"]

    def compile_during_edit(repo, main_tex, outdir):
        assert (repo / main_tex).read_bytes() == (paper_repo / main_tex).read_bytes()
        tex = paper_repo / main_tex
        tex.write_text(tex.read_text() + "source changed while compiling")
        assert (repo / main_tex).read_bytes() != tex.read_bytes()
        pdf = outdir / Path(main_tex).with_suffix(".pdf").name
        pdf.write_bytes(b"%PDF superseded")
        return latex.CompileResult(True, pdf, [], "")

    monkeypatch.setattr(latex, "compile_pdf", compile_during_edit)
    assert _compile(client)["problems"][0]["kind"] == "source_changed"
    status = client.get("/api/build/status").json()
    assert status["stale"] and status["pdf_rev"] == original
    assert client.get("/api/pdf").content == b"%PDF known good"


def test_pruned_api_posts_stay_404_with_a_built_ui(config, tmp_path, monkeypatch):
    import galley.app as composer

    dist = tmp_path / "ui-dist"
    dist.mkdir()
    (dist / "index.html").write_text("Galley")
    monkeypatch.setattr(composer, "UI_DIST", dist)
    with TestClient(composer.create_app(config), base_url="http://127.0.0.1") as client:
        assert client.get("/").text == "Galley"
        assert client.post("/api/sessions", json={}).status_code == 404
        assert client.post("/api/quick/warm").status_code == 404


def test_live_checkout_rename_is_built_as_seen_on_disk(
    client, tmp_path, paper_repo, git_helper, monkeypatch,
):
    (paper_repo / "before.tex").write_text("old file")
    git_helper(paper_repo, "add", "before.tex")
    git_helper(paper_repo, "commit", "-qm", "before the rename")
    other = tmp_path / "external-tree"
    git_helper(paper_repo, "worktree", "add", "-qb", "draft", str(other))
    git_helper(other, "mv", "before.tex", "after.tex")

    def verify_checkout(repo, main_tex, outdir):
        assert not (repo / "before.tex").exists()
        assert (repo / "after.tex").read_text() == "old file"
        return _good_build(repo, main_tex, outdir)

    monkeypatch.setattr(latex, "compile_pdf", verify_checkout)
    status = _compile(client, {"branch": "draft"})
    assert status["ok"] and not status["stale"]


def test_a_real_build_serves_synctex_from_its_snapshot(client):
    import shutil

    if shutil.which("latexmk") is None:
        pytest.skip("latexmk is not installed")
    status = _compile(client)
    assert status["ok"], status["problems"]
    assert client.get("/api/pdf").content.startswith(b"%PDF")
    mapped = client.get("/api/synctex/view", params={"path": "main.tex", "line": 4})
    assert mapped.status_code == 200, mapped.text
    assert mapped.json()["areas"]


def test_editing_a_build_dependency_makes_the_pdf_stale(client, paper_repo, monkeypatch):
    monkeypatch.setattr(latex, "compile_pdf", _good_build)
    good = _compile(client)
    assert good["ok"] and not good["stale"]
    for extension in ("sty", "cls", "bst", "bbx", "cbx", "def", "cfg"):
        dependency = paper_repo / f"local.{extension}"
        dependency.write_text("% local dependency\n")
        added = client.get("/api/build/status").json()
        assert added["source_rev"] != good["source_rev"] and added["stale"], extension
        dependency.write_text("% edited dependency\n")
        edited = client.get("/api/build/status").json()
        assert edited["source_rev"] != added["source_rev"] and edited["stale"], extension
        assert edited["pdf_rev"] == good["pdf_rev"]
        dependency.unlink()


def test_accepted_generation_cleanup_cannot_remove_a_branch_named_build(
    client, config, paper_repo, git_helper, monkeypatch,
):
    git_helper(paper_repo, "branch", "build")
    monkeypatch.setattr(latex, "compile_pdf", _good_build)
    branch = _compile(client, {"branch": "build"})
    assert branch["ok"]
    branch_pdf = Path(branch["pdf"])
    accepted_dir = config.paths.state_dir / "build" / "generations"
    assert not branch_pdf.is_relative_to(accepted_dir)

    for _ in range(3):
        assert _compile(client)["ok"]
    assert len(list(accepted_dir.glob("build-????????"))) == 2
    assert branch_pdf.is_file()
    result = client.get("/api/pdf", params={"branch": "build"})
    assert result.content == b"%PDF known good"
    assert result.headers["X-Galley-Pdf-Rev"] == branch["pdf_rev"]
