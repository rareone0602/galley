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


@pytest.mark.parametrize(("old", "proposal", "expected"), [
    ("% note", "% note\nNew assertion.", "% note\nNew assertion."),
    ("% note   ", "% note\r\nNext.", "% note\r\nNext."),
    ("Result.", "Result. Next.", "Result. Next."),
    ("Result.\n", "Result.\n\nNext.", "Result.\n\nNext."),
    ("First  line.\r\nResult.", "First line. Result. Next.", "First  line.\r\nResult. Next."),
    ("First  line. Result. More  text.", "First line. Result.\nNext. More text.",
     "First  line. Result.\nNext. More  text."),
])
def test_accepted_insertion_takes_only_its_separator(old, proposal, expected):
    ops = diff_text(old, proposal)
    insertion, = [op for op in ops if op.type == "change"]
    assert not insertion.old
    assert apply_ops(ops, {insertion.id}) == expected
    assert apply_ops(ops, set()) == old
    assert apply_ops(ops, {op.id for op in ops}) == proposal


@pytest.mark.parametrize(("old", "proposal", "rewrite", "expected"), [
    ("% note", "% note\nNew assertion.", "Edited assertion.", "% note\nEdited assertion."),
    ("% note", "% note\nNew assertion.", "  Edited assertion.", "% note\n  Edited assertion."),
    ("% note  ", "% note\r\n  Next.", "\tEdited.", "% note\r\n\tEdited."),
    ("% note", "% note\nNext.", " \t\r\nEdited.", "% note \t\r\nEdited."),
    (r"Rate 5\%.", "Rate 5\\%.\nNext.", "  Edited.", r"Rate 5\%.  Edited."),
    (r"Rate 5\% % note", "Rate 5\\% % note\nNext.", "  Edited.", "Rate 5\\% % note\n  Edited."),
    (r"Line\\% note", "Line\\\\% note\nNext.", "\tEdited.", "Line\\\\% note\n\tEdited."),
    ("End.", "% note\nEnd.", "% revised", "% revised\nEnd."),
    ("End.", "% note\r\nEnd.", "Text % revised  ", "Text % revised  \r\nEnd."),
    ("End.", "% note\nEnd.", "% revised\r\n", "% revised\r\nEnd."),
    ("End.", "% note\r\nEnd.", "% revised\n  ", "% revised\n  End."),
    ("End.", "% note\nEnd.", r"Rate 5\%. ", r"Rate 5\%. End."),
    ("End.", "% note\nEnd.", r"Rate 5\% % revised", "Rate 5\\% % revised\nEnd."),
    ("End.", "% note\nEnd.", r"Line\\% revised", "Line\\\\% revised\nEnd."),
    ("% first\nEnd.", "% first\n% note\nEnd.", "  % revised", "% first\n  % revised\nEnd."),
    ("% first\r\nEnd.", "% first\r\n  % note\r\nEnd.", "\t% revised", "% first\r\n\t% revised\r\nEnd."),
    ("% first\r\nEnd.", "% first\r\nNext. End.", "\t% revised", "% first\r\n\t% revised\r\nEnd."),
    ("% first", "% first\r\n% note\r\n", "  % revised", "% first\r\n  % revised"),
    ("\nEnd.", "% note\n\nEnd.", "% revised", "% revised\nEnd."),
    ("End.", "Next. End.", "% revised", "% revised\nEnd."),
    ("End.", "% note\nEnd.", "", "End."),
    ("Result.", "Result. Next.", "Edited.", "Result. Edited."),
    ("First  line.\r\nResult. ", "First line. Result.\r\nNext.", "Edited.", "First  line.\r\nResult.\r\nEdited."),
    ("Result.", "Result.\n\nNext.", "Edited.", "Result.\n\nEdited."),
    ("% note", "% note\r\n  Next.", "Edited.", "% note\r\n  Edited."),
    ("Result.\n", "Result.\n\n", "\n\n", "Result.\n\n"),
    ("% note", "% note\n\n", "\n", "% note\n\n"),
    ("Result.", "Result. Next.", "\tEdited.", "Result.\tEdited."),
    ("% note", "% note\nNew assertion.", "\r\nEdited.", "% note\r\nEdited."),
    ("% note  ", "% note\nNew assertion.", "", "% note  "),
])
def test_rewritten_insertion_inherits_only_a_missing_separator(old, proposal, rewrite, expected):
    ops = diff_text(old, proposal)
    insertion, = [op for op in ops if op.type == "change"]
    assert not insertion.old
    for accepted in (set(), {insertion.id}):
        assert apply_ops(ops, accepted, {insertion.id: rewrite}) == expected


def test_adjacent_comment_rewrites_preserve_both_terminators():
    ops = diff_text("% one\n% two\nEnd.", "% first\r\n% second\nEnd.")
    assert apply_ops(ops, set(), {0: "% edited", 1: "\t% revised"}) == "% edited\r\n\t% revised\nEnd."


@pytest.fixture
def live(paper_repo, tmp_path, git_helper):
    tree = tmp_path / "other"
    git_helper(paper_repo, "worktree", "add", "-q", "-b", "other", str(tree))
    return tree


def _diff(client, branch="other", **params):
    return client.get("/api/diff", params={"branch": branch, **params})


@pytest.mark.parametrize("impostor", ["other-repo", "wrong-branch", "wrong-backlink", "moved-tip"])
def test_live_source_requires_its_registered_checkout_and_pinned_tip(
    config, live, paper_repo, tmp_path, git_helper, monkeypatch, impostor,
):
    if impostor == "other-repo":
        # Even the same branch and commit in a clone cannot stand in for the checkout.
        live.rename(tmp_path / "displaced")
        git_helper(paper_repo, "clone", "-q", "-b", "other", str(paper_repo), str(live))
    elif impostor == "wrong-branch":
        # A branch switch after Git reported the registration can keep the same HEAD.
        registered = worktree.trees(paper_repo)
        git_helper(live, "switch", "-c", "different")
        monkeypatch.setattr(worktree, "trees", lambda _: registered)
    elif impostor == "wrong-backlink":
        second = tmp_path / "second"
        git_helper(paper_repo, "worktree", "add", "-qb", "second", str(second))
        git_helper(second, "switch", "--ignore-other-worktrees", "other")
        (live / ".git").write_bytes((second / ".git").read_bytes())
    else:
        checkout = source._checkout

        def advance_after_pinning(repo, branch, ours):
            if not ours:
                git_helper(live, "commit", "--allow-empty", "-qm", "new tip")
            return checkout(repo, branch, ours)

        monkeypatch.setattr(source, "_checkout", advance_after_pinning)

    def refuse_status(_):
        pytest.fail("status read before worktree identity was verified")

    monkeypatch.setattr(git, "status", refuse_status)
    with pytest.raises(git.GitError):
        source.find(config, {}, "other")


def test_locked_live_checkout_is_still_readable(client, live, paper_repo, git_helper):
    git_helper(paper_repo, "worktree", "lock", str(live))
    (live / "main.tex").write_text("A proposal.")
    assert _diff(client).json()["files"][0]["ops"][0]["new"] == "A proposal."


@pytest.mark.parametrize("change", ["clone", "backlink", "branch", "tip"])
def test_queued_source_rechecks_live_identity_before_state_or_snapshot(
    config, paper_repo, live, tmp_path, git_helper, monkeypatch, change,
):
    queued = source.find(config, {}, "other")
    if change == "clone":
        live.rename(tmp_path / "displaced")
        git_helper(paper_repo, "clone", "-qb", "other", str(paper_repo), str(live))
    elif change == "backlink":
        second = tmp_path / "second"
        git_helper(paper_repo, "worktree", "add", "--detach", str(second))
        git_helper(second, "switch", "--ignore-other-worktrees", "other")
        (live / ".git").write_bytes((second / ".git").read_bytes())
    elif change == "branch":
        git_helper(live, "switch", "-c", "different")
    else:
        git_helper(live, "commit", "--allow-empty", "-qm", "advanced")

    def refuse_read(*args):
        pytest.fail("read a switched checkout")

    monkeypatch.setattr(source, "_live_changes", refuse_read)
    monkeypatch.setattr(source, "_mirror_live", refuse_read)
    with pytest.raises(git.GitError):
        queued.state()
    with pytest.raises(git.GitError):
        source.build_tree(config, queued)
    assert not source.built_in(config, queued).exists()


def test_switch_during_snapshot_invalidates_the_copy(config, live, git_helper, monkeypatch):
    queued = source.find(config, {}, "other")
    mirror = source._mirror_live

    def switch_during_copy(*args):
        git_helper(live, "switch", "-c", "different")
        (live / "main.tex").write_text("Wrong branch.")
        mirror(*args)

    monkeypatch.setattr(source, "_mirror_live", switch_during_copy)
    with pytest.raises(git.GitError):
        source.build_tree(config, queued)


def test_state_rechecks_a_same_commit_switch_during_review(config, live, git_helper, monkeypatch):
    queued = source.find(config, {}, "other")
    changes = source._live_changes

    def switch_after_listing(*args):
        result = changes(*args)
        git_helper(live, "switch", "-c", "different")
        return result

    monkeypatch.setattr(source, "_live_changes", switch_after_listing)
    with pytest.raises(git.GitError):
        queued.state()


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


@pytest.mark.parametrize("committed", [False, True])
def test_numstat_paths_preserve_tabs_and_newlines(client, paper_repo, live, git_helper, committed):
    rel = "main.tex\tsection\tone\nsecond.tex"
    (live / rel).write_bytes(b"Proposal.\r\n")
    git_helper(live, "add", "--", rel)
    if committed:
        _commit_and_detach(paper_repo, live, git_helper)
    entry, = _diff(client).json()["files"]
    assert entry["path"] == rel and entry["added"] == 1 and entry["removed"] == 0
    assert entry["editable"] and entry["ops"][0]["new"] == "Proposal.\r\n"
    assert _diff(client, path="main.tex").status_code == 404


def test_committed_rename_uses_whole_destination_path(client, paper_repo, live, git_helper):
    rel = "destination\tchapter.tex"
    git_helper(live, "mv", "main.tex", rel)
    _commit_and_detach(paper_repo, live, git_helper)
    entry, = _diff(client).json()["files"]
    assert entry["path"] == rel and entry["editable"] and not entry["deleted"]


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


@pytest.mark.parametrize("rel", ["main.tex", "untracked.tex"])
def test_live_review_state_hashes_exact_text_even_with_restored_mtime(client, live, monkeypatch, rel):
    file = live / rel
    file.write_bytes(b"First.\r\n")
    original = file.stat()
    (live / "extra.tex").write_text("Also changed.\n")
    before = _diff(client, path=rel).json()
    assert before["state"] == _diff(client).json()["state"]
    assert before["state"] == client.get("/api/branches").json()[0]["state"]
    file.write_bytes(b"Other.\r\n")
    os.utime(file, ns=(original.st_atime_ns, original.st_mtime_ns))
    current = client.get("/api/branches").json()[0]["state"]
    assert before["state"] != current

    def later_state(_):
        pytest.fail("a later state read can label a diff with different proposal bytes")

    monkeypatch.setattr(source.Source, "state", later_state)
    after = _diff(client, path=rel).json()
    assert after["state"] == current
    assert "".join(op["new"] for op in after["files"][0]["ops"]) == "Other.\r\n"


@pytest.mark.parametrize("when", ["listed", "read", "added", "removed", "tip"])
def test_live_review_rejects_changes_during_enumeration_and_reading(
    client, live, monkeypatch, git_helper, when,
):
    main = live / "main.tex"
    main.write_bytes(b"First.\n")
    other = live / "extra.tex"
    other.write_text("Another.\n")
    original = main.stat()
    method = "changed" if when == "listed" else "read"
    real = getattr(source.Source, method)
    changed = False

    def move(src, *args):
        nonlocal changed
        result = real(src, *args)
        if not changed and (not args or args[0] == main.name):
            changed = True
            if when == "added":
                (live / "late.tex").write_text("Appeared.\n")
            elif when == "removed":
                other.unlink()
            elif when == "tip":
                git_helper(live, "commit", "--allow-empty", "-qm", "Moved")
            else:
                main.write_bytes(b"Other.\n")
                os.utime(main, ns=(original.st_atime_ns, original.st_mtime_ns))
        return result

    monkeypatch.setattr(source.Source, method, move)
    response = _diff(client, path="main.tex")
    assert changed and "files" not in response.json()
    assert response.status_code == (500 if when == "tip" else 409)
    assert _diff(client, path="main.tex").status_code == 200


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
    "unverified",
])
def test_continue_stages_only_resolved_text(config, paper_repo, git_helper, kind, monkeypatch):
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
    if kind in ("text", "mode", "latin1-stage", "binary", "unverified"):
        target.write_bytes("Resolved π.\n".encode())
    elif kind == "latin1-working":
        target.write_bytes(b"r\xe9solu\n")
    elif kind == "nul-working":
        target.write_bytes(b"resolved\0\n")
    elif kind == "marker":
        target.write_text("First.\n||||||| base\nLast.\n")

    if kind == "unverified":
        def refuse_checkout(path):
            assert path == repo
            raise git.GitError(["rev-parse"], 1, "checkout displaced")

        monkeypatch.setattr(git, "verify_checkout", refuse_checkout)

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
        "resolved_id": entry["resolved_id"], "record_fingerprint": entry["record_fingerprint"],
        "confirmed": True,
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
    entry = client.get("/api/evidence").json()["entries"][0]
    current = entry["claims"][0]
    assert not current["author_confirmed"]
    if change in ("live", "refresh"):
        assert "four benchmarks" in current["claim_text"]
    if change == "opaque":
        assert current["claim_text"] == "A different claim."
    fresh = {**stale, **locator, "claim_hash": current["claim_hash"], "resolved_id": record["resolved_id"],
             "record_fingerprint": entry["record_fingerprint"]}
    assert client.post("/api/evidence/confirm", json=fresh).json()["claims"][0]["author_confirmed"]
    stale["confirmed"] = False
    assert client.post("/api/evidence/confirm", json=stale).status_code == 409
    assert client.get("/api/evidence").json()["entries"][0]["claims"][0]["author_confirmed"]


@pytest.mark.parametrize("changed", ["canonical", "bibliography"])
def test_reverification_at_same_id_and_version_requires_a_new_passage_and_confirmation(
    client, paper_repo, changed,
):
    bib = paper_repo / "references.bib"
    bib.write_text("@book{result,title={A result},year={1997}}")
    record, locator, stale = _evidence_setup(client)
    assert client.post("/api/evidence/confirm", json=stale).json()["claims"][0]["author_confirmed"]
    unchanged = client.post("/api/evidence/verify", json=record).json()
    assert unchanged["record_fingerprint"] == stale["record_fingerprint"]
    assert unchanged["claims"][0]["author_confirmed"]

    if changed == "canonical":
        record["canonical_bib"] = "@book{result,title={A different result}}"
    else:
        bib.write_text(bib.read_text().replace("1997", "1998"))
    verified = client.post("/api/evidence/verify", json=record).json()
    fingerprint = verified["record_fingerprint"]
    assert fingerprint and fingerprint != stale["record_fingerprint"]
    link, = verified["claims"]
    assert link["reopened"] and not link["passage_located"] and not link["author_confirmed"]
    fresh = {**stale, "record_fingerprint": fingerprint}
    assert client.post("/api/evidence/confirm", json=stale).status_code == 409
    assert client.post("/api/evidence/confirm", json=fresh).status_code == 409
    # Re-locating identical text restores every other precondition.
    assert client.post("/api/evidence/passage", json=locator).json()["record_fingerprint"] == fingerprint
    assert client.get("/api/evidence").json()["entries"][0]["record_fingerprint"] == fingerprint
    assert client.post("/api/evidence/confirm", json=stale).status_code == 409
    assert client.post("/api/evidence/confirm", json=fresh).json()["claims"][0]["author_confirmed"]
    assert client.post("/api/evidence/confirm", json={**stale, "confirmed": False}).status_code == 409


def test_confirmation_requires_every_precondition(client):
    _, _, valid = _evidence_setup(client)
    for field in ("claim_hash", "passage_quote", "page_or_section", "version_label", "registry",
                  "resolved_id", "record_fingerprint"):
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
