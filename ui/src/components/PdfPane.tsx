import { useEffect, useRef, useState } from 'react'
import {
  HttpError,
  Unreachable,
  api,
  type BuildProblem,
  type BuildStatus,
  type Problem,
  type SourceLocation,
  type Work,
} from '../api'
import { record } from '../usage'
import { TakeToDiscord, paperAnchor, useRepo } from './discord'
import { shortRev } from './editor/SelectionActionBar'
import PdfViewer, { type Mark } from './PdfViewer'

type Mode = 'accepted' | 'branch' | 'review'

/** The build on screen, as against the one you last asked for. They come apart
 *  while latexmk runs, and stay apart if it fails: the paper you were reading
 *  is better company than an empty pane. */
type Shown = { mode: Mode; stamp: number; branch: string | null }

/** What the stamped build status said, or why it could not be read. A
 *  backend without the route says so on screen, rather than the pane guessing
 *  a revision. */
type StatusRead =
  | { kind: 'loading' }
  | { kind: 'ok'; status: BuildStatus }
  | { kind: 'unsupported' }
  | { kind: 'error'; message: string }

/** The problem kind the backend uses for a citation an AI suggested and
 *  nobody has verified. It blocks a draft, so it gets a banner of its own. */
const UNVERIFIED_AI_BIB = 'unverified_ai_bib'

/** Which branch's PDF a shown build is, if any. `accepted` is the paper
 *  itself, so it belongs to no branch even when one is open. */
const shownBranch = (shown: Shown) => (shown.mode === 'accepted' ? null : shown.branch)

/** A compile-log problem from the older `/api/compile` answer, in the
 *  contract's shape, for a backend that does not report `BuildStatus`. */
function fromLog(problem: Problem): BuildProblem {
  return {
    kind: 'log',
    file: problem.path,
    line: problem.line,
    message: problem.message,
    severity: problem.severity,
  }
}

/**
 * The right-hand pane: the paper as it will look in print, always on screen,
 * and stamped with the revision it was built from.
 *
 * The PDF on screen is the last one that built. When the source has moved on
 * since (a save not yet built, or a build that failed) the pane says so with
 * a stale stamp and the two revisions, and keeps the last good paper up: a
 * blank pane would hide the very page the errors are about.
 */
export default function PdfPane({
  branch,
  latexdiffAvailable,
  onCollapse,
  onJump,
  showInPdf,
  buildsPdf,
  savedAt,
  onBuilt,
  onStatus,
  onOpenEvidence,
}: {
  /** A branch under review, whose copy of the paper can be shown instead of
   *  yours. Null when nothing is being reviewed. */
  branch: string | null
  latexdiffAvailable: boolean
  onCollapse: () => void
  onJump: (where: SourceLocation) => void
  /** Whether the project has the LaTeX root it names. */
  buildsPdf: boolean
  /** A source line to go to, from the editor. The nonce is the gesture. */
  showInPdf?: { path: string; line: number; nonce: number } | null
  /** When you last saved a file the paper is built from. */
  savedAt?: number
  /** Your paper built: the PDF beside its source has just been rewritten. */
  onBuilt?: () => void
  /** The stamped status of your paper's build, whenever it is read again. */
  onStatus: (status: BuildStatus | null) => void
  /** Open the citation evidence drawer. */
  onOpenEvidence: () => void
}) {
  const repo = useRepo()
  const [work, setWork] = useState<Work | null>(null)
  const [mode, setMode] = useState<Mode>('accepted')
  const [shown, setShown] = useState<Shown | null>(null)
  const [listing, setListing] = useState(false)
  const [mark, setMark] = useState<Mark | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [statusRead, setStatusRead] = useState<StatusRead>({ kind: 'loading' })
  const poll = useRef<number | null>(null)
  /** Which run is current. Every run checks it is still the latest. */
  const generation = useRef(0)
  /** A save that arrived while a build was running, still to be built. */
  const missed = useRef(false)
  const onBuiltNow = useRef(onBuilt)
  onBuiltNow.current = onBuilt
  const onStatusNow = useRef(onStatus)
  onStatusNow.current = onStatus
  /** Which status read is current, so an older answer cannot land last. */
  const statusGeneration = useRef(0)

  function stopPolling() {
    if (poll.current) window.clearInterval(poll.current)
    poll.current = null
  }
  useEffect(
    () => () => {
      generation.current++
      statusGeneration.current++
      stopPolling()
    },
    [],
  )

  /** Read the stamped status again. A connection that drops keeps the last
   *  answer; the toolbar already says the connection is down. */
  async function readStatus() {
    const mine = ++statusGeneration.current
    try {
      const status = await api.buildStatus()
      if (mine !== statusGeneration.current) return
      setStatusRead({ kind: 'ok', status })
      onStatusNow.current(status)
    } catch (e) {
      if (mine !== statusGeneration.current || e instanceof Unreachable) return
      if (e instanceof HttpError && (e.status === 404 || e.status === 405)) {
        setStatusRead({ kind: 'unsupported' })
        onStatusNow.current(null)
        return
      }
      setStatusRead({ kind: 'error', message: e instanceof Error ? e.message : String(e) })
    }
  }

  async function run(which: Mode, auto = false) {
    setMode(which)
    stopPolling()
    missed.current = false
    const mine = ++generation.current
    const built = which === 'accepted' ? null : branch
    const kick = () =>
      which === 'review' && branch
        ? api.review(branch)
        : api.compile(which === 'branch' && branch ? branch : undefined, auto)
    const check = () =>
      which === 'review' && branch
        ? api.reviewStatus(branch)
        : api.compileStatus(which === 'branch' && branch ? branch : undefined)

    const settle = (result: Work) => {
      if (mine !== generation.current) return
      setWork(result)
      // Only a build that produced a PDF replaces the one on screen.
      if (result.state === 'done' && result.ok) {
        setShown({ mode: which, stamp: Date.now(), branch: built })
        if (which === 'accepted') onBuiltNow.current?.()
      }
      if (which === 'accepted') void readStatus()
      /* A save that landed while this build was running is not in it, so it
       * is built now, or the PDF would sit a version behind. */
      if (missed.current) {
        missed.current = false
        void run(which, true)
      }
    }

    try {
      const first = await kick()
      if (mine !== generation.current) return
      setWork(first)
      if (first.state !== 'running') return settle(first)
      const id = window.setInterval(async () => {
        if (mine !== generation.current) return window.clearInterval(id)
        try {
          const next = await check()
          if (mine !== generation.current) return window.clearInterval(id)
          setWork(next)
          if (next.state !== 'running') {
            window.clearInterval(id)
            settle(next)
          }
        } catch (e) {
          window.clearInterval(id)
          if (mine !== generation.current) return
          record('error.shown', { where: 'pdf', reason: 'build' })
          setWork({ state: 'failed', elapsed_seconds: null, error: String(e) })
        }
      }, 2000)
      poll.current = id
    } catch (e) {
      if (mine !== generation.current) return
      record('error.shown', { where: 'pdf', reason: 'build' })
      setWork({ state: 'failed', elapsed_seconds: null, error: String(e) })
    }
  }

  const status = statusRead.kind === 'ok' ? statusRead.status : null
  /* Your paper's problems come from the stamped status when the backend
   * reports one; a branch or marked-up build has only its compile log. */
  const problems: BuildProblem[] =
    mode === 'accepted' && status
      ? (status.problems ?? [])
      : work?.state === 'done'
        ? (work.problems ?? []).map(fromLog)
        : []
  const unverifiedAi = problems.filter((p) => p.kind === UNVERIFIED_AI_BIB)
  const listed = problems.filter((p) => p.kind !== UNVERIFIED_AI_BIB)
  const errors = listed.filter((p) => p.severity === 'error').length
  const warnings = listed.length - errors
  const firstError = listed.find((p) => p.severity === 'error' && p.file)
  const stale = mode === 'accepted' && status !== null && status.stale

  // Open the list when something actually failed; warnings stay folded.
  useEffect(() => {
    if (work?.state === 'done') setListing(errors > 0)
  }, [work, errors])

  // -- the editor asking the paper to go somewhere ----------------------
  useEffect(() => {
    if (!showInPdf) return
    if (!shown) {
      setNote('Compile the paper and it will follow the line you are on.')
      return
    }
    let gone = false
    setNote(null)
    api
      .synctexView(showInPdf.path, showInPdf.line, shownBranch(shown) ?? undefined, shown.mode === 'review')
      .then((view) => {
        if (gone) return
        setMark({ areas: view.areas, nonce: showInPdf.nonce })
        if (view.fell_forward)
          setNote(`Line ${view.asked_line} prints nothing, so this is line ${view.line}, the next one that does.`)
      })
      .catch((e) => {
        if (gone) return
        record('error.shown', { where: 'pdf', reason: 'synctex' })
        setNote(String(e))
      })
    return () => {
      gone = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showInPdf?.nonce])

  const busy = work?.state === 'running'

  /* Save is Recompile, for your paper only: a save cannot change a branch.
   * The status is read straight away too, so the stale stamp shows while
   * the new build runs rather than after it. */
  const lastSaved = useRef(savedAt)
  useEffect(() => {
    if (savedAt === undefined || savedAt === lastSaved.current) return
    lastSaved.current = savedAt
    if (!buildsPdf) return
    void readStatus()
    if (mode !== 'accepted') return
    if (busy) {
      missed.current = true
      return
    }
    void run('accepted', true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [savedAt])

  /* The paper is built as soon as it is on screen. */
  useEffect(() => {
    if (!buildsPdf) return
    void readStatus()
    void run('accepted', true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [buildsPdf])

  /* Closing a review brings your paper back. */
  const lastBranch = useRef(branch)
  useEffect(() => {
    if (branch === lastBranch.current) return
    lastBranch.current = branch
    if (mode !== 'accepted') void run('accepted')
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [branch])

  const jumpTo = (problem: BuildProblem) => {
    if (!problem.file) return
    onJump({ path: problem.file, line: problem.line ?? 1, in_project: true })
  }

  /** A problem as a review link, when there is a revision to pin it to. */
  const linkFor = (problem: BuildProblem) =>
    status && problem.file ? (
      <TakeToDiscord
        anchor={paperAnchor(repo, problem.file, problem.line ?? 1, problem.line ?? 1, status.source_rev)}
        summary={`${problem.severity === 'error' ? 'build error' : 'build warning'}: ${problem.message}`}
        label="copy review link"
      />
    ) : null

  return (
    <section className={`pane-column pdf-pane${stale ? ' is-stale' : ''}`}>
      <header className="pdf-bar">
        <button
          className="primary tiny"
          onClick={() => run(mode)}
          disabled={busy || !buildsPdf}
          title="Build this version of the paper again. Writing a file does this for you."
        >
          {busy ? 'compiling…' : 'compile'}
        </button>
        {branch && (
          <div className="seg" role="radiogroup" aria-label="Which version of the paper">
            <button
              role="radio"
              aria-checked={mode === 'accepted'}
              className={mode === 'accepted' ? 'on' : ''}
              onClick={() => run('accepted')}
              disabled={busy}
              title="Your files, as they are"
            >
              yours
            </button>
            <button
              role="radio"
              aria-checked={mode === 'branch'}
              className={mode === 'branch' ? 'on' : ''}
              onClick={() => run('branch')}
              disabled={busy}
              title={`The copy on ${branch}`}
            >
              {branch}
            </button>
            {latexdiffAvailable && (
              <button
                role="radio"
                aria-checked={mode === 'review'}
                className={mode === 'review' ? 'on' : ''}
                onClick={() => run('review')}
                disabled={busy}
                title={`Yours, with ${branch}'s changes marked in it. Takes a few minutes.`}
              >
                marked up
              </button>
            )}
          </div>
        )}
        <span className="spacer" />
        {mode === 'accepted' && <RevisionStamp read={statusRead} stale={stale} />}
        {busy && (
          <span className="muted small">
            {mode === 'review' ? 'latexdiff' : 'latexmk'} · {work?.elapsed_seconds ?? 0}s
          </span>
        )}
        <button className="tiny" onClick={onCollapse} title="Hide the PDF">
          hide
        </button>
      </header>

      <div className="pdf-body">
        {busy && mode === 'review' && (
          <div className="notice warn">
            latexdiff flattens and compares the whole paper, which takes a few minutes on one this size. It keeps going
            if you look away.
          </div>
        )}

        {stale && status && (
          <div className="notice stale-notice" role="status">
            <span className="grow">
              {status.pdf_rev ? `This is the build of ${shortRev(status.pdf_rev)}` : 'No build has succeeded yet'}
              ; the source is at {shortRev(status.source_rev)}.{' '}
              {busy ? 'Rebuilding now.' : !status.ok ? 'The last build failed.' : 'It has not been rebuilt since.'}
            </span>
            {firstError && (
              <button className="tiny" onClick={() => jumpTo(firstError)} title="Open the source at the first error">
                first error
              </button>
            )}
            {firstError && linkFor(firstError)}
          </div>
        )}

        {unverifiedAi.length > 0 && (
          <div className="notice bad draft-blocking" role="alert">
            <span className="grow">
              <strong>draft-blocking</strong>:{' '}
              {unverifiedAi.length === 1 ? 'one citation' : `${unverifiedAi.length} citations`} suggested by an AI and
              not verified against any registry
              {unverifiedAi.some((p) => p.key) && (
                <>
                  {' '}
                  (
                  {unverifiedAi
                    .map((p) => p.key)
                    .filter((k): k is string => Boolean(k))
                    .map((k, i) => (
                      <span key={k}>
                        {i > 0 && ', '}
                        <code>{k}</code>
                      </span>
                    ))}
                  )
                </>
              )}
              .
            </span>
            <button className="tiny" onClick={onOpenEvidence}>
              open evidence
            </button>
          </div>
        )}

        {statusRead.kind === 'error' && (
          <div className="notice warn">the build status could not be read: {statusRead.message}</div>
        )}

        {work?.state === 'failed' && (
          <div className="notice bad">
            <strong>could not build.</strong>
            <pre style={{ marginTop: 6 }}>{work.error}</pre>
          </div>
        )}
        {work?.state === 'done' && !work.ok && errors === 0 && (
          <div className="notice bad">
            <strong>compile failed</strong>, and the log says nothing this reader could pin down.
            {(status?.log_tail ?? work.log_tail) && (
              <details className="log-excerpt">
                <summary>the end of the log</summary>
                <pre>{status?.log_tail ?? work.log_tail}</pre>
              </details>
            )}
          </div>
        )}

        {listed.length > 0 && (
          <div className={`pdf-problems${errors ? ' failed' : ''}`}>
            <div className="pdf-problems-head">
              <button className="fold" onClick={() => setListing((open) => !open)} aria-expanded={listing}>
                <span className="fold-caret">{listing ? '▾' : '▸'}</span>
                <span>
                  {errors > 0 && <strong>{errors === 1 ? '1 error' : `${errors} errors`}</strong>}
                  {errors > 0 && warnings > 0 && ', '}
                  {warnings > 0 && (warnings === 1 ? '1 warning' : `${warnings} warnings`)}
                </span>
              </button>
            </div>
            {listing && (
              <ul className="pdf-problem-list">
                {listed.map((problem, i) => (
                  <li key={i} className={problem.severity}>
                    <button
                      className="pdf-problem"
                      disabled={!problem.file}
                      title={problem.file ? `Open ${problem.file}` : 'The log did not say where'}
                      onClick={() => jumpTo(problem)}
                    >
                      {problem.file && (
                        <span className="where mono">
                          {problem.file.split('/').pop()}
                          {problem.line ? `:${problem.line}` : ''}
                        </span>
                      )}
                      <span className="what">{problem.message}</span>
                    </button>
                    {linkFor(problem)}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}

        {note && <div className="notice info">{note}</div>}

        {shown ? (
          <PdfViewer
            src={api.pdfUrl(shownBranch(shown), shown.mode === 'review', shown.stamp)}
            branch={shownBranch(shown)}
            review={shown.mode === 'review'}
            onJump={(where) => {
              record('editor.jump_from_pdf')
              onJump(where)
            }}
            mark={mark}
          />
        ) : busy ? (
          <div className="empty small">building the paper…</div>
        ) : (
          <div className="empty">
            {buildsPdf ? (
              <>
                {work?.state === 'done' && !work.ok
                  ? 'no pdf: the build failed. what LaTeX said is above.'
                  : 'the paper has not been built yet.'}
                <div style={{ marginTop: 10 }}>
                  <button className="primary" onClick={() => run('accepted')}>
                    compile
                  </button>
                </div>
              </>
            ) : (
              <>
                this project builds no pdf.
                <div className="small" style={{ marginTop: 8 }}>
                  nothing here matches <span className="mono">[paper] main_tex</span>. Point it at the file latexmk
                  should build, or leave it: the editor, the margin notes and the review all work without one.
                </div>
              </>
            )}
          </div>
        )}
      </div>
    </section>
  )
}

/** The PDF's revision, and a stamp when the source has moved past it. */
function RevisionStamp({ read, stale }: { read: StatusRead; stale: boolean }) {
  if (read.kind === 'unsupported') {
    return (
      <span className="rev-badge unknown" title="This Galley does not report build revisions yet">
        rev unknown
      </span>
    )
  }
  if (read.kind !== 'ok') return null
  const { status } = read
  return (
    <>
      <span
        className="rev-badge"
        title={`PDF built from ${status.pdf_rev ?? 'nothing yet'}; source at ${status.source_rev}`}
      >
        pdf @ {status.pdf_rev ? shortRev(status.pdf_rev) : 'none'}
      </span>
      {stale && (
        <span className="stale-stamp" role="status" aria-label="Stale PDF: the source has changed since this build">
          stale pdf
        </span>
      )}
    </>
  )
}
