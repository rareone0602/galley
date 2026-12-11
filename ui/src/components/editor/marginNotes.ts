import { type EditorState, StateEffect, StateField, type Text } from '@codemirror/state'
import { Decoration, EditorView } from '@codemirror/view'
import type { MarginNote, QuickAction } from '../../api'

/**
 * Margin notes, kept inside each file's editor state.
 *
 * A note is anchored to a range of the document rather than to line numbers,
 * and the range is mapped through every edit, so a note follows its passage
 * while the author keeps writing above it. Each file's buffer keeps its own
 * state (see `./buffers`), so notes survive switching files.
 *
 * A request in flight is held as a pending anchor over the selection it was
 * made on. The anchor is mapped like a note, so findings that arrive after
 * the author has typed elsewhere still land on the passage they are about.
 */

export type AnchoredNote = {
  note: MarginNote
  action: QuickAction
  /** Document offsets of the passage, mapped through every change since. */
  from: number
  to: number
  /** The revision the finding was made against, for the Discord anchor. */
  baseRev: string
  /** The address the backend wrote for this finding's request. */
  discordAnchor: string
  /** The passage was deleted after the note was made. */
  gone: boolean
}

export type PendingAnchor = {
  id: string
  action: QuickAction
  from: number
  to: number
  /** The first line of the selection when the request was made, so note
   *  line numbers can be placed relative to wherever the passage is now. */
  requestLine: number
}

export type MarginState = {
  notes: AnchoredNote[]
  pending: PendingAnchor[]
}

const EMPTY: MarginState = { notes: [], pending: [] }

export const startPending = StateEffect.define<PendingAnchor>()
export const dropPending = StateEffect.define<string>()
/** Replace a pending anchor with the findings made for it. */
export const settlePending = StateEffect.define<{ id: string; notes: Omit<AnchoredNote, 'from' | 'to' | 'gone'>[] }>()
export const dismissNote = StateEffect.define<string>()
export const clearNotes = StateEffect.define<null>()

/** The document range covering lines `first..last`, clamped to the document. */
function lineRange(doc: Text, first: number, last: number): { from: number; to: number } {
  const total = doc.lines
  const a = Math.min(Math.max(1, first), total)
  const b = Math.min(Math.max(a, last), total)
  return { from: doc.line(a).from, to: doc.line(b).to }
}

export const marginField = StateField.define<MarginState>({
  create: () => EMPTY,
  update(value, tr) {
    let { notes, pending } = value
    if (tr.docChanged) {
      notes = notes.map((n) => {
        const from = tr.changes.mapPos(n.from, 1)
        const to = tr.changes.mapPos(n.to, -1)
        return { ...n, from, to: Math.max(from, to), gone: n.gone || to <= from }
      })
      pending = pending.map((p) => {
        const from = tr.changes.mapPos(p.from, 1)
        const to = tr.changes.mapPos(p.to, -1)
        return { ...p, from, to: Math.max(from, to) }
      })
    }
    for (const effect of tr.effects) {
      if (effect.is(startPending)) pending = [...pending.filter((p) => p.id !== effect.value.id), effect.value]
      else if (effect.is(dropPending)) pending = pending.filter((p) => p.id !== effect.value)
      else if (effect.is(dismissNote)) notes = notes.filter((n) => n.note.id !== effect.value)
      else if (effect.is(clearNotes)) notes = []
      else if (effect.is(settlePending)) {
        const anchor = pending.find((p) => p.id === effect.value.id)
        pending = pending.filter((p) => p.id !== effect.value.id)
        if (!anchor) continue
        const doc = tr.state.doc
        const anchorLine = doc.lineAt(anchor.from).number
        const placed = effect.value.notes.map((n): AnchoredNote => {
          // Note lines are numbered in the file as it was when asked; the
          // passage may have moved since, so place them relative to it.
          const offset = anchorLine - anchor.requestLine
          const range = lineRange(doc, n.note.line_start + offset, n.note.line_end + offset)
          // A note inside the selection marks only the selected text; one on
          // lines beyond it marks its own lines.
          const from = Math.max(range.from, Math.min(anchor.from, range.to))
          const to = Math.min(range.to, Math.max(anchor.to, range.from))
          const tight = to > from ? { from, to } : range
          return { ...n, ...tight, gone: false }
        })
        const replaced = new Set(placed.map((n) => n.note.id))
        notes = [...notes.filter((n) => !replaced.has(n.note.id)), ...placed]
      }
    }
    if (notes === value.notes && pending === value.pending) return value
    return { notes, pending }
  },
  provide: (field) =>
    EditorView.decorations.from(field, (value) => {
      const ranges = [
        ...value.notes
          .filter((n) => !n.gone && n.to > n.from)
          .map((n) =>
            Decoration.mark({
              class: `cm-noted cm-noted-${n.note.kind}`,
              attributes: { 'data-note': n.note.id },
            }).range(n.from, n.to),
          ),
        ...value.pending
          .filter((p) => p.to > p.from)
          .map((p) => Decoration.mark({ class: 'cm-noted-pending' }).range(p.from, p.to)),
      ]
      return Decoration.set(ranges, true)
    }),
})

export function marginOf(state: EditorState): MarginState {
  return state.field(marginField, false) ?? EMPTY
}

/** Class names for the source highlight of the note under the pointer. */
export const marginTheme = EditorView.baseTheme({
  '.cm-noted': {
    textDecoration: 'underline dotted',
    textDecorationColor: 'var(--ink-2)',
    textUnderlineOffset: '4px',
  },
  '.cm-noted.cm-noted-hot': { backgroundColor: 'var(--selection)' },
  '.cm-noted-pending': { backgroundColor: 'color-mix(in srgb, var(--ink) 6%, transparent)' },
})
