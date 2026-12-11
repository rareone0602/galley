import { useLayoutEffect, useRef } from 'react'
import type { EditorView } from '@codemirror/view'
import { TakeToDiscord } from '../discord'
import type { AnchoredNote, MarginState } from './marginNotes'

/** How each kind of finding is named in the margin. */
const KIND_LABEL: Record<AnchoredNote['note']['kind'], string> = {
  objection: 'objection',
  question: 'question',
  citation: 'citation',
  notation: 'notation',
  slop: 'slop',
}

/** Room left between two notes that would otherwise touch, in pixels. */
const GAP = 8

/**
 * The margin beside the source: one note per finding, level with the passage
 * it is about, the way a referee writes in the margin of a draft.
 *
 * Positions come from the editor's own line geometry, measured at render time
 * and again on every scroll. Notes that would overlap are pushed down in
 * document order, after layout, by writing `top` directly: measuring a note's
 * height needs it drawn, and a second render to apply the result would make
 * the column jump.
 */
export default function MarginLane({
  view,
  margin,
  scrollTick,
  onGo,
  onDismiss,
}: {
  view: EditorView | null
  margin: MarginState
  /** Changes whenever the editor scrolls or its geometry changes. */
  scrollTick: number
  onGo: (note: AnchoredNote) => void
  onDismiss: (id: string) => void
}) {
  const lane = useRef<HTMLDivElement>(null)
  const ordered = [...margin.notes].sort((a, b) => a.from - b.from)

  /** Where a document offset is, in pixels from the top of the lane. */
  function topOf(pos: number): number {
    const box = lane.current?.getBoundingClientRect()
    if (!view || !box) return 0
    const safe = Math.min(Math.max(0, pos), view.state.doc.length)
    return view.documentTop + view.lineBlockAt(safe).top - box.top
  }

  useLayoutEffect(() => {
    const host = lane.current
    if (!host) return
    let floor = -Infinity
    for (const el of Array.from(host.querySelectorAll<HTMLElement>('[data-want]'))) {
      const want = Number(el.dataset.want)
      const top = Math.max(want, floor)
      el.style.top = `${top}px`
      floor = top + el.offsetHeight + GAP
    }
  })

  function highlight(id: string, on: boolean) {
    view?.dom.querySelectorAll(`[data-note="${CSS.escape(id)}"]`).forEach((el) => el.classList.toggle('cm-noted-hot', on))
  }

  const nothing = ordered.length === 0 && margin.pending.length === 0

  return (
    <aside className="margin-lane" ref={lane} aria-label="Margin notes" data-tick={scrollTick}>
      {nothing && <p className="margin-empty">no margin notes yet.</p>}
      {margin.pending.map((p) => (
        <div key={p.id} className="margin-note pending" data-want={topOf(p.from)}>
          <span className="loading-squiggle" aria-hidden="true" />
          <span className="kind">{p.action.replace('_', ' ')}…</span>
        </div>
      ))}
      {ordered.map((n) => {
        const lines =
          n.note.line_start === n.note.line_end ? `l. ${n.note.line_start}` : `ll. ${n.note.line_start}–${n.note.line_end}`
        return (
          <article
            key={n.note.id}
            className={`margin-note kind-${n.note.kind}${n.gone ? ' gone' : ''}`}
            data-want={topOf(n.from)}
            onMouseEnter={() => highlight(n.note.id, true)}
            onMouseLeave={() => highlight(n.note.id, false)}
          >
            <div className="note-head">
              <span className="kind">{KIND_LABEL[n.note.kind]}</span>
              <button className="where" onClick={() => onGo(n)} disabled={n.gone} title="Select the passage">
                {lines}
              </button>
              <span className="grow" />
              <button
                className="dismiss"
                onClick={() => onDismiss(n.note.id)}
                aria-label="Dismiss this note"
                title="Dismiss"
              >
                ×
              </button>
            </div>
            <p className="message">{n.note.message}</p>
            {n.gone && <p className="gone-note">the passage it was about has been deleted.</p>}
            <div className="note-foot">
              <TakeToDiscord
                anchor={n.discordAnchor}
                summary={`${KIND_LABEL[n.note.kind]}: ${n.note.message}`}
                label="take to discord"
              />
            </div>
          </article>
        )
      })}
    </aside>
  )
}
