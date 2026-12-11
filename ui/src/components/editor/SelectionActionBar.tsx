import { useEffect, useMemo, useRef, useState } from 'react'
import {
  QUICK_ACTIONS,
  type QuickAction,
  type QuickActionResponse,
  type RevisionPatch,
  type SemanticDelta,
} from '../../api'
import { TakeToDiscord } from '../discord'
import { wordDiff } from './wordDiff'

/** What applying a proposal came to. */
export type ApplyOutcome =
  | { kind: 'applied' }
  | { kind: 'stale'; detail: string; currentRev: string | null }
  | { kind: 'failed'; message: string }

/** Each action's name on screen, and the key that runs it from the editor. */
export const ACTION_INFO: Record<QuickAction, { label: string; key: string; running: string }> = {
  challenge: { label: 'challenge', key: 'c', running: 'reading it as a referee…' },
  check_citation: { label: 'check citation', key: 'k', running: 'checking the citations…' },
  typeset: { label: 'typeset', key: 't', running: 'checking the typesetting…' },
  tighten: { label: 'tighten', key: 'w', running: 'tightening…' },
}

const DELTA_LABEL: Record<SemanticDelta['kind'], string> = {
  quantifier: 'quantifier',
  qualifier: 'qualifier',
  comparison: 'comparison',
  causal: 'causal verb',
  novelty: 'novelty claim',
  term: 'technical term',
}

type Phase =
  | { phase: 'choose' }
  | { phase: 'running'; action: QuickAction }
  | { phase: 'notes'; action: QuickAction; count: number }
  | { phase: 'proposal'; response: QuickActionResponse; patch: RevisionPatch; editing: boolean; draft: string; applying: boolean; problem: string | null }
  | { phase: 'stale'; response: QuickActionResponse; detail: string; currentRev: string | null }
  | { phase: 'failed'; action: QuickAction; message: string }

/**
 * The selection bar: four actions on a passage, notes first.
 *
 * Challenge, check citation and typeset never touch the text. Their findings
 * go to the margin, level with the passage, and a clean passage is said to be
 * clean rather than padded out with something to say. Tighten is the one
 * action that proposes new words: it shows what changed, word by word, and
 * separately every change in meaning the backend flagged (a quantifier, a
 * hedge, a causal verb), because a shorter sentence that claims more is not a
 * tighter one.
 *
 * Keys, from the editor with a passage selected: Alt+C, Alt+K, Alt+T, Alt+W.
 * On a proposal: A accepts, R rejects, E edits, D copies a review link.
 */
export default function SelectionActionBar({
  size,
  disabledWhy,
  canEdit,
  autoRun,
  run,
  apply,
  onClose,
}: {
  /** How much is selected, in words and lines. */
  size: string
  /** Why the actions cannot run here, or null when they can. */
  disabledWhy: string | null
  /** Whether the file can be written, which an accepted proposal needs. */
  canEdit: boolean
  /** An action asked for by key from the editor. The nonce is the gesture. */
  autoRun: { action: QuickAction; nonce: number } | null
  run: (action: QuickAction, instruction: string) => Promise<QuickActionResponse>
  apply: (response: QuickActionResponse, patch: RevisionPatch, replacement: string) => Promise<ApplyOutcome>
  onClose: () => void
}) {
  const [state, setState] = useState<Phase>({ phase: 'choose' })
  const [instruction, setInstruction] = useState('')
  const [steering, setSteering] = useState(false)
  const card = useRef<HTMLDivElement>(null)
  const draftBox = useRef<HTMLTextAreaElement>(null)
  /** Which request is current; an answer to an older one is dropped. */
  const generation = useRef(0)
  const ran = useRef<number | null>(null)
  /** Whether this bar is on screen. Set in the effect body as well as cleared
   *  in its cleanup, so a development double-mount leaves it true. */
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  async function start(action: QuickAction) {
    if (disabledWhy) return
    const mine = ++generation.current
    setState({ phase: 'running', action })
    try {
      const response = await run(action, instruction.trim())
      if (mine !== generation.current || !alive.current) return
      if (response.mode === 'patch' && response.patch) {
        setState({
          phase: 'proposal',
          response,
          patch: response.patch,
          editing: false,
          draft: response.patch.proposed,
          applying: false,
          problem: null,
        })
      } else {
        setState({ phase: 'notes', action, count: response.notes.length })
      }
    } catch (e) {
      if (mine !== generation.current || !alive.current) return
      setState({ phase: 'failed', action, message: e instanceof Error ? e.message : String(e) })
    }
  }

  useEffect(() => {
    if (!autoRun || ran.current === autoRun.nonce) return
    ran.current = autoRun.nonce
    void start(autoRun.action)
    // The nonce is the gesture; `start` reads the latest props when it runs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoRun?.nonce])

  /* A proposal takes the keyboard, so A, R, E and D reach it rather than the
   * editor (or Vim) underneath. */
  const proposalShown = state.phase === 'proposal' && !state.editing
  useEffect(() => {
    if (proposalShown) card.current?.focus()
  }, [proposalShown])
  const editingNow = state.phase === 'proposal' && state.editing
  useEffect(() => {
    if (editingNow) draftBox.current?.focus()
  }, [editingNow])

  async function accept(replacement: string) {
    if (state.phase !== 'proposal' || state.applying || !canEdit) return
    const { response, patch } = state
    setState({ ...state, applying: true, problem: null })
    const outcome = await apply(response, patch, replacement)
    if (!alive.current) return
    if (outcome.kind === 'applied') onClose()
    else if (outcome.kind === 'stale')
      setState({ phase: 'stale', response, detail: outcome.detail, currentRev: outcome.currentRev })
    else setState((now) => (now.phase === 'proposal' ? { ...now, applying: false, problem: outcome.message } : now))
  }

  function onProposalKey(e: React.KeyboardEvent<HTMLDivElement>) {
    if (state.phase !== 'proposal' || state.editing) return
    if (e.altKey || e.ctrlKey || e.metaKey) return
    const key = e.key.toLowerCase()
    if (key === 'a') {
      e.preventDefault()
      void accept(state.patch.proposed)
    } else if (key === 'r' || e.key === 'Escape') {
      e.preventDefault()
      onClose()
    } else if (key === 'e') {
      e.preventDefault()
      if (canEdit) setState({ ...state, editing: true })
    } else if (key === 'd') {
      e.preventDefault()
      card.current?.querySelector<HTMLButtonElement>('.take-discord')?.click()
    }
  }

  const pieces = useMemo(
    () => (state.phase === 'proposal' ? wordDiff(state.patch.original.trim(), state.patch.proposed.trim()) : null),
    [state],
  )

  if (state.phase === 'proposal') {
    const { patch, response } = state
    const unchanged = patch.original.trim() === patch.proposed.trim()
    const deltas = patch.semantic_deltas
    return (
      <div
        ref={card}
        className="action-card proposal"
        tabIndex={-1}
        onKeyDown={onProposalKey}
        aria-label="Tighten proposal. A accepts, R rejects, E edits, D copies a review link."
      >
        <div className="row card-head">
          <span className="action-title">tighten</span>
          <span className="muted small">
            ll. {response.line_start}–{response.line_end} @ {shortRev(patch.base_rev)}
          </span>
          <span className="grow" />
          <button className="tiny" onClick={onClose} title="Esc">
            close
          </button>
        </div>

        {state.editing ? (
          <textarea
            ref={draftBox}
            className="proposal-draft"
            rows={Math.min(10, Math.max(3, state.draft.split('\n').length + 1))}
            value={state.draft}
            aria-label="Edit the proposal before applying it"
            onChange={(e) => setState({ ...state, draft: e.target.value })}
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                e.preventDefault()
                e.stopPropagation()
                setState({ ...state, editing: false })
                card.current?.focus()
              } else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
                e.preventDefault()
                void accept(state.draft)
              }
            }}
          />
        ) : (
          <div className="proposal-diff" aria-live="polite">
            {pieces?.map((p, i) =>
              p.kind === 'same' ? (
                <span key={i}>{p.text}</span>
              ) : p.kind === 'gone' ? (
                <del key={i}>{p.text}</del>
              ) : (
                <ins key={i}>{p.text}</ins>
              ),
            )}
          </div>
        )}

        <section className="deltas" aria-label="Changes in meaning">
          {deltas.length === 0 ? (
            <p className="muted small">{unchanged ? 'no change: it reads the same.' : 'no change in meaning flagged.'}</p>
          ) : (
            <>
              <p className="deltas-head">
                {deltas.length === 1 ? '1 change in meaning' : `${deltas.length} changes in meaning`}
              </p>
              <ul>
                {deltas.map((d, i) => (
                  <li key={i} className={`delta kind-${d.kind}`}>
                    <span className="delta-kind">{DELTA_LABEL[d.kind]}</span>
                    <span className="delta-change">
                      <del>{d.before || '∅'}</del>
                      <span className="delta-arrow" aria-hidden="true" />
                      <ins>{d.after || '∅'}</ins>
                    </span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>

        {state.problem && <p className="bad small">{state.problem}</p>}

        <div className="row action-keys card-foot">
          <button
            className="tiny primary"
            onClick={() => void accept(state.editing ? state.draft : patch.proposed)}
            disabled={state.applying || !canEdit || (unchanged && !state.editing)}
            title={canEdit ? (state.editing ? 'Ctrl+Enter' : 'A') : 'This file cannot be edited here'}
          >
            {state.applying ? 'applying…' : state.editing ? 'apply edit' : 'accept'}
            {!state.editing && <kbd>a</kbd>}
          </button>
          <button className="tiny" onClick={onClose} title="R or Esc">
            reject <kbd>r</kbd>
          </button>
          {!state.editing && (
            <button className="tiny" onClick={() => setState({ ...state, editing: true })} disabled={!canEdit} title="E">
              edit <kbd>e</kbd>
            </button>
          )}
          <span className="grow" />
          <TakeToDiscord
            anchor={response.discord_anchor}
            summary={`tighten proposal${deltas.length ? `, ${deltas.length} change${deltas.length === 1 ? '' : 's'} in meaning` : ''}: “${oneLine(patch.proposed, 90)}”`}
          />
        </div>
      </div>
    )
  }

  if (state.phase === 'stale') {
    return (
      <div className="action-card stale" role="alert">
        <p className="stale-banner">
          <strong>passage changed since proposal</strong>: refresh before applying.
        </p>
        <p className="muted small">
          Nothing was written, and your text is as you left it. The proposal was made against{' '}
          {shortRev(state.response.base_rev)}
          {state.currentRev ? `; the file is now at ${shortRev(state.currentRev)}` : ''}. {state.detail}
        </p>
        <div className="row card-foot">
          <button className="tiny primary" onClick={() => void start('tighten')} disabled={disabledWhy !== null}>
            refresh
          </button>
          <button className="tiny" onClick={onClose}>
            discard
          </button>
          <span className="grow" />
          <TakeToDiscord anchor={state.response.discord_anchor} summary={`stale tighten proposal: ${state.detail}`} />
        </div>
      </div>
    )
  }

  return (
    <div className="action-card choose">
      <div className="row card-head">
        <span className="muted small">{size}</span>
        <span className="grow" />
        <button className="tiny" onClick={onClose} title="Esc" aria-label="Close">
          ×
        </button>
      </div>
      <div className="actions-row" role="toolbar" aria-label="Actions on the selection">
        {QUICK_ACTIONS.map((action) => {
          const info = ACTION_INFO[action]
          const busy = state.phase === 'running' && state.action === action
          return (
            <button
              key={action}
              className={`tiny action${action === 'tighten' ? ' proposes' : ''}${busy ? ' busy' : ''}`}
              onClick={() => void start(action)}
              disabled={disabledWhy !== null || state.phase === 'running'}
              title={`${disabledWhy ?? (action === 'tighten' ? 'Propose a tighter wording' : 'Notes in the margin; the text is not touched')} (Alt+${info.key.toUpperCase()})`}
            >
              {info.label}
              <kbd>{info.key}</kbd>
            </button>
          )
        })}
        <button
          className={`tiny steer${steering ? ' on' : ''}`}
          onClick={() => setSteering((on) => !on)}
          title="Add an instruction to the next action"
        >
          …
        </button>
      </div>
      {steering && (
        <input
          autoFocus
          value={instruction}
          placeholder="optional: what to look for, or what to keep"
          aria-label="Instruction for the next action"
          onChange={(e) => setInstruction(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Escape') {
              e.stopPropagation()
              setSteering(false)
            }
          }}
        />
      )}
      {disabledWhy && <p className="muted small">{disabledWhy}</p>}
      {state.phase === 'running' && (
        <p className="small running" role="status">
          <span className="loading-squiggle" aria-hidden="true" />
          {ACTION_INFO[state.action].running}
        </p>
      )}
      {state.phase === 'notes' && (
        <p className="small result" role="status">
          {state.count === 0
            ? `${ACTION_INFO[state.action].label}: no issues found.`
            : `${ACTION_INFO[state.action].label}: ${state.count === 1 ? '1 note' : `${state.count} notes`} in the margin.`}
        </p>
      )}
      {state.phase === 'failed' && (
        <p className="bad small" role="alert">
          {ACTION_INFO[state.action].label} failed: {state.message}
        </p>
      )}
    </div>
  )
}

/** A revision as people read it: the first seven characters. */
export function shortRev(rev: string | null | undefined): string {
  if (!rev) return 'an unknown revision'
  return /^[0-9a-f]{8,}$/i.test(rev) ? rev.slice(0, 7) : rev
}

function oneLine(text: string, limit: number): string {
  const flat = text.replace(/\s+/g, ' ').trim()
  return flat.length > limit ? `${flat.slice(0, limit - 1)}…` : flat
}
