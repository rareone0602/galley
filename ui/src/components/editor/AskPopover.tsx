import { useEffect, useMemo, useRef, useState } from 'react'
import { api, type Selection } from '../../api'
import { record } from '../../usage'
import { wordDiff } from './wordDiff'

/** Asks that are one click, because they are most of the small ones. */
const READY_MADE: [label: string, instruction: string][] = [
  ['tighten', 'Tighten the wording. Say the same thing in fewer words.'],
  ['fix grammar', 'Fix the grammar, spelling and punctuation. Change nothing else.'],
  ['clearer', 'Make this clearer and easier to read, without changing what it claims.'],
  ['more formal', 'Make the register more formal, as for a published paper.'],
]

type Answer = {
  text: string
  /** Still being written. */
  writing: boolean
  thread: string | null
  seconds: number | null
  failed: string | null
}

/**
 * What you can ask about a selection, in the two sizes there are.
 *
 * A suggestion is for wording: the passage goes to a fast model and its
 * replacement is written here in about a second, with what it changed marked,
 * for you to take, refine or leave. Nothing is touched until you take it, and
 * then it is an edit like any of yours, undone with Ctrl+Z.
 *
 * A chat is for work: an agent on its own copy of the paper, which can read
 * everything and takes as long as that takes.
 *
 * Enter asks for the suggestion, because the small ask is the common one and
 * the one whose wait you feel.
 */
export default function AskPopover({
  selection,
  size,
  agentName,
  quickWhy,
  canReplace,
  busy,
  context,
  onChat,
  onTake,
  onClose,
}: {
  selection: Selection
  size: string
  agentName: string
  /** Why a suggestion cannot be had here, or null when it can. */
  quickWhy: string | null
  canReplace: boolean
  busy: boolean
  /** The text on either side of the passage, read when the ask is sent. */
  context: () => { before: string; after: string }
  onChat: (instruction: string) => Promise<void>
  /** Put the replacement in the passage's place. False when the passage is
   *  no longer there to replace. */
  onTake: (text: string) => boolean
  onClose: () => void
}) {
  const [instruction, setInstruction] = useState('')
  const [answer, setAnswer] = useState<Answer | null>(null)
  const [refine, setRefine] = useState('')
  const [problem, setProblem] = useState<string | null>(null)
  const stop = useRef<AbortController | null>(null)
  const thread = useRef<string | null>(null)
  const refineBox = useRef<HTMLInputElement>(null)
  const quick = quickWhy === null

  /* The CLI behind a suggestion takes a second to start; you take longer than
   * that to type what you want. */
  useEffect(() => {
    if (quick) api.warmQuick()
  }, [quick])

  /* Put away with the box: a suggestion nobody is looking at stops being
   * written, and its conversation is closed. */
  useEffect(
    () => () => {
      stop.current?.abort()
      if (thread.current) api.closeQuick(thread.current)
    },
    [],
  )

  async function suggest(what: string) {
    const said = what.trim()
    if (!said || !quick) return
    stop.current?.abort()
    const mine = new AbortController()
    stop.current = mine
    setProblem(null)
    setRefine('')
    setAnswer({ text: '', writing: true, thread: thread.current, seconds: null, failed: null })
    try {
      const done = await api.quick(
        thread.current
          ? { instruction: said, thread: thread.current }
          : { instruction: said, passage: { path: selection.path, text: selection.text, ...context() } },
        (piece) => setAnswer((a) => (a ? { ...a, text: a.text + piece } : a)),
        mine.signal,
      )
      thread.current = done.thread
      setAnswer((a) => (a ? { ...a, writing: false, thread: done.thread, seconds: done.seconds } : a))
      refineBox.current?.focus()
    } catch (e) {
      if (mine.signal.aborted) return
      thread.current = null
      setAnswer((a) => (a ? { ...a, writing: false, failed: e instanceof Error ? e.message : String(e) } : a))
    }
  }

  async function chat() {
    const said = instruction.trim()
    if (!said) return
    try {
      await onChat(said)
    } catch (e) {
      setProblem(String(e))
    }
  }

  /* The reply stands where the selection stood, so it keeps the selection's
   * own leading and trailing space: a model that adds a line break, or drops
   * the space before the next sentence, should not be able to move either. */
  const replacement = useMemo(() => {
    if (!answer) return ''
    const lead = selection.text.match(/^\s*/)?.[0] ?? ''
    const trail = selection.text.match(/\s*$/)?.[0] ?? ''
    return lead + answer.text.trim() + trail
  }, [answer, selection.text])

  const isNote = !!answer && /^\s*NOTE:/.test(answer.text)
  const pieces = useMemo(
    () => (answer && !answer.writing && !answer.failed && !isNote ? wordDiff(selection.text.trim(), answer.text.trim()) : null),
    [answer, isNote, selection.text],
  )
  const unchanged = pieces !== null && pieces.every((p) => p.kind === 'same')

  function take() {
    if (!answer || answer.writing || answer.failed || isNote || !canReplace) return
    if (onTake(replacement)) {
      record('quick.take', { how: 'replace', seconds: answer.seconds })
      onClose()
    } else {
      setProblem('The passage has changed since you asked, so there is nothing to replace. Copy the suggestion instead.')
    }
  }

  function copy() {
    if (!answer) return
    void navigator.clipboard?.writeText(isNote ? answer.text.replace(/^\s*NOTE:\s*/, '') : answer.text.trim())
    record('quick.take', { how: 'copy' })
  }

  function discard() {
    if (answer && !answer.failed) record('quick.take', { how: 'discard' })
    onClose()
  }

  if (answer) {
    return (
      <>
        <div className={`suggestion${answer.writing ? ' writing' : ''}`} aria-live="polite">
          {answer.failed ? (
            <span className="bad">{answer.failed}</span>
          ) : isNote ? (
            answer.text.replace(/^\s*NOTE:\s*/, '')
          ) : pieces ? (
            pieces.map((p, i) =>
              p.kind === 'same' ? <span key={i}>{p.text}</span> : p.kind === 'gone' ? <del key={i}>{p.text}</del> : <ins key={i}>{p.text}</ins>,
            )
          ) : (
            answer.text || <span className="muted">writing…</span>
          )}
        </div>
        {unchanged && <span className="muted small">No change: it reads the same.</span>}
        {problem && <span className="bad small">{problem}</span>}
        <input
          ref={refineBox}
          autoFocus
          value={refine}
          placeholder={answer.failed ? 'ask again' : 'refine it: “shorter”, “keep the citation”…'}
          aria-label="Refine the suggestion"
          onChange={(e) => setRefine(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.stopPropagation()
              discard()
            }
            if (e.key !== 'Enter' || e.nativeEvent.isComposing) return
            e.preventDefault()
            if (refine.trim()) void suggest(refine)
            else take()
          }}
        />
        <div className="row">
          <span className="muted small">
            {answer.writing ? 'writing…' : answer.seconds !== null ? `${answer.seconds.toFixed(1)} s` : ''}
          </span>
          <span className="grow" />
          <button className="tiny" onClick={discard} title="Esc">
            discard
          </button>
          {!answer.failed && (
            <button className="tiny" onClick={copy} disabled={answer.writing}>
              copy
            </button>
          )}
          {!answer.failed && !isNote && (
            <button
              className="tiny primary"
              onClick={take}
              disabled={answer.writing || !canReplace || unchanged}
              title={canReplace ? 'Enter. Ctrl+Z in the editor undoes it.' : 'This file cannot be edited here'}
            >
              replace
            </button>
          )}
        </div>
      </>
    )
  }

  return (
    <>
      <span className="muted small">{size} selected</span>
      <div className="quoted">{selection.text.slice(0, 220)}</div>
      {quick && (
        <div className="ready-made">
          {READY_MADE.map(([label, what]) => (
            <button key={label} className="tiny" onClick={() => void suggest(what)}>
              {label}
            </button>
          ))}
        </div>
      )}
      <textarea
        autoFocus
        rows={2}
        value={instruction}
        placeholder={quick ? 'What should change? Enter suggests it here.' : `What should ${agentName} do with this passage?`}
        onChange={(e) => setInstruction(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') {
            // The editor's own Escape would put the whole bubble away; from
            // in here it should only close the form.
            e.stopPropagation()
            onClose()
          }
          if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing) return
          e.preventDefault()
          if (e.metaKey || e.ctrlKey || !quick) void chat()
          else void suggest(instruction)
        }}
      />
      {problem && <span className="bad small">{problem}</span>}
      <div className="row">
        <span className="muted small" title={quickWhy ?? undefined}>
          {quick ? 'A chat is for bigger work, on its own copy.' : `${agentName} drafts on its own copy.`}
        </span>
        <span className="grow" />
        <button className="tiny" onClick={onClose}>
          cancel
        </button>
        <button
          className={`tiny${quick ? '' : ' primary'}`}
          onClick={() => void chat()}
          disabled={!instruction.trim() || busy}
          title={quick ? 'Ctrl+Enter' : 'Enter'}
        >
          {busy ? 'starting…' : 'start a chat'}
        </button>
        {quick && (
          <button className="tiny primary" onClick={() => void suggest(instruction)} disabled={!instruction.trim()} title="Enter">
            suggest
          </button>
        )}
      </div>
    </>
  )
}
