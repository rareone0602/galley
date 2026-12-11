import { getRoute, postRoute } from './client'
import type {
  BuildStatus,
  CitationEvidence,
  CitationGateResponse,
  EvidenceConfirmRequest,
  EvidenceVerifyRequest,
  EvidenceLedgerResponse,
  EvidencePassageRequest,
  PatchApplyRequest,
  PatchApplyResponse,
  QuickActionRequest,
  QuickActionResponse,
} from './contract'

/**
 * The Phase 1 paper routes: quick actions on a selection, revision-pinned
 * patches, the stamped build status and the citation evidence ledger.
 *
 * Every call goes through the schema-typed helpers in `./client`, so a route
 * renamed or reshaped on the backend fails to compile here after
 * `npm run gen:api` rather than failing at runtime.
 */
export const paperApi = {
  /** Run one of the four quick actions on a selected passage. */
  quickAction: (request: QuickActionRequest): Promise<QuickActionResponse> =>
    postRoute('/api/quick/action', request),

  /** Apply an accepted proposal. Refused with 409 and a `StalePatchError`
   *  body when the passage or its file moved since `base_rev`. */
  applyPatch: (request: PatchApplyRequest): Promise<PatchApplyResponse> =>
    postRoute('/api/files/patch', request),

  /** Your paper's last build, stamped with the source and PDF revisions. */
  buildStatus: (): Promise<BuildStatus> => getRoute('/api/build/status'),

  evidence: (): Promise<EvidenceLedgerResponse> => getRoute('/api/evidence'),

  /** Verify a citation's record. With no registry, the backend infers one
   *  from the bibliography entry where it can; an entry it cannot infer comes
   *  back unchanged (AI origin) or is refused with a 409 (author origin), and
   *  the caller asks for the registry and identifier. */
  verifyCitation: (request: EvidenceVerifyRequest): Promise<CitationEvidence> =>
    postRoute('/api/evidence/verify', request),

  locatePassage: (request: EvidencePassageRequest): Promise<CitationEvidence> =>
    postRoute('/api/evidence/passage', request),

  confirmClaim: (request: EvidenceConfirmRequest): Promise<CitationEvidence> =>
    postRoute('/api/evidence/confirm', request),

  citationGate: (): Promise<CitationGateResponse> => postRoute('/api/evidence/gate'),
}
