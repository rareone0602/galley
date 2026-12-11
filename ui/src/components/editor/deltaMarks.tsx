import type { ReactNode } from 'react'
import type { SemanticDelta } from '../../api'
import type { Piece } from './wordDiff'

/** One flagged delta: its number in the list, and what kind of change it is. */
type Flag = { n: number; kind: SemanticDelta['kind'] }

/** A stretch of one of the two texts, by character range, ringed for every
 *  delta that falls on it. Rings in one text never overlap: two deltas on the
 *  same words, or on words that run into each other, share one ring. */
export type Ring = { start: number; end: number; flags: Flag[] }

type Span = { start: number; end: number }

const overlaps = (a: Span, b: Span) => a.start < b.end && b.start < a.end

/** Where in `text` the words `needle` stand. An occurrence that overlaps one
 *  of the changed spans is preferred: "many" in a sentence that also kept an
 *  unrelated "many" should ring the one that changed. Among those, one not
 *  already ringed for another delta is preferred, so two deltas on two copies
 *  of a word ring both copies rather than one twice. */
function locate(text: string, needle: string, changed: Span[], taken: Span[]): Span | null {
  const target = needle.trim()
  if (!target) return null
  let best: Span | null = null
  let bestScore = -1
  for (let at = text.indexOf(target); at >= 0; at = text.indexOf(target, at + 1)) {
    const span = { start: at, end: at + target.length }
    const score =
      (changed.some((c) => overlaps(c, span)) ? 2 : 0) + (taken.some((t) => overlaps(t, span)) ? 0 : 1)
    if (score > bestScore) {
      best = span
      bestScore = score
    }
  }
  return best
}

/** Fold overlapping spans into one ring each, in order of position. */
function merge(spans: (Span & Flag)[]): Ring[] {
  const rings: Ring[] = []
  for (const s of [...spans].sort((a, b) => a.start - b.start || b.end - a.end)) {
    const last = rings[rings.length - 1]
    if (last && s.start < last.end) {
      last.end = Math.max(last.end, s.end)
      last.flags.push({ n: s.n, kind: s.kind })
    } else {
      rings.push({ start: s.start, end: s.end, flags: [{ n: s.n, kind: s.kind }] })
    }
  }
  for (const r of rings) r.flags.sort((a, b) => a.n - b.n)
  return rings
}

/**
 * Where each delta sits in the diff. A delta's new words are ringed in the
 * proposal; a delta that only removed words is ringed in the original.
 * Returns rings in each text's own character offsets, sorted and disjoint.
 */
export function placeRings(pieces: Piece[], deltas: SemanticDelta[]): { before: Ring[]; after: Ring[] } {
  let original = ''
  let proposed = ''
  const gone: Span[] = []
  const added: Span[] = []
  for (const p of pieces) {
    if (p.kind !== 'new') {
      if (p.kind === 'gone') gone.push({ start: original.length, end: original.length + p.text.length })
      original += p.text
    }
    if (p.kind !== 'gone') {
      if (p.kind === 'new') added.push({ start: proposed.length, end: proposed.length + p.text.length })
      proposed += p.text
    }
  }
  const before: (Span & Flag)[] = []
  const after: (Span & Flag)[] = []
  deltas.forEach((d, i) => {
    const flag = { n: i + 1, kind: d.kind }
    const inNew = locate(proposed, d.after, added, after)
    if (inNew) {
      after.push({ ...inNew, ...flag })
      return
    }
    const inOld = locate(original, d.before, gone, before)
    if (inOld) before.push({ ...inOld, ...flag })
  })
  return { before: merge(before), after: merge(after) }
}

/** One diff piece's text, with the parts inside a ring wrapped in a mark.
 *  `base` is where the piece starts in its own text's offsets.
 *
 *  The text nodes put back together are `text` exactly, whatever the rings:
 *  each character is emitted once, in order, and a ring that reaches back over
 *  characters already emitted is cut to start where the last one ended. */
export function ringed(
  text: string,
  base: number,
  rings: Ring[],
  label: (kind: SemanticDelta['kind']) => string,
): ReactNode[] {
  const end = base + text.length
  const inside = rings.filter((r) => r.start < end && base < r.end).sort((a, b) => a.start - b.start)
  if (inside.length === 0) return [text]
  const out: ReactNode[] = []
  let at = base
  for (const r of inside) {
    const from = Math.max(r.start, at)
    const to = Math.min(r.end, end)
    if (to <= from) continue
    if (from > at) out.push(text.slice(at - base, from - base))
    const numbers = r.flags.map((f) => f.n).join(',')
    out.push(
      <mark
        key={`${numbers}:${from}`}
        className="delta-ring"
        title={r.flags.map((f) => `${f.n}. ${label(f.kind)}`).join('; ')}
      >
        {text.slice(from - base, to - base)}
        {to === r.end && <sup className="delta-n">{numbers}</sup>}
      </mark>,
    )
    at = to
  }
  if (at < end) out.push(text.slice(at - base))
  return out
}
