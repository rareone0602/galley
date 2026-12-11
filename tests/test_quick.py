"""Selection responses use the real file and a replaceable model call."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from galley.app import create_app
from galley.services import files
from galley.services.quick import ActionProposal, Finding, SemanticDelta


@pytest.fixture
def reviewing(config):
    calls = []

    def runner(request, mode):
        calls.append((request, mode))
        if request.instruction == "clean":
            return ActionProposal(notes=[], replacement=None, semantic_deltas=[])
        kind = {"challenge": "objection", "check_citation": "citation"}.get(
            request.action, "notation"
        )
        return ActionProposal(
            notes=[Finding(kind=kind, message="The wording overstates the evidence.")],
            replacement=request.selection.replace("all", "some"),
            semantic_deltas=[SemanticDelta(kind="quantifier", before="all", after="some")],
        )

    with TestClient(create_app(config, action_runner=runner), base_url="http://127.0.0.1") as client:
        yield client, calls


def _selection(client, **overrides):
    opened = client.get("/api/file", params={"path": "main.tex"}).json()
    return {
        "action": "challenge", "path": "main.tex",
        "selection": "across all settings", "line_start": 4, "line_end": 4,
        "base_rev": opened["source_rev"], **overrides,
    }


@pytest.mark.parametrize(("action", "kind"), [
    ("challenge", "objection"), ("check_citation", "citation"), ("typeset", "notation"),
])
def test_actions_default_to_notes(reviewing, action, kind):
    client, calls = reviewing
    request = _selection(client, action=action)
    response = client.post("/api/quick/action", json=request)
    assert response.status_code == 200
    result = response.json()
    assert result["mode"] == "note" and result["patch"] is None
    assert result["notes"][0]["kind"] == kind
    assert result["notes"][0]["id"]
    assert result["notes"][0]["span_anchor"] == result["discord_anchor"]
    assert result["discord_anchor"] == f"paper://paper/main.tex#L4-L4@{request['base_rev']}"
    assert calls[-1][1] == "note"


def test_critic_may_return_zero_findings(reviewing):
    client, _ = reviewing
    result = client.post("/api/quick/action", json=_selection(client, instruction="clean")).json()
    assert result["notes"] == []
    assert result["mode"] == "note" and result["patch"] is None


@pytest.mark.parametrize(("action", "instruction"), [
    ("tighten", ""), ("typeset", "replace: adjust the selection"),
])
def test_explicit_patch_includes_semantic_delta_and_applies(reviewing, paper_repo, action, instruction):
    client, _ = reviewing
    request = _selection(client, action=action, instruction=instruction)
    result = client.post("/api/quick/action", json=request).json()
    assert result["mode"] == "patch"
    patch = result["patch"]
    assert patch["base_rev"] == request["base_rev"]
    assert patch["semantic_deltas"] == [{"kind": "quantifier", "before": "all", "after": "some"}]
    path = paper_repo / "main.tex"
    before = path.read_bytes()
    assert patch["original"] == path.read_text().splitlines()[3]
    assert patch["base_fingerprint"] == files.digest(before.decode())
    applied = client.post("/api/files/patch", json={
        "path": result["path"], "base_rev": patch["base_rev"],
        "base_fingerprint": patch["base_fingerprint"],
        "line_start": 4, "line_end": 4, "expected_original": patch["original"],
        "replacement": patch["proposed"],
    })
    assert applied.status_code == 200, applied.text
    assert applied.json()["new_rev"] != request["base_rev"]
    assert applied.json()["new_fingerprint"] == files.digest(path.read_bytes().decode())
    assert path.read_bytes() == before.replace(b"across all settings", b"across some settings")


def test_changed_selection_is_refused_before_invocation(reviewing, paper_repo: Path):
    client, calls = reviewing
    request = _selection(client)
    path = paper_repo / "main.tex"
    path.write_text(path.read_text().replace("all", "some"))
    assert client.post("/api/quick/action", json=request).status_code == 409
    assert not calls
