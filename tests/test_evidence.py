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
ARXIV = """<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry><id>http://arxiv.org/abs/2410.12345v2</id><title>A &amp; B</title>
    <author><name>A. Author</name></author><published>2024-10-09T12:00:00Z</published>
    <arxiv:doi>10.1234/arxiv-example</arxiv:doi>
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
            if url.endswith("?id_list=2410.12345v1"):
                return ARXIV.replace("2410.12345v2", "2410.12345v1")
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


def _confirm(client, **overrides):
    request = _claim(**overrides)
    entry = next(e for e in client.get("/api/evidence").json()["entries"]
                 if e["bib_key"] == request["bib_key"])
    claim = next(c for c in entry["claims"] if c["claim_span_id"] == request["claim_span_id"])
    return client.post("/api/evidence/confirm", json={
        **request, "registry": entry["registry"], "resolved_id": entry["resolved_id"],
        "record_fingerprint": entry["record_fingerprint"],
        "claim_hash": claim["claim_hash"], "passage_quote": claim["passage_quote"],
        "page_or_section": claim["page_or_section"], "version_label": claim["version_label"],
    })


def _gate(client, **body):
    return client.post("/api/evidence/gate", json=body).json()


def test_facts_and_submission_gate_survive_reload(evidence, paper_repo):
    client, urls = evidence
    tex = paper_repo / "main.tex"
    claim_text = r"\parencite[see][p. 3]{measured} % \cite{ignored}"
    original = tex.read_text()
    tex.write_text(original + claim_text + "\n")
    claim = {"claim_span_id": f"main.tex#L{len(original.splitlines()) + 1}", "claim_text": claim_text}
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
    assert _confirm(client, **claim).status_code == 409
    located = _locate(client, **claim).json()["claims"][0]
    assert located["passage_located"] and not located["author_confirmed"]
    assert not _gate(client)["submission_ok"]
    link = _confirm(client, **claim).json()["claims"][0]
    assert link["author_confirmed"] and not link["reopened"]
    assert link["claim_hash"] == hashlib.sha256(claim_text.encode()).hexdigest()
    assert link["confirmed_version"] == "published"
    assert _gate(client)["submission_ok"]
    assert EvidenceLedger(paper_repo).listing().entries[0].claims[0].author_confirmed
    assert not list((paper_repo / ".galley").glob("tmp*"))
    assert json.loads((paper_repo / ".galley" / "evidence.json").read_bytes())["entries"]


def test_claim_and_version_edits_reopen_confirmation(evidence):
    client, _ = evidence
    cited = {"cited_keys": ["measured"]}
    _verify(client).raise_for_status()
    _locate(client).raise_for_status()
    _confirm(client).raise_for_status()

    updated_claim = _claim(claim_text="Every result is positive.")
    assert _confirm(client, **updated_claim).status_code == 409
    changed = _locate(client, **updated_claim).json()["claims"][0]
    assert changed["reopened"] and not changed["author_confirmed"]
    assert not _gate(client, **cited)["submission_ok"]
    assert _confirm(client, **updated_claim).json()["claims"][0]["author_confirmed"]

    updated_version = _verify(client, version_label="corrected").json()
    invalidated = updated_version["claims"][0]
    assert invalidated["reopened"] and not invalidated["author_confirmed"] and not invalidated["passage_located"]
    assert not _gate(client, **cited)["submission_ok"]
    revised = {**updated_claim, "version_label": "corrected"}
    _locate(client, claim_text=revised["claim_text"], version_label="corrected").raise_for_status()
    assert _confirm(client, **revised).json()["claims"][0]["confirmed_version"] == "corrected"
    assert _gate(client, **cited)["submission_ok"]

    _locate(client, claim_span_id="second-claim", version_label="corrected").raise_for_status()
    assert _gate(client, **cited)["unresolved_submission_keys"] == ["measured"]


@pytest.mark.parametrize(("registry", "identifier", "resolved", "record"), [
    ("arxiv", "arXiv:2410.12345", "2410.12345v2", r"A \& B"),
    ("dblp", "DBLP:conf/test/Author24", "conf/test/Author24", "@inproceedings{DBLP:conf/test/Author24,"),
    ("crossref", "https://doi.org:443/10.1234/example?ref=paper#abstract", "10.1234/example", CROSSREF),
    ("dblp", "https://dblp.org:443/rec/conf/test/Author24.bib?view=full#record", "conf/test/Author24", "@inproceedings{"),
])
def test_registries_pin_the_returned_identity(evidence, registry, identifier, resolved, record):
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
    _confirm(client, **locator, claim_text=None, confirmed=True).raise_for_status()
    assert _gate(client)["submission_ok"]

    tex.write_text(tex.read_text().replace("positive", "conclusive"))
    assert not _gate(client)["submission_ok"]
    stored = EvidenceLedger(paper_repo).listing().entries[0].claims[0]
    assert stored.reopened and not stored.author_confirmed and "conclusive" in stored.claim_text


@pytest.mark.parametrize("origin", ["author", "ai"])
def test_a_verified_key_cannot_authorize_a_different_registry_record(evidence, paper_repo, origin):
    client, _ = evidence
    path = paper_repo / "references.bib"
    path.write_text(
        f"@article{{measured, title={{Measured result}}, doi={{10.1234/another}}, source_origin={{{origin}}}}}"
    )
    answer = _verify(client, source_origin=origin)
    assert answer.status_code == 409, answer.text
    assert _gate(client)["draft_ok"] == (origin == "author")
    path.write_text(path.read_text().replace("10.1234/another", "10.1234/example"))
    assert _verify(client, source_origin=origin).json()["record_verified"] and _gate(client)["draft_ok"]
    path.write_text(path.read_text().replace("10.1234/example", "10.1234/another"))
    assert not client.get("/api/evidence").json()["entries"][0]["record_verified"]
    assert _gate(client)["draft_ok"] == (origin == "author")


@pytest.mark.parametrize(("doi", "eprint", "url", "status"), [
    ("10.1234/arxiv-example", "2410.12345v1", "https://arxiv.org/abs/2410.12345", 409),
    ("10.1234/arxiv-example", "2410.12345v2", "https://arxiv.org/pdf/2410.12345v1.pdf", 409),
    ("10.1234/another", "2410.12345v2", "https://arxiv.org/abs/2410.12345v2", 409),
    ("10.1234/arxiv-example", "2410.12345v2", "https://arxiv.org/abs/2410.12345", 200),
    ("https://doi.org/10.1234/ARXIV-EXAMPLE", "2410.12345", "https://arxiv.org/abs/2410.12345v2", 200),
])
def test_arxiv_verification_checks_every_identifier(evidence, paper_repo, doi, eprint, url, status):
    client, _ = evidence
    (paper_repo / "references.bib").write_text(
        rf"@misc{{measured,title={{A \& B}},doi={{{doi}}},eprint={{{eprint}}},url={{{url}}},source_origin={{ai}}}}"
    )
    answer = _verify(client, registry="arxiv", resolved_id="2410.12345")
    assert answer.status_code == status, answer.text
    assert _gate(client)["draft_ok"] == (status == 200)


@pytest.mark.parametrize("origin", ["author", "ai"])
@pytest.mark.parametrize("url", [
    "https://arxiv.org/pdf/2410.12345v1.pdf#page=2",
    r"https://arxiv.org/pdf/2410.12345v1.pdf\#page=2",
    "https://arxiv.org/abs/2410.12345v1?context=cs#details",
    "https://arxiv.org/html/2410.12345v1#S2",
    "https://arxiv.org/src/2410.12345v1?download=1",
    "https://arxiv.org/e-print/2410.12345v1?download=1#source",
    "https://arxiv.org/format/2410.12345v1#formats",
    "https://arxiv.org/ps/2410.12345v1.ps#page=2",
    "https://arxiv.org:443/html/2410.12345v1#S2",
    "http://www.arxiv.org:80/abs/2410.12345v1?context=cs",
    "https://export.arxiv.org:443/pdf/2410.12345v1.pdf#page=2",
])
def test_arxiv_urls_keep_the_exact_version_with_queries_and_fragments(evidence, paper_repo, origin, url):
    client, urls = evidence
    bib = paper_repo / "references.bib"
    bib.write_text(
        rf"@misc{{measured,title={{A \& B}},eprint={{2410.12345}},url={{{url}}},source_origin={{{origin}}}}}"
    )
    answer = _verify(client, source_origin=origin, registry="arxiv", resolved_id="2410.12345v2")
    assert answer.status_code == 409, answer.text
    assert "does not match the bibliography entry" in answer.json()["detail"]

    matching_url = url.replace("12345v1", "12345v2")
    bib.write_text(bib.read_text().replace(url, matching_url))
    answer = _verify(client, source_origin=origin, registry="arxiv", resolved_id=matching_url)
    assert answer.status_code == 200, answer.text
    assert answer.json()["resolved_id"] == "2410.12345v2"
    assert urls == ["https://export.arxiv.org/api/query?id_list=2410.12345v2"] * 2


@pytest.mark.parametrize("url", [
    "https://arxiv.org/pdf/2410.12345v1.pdf",
    "https://arxiv.org/html/2410.12345v1#S2",
])
def test_verify_by_key_prefers_the_exact_arxiv_version(evidence, paper_repo, url):
    client, urls = evidence
    (paper_repo / "references.bib").write_text(
        rf"@misc{{measured,title={{A \& B}},eprint={{2410.12345}},url={{{url}}}}}"
    )
    answer = client.post("/api/evidence/verify", json={"bib_key": "measured"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["record_verified"] and answer.json()["resolved_id"] == "2410.12345v1"
    assert urls == ["https://export.arxiv.org/api/query?id_list=2410.12345v1"]


@pytest.mark.parametrize("eprint", ["2410.12345v2", "2410.54321"])
def test_verify_by_key_refuses_conflicting_arxiv_identifiers(evidence, paper_repo, eprint):
    client, urls = evidence
    (paper_repo / "references.bib").write_text(
        rf"@misc{{measured,title={{A \& B}},eprint={{{eprint}}},url={{https://arxiv.org/pdf/2410.12345v1.pdf}}}}"
    )
    answer = client.post("/api/evidence/verify", json={"bib_key": "measured"})
    assert answer.status_code == 409, answer.text
    assert not urls


def test_matching_doi_cannot_verify_an_uncorroborated_arxiv_identifier(evidence, paper_repo):
    client, _ = evidence
    (paper_repo / "references.bib").write_text(
        "@misc{measured,title={Measured result},doi={10.1234/example},eprint={2410.12345v1},source_origin={ai}}"
    )
    response = _verify(client)
    assert response.status_code == 409, response.text
    assert not _gate(client)["draft_ok"]


@pytest.mark.parametrize(("registry", "identifier", "bib_fields", "matching_title"), [
    ("crossref", "10.1234/example", "doi={10.1234/example}", "{MEASURED} -- result!"),
    ("arxiv", "2410.12345", "eprint={2410.12345}", "{A} -- B!"),
    ("dblp", "conf/test/Author24", "url={https://dblp.org:443/rec/conf/test/Author24}", "{MEASURED} -- result!"),
])
def test_matching_registry_identifiers_cannot_verify_unrelated_titles(
    evidence, paper_repo, registry, identifier, bib_fields, matching_title,
):
    client, _ = evidence
    path = paper_repo / "references.bib"
    path.write_text(f"@misc{{measured, title={{Unrelated study}}, {bib_fields}, source_origin={{ai}}}}")

    response = _verify(client, registry=registry, resolved_id=identifier)
    assert response.status_code == 409 and "title" in response.json()["detail"]
    assert client.get("/api/evidence").json()["entries"][0]["record_verified"] is False
    gate = _gate(client)
    assert not gate["draft_ok"] and gate["blocking_draft_keys"] == ["measured"]

    path.write_text(path.read_text().replace("Unrelated study", matching_title))
    assert _verify(client, registry=registry, resolved_id=identifier).json()["record_verified"]
    assert _gate(client)["draft_ok"]


def test_the_stored_registry_title_is_checked_even_when_the_bib_fingerprint_matches(evidence, paper_repo):
    client, _ = evidence
    (paper_repo / "references.bib").write_text(
        "@article{measured, title={Measured result}, doi={10.1234/example}, source_origin={ai}}"
    )
    assert _verify(client).json()["record_verified"]
    ledger = paper_repo / ".galley" / "evidence.json"
    data = json.loads(ledger.read_text())
    data["entries"][0]["canonical_bib"] = CROSSREF.replace("Measured result", "Unrelated study")
    ledger.write_text(json.dumps(data))

    assert client.get("/api/evidence").json()["entries"][0]["record_verified"] is False
    gate = _gate(client)
    assert not gate["draft_ok"] and gate["blocking_draft_keys"] == ["measured"]


@pytest.mark.parametrize("migration", ["direct", "via-5a2e238", "version-1", "missing-fingerprint"])
def test_legacy_manual_confirmation_requires_a_new_location_and_confirmation(evidence, paper_repo, migration):
    client, _ = evidence
    cited = {"cited_keys": ["measured"]}
    manual = {
        "registry": "manual", "resolved_id": "library-1", "source_origin": "author",
        "canonical_bib": "@book{measured,title={Old book}}",
    }
    _verify(client, **manual).raise_for_status()
    _locate(client).raise_for_status()
    _confirm(client).raise_for_status()
    assert _gate(client, **cited)["submission_ok"]

    # b0fafc4 kept the old confirmation when re-verifying different BibTeX
    # under the same manual ID and version. Reproduce its persisted ledger.
    ledger = paper_repo / ".galley" / "evidence.json"
    data = json.loads(ledger.read_text())
    entry, = data["entries"]
    entry.pop("manual_confirm_version", None)
    original = entry.pop("record_fingerprint")
    entry["canonical_bib"] = "@book{measured,title={Different book}}"
    # 5a2e238's first gate read wrote this exact digest for Different book
    # while leaving Old book's passage and confirmation intact.
    fingerprint = "3e3f797be9b52d75373fd5fcaef79585589f19526ac80630849befc3ccd08def"
    if migration in ("via-5a2e238", "version-1"):
        entry["record_fingerprint"] = fingerprint
    if migration == "version-1":
        entry["manual_confirm_version"] = 1
    if migration == "missing-fingerprint":
        entry["manual_confirm_version"] = 2
    old_claim, = entry["claims"]
    assert old_claim["passage_located"] and old_claim["author_confirmed"]
    ledger.write_text(json.dumps(data))

    # The gate can be the first reader after upgrading, before any listing.
    gate = _gate(client, **cited)
    assert not gate["submission_ok"] and gate["unresolved_submission_keys"] == ["measured"]
    migrated, = json.loads(ledger.read_text())["entries"]
    assert migrated["record_verified"] and migrated["record_fingerprint"] == fingerprint != original
    link, = migrated["claims"]
    assert link["reopened"] and not link["passage_located"] and not link["author_confirmed"]
    assert _confirm(client).status_code == 409
    client.post("/api/evidence/passage", json={
        **_claim(), "passage_quote": "The new book reports a positive result.", "page_or_section": "p. 9",
    }).raise_for_status()
    assert not _gate(client, **cited)["submission_ok"]
    _confirm(client).raise_for_status()
    fresh, = json.loads(ledger.read_text())["entries"]
    assert fresh["manual_confirm_version"] == 2
    assert fresh["record_fingerprint"] == migrated["record_fingerprint"]
    assert _gate(client, **cited)["submission_ok"]

    # The migration version alone cannot authorize another source change.
    fresh["canonical_bib"] = manual["canonical_bib"]
    ledger.write_text(json.dumps({"entries": [fresh]}))
    assert not _gate(client, **cited)["submission_ok"]


def test_legacy_record_gets_a_fingerprint_and_detects_later_canonical_changes(evidence, paper_repo):
    client, _ = evidence
    record = _verify(client).json()
    _locate(client).raise_for_status()
    _confirm(client).raise_for_status()
    ledger = paper_repo / ".galley" / "evidence.json"
    data = json.loads(ledger.read_text())
    del data["entries"][0]["record_fingerprint"]
    ledger.write_text(json.dumps(data))
    restored, = client.get("/api/evidence").json()["entries"]
    assert restored["record_fingerprint"] == record["record_fingerprint"]
    assert restored["claims"][0]["author_confirmed"]

    data = json.loads(ledger.read_text())
    data["entries"][0]["canonical_bib"] = CROSSREF.replace("R. Author", "Another Author")
    ledger.write_text(json.dumps(data))
    changed, = client.get("/api/evidence").json()["entries"]
    assert not changed["record_verified"] and changed["record_fingerprint"] is None
    claim, = changed["claims"]
    assert not claim["passage_located"] and not claim["author_confirmed"]


def test_same_line_citations_of_one_key_require_separate_confirmations(evidence, paper_repo):
    client, _ = evidence
    tex = paper_repo / "main.tex"
    tex.write_text(r"A positive result \cite{measured}. A second claim \cite{measured}." + "\n")
    _verify(client).raise_for_status()
    claims = client.get("/api/evidence").json()["entries"][0]["claims"]
    ids = [claim["claim_span_id"] for claim in claims]
    assert ids == ["main.tex#L1", "main.tex#L1:2"]

    first = {"claim_span_id": ids[0], "claim_text": None}
    _locate(client, **first).raise_for_status()
    _confirm(client, **first).raise_for_status()
    claims = client.get("/api/evidence").json()["entries"][0]["claims"]
    assert [claim["author_confirmed"] for claim in claims] == [True, False]
    gate = _gate(client)
    assert not gate["submission_ok"] and gate["unresolved_submission_keys"] == ["measured"]

    second = {"claim_span_id": ids[1], "claim_text": None}
    _locate(client, **second).raise_for_status()
    _confirm(client, **second).raise_for_status()
    assert _gate(client)["submission_ok"]


def test_unchanged_citation_of_multiple_keys_keeps_stored_line_clearances(evidence, paper_repo):
    client, _ = evidence
    (paper_repo / "main.tex").write_text(r"Two sources \cite{a,b}." + "\n")
    for key in ("a", "b"):
        _verify(client, bib_key=key).raise_for_status()
        # Older ledgers used the same source line ID independently for both keys.
        claim = {"bib_key": key, "claim_span_id": "main.tex#L1", "claim_text": None}
        _locate(client, **claim).raise_for_status()
        _confirm(client, **claim).raise_for_status()

    entries = client.get("/api/evidence").json()["entries"]
    assert {entry["bib_key"]: [link["claim_span_id"] for link in entry["claims"]] for entry in entries} == {
        "a": ["main.tex#L1"], "b": ["main.tex#L1"],
    }
    assert _gate(client)["submission_ok"]

    (paper_repo / "main.tex").write_text(r"Two sources \cite{a,b}. Another claim \cite{a}." + "\n")
    entries = client.get("/api/evidence").json()["entries"]
    assert {entry["bib_key"]: [link["claim_span_id"] for link in entry["claims"]] for entry in entries} == {
        "a": ["main.tex#L1", "main.tex#L1:2"], "b": ["main.tex#L1"],
    }


def test_every_live_span_needs_its_own_confirmation(evidence, paper_repo):
    client, _ = evidence
    tex = paper_repo / "main.tex"
    tex.write_text(r"The first result is positive. \cite{measured}" + "\n")
    _verify(client).raise_for_status()
    first = {"claim_span_id": "main.tex#L1", "claim_text": None}
    _locate(client, **first).raise_for_status()
    _confirm(client, **first).raise_for_status()
    assert _gate(client)["submission_ok"]

    tex.write_text(tex.read_text() + r"The second result is also positive. \cite{measured}" + "\n")
    claims = client.get("/api/evidence").json()["entries"][0]["claims"]
    assert [(link["claim_span_id"], link["author_confirmed"]) for link in claims] == [
        ("main.tex#L1", True), ("main.tex#L2", False),
    ]
    blocked = _gate(client)
    assert blocked["draft_ok"] and not blocked["submission_ok"]
    assert blocked["unresolved_submission_keys"] == ["measured"]

    second = {"claim_span_id": "main.tex#L2", "claim_text": None}
    _locate(client, **second).raise_for_status()
    _confirm(client, **second).raise_for_status()
    assert _gate(client)["submission_ok"]


@pytest.mark.parametrize(("old", "new"), [
    ("Measured result", "Different study"),
    ("R. Author", "S. Author"),
    ("2024", "2023"),
    ("https://example.org/record", "https://example.org/revised"),
    ("P. 3", "P. 9"),
    ("doi={10.1234/example}, ", ""),
])
def test_bib_edits_invalidate_verification_and_confirmations(evidence, paper_repo, old, new):
    client, urls = evidence
    (paper_repo / "main.tex").write_text(r"A positive result. \cite{measured}" + "\n")
    path = paper_repo / "references.bib"
    original = (
        "@article{measured, title={Measured result}, author={R. Author}, year={2024}, "
        "doi={10.1234/example}, url={https://example.org/record}, note={P. 3}, source_origin={ai}}"
    )
    path.write_text(original)
    _verify(client).raise_for_status()
    claim = {"claim_span_id": "main.tex#L1", "claim_text": None}
    _locate(client, **claim).raise_for_status()
    _confirm(client, **claim).raise_for_status()
    assert _gate(client)["submission_ok"]

    path.write_text(original.replace(old, new))
    implicit = client.post("/api/evidence/verify", json={"bib_key": "measured", "source_origin": "ai"})
    assert implicit.status_code == 200 and implicit.json()["record_verified"] is False
    assert client.post("/api/evidence/verify", json={"bib_key": "measured"}).status_code == 409
    assert len(urls) == 1
    entry = client.get("/api/evidence").json()["entries"][0]
    assert entry["record_verified"] is False
    assert entry["claims"][0]["reopened"] and not entry["claims"][0]["author_confirmed"]
    assert _gate(client)["blocking_draft_keys"] == ["measured"]
    path.write_text(original)
    assert not EvidenceLedger(paper_repo).listing().entries[0].record_verified


def test_listing_invalidates_author_verification_when_bib_content_changes(evidence, paper_repo):
    client, _ = evidence
    path = paper_repo / "references.bib"
    path.write_text('@string{authors = "R. Author"}\n@article{measured, author=authors, title={Measured result}}')
    assert _verify(client, source_origin="author").json()["record_verified"]
    path.write_text(path.read_text().replace("R. Author", "S. Author"))
    assert not client.get("/api/evidence").json()["entries"][0]["record_verified"]
