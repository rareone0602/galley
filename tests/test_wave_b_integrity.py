"""Data integrity at the review, confirmation and rebase boundaries."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from galley.segment.diff import apply_ops, diff_text
from galley.services import files, git, publish, source, worktree


@pytest.mark.parametrize("name", ["verbatim", "Verbatim*", "lstlisting", "minted", "code", "filecontents*"])
def test_literal_whitespace_is_a_separate_decision(name):
    code = f"\\begin{{{name}}}\n    run()\n\\end{{{name}}}\n"
    old = "Keep  this.\r\n" + code + "Before.\n"
    new = "Keep this.\n" + code.replace("    ", "\t") + "After.\n"
    ops = diff_text(old, new)
    assert [op.type for op in ops] == ["equal", "change", "change"]
    assert ops[1].old == code
    assert apply_ops(ops, set()) == old
    assert apply_ops(ops, {2}) == old.replace("Before", "After")
    assert apply_ops(ops, {1, 2}) == new.replace("Keep this.\n", "Keep  this.\r\n")


def test_inline_literal_whitespace_is_reviewable():
    assert diff_text(r"See \verb|a  b|.", r"See \verb|a b|.")[0].type == "change"


@pytest.fixture
def live(paper_repo, tmp_path, git_helper):
    tree = tmp_path / "other"
    git_helper(paper_repo, "worktree", "add", "-q", "-b", "other", str(tree))
    return tree


def _diff(client, branch="other", **params):
    return client.get("/api/diff", params={"branch": branch, **params})


@pytest.mark.parametrize("tracked", [True, False])
def test_external_links_are_not_read_even_to_count_untracked_lines(
    client, config, live, tmp_path, tracked, monkeypatch,
):
    target = tmp_path / "private"
    target.write_text("private contents\n")
    link = live / ("main.tex" if tracked else "new.tex")
    link.unlink(missing_ok=True)
    link.symlink_to(target)
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path.resolve() != target, "external content must never be opened"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    src = source.find(config, {}, "other")
    with pytest.raises(ValueError):
        src.read(link.name)
    entry, = _diff(client).json()["files"]
    assert not entry["editable"] and not entry["ops"]
    assert entry["added"] is None
    assert client.get("/api/branches").status_code == 200


def test_replacing_a_resolved_parent_with_a_link_cannot_redirect_a_read(
    config, live, tmp_path, monkeypatch,
):
    sub = live / "section"
    sub.mkdir()
    (sub / "a.tex").write_text("safe")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.tex").write_text("outside")
    src = source.find(config, {}, "other")
    resolve = files.editable_path

    def swap(root, rel):
        result = resolve(root, rel)
        sub.rename(live / "previous")
        sub.symlink_to(outside)
        return result

    monkeypatch.setattr(files, "editable_path", swap)
    with pytest.raises((OSError, ValueError)):
        src.read("section/a.tex")


@pytest.mark.parametrize("obstacle", ["dirty", "locked"])
def test_failed_cleanup_leaves_worktree_and_branch_intact(client, paper_repo, git_helper, obstacle):
    tree = worktree.create(paper_repo, "keep", "main")
    if obstacle == "dirty":
        (tree.path / "uncommitted").write_text("only copy")
    else:
        git_helper(paper_repo, "worktree", "lock", str(tree.path))
    response = client.delete("/api/branches", params={"branch": tree.branch})
    assert response.status_code == 409
    assert git.branch_exists(paper_repo, tree.branch)
    assert (tree.path / "main.tex").exists()
    if obstacle == "dirty":
        assert (tree.path / "uncommitted").read_text() == "only copy"


@pytest.mark.parametrize("impostor", ["symlink", "foreign", "attached", "borrowed-gitdir"])
def test_build_never_resets_a_different_checkout(
    config, paper_repo, git_helper, tmp_path, impostor,
):
    git_helper(paper_repo, "branch", "proposal")
    src = source.find(config, {}, "proposal")
    path = source.built_in(config, src)
    path.parent.mkdir(parents=True, exist_ok=True)
    if impostor == "symlink":
        path.symlink_to(paper_repo)
    elif impostor == "foreign":
        git_helper(paper_repo, "clone", "-q", str(paper_repo), str(path))
    elif impostor == "attached":
        git_helper(paper_repo, "worktree", "add", "-q", "-b", "manual", str(path))
    else:
        source.build_tree(config, src)
        other = tmp_path / "different"
        git_helper(paper_repo, "worktree", "add", "--detach", str(other))
        (path / ".git").write_bytes((other / ".git").read_bytes())
    (path / "mine").write_text("only copy")
    with pytest.raises((ValueError, git.GitError)):
        source.build_tree(config, src)
    assert (path / "mine").read_text() == "only copy"


def test_disposable_checkout_can_be_refreshed(config, paper_repo, git_helper):
    git_helper(paper_repo, "branch", "proposal")
    src = source.find(config, {}, "proposal")
    path = source.build_tree(config, src)
    (path / "stale").write_text("generated")
    assert source.build_tree(config, src) == path
    assert not (path / "stale").exists()


def _commit_and_detach(repo, live, git_helper):
    git_helper(live, "add", "-A")
    git_helper(live, "commit", "-qm", "proposal")
    git_helper(repo, "worktree", "remove", str(live))


def test_diff_reads_a_single_commit_even_when_the_branch_moves(
    client, paper_repo, live, git_helper, monkeypatch,
):
    (live / "main.tex").write_bytes(b"Proposed.\r\n")
    _commit_and_detach(paper_repo, live, git_helper)
    changed = source.Source.changed

    def move_after_listing(src):
        entries = changed(src)
        git_helper(paper_repo, "branch", "-f", "other", "main")
        return entries

    monkeypatch.setattr(source.Source, "changed", move_after_listing)
    result = _diff(client).json()
    entry, = result["files"]
    assert "".join(op["new"] for op in entry["ops"]) == "Proposed.\r\n"
    assert result["state"] != _diff(client).json()["state"]


@pytest.mark.parametrize("side", ["base", "proposal"])
def test_unreadable_blob_is_a_server_error_not_a_deletion(
    client, paper_repo, live, git_helper, monkeypatch, side,
):
    (live / "main.tex").write_text("Changed.\n")
    _commit_and_detach(paper_repo, live, git_helper)
    broken = git_helper(paper_repo, "rev-parse", ("main" if side == "base" else "other") + ":main.tex").strip()
    read = source.git_bytes

    def fail_read(repo, *args):
        if "cat-file" in args and broken in args:
            raise git.GitError(list(args), 128, "simulated object read failure")
        return read(repo, *args)

    monkeypatch.setattr(source, "git_bytes", fail_read)
    result = _diff(client)
    assert result.status_code == 500
    assert "files" not in result.json()


def test_actual_commit_absence_is_a_deletion_or_a_new_file(client, paper_repo, live, git_helper):
    (live / "main.tex").unlink()
    (live / "added[1].tex").write_text("New.\n")
    _commit_and_detach(paper_repo, live, git_helper)
    added, removed = _diff(client).json()["files"]
    assert added["editable"] and not added["yours_moved"]
    assert added["ops"][0]["new"] == "New.\n"
    assert removed["deleted"] and not removed["editable"] and not removed["ops"]


@pytest.mark.parametrize("side", ["working", "live", "commit"])
@pytest.mark.parametrize("bad", ["latin1", "nul", "large", "figure"])
def test_both_sides_must_be_editable(client, paper_repo, live, git_helper, side, bad):
    rel = "figure.svg" if bad == "figure" else "main.tex"
    raw = {"latin1": b"Caf\xe9", "nul": b"Text\0Data", "large": b"x" * (files.MAX_TEXT_BYTES + 1),
           "figure": b"<svg/>"}[bad]
    (live / rel).write_bytes(b"Changed.\n" if side == "working" else raw)
    if side == "working":
        (paper_repo / rel).write_bytes(raw)
        assert client.get("/api/segments", params={"path": rel}).status_code == 400
    if side == "commit":
        _commit_and_detach(paper_repo, live, git_helper)
    entry, = _diff(client).json()["files"]
    assert not entry["editable"] and not entry["ops"] and not entry["deleted"]
    assert "read-only" in entry["read_only_reason"].lower()
    if bad == "latin1":
        assert "UTF-8" in entry["read_only_reason"]


def test_strict_diff_preserves_working_bytes_and_fingerprint(client, paper_repo, live):
    old = "Keep  this.\r\nBefore.\r\n"
    (paper_repo / "main.tex").write_bytes(old.encode())
    (live / "main.tex").write_bytes(b"Keep this.\nAfter.\n")
    entry, = _diff(client).json()["files"]
    assert entry["sha"] == files.digest(old)
    assert "".join(op["old"] for op in entry["ops"]) == old


@pytest.mark.parametrize("kind", [
    "binary", "add-add-binary", "modify-delete", "delete-modify", "symlink", "mode",
    "latin1-stage", "binary-driver", "binary-default", "latin1-working", "nul-working", "marker", "text",
])
def test_continue_stages_only_resolved_text(config, paper_repo, git_helper, kind):
    repo = paper_repo
    target = repo / "conflict [1].tex"

    def save(side):
        target.unlink(missing_ok=True)
        if (side, kind) in {
            ("base", "add-add-binary"), ("upstream", "delete-modify"), ("local", "modify-delete"),
        }:
            pass
        elif kind == "symlink":
            target.symlink_to(side + ".tex")
        else:
            data = side.encode()
            if kind in ("binary", "add-add-binary"):
                data += b"\x00"
            if kind == "latin1-stage" and side == "local":
                data += b"\xe9"
            target.write_bytes(data + b"\n")
            if kind == "mode" and side == "upstream":
                target.chmod(0o755)
        git_helper(repo, "add", "-A")
        git_helper(repo, "commit", "-qm", side, "--allow-empty")

    if kind == "binary-driver":
        (repo / ".gitattributes").write_text("*.tex binary\n")
    if kind == "binary-default":
        git_helper(repo, "config", "merge.default", "binary")
    save("base")
    git_helper(repo, "checkout", "-qb", "upstream")
    save("upstream")
    git_helper(repo, "checkout", "-q", "main")
    save("local")
    with pytest.raises(git.GitError):
        git.run(repo, "rebase", "upstream")
    before = git_helper(repo, "ls-files", "-u", "-z")
    assert before and target.name in before
    if kind in ("text", "mode", "latin1-stage", "binary"):
        target.write_bytes("Resolved π.\n".encode())
    elif kind == "latin1-working":
        target.write_bytes(b"r\xe9solu\n")
    elif kind == "nul-working":
        target.write_bytes(b"resolved\0\n")
    elif kind == "marker":
        target.write_text("First.\n||||||| base\nLast.\n")

    result = publish.continue_rebase(config)
    if kind == "text":
        assert result.ok, result.message
        assert git_helper(repo, "show", f"HEAD:{target.name}") == "Resolved π.\n"
    else:
        assert not result.ok and result.conflicts == [target.name]
        assert git_helper(repo, "ls-files", "-u", "-z") == before


def _evidence_setup(client, opaque=False):
    record = {
        "bib_key": "result", "registry": "manual", "resolved_id": "catalog-1",
        "canonical_bib": "@book{result,title={A result}}", "version_label": "v1",
    }
    client.post("/api/evidence/verify", json=record).raise_for_status()
    locator = {
        "bib_key": "result", "claim_span_id": "main.tex#L3", "passage_quote": "The passage.",
        "page_or_section": "Section 1", "version_label": "v1",
    }
    if opaque:
        locator.update(claim_span_id="opaque", claim_text="The claim.")
    entry = client.post("/api/evidence/passage", json=locator).json()
    link, = entry["claims"]
    confirmation = {
        **locator, "claim_hash": link["claim_hash"], "registry": entry["registry"],
        "resolved_id": entry["resolved_id"], "confirmed": True,
    }
    return record, locator, confirmation


@pytest.mark.parametrize("change", ["live", "refresh", "opaque", "passage", "location", "version", "identity"])
def test_confirmation_cannot_follow_a_mutated_claim_or_passage(client, paper_repo, change):
    record, locator, stale = _evidence_setup(client, opaque=change == "opaque")
    if change in ("live", "refresh"):
        tex = paper_repo / "main.tex"
        tex.write_text(tex.read_text().replace("three benchmarks", "four benchmarks"))
        if change == "refresh":
            client.get("/api/evidence").raise_for_status()
    else:
        if change == "version":
            record["version_label"] = locator["version_label"] = "v2"
        elif change == "identity":
            record["resolved_id"] = "catalog-2"
        elif change == "opaque":
            locator["claim_text"] = "A different claim."
        elif change == "passage":
            locator["passage_quote"] = "Another passage."
        elif change == "location":
            locator["page_or_section"] = "Section 2"
        client.post("/api/evidence/verify", json=record).raise_for_status()
        client.post("/api/evidence/passage", json=locator).raise_for_status()
    result = client.post("/api/evidence/confirm", json=stale)
    assert result.status_code == 409 and "Refresh" in result.json()["detail"]
    current = client.get("/api/evidence").json()["entries"][0]["claims"][0]
    assert not current["author_confirmed"]
    if change in ("live", "refresh"):
        assert "four benchmarks" in current["claim_text"]
    if change == "opaque":
        assert current["claim_text"] == "A different claim."
    fresh = {**stale, **locator, "claim_hash": current["claim_hash"], "resolved_id": record["resolved_id"]}
    assert client.post("/api/evidence/confirm", json=fresh).json()["claims"][0]["author_confirmed"]
    stale["confirmed"] = False
    assert client.post("/api/evidence/confirm", json=stale).status_code == 409
    assert client.get("/api/evidence").json()["entries"][0]["claims"][0]["author_confirmed"]


def test_confirmation_requires_every_precondition(client):
    _, _, valid = _evidence_setup(client)
    for field in ("claim_hash", "passage_quote", "page_or_section", "version_label", "registry", "resolved_id"):
        incomplete = {key: value for key, value in valid.items() if key != field}
        assert client.post("/api/evidence/confirm", json=incomplete).status_code == 422
    assert not client.get("/api/evidence").json()["entries"][0]["claims"][0]["author_confirmed"]


def test_review_build_mirrors_safe_inputs_and_never_follows_replaced_links(
    config, live, tmp_path, monkeypatch,
):
    (live / ".gitignore").write_text("ignored.tex\n")
    ignored = live / "ignored.tex"
    ignored.write_text("local\n")
    outside = tmp_path / "external.tex"
    outside.write_text("external\n")
    (live / "external.tex").symlink_to(outside)
    src = source.find(config, {}, "other")
    checkout = source.build_tree(config, src, review=True)
    assert (checkout / "ignored.tex").read_text() == "local\n"
    assert not (checkout / "external.tex").exists()
    original = os.open

    def swap(name, flags, *args, **kwargs):
        if name == ignored.name and flags & os.O_NONBLOCK and not ignored.is_symlink():
            ignored.unlink()
            ignored.symlink_to(outside)
        return original(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(OSError):
        source.build_tree(config, src, review=True)
    assert ignored.is_symlink()
    assert not (checkout / "ignored.tex").exists()


def test_listing_failure_is_not_proof_of_commit_absence(client, paper_repo, live, git_helper, monkeypatch):
    (live / "main.tex").write_text("Proposal.\n")
    _commit_and_detach(paper_repo, live, git_helper)
    run = source.git_bytes

    def failed_lookup(repo, *args):
        if "ls-tree" in args:
            raise git.GitError(list(args), 128, "object unavailable")
        return run(repo, *args)

    monkeypatch.setattr(source, "git_bytes", failed_lookup)
    response = _diff(client)
    assert response.status_code == 500 and "files" not in response.json()


def test_vanishing_live_file_cannot_become_an_empty_proposal(client, live, monkeypatch):
    (live / "main.tex").write_text("Proposal.\n")
    read = source.Source.read

    def disappear(src, rel):
        (live / rel).unlink()
        return read(src, rel)

    monkeypatch.setattr(source.Source, "read", disappear)
    response = _diff(client)
    assert response.status_code == 500 and "files" not in response.json()
