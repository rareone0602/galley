import { useEffect, useRef, useState } from 'react'
import { HttpError, Unreachable, api, type BuildProblem, type BuildStatus, type SourceLocation } from '../api'
import { record } from '../usage'
import { TakeToDiscord, paperAnchor, useRepo } from './discord'
import { shortRev } from './editor/SelectionActionBar'
import PdfViewer, { type Mark } from './PdfViewer'

type Mode = 'accepted' | 'branch' | 'review'

/** The build on screen, as against the one you last asked for. They come apart
 *  while latexmk runs, and stay apart if it fails: the paper you were reading
 *  is better company than an empty pane. */
type Shown = { mode: Mode; generation: string; branch: string | null; status: BuildStatus }

/** What the stamped build status said, or why it could not be read. A
 *  backend without the route says so on screen, rather than the pane guessing
 *  a revision. */
type StatusRead =
  | { kind: 'loading' }
  | { kind: 'ok'; status: BuildStatus }
  | { kind: 'unsupported' }
  | { kind: 'error'; message: string }

/** A status refresh can discover a newer generation while the old PDF is
 *  still open. Only a viewer reload can advance its PDF revision. */
function refreshed(view: Shown, status: BuildStatus): Shown {
  const same = view.generation === status.generation && view.status.pdf_rev === status.pdf_rev
  return { ...view, status: same ? status : { ...view.status, source_rev: status.source_rev, stale: true } }
}

export function pdfStamp(shown: Shown | null, empty: StatusRead, rebuilding: boolean) {
  const read: StatusRead = shown ? { kind: 'ok', status: shown.status } : empty
  const status = read.kind === 'ok' ? read.status : null
  return { read, status, stale: status?.stale === true && !rebuilding }
}

/** The problem kind the backend uses for a citation an AI suggested and
 *  nobody has verified. It blocks a draft, so it gets a banner of its own. */
const UNVERIFIED_AI_BIB = 'unverified_ai_bib'

/** Which branch's PDF a shown build is, if any. `accepted` is the paper
 *  itself, so it belongs to no branch even when one is open. */
const shownBranch = (shown: Shown) => (shown.mode === 'accepted' ? null : shown.branch)

/** The first non-empty line of a message, for a one-line Discord summary. */
const firstLine = (text: string | null | undefined) =>
  (text ?? '')
    .split('\n')
    .map((line) => line.trim())
    .find(Boolean) ?? ''

/**
 * The right-hand pane: the paper as it will look in print, always on screen,
 * and stamped with the revision it was built from.
 *
 * The PDF on screen is the last one that built. While a build runs the bar
 * says "rebuilding" in graphite and nothing else moves: a save is routine,
 * and the amber stale stamp is kept for the case that needs attention, a
 * build that failed or a PDF that has not been rebuilt since the source
 * moved. The last good paper stays up either way.
 */
export default function PdfPane({
  branch,
  mainTex,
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
  /** The paper's root file, which a failure with no located line points at. */
  mainTex: string
  latexdiffAvailable: boolean
  onCollapse: () => void
  onJump: (where: SourceLocation) => void
  /** Whether the project has the LaTeX root it names. */
  buildsPdf: boolean
  /** A source line to go to, from the editor. The nonce is the gesture. */
  showInPdf?: { path: string; line: number; nonce: number } | null
  /** Sequence number of the last save or file-tree change, including data inputs. */
  savedAt?: number
  /** Your paper built: the PDF beside its source has just been rewritten. */
  onBuilt?: () => void
  /** The stamped status of your paper's build, whenever it is read again. */
  onStatus: (status: BuildStatus | null) => void
  /** Open the citation evidence drawer. */
  onOpenEvidence: () => void
}) {
  const repo = useRepo()
  /** The build last asked for, as the build routes report it. */
  const [work, setWork] = useState<BuildStatus | null>(null)
  /** A build request or status poll that got no answer at all (as against a failed build). */
  const [unreached, setUnreached] = useState<{ phase: 'start' | 'poll'; message: string } | null>(null)
  /** A build has been asked for and its first answer is not back yet. */
  const [kicking, setKicking] = useState(false)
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
  const saveSequence = useRef(savedAt)
  saveSequence.current = savedAt
  const modeNow = useRef(mode)
  modeNow.current = mode

  /** A failed build can fill an empty pane, or update the status of the
   *  same PDF. It cannot replace a different document's badge. */
  function showResult(which: Mode, built: string | null, result: BuildStatus, replace = false) {
    const requested = modeNow.current === which
    setShown((prev) => {
      if (result.pdf !== null && result.generation && (replace || (!prev && requested))) {
        return { mode: which, generation: result.generation, branch: built, status: result }
      }
      return prev?.mode === which && prev.branch === built ? refreshed(prev, result) : prev
    })
  }

  async function refreshDisplayed(view: Shown) {
    if (view.branch === null) return
    const save = saveSequence.current
    // A save invalidates the last freshness check. Each save gets a new
    // object so a slow reply cannot overwrite a later save or viewer reload.
    const pending = { ...view, status: { ...view.status, stale: true } }
    setShown((prev) => (prev === view ? pending : prev))
    try {
      const next = await (view.mode === 'review' ? api.reviewStatus(view.branch) : api.compileStatus(view.branch))
      if (save !== saveSequence.current) return
      setShown((prev) => (prev === pending ? refreshed(view, next) : prev))
    } catch {
      // Keep the PDF stale if the branch can no longer be queried.
    }
  }

  function stopPolling() {
    if (poll.current) window.clearTimeout(poll.current)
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

  /** Read the stamped status of your paper again. A connection that drops
   *  keeps the last answer; the toolbar already says the connection is down. */
  async function readStatus() {
    const mine = ++statusGeneration.current
    const save = saveSequence.current
    try {
      const status = await api.buildStatus()
      if (mine !== statusGeneration.current || save !== saveSequence.current) return
      setStatusRead({ kind: 'ok', status })
      onStatusNow.current(status)
      showResult('accepted', null, status)
    } catch (e) {
      if (mine !== statusGeneration.current || save !== saveSequence.current || e instanceof Unreachable) return
      if (e instanceof HttpError && (e.status === 404 || e.status === 405)) {
        setStatusRead({ kind: 'unsupported' })
        onStatusNow.current(null)
        return
      }
      setStatusRead({ kind: 'error', message: e instanceof Error ? e.message : String(e) })
    }
  }

  async function run(which: Mode, auto = false) {
    if (which !== modeNow.current) setWork(null)
    setMode(which)
    stopPolling()
    missed.current = false
    setUnreached(null)
    setKicking(true)
    const mine = ++generation.current
    const save = saveSequence.current
    const built = which === 'accepted' ? null : branch
    const kick = () =>
      which === 'review' && branch
        ? api.review(branch)
        : api.compile(which === 'branch' && branch ? branch : undefined, auto)
    const check = () =>
      which === 'review' && branch
        ? api.reviewStatus(branch)
        : api.compileStatus(which === 'branch' && branch ? branch : undefined)

    const settle = (result: BuildStatus) => {
      if (mine !== generation.current) return
      // The build can still supply a PDF, but an answer from before the
      // last save cannot certify its freshness, even if the build succeeded.
      if (save !== saveSequence.current) result = { ...result, stale: true }
      setWork(result)
      // Only a build that produced a PDF replaces the one on screen; a failed
      // one that kept the last good PDF fills an empty pane with it.
      const succeeded = result.state === 'done' && result.ok === true
      showResult(which, built, result, succeeded)
      if (succeeded && which === 'accepted') onBuiltNow.current?.()
      if (which === 'accepted') void readStatus()
      /* A save that landed while this build was running is not in it, so it
       * is built now, or the PDF would sit a version behind. */
      if (missed.current) {
        missed.current = false
        void run(which, true)
      }
    }

    const lost = (phase: 'start' | 'poll', e: unknown) => {
      if (mine !== generation.current) return
      // Nothing this run asked for counts after this: a late answer saying
      // "running" must not bring back a build nobody is watching.
      generation.current++
      stopPolling()
      record('error.shown', { where: 'pdf', reason: 'build' })
      setWork((prev) => (prev?.state === 'running' ? null : prev))
      setUnreached({ phase, message: e instanceof Error ? e.message : String(e) })
      /* The stamped status may still say "running" from before contact was
       * lost. It no longer counts as a build under way (see `building`), and
       * it is read again: this drops any read still in flight, and replaces
       * the snapshot if the server answers. */
      void readStatus()
    }

    try {
      const first = await kick()
      if (mine !== generation.current) return
      setKicking(false)
      setWork(first)
      if (first.state !== 'running') return settle(first)
      /* One poll at a time: the next is scheduled only once the last has
       * answered, so a slow answer can never land after a newer one. */
      const step = async () => {
        poll.current = null
        if (mine !== generation.current) return
        try {
          const next = await check()
          if (mine !== generation.current) return
          setWork(next)
          if (next.state !== 'running') return settle(next)
          poll.current = window.setTimeout(() => void step(), 2000)
        } catch (e) {
          lost('poll', e)
        }
      }
      poll.current = window.setTimeout(() => void step(), 2000)
    } catch (e) {
      if (mine === generation.current) setKicking(false)
      lost('start', e)
    }
  }

  const status = statusRead.kind === 'ok' ? statusRead.status : null
  const workRunning = work?.state === 'running'
  /** A build is under way: asked for, or reported running by either route.
   *  Not after contact was lost: a "running" read before then is not news of
   *  a build anyone is watching, and Compile has to be pressable again. */
  const building =
    kicking || workRunning || (mode === 'accepted' && status?.state === 'running' && unreached === null)
  const settled = work !== null && !workRunning
  /* Your paper's problems come from the stamped status; a branch or marked-up
   * build carries its own, from the route that built it. */
  const problems: BuildProblem[] =
    mode === 'accepted' && status ? (status.problems ?? []) : settled ? (work.problems ?? []) : []
  const unverifiedAi = problems.filter((p) => p.kind === UNVERIFIED_AI_BIB)
  const listed = problems.filter((p) => p.kind !== UNVERIFIED_AI_BIB)
  const errors = listed.filter((p) => p.severity === 'error').length
  const warnings = listed.length - errors
  const firstError = listed.find((p) => p.severity === 'error' && p.file)
  /** Amber is for a PDF that needs attention: the build failed, or the source
   *  moved and nothing is rebuilding it. Never for a routine rebuild. */
  const sameTarget = !shown || (shown.mode === mode && shown.branch === (mode === 'accepted' ? null : branch))
  const { read, status: stamped, stale } = pdfStamp(
    shown, mode === 'accepted' ? statusRead : { kind: 'loading' }, building && sameTarget,
  )
  /** The revision a review link is pinned to: the build's own source stamp.
   *  A marked-up review's line numbers belong to latexdiff's generated files,
   *  which nobody can open, so it offers no links. */
  const pinRev: string | null =
    mode === 'review' ? null : mode === 'accepted' ? (status?.source_rev ?? work?.source_rev ?? null) : (work?.source_rev ?? null)

  // Open the list when something actually failed; warnings stay folded.
  useEffect(() => {
    if (settled) setListing(errors > 0)
  }, [work, settled, errors])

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

  /* Accepted inputs can also feed a marked review or a branch's absolute
   * dependencies. Refresh the visible PDF even if a different build failed. */
  const lastSaved = useRef(savedAt)
  useEffect(() => {
    if (savedAt === undefined || savedAt === lastSaved.current) return
    lastSaved.current = savedAt
    if (!buildsPdf) return
    if (shown?.branch) void refreshDisplayed(shown)
    else setShown((prev) => prev && { ...prev, status: { ...prev.status, stale: true } })
    if (mode !== 'accepted') {
      void readStatus()
      return
    }
    if (building) {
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

  /** Which version a summary is about, when it is not your paper. */
  const whose = mode === 'branch' && branch ? ` on ${branch}` : ''

  /** A located problem as a review link, pinned to the build's revision. */
  const linkFor = (problem: BuildProblem) =>
    pinRev && problem.file ? (
      <TakeToDiscord
        anchor={paperAnchor(repo, problem.file, problem.line ?? 1, problem.line ?? 1, pinRev)}
        summary={`${problem.severity === 'error' ? 'build error' : 'build warning'}${whose}: ${problem.message}`}
      />
    ) : null

  /** A failure with no located line, pinned to the paper's root file. */
  const linkForFailure = (summary: string) =>
    pinRev ? <TakeToDiscord anchor={paperAnchor(repo, mainTex, 1, 1, pinRev)} summary={summary} /> : null

  const failedOutright = settled && work.state === 'failed'
  const failedUnlocated = settled && work.state === 'done' && work.ok === false && errors === 0
  const logTail = (mode === 'accepted' ? status?.log_tail : null) ?? work?.log_tail ?? null

  return (
    <section className={`pane-column pdf-pane${stale ? ' is-stale' : ''}`}>
      <header className="pdf-bar">
        <button
          className="primary tiny"
          onClick={() => run(mode)}
          disabled={building || !buildsPdf}
          title="Build this version of the paper again. Writing a file does this for you."
        >
          compile
        </button>
        {branch && (
          <div className="seg" role="radiogroup" aria-label="Which version of the paper">
            <button
              role="radio"
              aria-checked={mode === 'accepted'}
              className={mode === 'accepted' ? 'on' : ''}
              onClick={() => run('accepted')}
              disabled={building}
              title="Your files, as they are"
            >
              yours
            </button>
            <button
              role="radio"
              aria-checked={mode === 'branch'}
              className={mode === 'branch' ? 'on' : ''}
              onClick={() => run('branch')}
              disabled={building}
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
                disabled={building}
                title={`Yours, with ${branch}'s changes marked in it. Takes a few minutes.`}
              >
                marked up
              </button>
            )}
          </div>
        )}
        <span className="spacer" />
        {building && (
          <span className="rebuilding" role="status">
            {mode === 'review' ? 'running latexdiff…' : 'rebuilding…'}
            {work?.elapsed_seconds ? ` ${work.elapsed_seconds}s` : ''}
          </span>
        )}
        <RevisionStamp read={read} stale={stale} />
        <button className="tiny" onClick={onCollapse} title="Hide the PDF">
          hide
        </button>
      </header>

      <div className="pdf-body">
        {building && mode === 'review' && (
          <div className="notice warn">
            latexdiff flattens and compares the whole paper, which takes a few minutes on one this size. It keeps going
            if you look away.
          </div>
        )}

        {stale && stamped && (
          <div className="notice stale-notice" role="status">
            <span className="grow">
              {stamped.pdf_rev ? `This is the build of ${shortRev(stamped.pdf_rev)}` : 'No build has succeeded yet'}
              . The source is at {shortRev(stamped.source_rev)}.{' '}
              {stamped.ok === false || stamped.state === 'failed'
                ? 'The last build failed.'
                : 'It has not been rebuilt since.'}
            </span>
            {sameTarget && firstError && (
              <button className="tiny" onClick={() => jumpTo(firstError)} title="Open the source at the first error">
                first error
              </button>
            )}
            {sameTarget && firstError && linkFor(firstError)}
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

        {unreached && (
          <div className="notice bad">
            <strong>
              {unreached.phase === 'start'
                ? 'the build could not be asked for.'
                : 'lost contact with the build while it was running.'}
            </strong>
            <pre style={{ marginTop: 6 }}>{unreached.message}</pre>
          </div>
        )}
        {failedOutright && (
          <div className="notice bad failure-notice">
            <div className="row">
              <strong className="grow">could not build{whose}.</strong>
              {linkForFailure(`build could not run${whose}: ${firstLine(work.error) || 'no reason given'}`)}
            </div>
            {work.error && <pre style={{ marginTop: 6 }}>{work.error}</pre>}
          </div>
        )}
        {failedUnlocated && (
          <div className="notice bad failure-notice">
            <div className="row">
              <span className="grow">
                <strong>compile failed{whose}</strong>, and the log says nothing this reader could pin down.
              </span>
              {linkForFailure(
                `compile failed${whose}, no line located${logTail ? `; log ends: ${firstLine(logTail.split('\n').slice(-3).join('\n'))}` : ''}`,
              )}
            </div>
            {logTail && (
              <details className="log-excerpt">
                <summary>the end of the log</summary>
                <pre>{logTail}</pre>
              </details>
            )}
          </div>
        )}

        {listed.length > 0 && (
          <div className={`pdf-problems${errors ? ' failed' : ''}`}>
            <div className="pdf-problems-head">
              <button className="fold" onClick={() => setListing((open) => !open)} aria-expanded={listing}>
                <span className={`fold-caret${listing ? '' : ' shut'}`} aria-hidden="true" />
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
                      disabled={!problem.file || mode === 'review'}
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
            key={shown.generation}
            src={api.pdfUrl(shownBranch(shown), shown.mode === 'review', shown.generation)}
            branch={shownBranch(shown)}
            review={shown.mode === 'review'}
            onJump={(where) => {
              record('editor.jump_from_pdf')
              onJump(where)
            }}
            mark={mark}
          />
        ) : building ? (
          <div className="empty small">building the paper…</div>
        ) : (
          <div className="empty">
            {buildsPdf ? (
              <>
                {settled && work.ok === false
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

/** The PDF's revision, and a stamp when it needs attention. */
export function RevisionStamp({ read, stale }: { read: StatusRead; stale: boolean }) {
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
        <span className="stale-stamp" role="status" aria-label="Stale PDF: the build failed or has not caught up">
          stale pdf
        </span>
      )}
    </>
  )
}
