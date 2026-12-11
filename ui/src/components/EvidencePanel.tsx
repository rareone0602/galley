import { useCallback, useEffect, useState } from 'react'
import {
  HttpError,
  Unreachable,
  api,
  type CitationEvidence,
  type CitationGateResponse,
  type ClaimLink,
  type EvidenceLedgerResponse,
  type SourceLocation,
} from '../api'
import { record } from '../usage'

type Load =
  | { kind: 'loading' }
  | { kind: 'ok'; ledger: EvidenceLedgerResponse; gate: CitationGateResponse | null }
  | { kind: 'unsupported' }
  | { kind: 'error'; message: string }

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
  onJump,
}: {
  /** The drawer is on screen; the ledger is read when it first is. */
  shown: boolean
  onJump: (where: SourceLocation) => void
}) {
  const [load, setLoad] = useState<Load>({ kind: 'loading' })
  const [busy, setBusy] = useState<string | null>(null)
  const [problem, setProblem] = useState<string | null>(null)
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

  const [looked, setLooked] = useState(false)
  useEffect(() => {
    if (shown && !looked) {
      setLooked(true)
      void refresh()
    }
  }, [shown, looked, refresh])

  /** Run one change to the ledger, then read the ledger and the gate again:
   *  a confirmation can change the gate, and the backend owns both. */
  async function change(tag: string, what: () => Promise<unknown>, event: string) {
    setBusy(tag)
    setProblem(null)
    try {
      await what()
      record(event)
      await refresh()
    } catch (e) {
      setProblem(e instanceof Error ? e.message : String(e))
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
      <section className="gate" aria-label="Submission check">
        <div className="row">
          <h3 className="hand">submission check</h3>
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

      {problem && <p className="bad small">{problem}</p>}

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
            <li className={`fact ${entry.record_verified ? 'done' : blocking(entry) ? 'failed' : 'todo'}`}>
              <span className="fact-name">record</span>
              <span className="fact-detail">
                {entry.record_verified ? (
                  <>
                    verified with {entry.registry ?? 'a registry'}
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
              {!entry.record_verified && (
                <button
                  className="tiny"
                  disabled={busy !== null}
                  onClick={() =>
                    void change(
                      `verify:${entry.bib_key}`,
                      () => api.verifyCitation(entry.bib_key, entry.source_origin),
                      'evidence.verify',
                    )
                  }
                >
                  {busy === `verify:${entry.bib_key}` ? 'verifying…' : 'verify'}
                </button>
              )}
            </li>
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

function Claim({
  entry,
  claim,
  busy,
  locating,
  onLocate,
  onJump,
  onChange,
}: {
  entry: CitationEvidence
  claim: ClaimLink
  busy: string | null
  locating: boolean
  onLocate: (open: boolean) => void
  onJump: (where: SourceLocation) => void
  onChange: (tag: string, what: () => Promise<unknown>, event: string) => Promise<void>
}) {
  const where = claimLocation(claim.claim_span_id)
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
                  ).then(() => onLocate(false))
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
              disabled={busy !== null || !claim.passage_located}
              onChange={(e) =>
                void onChange(
                  `confirm:${tag}`,
                  () =>
                    api.confirmClaim({
                      bib_key: entry.bib_key,
                      claim_span_id: claim.claim_span_id,
                      confirmed: e.target.checked,
                    }),
                  'evidence.confirm',
                )
              }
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
      </ol>
    </section>
  )
}
