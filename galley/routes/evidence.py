"""The paper's citation evidence API."""

from fastapi import FastAPI, HTTPException

from ..services.evidence import (
    CitationEvidence, CitationGateRequest, CitationGateResponse,
    ConfirmApplicabilityRequest, EvidenceConflict, EvidenceLedgerResponse,
    LocatePassageRequest, RegistryError, VerifyCitationRequest,
)
from .deps import Deps


def register(app: FastAPI, d: Deps) -> None:
    @app.get("/api/evidence", response_model=EvidenceLedgerResponse)
    def evidence_ledger() -> EvidenceLedgerResponse:
        return d.evidence.listing()

    @app.post("/api/evidence/verify", response_model=CitationEvidence)
    def evidence_verify(body: VerifyCitationRequest) -> CitationEvidence:
        try:
            return d.evidence.verify(body)
        except EvidenceConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except RegistryError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post("/api/evidence/passage", response_model=CitationEvidence)
    def evidence_passage(body: LocatePassageRequest) -> CitationEvidence:
        try:
            return d.evidence.locate(body)
        except EvidenceConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/evidence/confirm", response_model=CitationEvidence)
    def evidence_confirm(body: ConfirmApplicabilityRequest) -> CitationEvidence:
        try:
            return d.evidence.confirm(body)
        except EvidenceConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/evidence/gate", response_model=CitationGateResponse)
    def evidence_gate(body: CitationGateRequest = CitationGateRequest()) -> CitationGateResponse:
        return d.evidence.gate(body)
