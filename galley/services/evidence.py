"""A paper's bibliographic record, located passage and author confirmation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import quote, urlencode, urlsplit
from xml.etree import ElementTree

import httpx
from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator

from .files import edit_lock, editable_path, line_span, normalize_lines
from .project import BibEntry, bib_entries, citation_spans_in
from .revision import contained_path, input_paths

SourceOrigin = Literal["author", "ai"]
Registry = Literal["crossref", "arxiv", "dblp", "manual"]
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_MANUAL_CONFIRM_VERSION = 2


class ClaimLink(BaseModel):
    claim_span_id: str
    claim_text: str
    claim_hash: str
    passage_located: bool
    passage_quote: str
    page_or_section: str
    version_label: str
    author_confirmed: bool = False
    confirmed_version: str | None = None
    reopened: bool = False


class CitationEvidence(BaseModel):
    bib_key: str
    source_origin: SourceOrigin = "author"
    record_verified: bool = False
    record_fingerprint: str | None = None
    registry: Registry | None = None
    resolved_id: str | None = None
    canonical_bib: str | None = None
    version_label: str | None = None
    claims: list[ClaimLink] = Field(default_factory=lambda: [])


class EvidenceLedgerResponse(BaseModel):
    entries: list[CitationEvidence]
    unverified_ai_keys: list[str]


class VerifyCitationRequest(BaseModel):
    bib_key: NonEmpty
    source_origin: SourceOrigin = "author"
    registry: Registry | None = None
    resolved_id: NonEmpty | None = None
    version_label: NonEmpty | None = None
    canonical_bib: NonEmpty | None = None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if self.registry is None:
            if any(
                (self.resolved_id, self.version_label, self.canonical_bib)
            ):
                raise ValueError("Use a registry when specifying record metadata")
        elif not self.resolved_id:
            raise ValueError("A registry needs a resolved_id")
        elif self.registry == "manual":
            if self.source_origin != "author" or not self.canonical_bib or not self.version_label:
                raise ValueError("Manual verification requires an author source, BibTeX and a version")
        elif self.canonical_bib is not None:
            raise ValueError("Only a manual source accepts client-supplied BibTeX")
        return self


class LocatePassageRequest(BaseModel):
    bib_key: NonEmpty
    claim_span_id: NonEmpty
    claim_text: str | None = Field(default=None, min_length=1)
    passage_quote: NonEmpty
    page_or_section: NonEmpty
    version_label: NonEmpty


class ConfirmApplicabilityRequest(BaseModel):
    bib_key: NonEmpty
    claim_span_id: NonEmpty
    claim_hash: str
    passage_quote: str
    page_or_section: str
    version_label: str
    registry: Registry
    resolved_id: str
    record_fingerprint: str
    claim_text: str | None = Field(default=None, min_length=1)
    confirmed: bool = True


class CitationGateRequest(BaseModel):
    cited_keys: list[NonEmpty] = Field(default_factory=lambda: [])


class CitationGateResponse(BaseModel):
    draft_ok: bool
    submission_ok: bool
    blocking_draft_keys: list[str]
    unresolved_submission_keys: list[str]


class _StoredEvidence(CitationEvidence):
    bib_fingerprint: str | None = None
    manual_confirm_version: int | None = None

    @property
    def needs_manual_migration(self) -> bool:
        return self.registry == "manual" and (
            self.record_fingerprint is None or (self.manual_confirm_version or 0) < _MANUAL_CONFIRM_VERSION
        )


class _StoredLedger(BaseModel):
    entries: list[_StoredEvidence] = Field(default_factory=lambda: [])


class EvidenceConflict(ValueError):
    pass


class RegistryError(RuntimeError):
    pass


RegistryFetcher = Callable[[str], str]
LEDGER_PATH = Path(".galley/evidence.json")


def fetch_registry(url: str) -> str:
    response = httpx.get(url, timeout=10, headers={
        "Accept": "application/sparql-results+json" if url.startswith("https://sparql.dblp.org/") else "*/*",
    })
    response.raise_for_status()
    return response.text


_DOI = re.compile(r"10\.\d{4,9}/\S+", re.IGNORECASE)
_ARXIV = re.compile(r"(?:\d{4}\.\d{4,5}|[A-Za-z][\w.-]*/\d{7})(?:v[1-9]\d*)?")
_ARXIV_PATH = re.compile(r"^/(?P<route>abs|pdf|html|src|e-print|format|ps)/", re.I)
_ARXIV_VERSION = re.compile(r"v\d+$")
_DBLP = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)+")
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_ATOM = "{http://arxiv.org/schemas/atom}"


def _url_path(text: str, hosts: tuple[str, ...]) -> str | None:
    try:
        # BibTeX values can escape URL delimiters.
        parsed = urlsplit(re.sub(r"\\([?#])", r"\1", text))
    except ValueError:
        return None
    if parsed.scheme in ("http", "https") and parsed.hostname in hosts:
        return parsed.path
    return None


def _doi(text: str) -> str:
    text = text.strip()
    path = _url_path(text, ("doi.org", "dx.doi.org"))
    identifier = path.removeprefix("/") if path is not None else re.sub(r"^doi:\s*", "", text, flags=re.I)
    return re.sub(r"\\([&%#_${}])", r"\1", identifier).lower()


def _arxiv_id(text: str) -> str:
    text = text.strip()
    path = _url_path(text, ("arxiv.org", "www.arxiv.org", "export.arxiv.org"))
    if path is None:
        return re.sub(r"^arxiv:\s*", "", text, flags=re.I)
    prefix = _ARXIV_PATH.match(path)
    if prefix is None:
        return text
    identifier = path[prefix.end():]
    route = prefix["route"].lower()
    return identifier.removesuffix(f".{route}") if route in ("pdf", "html", "ps") else identifier


def _dblp_id(text: str) -> str:
    text = text.strip()
    path = _url_path(text, ("dblp.org",))
    identifier = path[5:] if path is not None and path.lower().startswith("/rec/") else re.sub(
        r"^dblp:", "", text, flags=re.I,
    )
    return identifier.removesuffix(".bib").removesuffix(".html")


def _bib_value(text: str) -> str:
    escaped = {c: "\\" + c for c in "&%#_${}"}
    escaped["\\"] = r"\textbackslash{}"
    return "".join(escaped.get(c, c) for c in " ".join(text.split()))


def _arxiv_record(identifier: str, body: str) -> tuple[str, str]:
    feed = ElementTree.fromstring(body)
    entry = feed.find(f"{_ATOM}entry")
    if entry is None:
        raise RegistryError("arXiv returned no matching record")
    actual = _arxiv_id(entry.findtext(f"{_ATOM}id", ""))
    title = entry.findtext(f"{_ATOM}title", "").strip()
    authors = " and ".join(
        author.findtext(f"{_ATOM}name", "")
        for author in entry.findall(f"{_ATOM}author")
    )
    year = entry.findtext(f"{_ATOM}published", "")[:4]
    unversioned = _ARXIV_VERSION.sub("", actual)
    if (
        not _ARXIV.fullmatch(actual) or identifier not in (actual, unversioned)
        or not title or not authors or not year.isdecimal()
    ):
        raise RegistryError("arXiv returned incomplete or different metadata")
    doi = _doi(entry.findtext(f"{_ARXIV_ATOM}doi", ""))
    doi_field = f"  doi = {{{_bib_value(doi)}}},\n" if _DOI.fullmatch(doi) else ""
    canonical = (
        f"@misc{{arxiv:{actual},\n"
        f"  title = {{{_bib_value(title)}}},\n"
        f"  author = {{{_bib_value(authors)}}},\n"
        f"  year = {{{year}}},\n"
        f"  eprint = {{{actual}}},\n"
        "  archivePrefix = {arXiv},\n"
        f"{doi_field}"
        f"  url = {{https://arxiv.org/abs/{actual}}}\n"
        "}"
    )
    return actual, canonical


class _SparqlValue(BaseModel):
    value: str


class _SparqlResults(BaseModel):
    bindings: list[dict[str, _SparqlValue]]


class _SparqlResponse(BaseModel):
    results: _SparqlResults


def _dblp_query(identifier: str) -> str:
    uri = f"https://dblp.org/rec/{quote(identifier)}"
    query = f"""
        PREFIX dblp: <https://dblp.org/rdf/schema#>
        SELECT ?title ?year ?bibtype ?journal ?booktitle ?volume ?number ?pages ?doi
               ?person ?ordinal ?role WHERE {{
          <{uri}> dblp:title ?title ;
                  dblp:yearOfPublication ?year ;
                  dblp:bibtexType ?bibtype .
          OPTIONAL {{ <{uri}> dblp:publishedInJournal ?journal }}
          OPTIONAL {{ <{uri}> dblp:publishedInBook ?booktitle }}
          OPTIONAL {{ <{uri}> dblp:publishedInJournalVolume ?volume }}
          OPTIONAL {{ <{uri}> dblp:publishedInJournalVolumeIssue ?number }}
          OPTIONAL {{ <{uri}> dblp:pagination ?pages }}
          OPTIONAL {{ <{uri}> dblp:doi ?doi }}
          OPTIONAL {{
            <{uri}> dblp:hasSignature ?signature .
            ?signature dblp:signatureDblpName ?person ; dblp:signatureOrdinal ?ordinal .
            VALUES ?role {{ dblp:AuthorSignature dblp:EditorSignature }}
            ?signature a ?role .
          }}
        }}
        ORDER BY ?ordinal ?person ?doi
    """
    return "https://sparql.dblp.org/sparql?" + urlencode({"query": " ".join(query.split())})


def _dblp_record(identifier: str, body: str) -> str:
    rows = _SparqlResponse.model_validate_json(body).results.bindings
    if not rows:
        raise RegistryError("DBLP returned no matching record")
    first = rows[0]
    entry_type = first["bibtype"].value.rsplit("#", 1)[-1].lower()
    title, year = first["title"].value, first["year"].value
    if not re.fullmatch(r"[a-z]+", entry_type) or not title.strip() or not year.isdecimal():
        raise RegistryError("DBLP returned incomplete metadata")
    fields = {"title": title, "year": year}
    for name in ("journal", "booktitle", "volume", "number", "pages", "doi"):
        item = first.get(name)
        if item:
            fields[name] = _doi(item.value) if name == "doi" else item.value
    for role in ("author", "editor"):
        names = [
            row["person"].value for row in rows if "person" in row and "role" in row
            and row["role"].value.endswith(f"#{role.capitalize()}Signature")
        ]
        if names:
            fields[role] = " and ".join(dict.fromkeys(names))
    fields["url"] = f"https://dblp.org/rec/{identifier}"
    formatted = ",\n".join(f"  {name} = {{{_bib_value(value)}}}" for name, value in fields.items())
    return f"@{entry_type}{{DBLP:{identifier},\n{formatted}\n}}"


def _registry_record(
    registry: Registry, identifier: str, fetcher: RegistryFetcher
) -> tuple[str, str]:
    if registry == "crossref":
        identifier = _doi(identifier)
        if not _DOI.fullmatch(identifier) or any(part in (".", "..") for part in identifier.split("/")):
            raise EvidenceConflict("Provide a Crossref DOI")
        url = f"https://api.crossref.org/works/{quote(identifier, safe='')}/transform/application/x-bibtex"
    elif registry == "arxiv":
        identifier = _arxiv_id(identifier)
        if not _ARXIV.fullmatch(identifier):
            raise EvidenceConflict("Provide an arXiv identifier")
        url = "https://export.arxiv.org/api/query?" + urlencode({"id_list": identifier})
    else:
        identifier = _dblp_id(identifier)
        if not _DBLP.fullmatch(identifier) or any(part in (".", "..") for part in identifier.split("/")):
            raise EvidenceConflict("Provide a DBLP publication key")
        url = _dblp_query(identifier)
    try:
        body = fetcher(url).strip()
        if registry == "arxiv":
            return _arxiv_record(identifier, body)
        if registry == "dblp":
            return identifier, _dblp_record(identifier, body)
        entries = bib_entries(body)
        if len(entries) == 1 and entries[0].fields.get("title", "").strip():
            if registry == "crossref" and _doi(entries[0].fields.get("doi", "")) == identifier:
                return identifier, body
    except (httpx.HTTPError, OSError, ElementTree.ParseError, ValidationError, KeyError) as exc:
        raise RegistryError(f"{registry} metadata lookup failed") from exc
    raise RegistryError(f"{registry} returned incomplete or different metadata")


def _bibliography(repo: Path) -> dict[str, list[BibEntry]]:
    bib: dict[str, list[BibEntry]] = {}
    for path in input_paths(repo):
        if path.suffix.lower() == ".bib":
            for entry in bib_entries(path.read_text(encoding="utf-8", errors="replace")):
                bib.setdefault(entry.key, []).append(entry)
    return bib


def _ai_keys(bib: dict[str, list[BibEntry]]) -> set[str]:
    return {
        key for key, records in bib.items()
        if any(
            record.fields.get("source_origin", record.fields.get("source-origin", "")).strip().lower()
            == "ai" for record in records
        )
    }


def _bib_fingerprint(records: list[BibEntry]) -> str:
    # Use the expanded fields as well as the entry text so a change to a
    # referenced BibTeX string invalidates verification too.
    normalized = sorted(json.dumps(
        [" ".join(record.raw.split()), {name: " ".join(value.split()) for name, value in record.fields.items()}],
        sort_keys=True,
    ) for record in records)
    return hashlib.sha256(json.dumps(normalized).encode()).hexdigest()


def _record_fingerprint(entry: _StoredEvidence) -> str:
    """A manual ID and version can be reused for different source material."""
    record = [
        entry.bib_key, entry.bib_fingerprint, entry.registry, entry.resolved_id,
        entry.version_label, entry.canonical_bib,
    ]
    return hashlib.sha256(json.dumps(record).encode()).hexdigest()


@dataclass(frozen=True)
class CitedSpan:
    id: str
    text: str


def _paper_citations(repo: Path, bib: dict[str, list[BibEntry]]) -> dict[str, dict[str, CitedSpan]]:
    citations: dict[str, dict[str, CitedSpan]] = {}
    for path in input_paths(repo):
        if path.suffix.lower() != ".tex":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(repo.resolve()).as_posix()
        occurrences: Counter[tuple[str, int, int]] = Counter()
        for key, start, end in citation_spans_in(text):
            base_id = f"{rel}#L{start}" + (f"-L{end}" if end != start else "")
            _, span_text, _ = line_span(text, start, end)
            for item in bib if key == "*" else (key,):
                occurrences[item, start, end] += 1
                count = occurrences[item, start, end]
                span_id = base_id if count == 1 else f"{base_id}:{count}"
                citations.setdefault(item, {})[span_id] = CitedSpan(span_id, span_text)
    return citations


def _record_identifiers(record: BibEntry) -> Iterator[tuple[Registry, str]]:
    """Yield every identifier, starting with the preferred registry for lookup."""
    url = record.fields.get("url", "").strip()
    for raw in (record.fields.get("doi", ""), url):
        doi = _doi(raw)
        if _DOI.fullmatch(doi):
            yield "crossref", doi
    for raw in (record.fields.get("eprint", ""), url):
        arxiv = _arxiv_id(raw)
        if _ARXIV.fullmatch(arxiv):
            yield "arxiv", arxiv
    if record.key.lower().startswith("arxiv:") and _ARXIV.fullmatch(arxiv := _arxiv_id(record.key)):
        yield "arxiv", arxiv
    for raw in (record.key, url):
        if raw.lower().startswith(("dblp:", "http://", "https://")) and _DBLP.fullmatch(dblp := _dblp_id(raw)):
            yield "dblp", dblp


def _infer_registry(records: list[BibEntry]) -> tuple[Registry, str] | None:
    choices: set[tuple[Registry, str]] = set()
    for record in records:
        identifiers = _record_identifiers(record)
        preferred = next(identifiers, None)
        if preferred is None:
            continue
        choices.add(preferred)
        if preferred[0] == "arxiv":
            choices.update(choice for choice in identifiers if choice[0] == "arxiv")

    # A versioned ID subsumes its own base ID. Different bases and versions
    # remain separate choices and require an explicit lookup.
    for registry, identifier in tuple(choices):
        if registry == "arxiv":
            base = _ARXIV_VERSION.sub("", identifier)
            if base != identifier:
                choices.discard((registry, base))
    return next(iter(choices)) if len(choices) == 1 else None


def _same_identifier(registry: Registry, expected: str, verified: set[str]) -> bool:
    if registry == "arxiv":
        base = _ARXIV_VERSION.sub("", expected)
        if expected == base:
            return {_ARXIV_VERSION.sub("", value) for value in verified} == {base}
        return expected in verified and verified <= {base, expected}
    return verified == {expected}


def _title_key(value: str) -> str:
    # BibTeX uses braces to preserve capitalization. Ignore punctuation and
    # spacing when comparing the human-readable titles.
    return "".join(char for char in value.casefold() if char.isalnum())


def _record_mismatch(
    entry: CitationEvidence, records: list[BibEntry]
) -> str | None:
    if entry.registry == "manual" and entry.source_origin == "author":
        return None
    mismatch = "The registry record does not match the bibliography entry"
    if entry.registry is None or entry.resolved_id is None or entry.canonical_bib is None:
        return mismatch
    if entry.registry == "manual":
        return "AI-introduced entries require external registry verification"
    canonical = bib_entries(entry.canonical_bib)
    if len(canonical) != 1:
        return mismatch
    title = _title_key(canonical[0].fields.get("title", ""))
    # The lookup ID establishes the queried registry identity. Other identifiers
    # need corroboration from the returned record.
    verified = {entry.registry: {entry.resolved_id}}
    for registry, identifier in _record_identifiers(canonical[0]):
        verified.setdefault(registry, set()).add(identifier)
    for record in records:
        bib_title = record.fields.get("title", "").strip()
        title_matches = bool(title) and _title_key(bib_title) == title
        if bib_title and not title_matches:
            return "The bibliography title does not match the registry record title"
        identifiers = list(_record_identifiers(record))
        if any(
            not _same_identifier(registry, identifier, verified.get(registry, set()))
            for registry, identifier in identifiers
        ):
            return mismatch
        if entry.source_origin == "ai" and not identifiers and not title_matches:
            return mismatch
    return None


_SPAN = re.compile(r"(?P<path>.+)#L(?P<start>[1-9]\d*)(?:-L(?P<end>[1-9]\d*))?(?::[1-9]\d*)?")


def _source_claim(repo: Path, span_id: str) -> str | None:
    match = _SPAN.fullmatch(span_id)
    if match is None:
        return None
    try:
        path = editable_path(repo, match["path"])
        start, end = int(match["start"]), int(match["end"] or match["start"])
        if end < start:
            return None
        return line_span(path.read_text(encoding="utf-8"), start, end)[1]
    except (FileNotFoundError, ValueError, IndexError, IsADirectoryError):
        return None


def _claim_hash(claim_text: str) -> str:
    return hashlib.sha256(claim_text.encode()).hexdigest()


def _reopen(link: ClaimLink, *, clear_location: bool = False) -> None:
    if clear_location:
        link.passage_located = False
    link.reopened = True
    link.author_confirmed = False


def _invalidate(entry: CitationEvidence) -> None:
    entry.record_verified = False
    entry.record_fingerprint = None
    for link in entry.claims:
        _reopen(link, clear_location=True)


class EvidenceLedger:
    def __init__(self, repo: Path, fetcher: RegistryFetcher | None = None) -> None:
        self.repo = repo
        self.path = repo / LEDGER_PATH
        self.fetcher = fetcher or fetch_registry

    def _read(self) -> dict[str, _StoredEvidence]:
        path = contained_path(self.repo.resolve(), self.path)
        if path is None:
            raise EvidenceConflict("The citation ledger is outside the paper checkout")
        try:
            data = _StoredLedger.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return {}
        return {entry.bib_key: entry for entry in data.entries}

    def _save(self, entries: dict[str, _StoredEvidence]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = _StoredLedger(entries=[entries[key] for key in sorted(entries)])
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write((data.model_dump_json(indent=2) + "\n").encode())
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _refresh_records(
        entries: dict[str, _StoredEvidence], bib: dict[str, list[BibEntry]], ai_keys: set[str]
    ) -> bool:
        changed = False
        for key, entry in entries.items():
            if key in ai_keys and entry.source_origin != "ai":
                entry.source_origin = "ai"
                changed = True
            records = bib.get(key, [])
            if not entry.record_verified:
                continue
            fingerprint = _record_fingerprint(entry)
            if (
                entry.bib_fingerprint != _bib_fingerprint(records)
                or _record_mismatch(entry, records) is not None
                or entry.record_fingerprint not in (None, fingerprint)
            ):
                _invalidate(entry)
                changed = True
                continue
            # Earlier migrations could fingerprint new manual BibTeX while
            # retaining passages from the previous source. Reopen every link
            # before advancing the migration version for the whole record.
            if entry.needs_manual_migration:
                for link in entry.claims:
                    _reopen(link, clear_location=True)
                entry.manual_confirm_version = _MANUAL_CONFIRM_VERSION
                changed = True
            if entry.record_fingerprint is None:
                entry.record_fingerprint = fingerprint
                changed = True
        return changed

    def _entries(
        self, bib: dict[str, list[BibEntry]], *, refresh_claims: bool = False, persist: bool = True,
    ) -> dict[str, _StoredEvidence]:
        entries = self._read()
        ai_keys = _ai_keys(bib)
        records_changed = self._refresh_records(entries, bib, ai_keys)
        claims_changed = refresh_claims and self._refresh_claims(entries)
        if persist and (records_changed or claims_changed):
            self._save(entries)
        for key in ai_keys:
            entries.setdefault(key, _StoredEvidence(bib_key=key, source_origin="ai"))
        return entries

    @staticmethod
    def _unverified_ai(entries: dict[str, _StoredEvidence]) -> list[str]:
        return sorted(
            entry.bib_key for entry in entries.values()
            if entry.source_origin == "ai" and not entry.record_verified
        )

    def _refresh_claims(self, stored: dict[str, _StoredEvidence]) -> bool:
        changed = False
        for entry in stored.values():
            for link in entry.claims:
                if _SPAN.fullmatch(link.claim_span_id) is None:
                    continue
                current = _source_claim(self.repo, link.claim_span_id) or ""
                if link.claim_hash != _claim_hash(current):
                    _reopen(link)
                    link.claim_text, link.claim_hash = current, _claim_hash(current)
                    changed = True
        return changed

    def listing(self) -> EvidenceLedgerResponse:
        with edit_lock(self.repo):
            bib = _bibliography(self.repo)
            entries = self._entries(bib, refresh_claims=True)
            for key, spans in _paper_citations(self.repo, bib).items():
                entry = entries.setdefault(key, _StoredEvidence(bib_key=key))
                known = {link.claim_span_id for link in entry.claims}
                entry.claims.extend(
                    ClaimLink(
                        claim_span_id=span.id, claim_text=span.text, claim_hash=_claim_hash(span.text),
                        passage_located=False, passage_quote="", page_or_section="",
                        version_label=entry.version_label or "",
                    )
                    for span in spans.values() if span.id not in known
                )
            return EvidenceLedgerResponse(
                entries=[entries[key] for key in sorted(entries)],
                unverified_ai_keys=self._unverified_ai(entries),
            )

    def draft_blockers(self, tree: Path, *, ledger_tree: Path | None = None) -> list[str]:
        ledger_tree = ledger_tree or tree
        if tree == ledger_tree == self.repo:
            with edit_lock(self.repo):
                return self._unverified_ai(self._entries(_bibliography(tree)))

        ledger = self if ledger_tree == self.repo else EvidenceLedger(ledger_tree)
        return self._unverified_ai(ledger._entries(_bibliography(tree), persist=False))

    def _claim_text(
        self, span_id: str, supplied: str | None, previous: str | None = None
    ) -> str:
        if _SPAN.fullmatch(span_id):
            actual = _source_claim(self.repo, span_id)
            if actual is None or not actual.strip():
                raise EvidenceConflict("This claim span could not be read from the paper")
            if supplied is not None and normalize_lines(supplied) != actual:
                raise EvidenceConflict("The claim changed in the paper. Reload the claim span.")
            return actual
        if supplied is None and previous is None:
            raise EvidenceConflict("Provide claim_text for a span ID without source lines")
        return supplied if supplied is not None else previous or ""

    def verify(self, request: VerifyCitationRequest) -> CitationEvidence:
        key = request.bib_key
        registry = request.registry
        identifier = request.resolved_id
        with edit_lock(self.repo):
            bib = _bibliography(self.repo)
            entries = self._entries(bib)
            entry = entries.setdefault(key, _StoredEvidence(bib_key=key))
            if request.source_origin == "ai" or key in _ai_keys(bib):
                entry.source_origin = "ai"
                if entry.registry == "manual":
                    _invalidate(entry)
                # Keep the AI registration even if the registry lookup fails.
                self._save(entries)
            if entry.source_origin == "ai" and registry == "manual":
                raise EvidenceConflict("AI-introduced entries require external registry verification")
            records = bib.get(key, [])
            fingerprint = _bib_fingerprint(records)
            if registry is None:
                inferred = _infer_registry(records)
                if inferred is None or (entry.registry is not None and entry.bib_fingerprint != fingerprint):
                    if request.source_origin == "ai":
                        _invalidate(entry)
                        self._save(entries)
                        return entry
                    raise EvidenceConflict("Provide the registry and identifier for this bibliography entry")
                registry, identifier = inferred
        if identifier is None:
            raise EvidenceConflict("Verification requires a registry identifier")
        if registry == "manual":
            canonical = request.canonical_bib or ""
            records = bib_entries(canonical)
            if len(records) != 1 or not records[0].fields.get("title", "").strip():
                raise EvidenceConflict("Provide one complete BibTeX entry for the manual source")
        else:
            identifier, canonical = _registry_record(registry, identifier, self.fetcher)
        version = request.version_label or identifier
        with edit_lock(self.repo):
            current_bib = _bibliography(self.repo)
            entries = self._entries(current_bib)
            entry = entries.setdefault(key, _StoredEvidence(bib_key=key))
            current_records = current_bib.get(key, [])
            if _bib_fingerprint(current_records) != fingerprint:
                raise EvidenceConflict("The bibliography entry changed during verification. Reload and verify again.")
            if entry.source_origin == "ai" and registry == "manual":
                raise EvidenceConflict("AI-introduced entries require external registry verification")
            verified = entry.model_copy(update={
                "registry": registry, "resolved_id": identifier, "version_label": version,
                "canonical_bib": canonical, "record_verified": True, "bib_fingerprint": fingerprint,
            })
            mismatch = _record_mismatch(verified, current_records)
            if mismatch is not None:
                _invalidate(entry)
                self._save(entries)
                raise EvidenceConflict(mismatch)
            verified.record_fingerprint = _record_fingerprint(verified)
            source_changed = verified.record_fingerprint != entry.record_fingerprint
            for link in verified.claims:
                if source_changed or link.version_label != version:
                    _reopen(link, clear_location=True)
            if source_changed:
                verified.manual_confirm_version = _MANUAL_CONFIRM_VERSION if registry == "manual" else None
            entries[key] = verified
            self._save(entries)
            return verified

    def locate(self, request: LocatePassageRequest) -> CitationEvidence:
        with edit_lock(self.repo):
            entries = self._entries(_bibliography(self.repo))
            entry = entries.setdefault(request.bib_key, _StoredEvidence(bib_key=request.bib_key))
            link = next(
                (link for link in entry.claims if link.claim_span_id == request.claim_span_id),
                None,
            )
            claim_text = self._claim_text(
                request.claim_span_id, request.claim_text, link.claim_text if link else None
            )
            claim_hash = _claim_hash(claim_text)
            if link is None:
                link = ClaimLink(
                    claim_span_id=request.claim_span_id, claim_text=claim_text,
                    claim_hash=claim_hash, passage_located=True, passage_quote=request.passage_quote,
                    page_or_section=request.page_or_section, version_label=request.version_label,
                )
                entry.claims.append(link)
            else:
                if (
                    link.claim_hash != claim_hash or link.version_label != request.version_label
                    or link.passage_quote != request.passage_quote
                    or link.page_or_section != request.page_or_section
                ):
                    _reopen(link)
                link.claim_text = claim_text
                link.claim_hash = claim_hash
                link.passage_quote = request.passage_quote
                link.page_or_section = request.page_or_section
                link.version_label = request.version_label
                link.passage_located = True
            self._save(entries)
            return entry

    def confirm(self, request: ConfirmApplicabilityRequest) -> CitationEvidence:
        with edit_lock(self.repo):
            # Reread source spans under the same lock as the comparison and
            # write. Another tab may already have refreshed the stored hash.
            entries = self._entries(_bibliography(self.repo), refresh_claims=True)
            entry = entries.get(request.bib_key)
            if entry is None:
                raise EvidenceConflict("Locate a passage before confirming applicability")
            link = next(
                (link for link in entry.claims if link.claim_span_id == request.claim_span_id),
                None,
            )
            if link is None:
                raise EvidenceConflict("Locate a passage before confirming applicability")
            if (
                not link.claim_text.strip()
                or request.claim_hash != link.claim_hash
                or request.claim_hash != _claim_hash(link.claim_text)
                or (request.claim_text is not None and request.claim_text != link.claim_text)
                or request.passage_quote != link.passage_quote
                or request.page_or_section != link.page_or_section
                or request.version_label != link.version_label
                or request.version_label != entry.version_label
                or request.registry != entry.registry
                or request.resolved_id != entry.resolved_id
                or request.record_fingerprint != entry.record_fingerprint
            ):
                raise EvidenceConflict("The claim, passage or source changed. Refresh and review it again.")
            if not request.confirmed:
                link.author_confirmed = False
                link.confirmed_version = None
            else:
                if not entry.record_verified or not link.passage_located:
                    raise EvidenceConflict("Verify the record and locate a passage in that version before confirming")
                link.author_confirmed = True
                link.confirmed_version = link.version_label
                link.reopened = False
            self._save(entries)
            return entry

    def gate(self, request: CitationGateRequest) -> CitationGateResponse:
        with edit_lock(self.repo):
            bib = _bibliography(self.repo)
            entries = self._entries(bib, refresh_claims=True)
            blocking = self._unverified_ai(entries)
            cited = _paper_citations(self.repo, bib)
            unresolved = sorted(
                key for key in cited.keys() | set(request.cited_keys)
                if not _submission_ready(entries.get(key), cited.get(key, {}))
            )
            return CitationGateResponse(
                draft_ok=not blocking, submission_ok=not blocking and not unresolved,
                blocking_draft_keys=blocking, unresolved_submission_keys=unresolved,
            )


def _submission_ready(entry: _StoredEvidence | None, live: dict[str, CitedSpan]) -> bool:
    if entry is None or not entry.record_verified or not entry.record_fingerprint or entry.needs_manual_migration:
        return False
    confirmed = {
        link.claim_span_id for link in entry.claims
        if link.passage_located and link.author_confirmed and not link.reopened
        and link.confirmed_version == link.version_label == entry.version_label
        and link.claim_hash == _claim_hash(link.claim_text)
    }
    required = live.keys() | {
        link.claim_span_id for link in entry.claims if not live or _SPAN.fullmatch(link.claim_span_id) is None
    }
    return bool(required) and required <= confirmed
