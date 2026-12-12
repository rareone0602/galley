import { useCallback, useEffect, useState } from 'react'
import {
  HttpError,
  Unreachable,
  api,
  type CitationEvidence,
  type CitationGateResponse,
  type ClaimLink,
  type EvidenceLedgerResponse,
  type EvidenceVerifyRequest,
  type SourceLocation,
} from '../api'
import { record } from '../usage'

type Load =
  | { kind: 'loading' }
  | { kind: 'ok'; ledger: EvidenceLedgerResponse; gate: CitationGateResponse | null }
  | { kind: 'unsupported' }
  | { kind: 'error'; message: string }

/** The registries a record can be verified against. */
type Registry = NonNullable<EvidenceVerifyRequest['registry']>
const REGISTRIES: { id: Registry; label: string; placeholder: string }[] = [
  { id: 'crossref', label: 'crossref', placeholder: 'a DOI, like 10.1145/3292500' },
  { id: 'arxiv', label: 'arxiv', placeholder: 'an arXiv id, like 2001.08361' },
  { id: 'dblp', label: 'dblp', placeholder: 'a DBLP key, like conf/nips/VaswaniSPUJGKP17' },
  { id: 'manual', label: 'by hand', placeholder: 'a name for the source, like isbn:9780262046824' },
]

/** Runs one change to the ledger. Resolves with the answer, or with null
 *  after the refusal has been written on the row it belongs to. */
type Change = <T>(scope: string, tag: string, what: () => Promise<T>, event: string) => Promise<T | null>

/** Where a claim span points, when its id is written `path#L<n>`. */
function claimLocation(spanId: string): SourceLocation | null {
  const match = /^(.+?)#L(\d+)/.exec(spanId)
  if (!match || !match[1] || !match[2]) return null
  return { path: match[1], line: Number(match[2]), in_project: true }
}

const blocking = (entry: CitationEvidence) => entry.source_origin === 'ai' && !entry.record_verified
const complete = (entry: CitationEvidence) =>
  entry.record_verified && (entry.claims ?? []).every((c) => c.passage_located && c.author_confirmed && !c.reopened)

/** The order a referee would read the ledger in: what blocks the draft,
 *  then what was reopened, then what is unfinished, then what is done. */
function urgency(entry: CitationEvidence): number {
  if (blocking(entry)) return 0
  if ((entry.claims ?? []).some((c) => c.reopened)) return 1
  if (!complete(entry)) return 2
  return 3
}

/**
 * The citation evidence drawer: three facts per citation, never one.
 *
 * A citation is sound when its record exists (verified against Crossref,
 * arXiv, DBLP or by hand), when the passage that supports the claim has been
 * found in the source (quote, page or section, and version), and when the
 * author has confirmed that the passage supports this claim. The three are
 * shown apart because they fail apart: a real paper can be cited for
 * something it never says.
 *
 * A confirmation is reopened by the backend when the claim's wording or the
 * source's version changes, and the drawer says so rather than keeping a
 * tick that no longer means anything.
 */
export default function EvidencePanel({
  shown,
  stamp,
  onJump,
}: {
  /** The drawer is on screen. The ledger is read every time it comes into
   *  view, so a banner's "open evidence" never opens an old ledger. */
  shown: boolean
  /** Changes when the build status does: a new blocking key, a new source
   *  revision. The ledger is read again when it changes while on screen. */
  stamp: string
  onJump: (where: SourceLocation) => void
}) {
  const [load, setLoad] = useState<Load>({ kind: 'loading' })
  const [busy, setBusy] = useState<string | null>(null)
  /** Refusals, by the row they belong to: a citation's key, or a claim's. */
  const [problems, setProblems] = useState<Record<string, string>>({})
  const [locating, setLocating] = useState<string | null>(null)

  const refresh = useCallback(async () => {
    try {
      const [ledger, gate] = await Promise.all([
        api.evidence(),
        api.citationGate().catch((e: unknown) => {
          if (e instanceof HttpError && (e.status === 404 || e.status === 405)) return null
          throw e
        }),
      ])
      setLoad({ kind: 'ok', ledger, gate })
    } catch (e) {
      if (e instanceof Unreachable) return
      if (e instanceof HttpError && (e.status === 404 || e.status === 405)) setLoad({ kind: 'unsupported' })
      else setLoad({ kind: 'error', message: e instanceof Error ? e.message : String(e) })
    }
  }, [])

  useEffect(() => {
    if (shown) void refresh()
  }, [shown, stamp, refresh])

  /** Run one change to the ledger, then read the ledger and the gate again:
   *  a confirmation can change the gate, and the backend owns both. A
   *  refusal is written on the row the change was made from. */
  const change: Change = async (scope, tag, what, event) => {
    setBusy(tag)
    setProblems(({ [scope]: _dropped, ...rest }) => rest)
    try {
      const answer = await what()
      record(event)
      await refresh()
      return answer
    } catch (e) {
      setProblems((all) => ({ ...all, [scope]: e instanceof Error ? e.message : String(e) }))
      return null
    } finally {
      setBusy(null)
    }
  }

  if (load.kind === 'loading') return <div className="evidence empty small">reading the ledger…</div>
  if (load.kind === 'unsupported')
    return <div className="evidence empty small">this galley does not keep a citation ledger yet.</div>
  if (load.kind === 'error')
    return (
      <div className="evidence">
        <p className="bad small">the ledger could not be read: {load.message}</p>
        <button className="tiny" onClick={() => void refresh()}>
          try again
        </button>
      </div>
    )

  const { ledger, gate } = load
  const entries = [...ledger.entries].sort((a, b) => urgency(a) - urgency(b) || a.bib_key.localeCompare(b.bib_key))
  const done = entries.filter(complete).length

  const scrollTo = (key: string) =>
    document.getElementById(`evidence-${key}`)?.scrollIntoView({ block: 'start', behavior: 'smooth' })

  return (
    <div className="evidence">
      <section className="gate" aria-label="Citation gate">
        <div className="row">
          <h3 className="hand">citation gate</h3>
          <span className="grow" />
          <button className="tiny" onClick={() => void refresh()} disabled={busy !== null}>
            refresh
          </button>
        </div>
        {gate ? (
          <>
            <GateLine
              label="draft"
              ok={gate.draft_ok}
              okText="clear to circulate"
              keys={gate.blocking_draft_keys}
              badText={(n) => `blocked by ${n === 1 ? 'one citation' : `${n} citations`}`}
              severe
              onKey={scrollTo}
            />
            <GateLine
              label="submission"
              ok={gate.submission_ok}
              okText="every citation has all three facts"
              keys={gate.unresolved_submission_keys}
              badText={(n) => `${n === 1 ? 'one citation' : `${n} citations`} still unresolved`}
              severe={false}
              onKey={scrollTo}
            />
          </>
        ) : (
          <p className="muted small">this galley does not compute the gate yet.</p>
        )}
        <p className="muted small">
          {entries.length === 1 ? '1 citation' : `${entries.length} citations`} · {done} complete
          {ledger.unverified_ai_keys.length > 0 && ` · ${ledger.unverified_ai_keys.length} from an AI, unverified`}
        </p>
      </section>

      {entries.length === 0 && <p className="empty small">no citations in the ledger yet.</p>}

      {entries.map((entry) => (
        <article
          key={entry.bib_key}
          id={`evidence-${entry.bib_key}`}
          className={`ev-entry${complete(entry) ? ' complete' : ''}${blocking(entry) ? ' blocking' : ''}`}
        >
          <div className="row entry-head">
            <code className="bib-key">{entry.bib_key}</code>
            <span className="origin">{entry.source_origin === 'ai' ? 'suggested by an AI' : 'added by the author'}</span>
            <span className="grow" />
            {blocking(entry) && <span className="blocking-stamp">draft-blocking</span>}
          </div>

          <ol className="facts">
            <RecordFact entry={entry} busy={busy} problem={problems[entry.bib_key] ?? null} onChange={change} />
          </ol>

          {(entry.claims ?? []).length === 0 ? (
            <p className="muted small claim-none">no claim in the paper cites it yet.</p>
          ) : (
            (entry.claims ?? []).map((claim) => (
              <Claim
                key={claim.claim_span_id}
                entry={entry}
                claim={claim}
                busy={busy}
                locating={locating === `${entry.bib_key}:${claim.claim_span_id}`}
                onLocate={(open) => setLocating(open ? `${entry.bib_key}:${claim.claim_span_id}` : null)}
                problem={problems[`${entry.bib_key}:${claim.claim_span_id}`] ?? null}
                onJump={onJump}
                onChange={change}
              />
            ))
          )}
        </article>
      ))}
    </div>
  )
}

function GateLine({
  label,
  ok,
  okText,
  keys,
  badText,
  severe,
  onKey,
}: {
  label: string
  ok: boolean
  okText: string
  keys: string[]
  badText: (n: number) => string
  /** A failure here is an error (red), not merely unfinished work. */
  severe: boolean
  onKey: (key: string) => void
}) {
  return (
    <p className={`gate-line ${ok ? 'ok' : severe ? 'failed' : 'todo'}`}>
      <span className="gate-label">{label}</span>
      <span>
        {ok ? okText : badText(keys.length)}
        {!ok && keys.length > 0 && ': '}
        {!ok &&
          keys.map((key, i) => (
            <span key={key}>
              {i > 0 && ', '}
              <button className="link mono" onClick={() => onKey(key)}>
                {key}
              </button>
            </span>
          ))}
      </span>
    </p>
  )
}

/**
 * The first fact: does the cited record exist. "verify" first lets the
 * backend read the registry off the bibliography entry (a DOI, an arXiv id);
 * when it cannot, the row asks for the registry and identifier itself rather
 * than leaving a red blocker with nothing to press. A source verified by
 * hand takes one complete BibTeX entry, and only for a citation the author
 * added: an AI-suggested one must match an external registry.
 */
function RecordFact({
  entry,
  busy,
  problem,
  onChange,
}: {
  entry: CitationEvidence
  busy: string | null
  problem: string | null
  onChange: Change
}) {
  const [formOpen, setFormOpen] = useState(false)
  const [hint, setHint] = useState<string | null>(null)
  const [registry, setRegistry] = useState<Registry>(entry.registry && entry.registry !== 'manual' ? entry.registry : 'crossref')
  const [identifier, setIdentifier] = useState(entry.resolved_id ?? '')
  const [canonical, setCanonical] = useState(entry.canonical_bib ?? '')
  const [version, setVersion] = useState(entry.version_label ?? '')
  const tag = `verify:${entry.bib_key}`
  const manualAllowed = entry.source_origin === 'author'
  const manual = registry === 'manual' && manualAllowed
  const choices = REGISTRIES.filter((r) => r.id !== 'manual' || manualAllowed)
  const missing = !identifier.trim()
    ? 'provide the registry and identifier to verify.'
    : manual && !canonical.trim()
      ? 'paste one complete BibTeX entry for a source verified by hand.'
      : manual && !version.trim()
        ? 'enter the edition or version for a source verified by hand.'
        : null

  /** Let the backend read the registry off the entry. */
  async function infer() {
    setHint(null)
    const answer = await onChange(
      entry.bib_key,
      tag,
      () => api.verifyCitation({ bib_key: entry.bib_key, source_origin: entry.source_origin }),
      'evidence.verify',
    )
    if (answer === null || !answer.record_verified) {
      // Refused (the refusal is on the row), or answered without verifying:
      // either way nothing could be read off the entry, so ask for it.
      if (answer !== null) setHint('nothing in the entry names a registry. provide the registry and identifier.')
      setFormOpen(true)
    }
  }

  async function submit() {
    if (missing) {
      setHint(missing)
      return
    }
    setHint(null)
    const request: EvidenceVerifyRequest = {
      bib_key: entry.bib_key,
      source_origin: entry.source_origin,
      registry: manual ? 'manual' : registry,
      resolved_id: identifier.trim(),
      ...(manual ? { canonical_bib: canonical.trim() } : {}),
      ...(manual && version.trim() ? { version_label: version.trim() } : {}),
    }
    const answer = await onChange(entry.bib_key, tag, () => api.verifyCitation(request), 'evidence.verify')
    if (answer?.record_verified) setFormOpen(false)
    // Answered without verifying: the form stays open, and says why.
    else if (answer !== null) setHint('the registry did not confirm this record. check the registry and identifier.')
  }

  return (
    <>
      <li className={`fact ${entry.record_verified ? 'done' : blocking(entry) ? 'failed' : 'todo'}`}>
        <span className="fact-name">record</span>
        <span className="fact-detail">
          {entry.record_verified ? (
            <>
              verified with {entry.registry === 'manual' ? 'a hand-checked entry' : (entry.registry ?? 'a registry')}
              {entry.resolved_id && (
                <>
                  {' · '}
                  <code>{entry.resolved_id}</code>
                </>
              )}
              {entry.version_label && ` · ${entry.version_label}`}
            </>
          ) : (
            'not verified'
          )}
        </span>
        {!entry.record_verified && !formOpen && (
          <button className="tiny" disabled={busy !== null} onClick={() => void infer()}>
            {busy === tag ? 'verifying…' : 'verify'}
          </button>
        )}
        {!entry.record_verified && formOpen && (
          <button className="tiny" disabled={busy !== null} onClick={() => setFormOpen(false)}>
            cancel
          </button>
        )}
      </li>
      {(problem ?? hint) && !entry.record_verified && (
        <li className={`fact-problem small${problem ? ' refusal' : ''}`} role={problem ? 'alert' : 'status'}>
          {problem ?? hint}
        </li>
      )}
      {formOpen && !entry.record_verified && (
        <li className="verify-form">
          <div className="row">
            <label className="registry-pick">
              <span>registry</span>
              <select value={manual ? 'manual' : registry} onChange={(e) => setRegistry(e.target.value as Registry)}>
                {choices.map((r) => (
                  <option key={r.id} value={r.id}>
                    {r.label}
                  </option>
                ))}
              </select>
            </label>
            <label className="grow">
              <span>identifier</span>
              <input
                value={identifier}
                onChange={(e) => setIdentifier(e.target.value)}
                placeholder={REGISTRIES.find((r) => r.id === (manual ? 'manual' : registry))?.placeholder}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && busy === null) void submit()
                }}
              />
            </label>
          </div>
          {manual && (
            <>
              <label>
                <span>the source, as one complete BibTeX entry</span>
                <textarea rows={4} value={canonical} onChange={(e) => setCanonical(e.target.value)} />
              </label>
              <label>
                <span>version</span>
                <input value={version} onChange={(e) => setVersion(e.target.value)} placeholder="2nd edition, 2021" />
              </label>
            </>
          )}
          {!manualAllowed && <p className="muted small">an entry an AI suggested is verified against a registry, never by hand.</p>}
          <div className="row">
            <span className="grow" />
            <button className="tiny primary" disabled={busy !== null} onClick={() => void submit()}>
              {busy === tag ? 'verifying…' : 'verify'}
            </button>
          </div>
        </li>
      )}
    </>
  )
}

/** Capture the rendered ledger values, never an unsaved passage form or a later fetch. */
export function confirmationFor(entry: CitationEvidence, claim: ClaimLink) {
  if (
    !entry.record_verified || !entry.registry || !entry.resolved_id || !entry.record_fingerprint ||
    !claim.passage_located || !claim.claim_text.trim() || claim.version_label !== entry.version_label
  ) return null
  return {
    bib_key: entry.bib_key,
    claim_span_id: claim.claim_span_id,
    claim_hash: claim.claim_hash,
    passage_quote: claim.passage_quote,
    page_or_section: claim.page_or_section,
    version_label: claim.version_label,
    registry: entry.registry,
    resolved_id: entry.resolved_id,
    record_fingerprint: entry.record_fingerprint,
  }
}

function Claim({
  entry,
  claim,
  busy,
  locating,
  problem,
  onLocate,
  onJump,
  onChange,
}: {
  entry: CitationEvidence
  claim: ClaimLink
  busy: string | null
  locating: boolean
  problem: string | null
  onLocate: (open: boolean) => void
  onJump: (where: SourceLocation) => void
  onChange: Change
}) {
  const where = claimLocation(claim.claim_span_id)
  const confirmation = confirmationFor(entry, claim)
  const tag = `${entry.bib_key}:${claim.claim_span_id}`
  const [quote, setQuote] = useState(claim.passage_quote)
  const [page, setPage] = useState(claim.page_or_section)
  const [version, setVersion] = useState(claim.version_label || entry.version_label || '')

  return (
    <section className={`claim${claim.reopened ? ' reopened' : ''}`}>
      <div className="row entry-head">
        <span className="claim-label">claim</span>
        {where ? (
          <button className="link mono" onClick={() => onJump(where)} title="Open the claim in the source">
            {claim.claim_span_id}
          </button>
        ) : (
          <code>{claim.claim_span_id}</code>
        )}
        <span className="grow" />
        {claim.reopened && <span className="reopened-stamp">reopened</span>}
      </div>
      {claim.claim_text && <p className="small">{claim.claim_text}</p>}
      <ol className="facts">
        <li className={`fact ${claim.passage_located ? 'done' : 'todo'}`}>
          <span className="fact-name">passage</span>
          <span className="fact-detail">
            {claim.passage_located ? (
              <>
                <q className="passage-quote">{claim.passage_quote}</q>
                <span className="passage-where">
                  {[claim.page_or_section, claim.version_label].filter(Boolean).join(' · ')}
                </span>
              </>
            ) : (
              'not located in the source'
            )}
          </span>
          <button className="tiny" onClick={() => onLocate(!locating)} disabled={busy !== null}>
            {locating ? 'cancel' : claim.passage_located ? 'change' : 'locate'}
          </button>
        </li>
        {locating && (
          <li className="locate-form">
            <label>
              <span>the passage, quoted</span>
              <textarea rows={3} value={quote} onChange={(e) => setQuote(e.target.value)} />
            </label>
            <div className="row">
              <label className="grow">
                <span>page or section</span>
                <input value={page} onChange={(e) => setPage(e.target.value)} placeholder="§3.2, p. 4" />
              </label>
              <label className="grow">
                <span>version</span>
                <input value={version} onChange={(e) => setVersion(e.target.value)} placeholder="arXiv v3" />
              </label>
            </div>
            <div className="row">
              <span className="grow" />
              <button
                className="tiny primary"
                disabled={busy !== null || !quote.trim() || !page.trim()}
                onClick={() =>
                  void onChange(
                    tag,
                    `passage:${tag}`,
                    () =>
                      api.locatePassage({
                        bib_key: entry.bib_key,
                        claim_span_id: claim.claim_span_id,
                        passage_quote: quote.trim(),
                        page_or_section: page.trim(),
                        version_label: version.trim(),
                      }),
                    'evidence.passage',
                  ).then((answer) => {
                    if (answer !== null) onLocate(false)
                  })
                }
              >
                {busy === `passage:${tag}` ? 'saving…' : 'record passage'}
              </button>
            </div>
          </li>
        )}
        <li className={`fact ${claim.author_confirmed && !claim.reopened ? 'done' : 'todo'}`}>
          <span className="fact-name">applies</span>
          <label className="fact-detail check">
            <input
              type="checkbox"
              checked={claim.author_confirmed && !claim.reopened}
              disabled={busy !== null || !confirmation || locating}
              onChange={(e) => {
                if (!confirmation) return
                const confirmed = e.target.checked
                void onChange(
                  tag,
                  `confirm:${tag}`,
                  () => api.confirmClaim({ ...confirmation, confirmed }),
                  'evidence.confirm',
                )
              }}
            />
            <span>
              {!claim.passage_located
                ? 'locate the passage first'
                : claim.reopened
                  ? 'the claim or the source changed since you confirmed it; read it again'
                  : claim.author_confirmed
                    ? 'you confirmed the passage supports this claim'
                    : 'the passage supports this claim'}
            </span>
          </label>
        </li>
        {problem && (
          <li className="fact-problem small refusal" role="alert">
            {problem}
          </li>
        )}
      </ol>
    </section>
  )
}
