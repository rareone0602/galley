"""Check the three citation facts without reaching a public registry."""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from galley.app import create_app
from galley.services.evidence import EvidenceLedger

CROSSREF = "@article{RegistryKey, title={Measured result}, author={R. Author}, doi={10.1234/example}}"
ARXIV = """<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><id>http://arxiv.org/abs/2410.12345v2</id><title>A &amp; B</title>
    <author><name>A. Author</name></author><published>2024-10-09T12:00:00Z</published>
  </entry>
</feed>"""
DBLP = json.dumps({"results": {"bindings": [{
    "bibtype": {"value": "http://purl.org/net/nknouf/ns/bibtex#Inproceedings"},
    "title": {"value": "Measured result"}, "year": {"value": "2024"},
    "person": {"value": "R. Author"},
    "role": {"value": "https://dblp.org/rdf/schema#AuthorSignature"},
}]}})


@pytest.fixture
def evidence(config):
    urls = []

    def fetch(url):
        urls.append(url)
        if "api.crossref.org" in url:
            return CROSSREF
        if "export.arxiv.org" in url:
            return ARXIV
        if "dblp.org" in url:
            return DBLP
        pytest.fail(f"unexpected registry URL {url}")

    with TestClient(create_app(config, registry_fetcher=fetch), base_url="http://127.0.0.1") as client:
        yield client, urls


def _verify(client, **overrides):
    return client.post("/api/evidence/verify", json={
        "bib_key": "measured", "registry": "crossref", "resolved_id": "10.1234/example",
        "version_label": "published", "source_origin": "ai", **overrides,
    })


def _claim(**overrides):
    return {
        "bib_key": "measured", "claim_span_id": "main.tex:claim",
        "claim_text": "The reported result is positive.", "version_label": "published", **overrides,
    }


def _locate(client, **overrides):
    return client.post("/api/evidence/passage", json={
        **_claim(**overrides), "passage_quote": "We observe a positive result.", "page_or_section": "p. 3",
    })


def _gate(client):
    return client.post("/api/evidence/gate").json()


def test_facts_and_submission_gate_survive_reload(evidence, paper_repo):
    client, urls = evidence
    tex = paper_repo / "main.tex"
    tex.write_text(tex.read_text() + r"\parencite[see][p. 3]{measured} % \cite{ignored}" + "\n")
    (paper_repo / "references.bib").write_text("@article{measured, title={Measured result}, source_origin={ai}}")
    assert _gate(client) == {
        "draft_ok": False, "submission_ok": False, "blocking_draft_keys": ["measured"],
        "unresolved_submission_keys": ["measured"],
    }
    checked = _verify(client)
    assert checked.status_code == 200, checked.text
    record = checked.json()
    assert record["record_verified"] and record["canonical_bib"] == CROSSREF
    assert record["registry"] == "crossref" and record["resolved_id"] == "10.1234/example"
    assert urls == ["https://api.crossref.org/works/10.1234%2Fexample/transform/application/x-bibtex"]
    assert _gate(client)["draft_ok"] and not _gate(client)["submission_ok"]
    assert client.post("/api/evidence/confirm", json=_claim()).status_code == 409
    located = _locate(client).json()["claims"][0]
    assert located["passage_located"] and not located["author_confirmed"]
    assert not _gate(client)["submission_ok"]
    link = client.post("/api/evidence/confirm", json=_claim()).json()["claims"][0]
    assert link["author_confirmed"] and not link["reopened"]
    assert link["claim_hash"] == hashlib.sha256(_claim()["claim_text"].encode()).hexdigest()
    assert link["confirmed_version"] == "published"
    assert _gate(client)["submission_ok"]
    assert EvidenceLedger(paper_repo).listing().entries[0].claims[0].author_confirmed
    assert not list((paper_repo / ".galley").glob("tmp*"))
    assert json.loads((paper_repo / ".galley" / "evidence.json").read_bytes())["entries"]


def test_claim_and_version_edits_reopen_confirmation(evidence, paper_repo):
    client, _ = evidence
    (paper_repo / "main.tex").write_text(r"\cite{measured}")
    _verify(client).raise_for_status()
    _locate(client).raise_for_status()
    client.post("/api/evidence/confirm", json=_claim()).raise_for_status()

    updated_claim = _claim(claim_text="Every result is positive.")
    changed = client.post("/api/evidence/confirm", json=updated_claim).json()["claims"][0]
    assert changed["reopened"] and not changed["author_confirmed"]
    assert not _gate(client)["submission_ok"]
    assert client.post("/api/evidence/confirm", json=updated_claim).json()["claims"][0]["author_confirmed"]

    updated_version = _verify(client, version_label="corrected").json()
    invalidated = updated_version["claims"][0]
    assert invalidated["reopened"] and not invalidated["author_confirmed"] and not invalidated["passage_located"]
    assert not _gate(client)["submission_ok"]
    revised = {**updated_claim, "version_label": "corrected"}
    _locate(client, claim_text=revised["claim_text"], version_label="corrected").raise_for_status()
    assert client.post("/api/evidence/confirm", json=revised).json()["claims"][0]["confirmed_version"] == "corrected"
    assert _gate(client)["submission_ok"]

    _locate(client, claim_span_id="second-claim", version_label="corrected").raise_for_status()
    assert _gate(client)["unresolved_submission_keys"] == ["measured"]


@pytest.mark.parametrize(("registry", "identifier", "resolved", "record"), [
    ("arxiv", "arXiv:2410.12345", "2410.12345v2", r"A \& B"),
    ("dblp", "DBLP:conf/test/Author24", "conf/test/Author24", "@inproceedings{DBLP:conf/test/Author24,"),
])
def test_other_registries_pin_the_returned_identity(evidence, registry, identifier, resolved, record):
    client, _ = evidence
    answer = _verify(client, registry=registry, resolved_id=identifier, version_label=None)
    assert answer.status_code == 200, answer.text
    assert answer.json()["resolved_id"] == resolved
    assert answer.json()["version_label"] == resolved
    assert record in answer.json()["canonical_bib"]


def test_author_manual_override_and_ai_registration_are_distinct(evidence, paper_repo):
    client, urls = evidence
    manual = {
        "registry": "manual", "resolved_id": "library-catalog-1",
        "canonical_bib": "@book{measured,title={Old book},year={1910}}", "version_label": "first edition",
    }
    assert _verify(client, source_origin="author", **manual).json()["record_verified"]
    (paper_repo / "references.bib").write_text("@book{measured,title={Old book},source_origin={ai}}")
    assert _verify(client, source_origin="author", **manual).status_code == 409
    assert client.get("/api/evidence").json()["unverified_ai_keys"] == ["measured"]
    assert not urls

    result = client.post("/api/evidence/verify", json={"bib_key": "other", "source_origin": "ai"})
    assert result.status_code == 200 and not result.json()["record_verified"]
    assert _gate(client)["blocking_draft_keys"] == ["measured", "other"]


def test_failed_registry_lookup_keeps_an_ai_registration(config):
    def fetch(url):
        raise httpx.ConnectError("offline test")

    with TestClient(create_app(config, registry_fetcher=fetch), base_url="http://127.0.0.1") as client:
        assert _verify(client).status_code == 502
        assert _gate(client)["blocking_draft_keys"] == ["measured"]


def test_live_claim_can_be_verified_by_key_and_reopens_on_source_edit(evidence, paper_repo):
    client, _ = evidence
    tex = paper_repo / "main.tex"
    tex.write_text("Header\n" + r"The result is positive. \cite{measured}" + "\n")
    (paper_repo / "sources.bib").write_text(
        "@article{measured, title={Measured result}, doi={10.1234/example}, source_origin={ai}}"
    )
    entry = client.get("/api/evidence").json()["entries"][0]
    pending = entry["claims"][0]
    assert pending["claim_span_id"] == "main.tex#L2" and not pending["passage_located"]
    check = client.post("/api/evidence/verify", json={"bib_key": "measured"}).json()
    assert check["record_verified"] and check["source_origin"] == "ai"
    locator = {"bib_key": "measured", "claim_span_id": pending["claim_span_id"]}
    client.post("/api/evidence/passage", json={
        **locator, "version_label": check["version_label"],
        "passage_quote": "A positive result.", "page_or_section": "p. 3",
    }).raise_for_status()
    client.post("/api/evidence/confirm", json={**locator, "confirmed": True}).raise_for_status()
    assert _gate(client)["submission_ok"]

    tex.write_text(tex.read_text().replace("positive", "conclusive"))
    assert not _gate(client)["submission_ok"]
    stored = EvidenceLedger(paper_repo).listing().entries[0].claims[0]
    assert stored.reopened and not stored.author_confirmed and "conclusive" in stored.claim_text


def test_a_verified_key_cannot_authorize_a_different_registry_record(evidence, paper_repo):
    client, _ = evidence
    path = paper_repo / "references.bib"
    path.write_text(
        "@article{measured, title={Measured result}, doi={10.1234/another}, source_origin={ai}}"
    )
    answer = _verify(client)
    assert answer.status_code == 409 and not _gate(client)["draft_ok"]
    path.write_text(path.read_text().replace("10.1234/another", "10.1234/example"))
    assert _verify(client).json()["record_verified"] and _gate(client)["draft_ok"]
    path.write_text(path.read_text().replace("10.1234/example", "10.1234/another"))
    assert not _gate(client)["draft_ok"]
