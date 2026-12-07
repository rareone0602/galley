import { useEffect, useRef, useState } from 'react'
import { api, type Problem, type SourceLocation, type Work } from '../api'
import { record } from '../usage'
import PdfViewer, { type Mark } from './PdfViewer'

type Mode = 'accepted' | 'branch' | 'review'

/** The build on screen, as against the one you last asked for. They come apart
 *  while latexmk runs, and stay apart if it fails: the paper you were reading
 *  is better company than an empty pane. */
type Shown = { mode: Mode; stamp: number; branch: string | null }

/** Which branch's PDF a shown build is, if any. `accepted` is the paper
 *  itself, so it belongs to no branch even when one is open. Recorded when the
 *  build lands rather than read from the current pick: after you pick another
 *  branch the pane still shows the one that was built, and SyncTeX has to ask
 *  about that one. */
const shownBranch = (shown: Shown) => (shown.mode === 'accepted' ? null : shown.branch)

/**
 * The right-hand pane: the paper as it will look in print, always on screen.
 *
 * Both builds run on the server and are polled rather than awaited — latexmk
 * takes tens of seconds on a real paper and latexdiff takes minutes, which is
 * far too long to hold a request open. The paper stays up throughout: a build
 * you cannot see the result of is a build you have stopped reading during.
 */
export default function PdfPane({
  branch,
  theirs,
  latexdiffAvailable,
  onCollapse,
  onJump,
  onFix,
  agentName = 'Claude',
  sessionBusy,
  showInPdf,
  buildsPdf,
  savedAt,
  onBuilt,
}: {
  /** The chat on screen, whose copy of the paper can be shown instead of
   *  yours. Null when the middle shows anything else. */
  branch: string | null
  /** Who wrote that copy, as it is named on screen. */
  theirs: string
  latexdiffAvailable: boolean
  onCollapse: () => void
  onJump: (where: SourceLocation) => void
  /** Hand a failed build to Claude. `onBranch` says the build that failed was
   *  a session's own, where the fix belongs to that session: a fresh one is
   *  forked from the working copy and would not contain the change that broke
   *  it, so it would go looking for an error that is not there. */
  onFix: (prompt: string, onBranch: boolean) => Promise<void>
  /** Who a failed build is handed to, as it is named on screen. */
  agentName?: string
  /** Whether the open session's agent is mid-turn. It cannot be told anything
   *  while it is, so the button says why rather than failing on the click. */
  sessionBusy: boolean
  /** Whether the project has the LaTeX root it names. When it does not there
   *  is no paper to draw, and saying so beats a button that cannot work. */
  buildsPdf: boolean
  /** A source line to go to, from the editor. The nonce is the gesture: the
   *  same line asked for twice should scroll and flash twice. */
  showInPdf?: { path: string; line: number; nonce: number } | null
  /** When you last saved a file the paper is built from. Changing it is the
   *  gesture, the way `showInPdf`'s nonce is: two saves are two builds. */
  savedAt?: number
  /** Your paper built: the PDF beside its source has just been rewritten. */
  onBuilt?: () => void
}) {
  const [work, setWork] = useState<Work | null>(null)
  const [mode, setMode] = useState<Mode>('accepted')
  const [shown, setShown] = useState<Shown | null>(null)
  const [listing, setListing] = useState(false)
  const [mark, setMark] = useState<Mark | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [asking, setAsking] = useState(false)
  const poll = useRef<number | null>(null)
  /** Which run is current. Two runs can overlap — two saves in quick
   *  succession — and the older one's interval, installed after the newer one
   *  had already cleared `poll`, used to tick forever and reload the PDF
   *  every two seconds. Every run checks it is still the latest. */
  const generation = useRef(0)
  /** A save that arrived while a build was running, still to be built. */
  const missed = useRef(false)
  /* A build outlives the render that started it; tell whoever is listening now. */
  const onBuiltNow = useRef(onBuilt)
  onBuiltNow.current = onBuilt

  function stopPolling() {
    if (poll.current) window.clearInterval(poll.current)
    poll.current = null
  }
  useEffect(
    () => () => {
      generation.current++
      stopPolling()
    },
    [],
  )

  async function run(which: Mode, auto = false) {
    setMode(which)
    stopPolling()
    // Whatever was written before this run is in it. Only a write that lands
    // while it runs is missed by it.
    missed.current = false
    const mine = ++generation.current
    const built = which === 'accepted' ? null : branch
    // The build itself is recorded by the server, which knows its real
    // duration and its real outcome and does not stop knowing them when this
    // tab closes. What is recorded here is only what the server cannot see:
    // the request never landing, or the polling failing.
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
      // Only a build that produced a PDF replaces the one on screen. A failed
      // recompile leaves the last good paper where it was, which is what the
      // errors beside it are about.
      if (result.state === 'done' && result.ok) {
        setShown({ mode: which, stamp: Date.now(), branch: built })
        if (which === 'accepted') onBuiltNow.current?.()
      }
      /* A save that landed while this build was running is not in it: asking
       * to compile while latexmk runs joins the run already going, and that
       * run read the file before you saved. So the save is remembered and
       * built now, or the PDF would sit there a version behind with nothing
       * on screen saying so. */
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

  const problems: Problem[] = work?.state === 'done' ? (work.problems ?? []) : []
  const errors = problems.filter((p) => p.severity === 'error').length
  const warnings = problems.length - errors

  // Open the list when something actually failed, and leave warnings folded
  // away: on a paper this size they are a dozen underfull boxes you have
  // already decided to live with.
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
    let stale = false
    setNote(null)
    api
      .synctexView(
        showInPdf.path,
        showInPdf.line,
        shownBranch(shown) ?? undefined,
        shown.mode === 'review',
      )
      .then((view) => {
        if (stale) return
        setMark({ areas: view.areas, nonce: showInPdf.nonce })
        if (view.fell_forward)
          setNote(
            `Line ${view.asked_line} prints nothing, so this is line ${view.line}, the next one that does.`,
          )
      })
      .catch((e) => {
        if (stale) return
        record('error.shown', { where: 'pdf', reason: 'synctex' })
        setNote(String(e))
      })
    return () => {
      stale = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showInPdf?.nonce])

  const busy = work?.state === 'running'

  /* Save is Recompile, the way it is in Overleaf.
   *
   * Only the accepted build, because that is the only one a save can make
   * stale: the editor writes to the paper's own working copy and never to a
   * session's checkout, so a saved file changes nothing about what is on a
   * branch. Looking at a proposed or a marked-up build therefore keeps it —
   * and a marked-up one takes minutes, which is not something to start
   * because somebody pressed Ctrl-S. */
  const lastSaved = useRef(savedAt)
  useEffect(() => {
    if (savedAt === undefined || savedAt === lastSaved.current) return
    lastSaved.current = savedAt
    if (!buildsPdf || mode !== 'accepted') return
    if (busy) {
      missed.current = true
      return
    }
    void run('accepted', true)
    // The gesture is the save. Re-running for anything else here would build
    // the paper every time the pane re-rendered.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [savedAt])

  /* The paper is built as soon as it is on screen. "Compile to see the
   * paper" was one more thing to know before the page showed anything. */
  useEffect(() => {
    if (buildsPdf) void run('accepted', true)
    // Once, on the way in.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [buildsPdf])

  /* Leaving a chat — for a file, another chat, anything — brings your paper
   * back. Its copy stayed up otherwise, and you could type into your file
   * while reading someone else's version of it without anything saying so. */
  const lastBranch = useRef(branch)
  useEffect(() => {
    if (branch === lastBranch.current) return
    lastBranch.current = branch
    if (mode !== 'accepted') void run('accepted')
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [branch])

  /* A failed build, with the words to ask about it. The server writes those
   * words and withholds them when there is nothing to ask — a build that
   * worked, or the marked-up review, whose line numbers are in generated
   * files. So the button is here exactly when there is something to send. */
  const fixPrompt = work?.state === 'done' && !work.ok ? (work.fix_prompt ?? null) : null
  const onBranch = mode === 'branch'
  const cannotAsk = onBranch && sessionBusy

  async function askForFix() {
    if (!fixPrompt) return
    setAsking(true)
    record('compile.ask_fix', { mode, errors, continued: onBranch })
    try {
      await onFix(fixPrompt, onBranch)
    } catch {
      /* The shell shows it and counts it; a second notice here would be the
       * same failure twice. */
    } finally {
      setAsking(false)
    }
  }

  const askButton = fixPrompt && (
    <button
      className="tiny ask-fix"
      onClick={askForFix}
      disabled={asking || cannotAsk}
      title={
        cannotAsk
          ? 'That session is still working. It can be told when it stops.'
          : onBranch
            ? 'Tell this session what its own branch does not compile'
            : 'Start a session on the errors above, with the log'
      }
    >
      {asking ? 'asking…' : `ask ${agentName} to fix`}
    </button>
  )

  return (
    <section className="pane-column pdf-pane">
      <header className="pdf-bar">
        <button
          className="primary tiny"
          onClick={() => run(mode)}
          disabled={busy || !buildsPdf}
          title="Build this version of the paper again. Writing a file does this for you."
        >
          {busy ? 'compiling…' : 'compile'}
        </button>
        {/* Which paper this is. Only with a chat open, when there is a
            choice; otherwise it is yours, and saying so would be noise. */}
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
              title={`${theirs}'s copy, with everything it changed`}
            >
              {theirs}'s
            </button>
            {latexdiffAvailable && (
              <button
                role="radio"
                aria-checked={mode === 'review'}
                className={mode === 'review' ? 'on' : ''}
                onClick={() => run('review')}
                disabled={busy}
                title={`Yours, with ${theirs}'s changes marked in it. Takes a few minutes.`}
              >
                marked up
              </button>
            )}
          </div>
        )}
        <span className="spacer" />
        {busy && (
          <span className="muted small">
            {mode === 'review' ? 'latexdiff' : 'latexmk'} · {work?.elapsed_seconds ?? 0}s
          </span>
        )}
        {!busy && work?.state === 'done' && work.ok && (
          <span className="muted small">built in {work.elapsed_seconds}s</span>
        )}
        <button className="tiny" onClick={onCollapse} title="Hide the PDF">
          hide
        </button>
      </header>

      <div className="pdf-body">
        {busy && mode === 'review' && (
          <div className="notice warn">
            latexdiff flattens and compares the whole paper, which takes a few
            minutes on one this size. It keeps going if you look away.
          </div>
        )}
        {work?.state === 'failed' && (
          <div className="notice bad">
            <strong>could not build.</strong>
            <pre style={{ marginTop: 6 }}>{work.error}</pre>
          </div>
        )}
        {work?.state === 'done' && !work.ok && errors === 0 && (
          <div className="notice bad">
            <strong>compile failed</strong>, and the log says nothing this reader
            could pin down. The end of it is in the terminal Galley is running in.
            {/* Nothing to click through to, which is precisely when handing the
                log to someone who can read it is worth the most. */}
            {askButton && <div style={{ marginTop: 8 }}>{askButton}</div>}
          </div>
        )}

        {problems.length > 0 && (
          <div className={`pdf-problems${errors ? ' failed' : ''}`}>
            <div className="pdf-problems-head">
              <button className="fold" onClick={() => setListing((open) => !open)}>
                <span className="fold-caret">{listing ? '▾' : '▸'}</span>
                <span>
                  {errors > 0 && <strong>{errors === 1 ? '1 error' : `${errors} errors`}</strong>}
                  {errors > 0 && warnings > 0 && ', '}
                  {warnings > 0 && (warnings === 1 ? '1 warning' : `${warnings} warnings`)}
                </span>
              </button>
              {askButton}
            </div>
            {listing && (
              <ul className="pdf-problem-list">
                {problems.map((problem, i) => (
                  <li key={i} className={problem.severity}>
                    <button
                      className="pdf-problem"
                      disabled={!problem.path}
                      title={problem.path ? `Open ${problem.path}` : 'The log did not say where'}
                      onClick={() =>
                        problem.path &&
                        onJump({
                          path: problem.path,
                          line: problem.line ?? 1,
                          in_project: true,
                        })
                      }
                    >
                      {problem.path && (
                        <span className="where mono">
                          {problem.path.split('/').pop()}
                          {problem.line ? `:${problem.line}` : ''}
                        </span>
                      )}
                      <span className="what">{problem.message}</span>
                    </button>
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
            // Recorded here rather than where the jump lands: the viewer calls
            // this only for a double-click that found its source, which is the
            // gesture worth counting. The problem list uses `onJump` too, and
            // clicking an error is not the same thing at all.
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
                  ? 'No PDF: the build failed. What LaTeX said is above.'
                  : 'The paper has not been built yet.'}
                <div style={{ marginTop: 10 }}>
                  <button className="primary" onClick={() => run('accepted')}>
                    compile
                  </button>
                </div>
              </>
            ) : (
              <>
                this project builds no PDF.
                <div className="small" style={{ marginTop: 8 }}>
                  nothing here matches <span className="mono">[paper] main_tex</span>.
                  Point it at the file latexmk should build, or leave it — the
                  editor, the rail, Claude and the merge pane all work without one.
                </div>
              </>
            )}
          </div>
        )}
      </div>
    </section>
  )
}
