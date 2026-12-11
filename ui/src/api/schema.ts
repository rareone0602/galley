/**
 * The Phase 1 paper-workbench contract, in the shape `openapi-typescript`
 * emits.
 *
 * This file is a hand-written stand-in for generated output. It mirrors the
 * Pydantic v2 models agreed with the backend branch (`galley/paper-v2`), and it
 * is laid out exactly as `openapi-typescript` lays out a FastAPI schema
 * (`paths`, `components`, `operations`), so that regenerating it from the real
 * schema is a drop-in replacement:
 *
 *     GALLEY_OPENAPI=http://127.0.0.1:<scratch-port>/openapi.json npm run gen:api
 *
 * After regeneration, `npx tsc --noEmit` reports every place where the backend
 * and this stand-in disagree, through `./contract.ts` and `./client.ts`.
 *
 * Request bodies marked "not in the locked contract" were not specified by the
 * Phase 1 brief. They are the frontend's proposal and must be confirmed against
 * the backend's models when the branches merge.
 *
 * Only the Phase 1 routes are described here. The older routes (files, tree,
 * compile, synctex, git, branches, diff) are still typed by hand in
 * `./types.ts` until the generated schema covers them.
 */

export interface paths {
  '/api/quick/action': {
    parameters: { query?: never; header?: never; path?: never; cookie?: never }
    get?: never
    put?: never
    post: operations['quick_action_api_quick_action_post']
    delete?: never
    options?: never
    head?: never
    patch?: never
    trace?: never
  }
  '/api/files/patch': {
    parameters: { query?: never; header?: never; path?: never; cookie?: never }
    get?: never
    put?: never
    post: operations['apply_patch_api_files_patch_post']
    delete?: never
    options?: never
    head?: never
    patch?: never
    trace?: never
  }
  '/api/build/status': {
    parameters: { query?: never; header?: never; path?: never; cookie?: never }
    get: operations['build_status_api_build_status_get']
    put?: never
    post?: never
    delete?: never
    options?: never
    head?: never
    patch?: never
    trace?: never
  }
  '/api/evidence': {
    parameters: { query?: never; header?: never; path?: never; cookie?: never }
    get: operations['evidence_ledger_api_evidence_get']
    put?: never
    post?: never
    delete?: never
    options?: never
    head?: never
    patch?: never
    trace?: never
  }
  '/api/evidence/verify': {
    parameters: { query?: never; header?: never; path?: never; cookie?: never }
    get?: never
    put?: never
    post: operations['evidence_verify_api_evidence_verify_post']
    delete?: never
    options?: never
    head?: never
    patch?: never
    trace?: never
  }
  '/api/evidence/passage': {
    parameters: { query?: never; header?: never; path?: never; cookie?: never }
    get?: never
    put?: never
    post: operations['evidence_passage_api_evidence_passage_post']
    delete?: never
    options?: never
    head?: never
    patch?: never
    trace?: never
  }
  '/api/evidence/confirm': {
    parameters: { query?: never; header?: never; path?: never; cookie?: never }
    get?: never
    put?: never
    post: operations['evidence_confirm_api_evidence_confirm_post']
    delete?: never
    options?: never
    head?: never
    patch?: never
    trace?: never
  }
  '/api/evidence/gate': {
    parameters: { query?: never; header?: never; path?: never; cookie?: never }
    get?: never
    put?: never
    post: operations['evidence_gate_api_evidence_gate_post']
    delete?: never
    options?: never
    head?: never
    patch?: never
    trace?: never
  }
}

export type webhooks = Record<string, never>

export interface components {
  schemas: {
    /** One thing the build log says needs attention. */
    BuildProblem: {
      kind: string
      file?: string | null
      line?: number | null
      key?: string | null
      message: string
      /** @enum {string} */
      severity: 'error' | 'warning'
    }
    /** The paper's build, stamped with the revisions it describes. */
    BuildStatus: {
      ok: boolean
      source_rev: string
      pdf_rev: string | null
      stale: boolean
      problems: components['schemas']['BuildProblem'][]
      log_excerpt?: string
    }
    /** A finding anchored to a span of the source. */
    MarginNote: {
      id: string
      /** @enum {string} */
      kind: 'objection' | 'question' | 'citation' | 'notation' | 'slop'
      message: string
      line_start: number
      line_end: number
      span_anchor: string
    }
    /** A change in meaning, not only in wording, between original and proposal. */
    SemanticDelta: {
      /** @enum {string} */
      kind: 'quantifier' | 'qualifier' | 'comparison' | 'causal' | 'novelty' | 'term'
      before: string
      after: string
    }
    RevisionPatch: {
      original: string
      proposed: string
      base_rev: string
      base_fingerprint: string
      semantic_deltas: components['schemas']['SemanticDelta'][]
    }
    QuickActionRequest: {
      /** @enum {string} */
      action: 'challenge' | 'check_citation' | 'typeset' | 'tighten'
      path: string
      selection: string
      line_start: number
      line_end: number
      base_rev: string
      instruction?: string
    }
    QuickActionResponse: {
      action: string
      base_rev: string
      path: string
      line_start: number
      line_end: number
      /** @enum {string} */
      mode: 'note' | 'patch'
      notes: components['schemas']['MarginNote'][]
      patch: components['schemas']['RevisionPatch'] | null
      discord_anchor: string
    }
    PatchApplyRequest: {
      path: string
      base_rev: string
      base_fingerprint: string
      line_start: number
      line_end: number
      expected_original: string
      replacement: string
    }
    PatchApplyResponse: {
      ok: boolean
      new_rev: string
      new_fingerprint: string
    }
    /** The body of a 409: the passage moved since the proposal was made. */
    StalePatchError: {
      detail: string
      current_rev: string
      current_fingerprint: string
    }
    ClaimLink: {
      claim_span_id: string
      passage_quote: string
      page_or_section: string
      version_label: string
      passage_located: boolean
      claim_hash: string
      author_confirmed: boolean
      reopened: boolean
    }
    CitationEvidence: {
      bib_key: string
      /** @enum {string} */
      source_origin: 'author' | 'ai'
      record_verified: boolean
      registry: string | null
      resolved_id: string | null
      canonical_bib: string | null
      version_label: string | null
      claims: components['schemas']['ClaimLink'][]
    }
    EvidenceLedgerResponse: {
      entries: components['schemas']['CitationEvidence'][]
      unverified_ai_keys: string[]
    }
    CitationGateResponse: {
      draft_ok: boolean
      submission_ok: boolean
      blocking_draft_keys: string[]
      unresolved_submission_keys: string[]
    }
    /** Not in the locked contract: ask the registries to verify one record. */
    EvidenceVerifyRequest: {
      bib_key: string
    }
    /** Not in the locked contract: record where a claim's support was found. */
    EvidencePassageRequest: {
      bib_key: string
      claim_span_id: string
      passage_quote: string
      page_or_section: string
      version_label: string
    }
    /** Not in the locked contract: the author's applicability decision. */
    EvidenceConfirmRequest: {
      bib_key: string
      claim_span_id: string
      confirmed: boolean
    }
    HTTPValidationError: {
      detail?: components['schemas']['ValidationError'][]
    }
    ValidationError: {
      loc: (string | number)[]
      msg: string
      type: string
    }
  }
  responses: never
  parameters: never
  requestBodies: never
  headers: never
  pathItems: never
}

export type $defs = Record<string, never>

type JsonContent<T> = { headers: { [name: string]: unknown }; content: { 'application/json': T } }
type NoParameters = { query?: never; header?: never; path?: never; cookie?: never }
type Unprocessable = JsonContent<components['schemas']['HTTPValidationError']>

export interface operations {
  quick_action_api_quick_action_post: {
    parameters: NoParameters
    requestBody: { content: { 'application/json': components['schemas']['QuickActionRequest'] } }
    responses: {
      200: JsonContent<components['schemas']['QuickActionResponse']>
      422: Unprocessable
    }
  }
  apply_patch_api_files_patch_post: {
    parameters: NoParameters
    requestBody: { content: { 'application/json': components['schemas']['PatchApplyRequest'] } }
    responses: {
      200: JsonContent<components['schemas']['PatchApplyResponse']>
      409: JsonContent<components['schemas']['StalePatchError']>
      422: Unprocessable
    }
  }
  build_status_api_build_status_get: {
    parameters: NoParameters
    requestBody?: never
    responses: {
      200: JsonContent<components['schemas']['BuildStatus']>
    }
  }
  evidence_ledger_api_evidence_get: {
    parameters: NoParameters
    requestBody?: never
    responses: {
      200: JsonContent<components['schemas']['EvidenceLedgerResponse']>
    }
  }
  evidence_verify_api_evidence_verify_post: {
    parameters: NoParameters
    requestBody: { content: { 'application/json': components['schemas']['EvidenceVerifyRequest'] } }
    responses: {
      200: JsonContent<components['schemas']['CitationEvidence']>
      422: Unprocessable
    }
  }
  evidence_passage_api_evidence_passage_post: {
    parameters: NoParameters
    requestBody: { content: { 'application/json': components['schemas']['EvidencePassageRequest'] } }
    responses: {
      200: JsonContent<components['schemas']['CitationEvidence']>
      422: Unprocessable
    }
  }
  evidence_confirm_api_evidence_confirm_post: {
    parameters: NoParameters
    requestBody: { content: { 'application/json': components['schemas']['EvidenceConfirmRequest'] } }
    responses: {
      200: JsonContent<components['schemas']['CitationEvidence']>
      422: Unprocessable
    }
  }
  evidence_gate_api_evidence_gate_post: {
    parameters: NoParameters
    requestBody?: never
    responses: {
      200: JsonContent<components['schemas']['CitationGateResponse']>
    }
  }
}
