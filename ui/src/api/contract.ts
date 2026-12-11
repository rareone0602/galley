/**
 * Named types for the Phase 1 contract, read out of `./schema.ts`.
 *
 * Components import these names rather than reaching into `components`
 * directly, so a regenerated schema changes one file's worth of aliases and
 * nothing else. Every alias below must keep compiling after `npm run gen:api`;
 * one that does not is a contract drift to settle with the backend, not a type
 * to loosen.
 */
import type { components } from './schema'

type Schemas = components['schemas']

export type BuildProblem = Schemas['BuildProblem']
export type BuildStatus = Schemas['BuildStatus']
export type MarginNote = Schemas['MarginNote']
export type SemanticDelta = Schemas['SemanticDelta']
export type RevisionPatch = Schemas['RevisionPatch']
export type QuickActionRequest = Schemas['QuickActionRequest']
export type QuickActionResponse = Schemas['QuickActionResponse']
export type PatchApplyRequest = Schemas['PatchApplyRequest']
export type PatchApplyResponse = Schemas['PatchApplyResponse']
export type StalePatchError = Schemas['StalePatchError']
export type ClaimLink = Schemas['ClaimLink']
export type CitationEvidence = Schemas['CitationEvidence']
export type EvidenceLedgerResponse = Schemas['EvidenceLedgerResponse']
export type CitationGateResponse = Schemas['CitationGateResponse']
export type EvidenceVerifyRequest = Schemas['VerifyCitationRequest']
export type EvidencePassageRequest = Schemas['LocatePassageRequest']
export type EvidenceConfirmRequest = Schemas['ConfirmApplicabilityRequest']

export type QuickAction = QuickActionRequest['action']
export type MarginNoteKind = MarginNote['kind']
export type SemanticDeltaKind = SemanticDelta['kind']

/** Every quick action, in the order the selection bar offers them. The
 *  `satisfies` clause fails to compile if the schema gains or loses one. */
export const QUICK_ACTIONS = ['challenge', 'check_citation', 'typeset', 'tighten'] as const satisfies readonly QuickAction[]

type MissingAction = Exclude<QuickAction, (typeof QUICK_ACTIONS)[number]>
/** Compile-time check that `QUICK_ACTIONS` is exhaustive. */
export const QUICK_ACTIONS_EXHAUSTIVE: MissingAction extends never ? true : never = true

/** Narrow an unknown 409 body to `StalePatchError`.
 *
 *  FastAPI's `HTTPException(409, detail=model.model_dump())` nests the model
 *  under `detail`, while a `JSONResponse` returns it at the top level. Both
 *  shapes are accepted; anything else is not a stale-patch refusal. */
export function asStalePatchError(body: unknown): StalePatchError | null {
  const candidates: unknown[] = [body]
  if (isRecord(body) && isRecord(body.detail)) candidates.unshift(body.detail)
  for (const candidate of candidates) {
    if (
      isRecord(candidate) &&
      typeof candidate.detail === 'string' &&
      typeof candidate.current_rev === 'string' &&
      typeof candidate.current_fingerprint === 'string'
    ) {
      return {
        detail: candidate.detail,
        current_rev: candidate.current_rev,
        current_fingerprint: candidate.current_fingerprint,
      }
    }
  }
  return null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}
