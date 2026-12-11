import type { ReactNode } from 'react'
import type { SemanticDelta } from '../../api'
import type { Piece } from './wordDiff'

/** A semantic delta located in one of the two texts, by character range. */
type Ring = { start: number; end: number; n: number; kind: SemanticDelta['kind'] }

type Span = { start: number; end: number }

/** Where in `text` the words `needle` stand, preferring an occurrence that
 *  overlaps one of the changed spans: "many" in a sentence that also kept an
 *  unrelated "many" should ring the one that changed. */
function locate(text: string, needle: string, changed: Span[]): Span | null {
  const target = needle.trim()
  if (!target) return null
  let first: Span | null = null
  for (let at = text.indexOf(target); at >= 0; at = text.indexOf(target, at + 1)) {
    const span = { start: at, end: at + target.length }
    if (changed.some((c) => c.start < span.end && span.start < c.end)) return span
    first ??= span
  }
  return first
}

/**
 * Where each delta sits in the diff. A delta's new words are ringed in the
 * proposal; a delta that only removed words is ringed in the original.
 * Returns rings in each text's own character offsets.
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
  const before: Ring[] = []
  const after: Ring[] = []
  deltas.forEach((d, i) => {
    const inNew = locate(proposed, d.after, added)
    if (inNew) {
      after.push({ ...inNew, n: i + 1, kind: d.kind })
      return
    }
    const inOld = locate(original, d.before, gone)
    if (inOld) before.push({ ...inOld, n: i + 1, kind: d.kind })
  })
  return { before, after }
}

/** One diff piece's text, with the parts inside a ring wrapped in a mark.
 *  `base` is where the piece starts in its own text's offsets. */
export function ringed(text: string, base: number, rings: Ring[], label: (kind: Ring['kind']) => string): ReactNode[] {
  const end = base + text.length
  const inside = rings.filter((r) => r.start < end && base < r.end).sort((a, b) => a.start - b.start)
  if (inside.length === 0) return [text]
  const out: ReactNode[] = []
  let at = base
  for (const r of inside) {
    const from = Math.max(r.start, base)
    const to = Math.min(r.end, end)
    if (from > at) out.push(text.slice(at - base, from - base))
    out.push(
      <mark key={`${r.n}:${from}`} className="delta-ring" title={`${r.n}. ${label(r.kind)}`}>
        {text.slice(from - base, to - base)}
        {to === r.end && <sup className="delta-n">{r.n}</sup>}
      </mark>,
    )
    at = Math.max(at, to)
  }
  if (at < end) out.push(text.slice(at - base))
  return out
}
