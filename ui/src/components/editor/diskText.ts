import type { ChangeSpec } from '@codemirror/state'

/* The editor and the disk do not spell a line break the same way.
 *
 * CodeMirror keeps every line break as "\n", whatever the file had; a file on
 * disk may have "\r\n" (or, rarely, a lone "\r"). Every comparison and every
 * diff between the two is made on the editor's spelling, and a write puts the
 * file's own spelling back, so a CRLF file stays CRLF and opening one is not a
 * change. `FileBuffer.saved` keeps the raw disk text: it is what the write
 * guard's fingerprint is taken of.
 */

export type LineBreak = '\n' | '\r\n'

/** Text as the editor holds it: every line break a "\n". */
export function asEditorText(text: string): string {
  return text.includes('\r') ? text.replace(/\r\n?/g, '\n') : text
}

/** The line break a file is written with: "\r\n" when most of its breaks
 *  are, else "\n". A file that mixes the two is written with the majority. */
export function lineBreakOf(disk: string): LineBreak {
  const crlf = disk.match(/\r\n/g)?.length ?? 0
  if (crlf === 0) return '\n'
  const all = disk.match(/\r\n|\r|\n/g)?.length ?? 0
  return crlf * 2 >= all ? '\r\n' : '\n'
}

/** Editor text spelled for a file whose breaks are `lineBreak`. */
export function asDiskText(text: string, lineBreak: LineBreak): string {
  return lineBreak === '\n' ? text : text.replace(/\n/g, '\r\n')
}

/** Whether editor text and disk text say the same thing. */
export function sameText(editor: string, disk: string): boolean {
  return editor === asEditorText(disk)
}

/** Lines with their own "\n" kept on, so they join back to the text. */
function lines(text: string): string[] {
  return text === '' ? [] : text.split(/(?<=\n)/)
}

/** The edit distance, in lines, past which Myers' search between two anchors
 *  stops and replaces that stretch as one hunk. Each step costs O(lines), so
 *  this bounds the work on a long paper; past it the text is still exactly
 *  right, but a selection inside the rewritten stretch collapses. */
const MAX_EDITS = 400

type Hunk = { a0: number; a1: number; b0: number; b1: number }
type Match = [number, number]

/** Lines of `a[a0..a1)` and `b[b0..b1)` that occur exactly once in each,
 *  paired up, in the longest run that keeps both orders. */
function anchors(a: string[], a0: number, a1: number, b: string[], b0: number, b1: number): Match[] {
  const seen = new Map<string, { na: number; nb: number; i: number; j: number }>()
  for (let i = a0; i < a1; i++) {
    const line = a[i] ?? ''
    const e = seen.get(line)
    if (e) e.na++
    else seen.set(line, { na: 1, nb: 0, i, j: -1 })
  }
  for (let j = b0; j < b1; j++) {
    const e = seen.get(b[j] ?? '')
    if (e) {
      e.nb++
      e.j = j
    }
  }
  const pairs: Match[] = []
  for (const e of seen.values()) if (e.na === 1 && e.nb === 1) pairs.push([e.i, e.j])
  pairs.sort((x, y) => x[0] - y[0])
  // Longest increasing run of `j` (patience sorting).
  const tops: number[] = []
  const back = new Int32Array(pairs.length).fill(-1)
  pairs.forEach(([, j], p) => {
    let lo = 0
    let hi = tops.length
    while (lo < hi) {
      const mid = (lo + hi) >> 1
      if ((pairs[tops[mid] ?? 0]?.[1] ?? 0) < j) lo = mid + 1
      else hi = mid
    }
    if (lo > 0) back[p] = tops[lo - 1] ?? -1
    tops[lo] = p
  })
  const run: Match[] = []
  for (let p = tops[tops.length - 1] ?? -1; p >= 0; p = back[p] ?? -1) {
    const pair = pairs[p]
    if (pair) run.push(pair)
  }
  return run.reverse()
}

/** Myers' shortest edit script between `a[a0..a1)` and `b[b0..b1)`, as the
 *  matched lines. Null when it would take more than MAX_EDITS edits. */
function myers(a: string[], a0: number, a1: number, b: string[], b0: number, b1: number): Match[] | null {
  const n = a1 - a0
  const m = b1 - b0
  const limit = Math.min(n + m, MAX_EDITS)
  const offset = limit + 1
  const v = new Int32Array(2 * limit + 3)
  /** `v` after each step d, for diagonals -d..d. */
  const trace: Int32Array[] = []
  let found = -1
  search: for (let d = 0; d <= limit; d++) {
    for (let k = -d; k <= d; k += 2) {
      const down = k === -d || (k !== d && (v[offset + k - 1] ?? 0) < (v[offset + k + 1] ?? 0))
      let x = down ? (v[offset + k + 1] ?? 0) : (v[offset + k - 1] ?? 0) + 1
      let y = x - k
      while (x < n && y < m && a[a0 + x] === b[b0 + y]) {
        x++
        y++
      }
      v[offset + k] = x
      if (x >= n && y >= m) {
        trace.push(v.slice(offset - d, offset + d + 1))
        found = d
        break search
      }
    }
    trace.push(v.slice(offset - d, offset + d + 1))
  }
  if (found < 0) return null
  const at = (d: number, k: number) => trace[d]?.[k + d] ?? 0
  const matches: Match[] = []
  let x = n
  let y = m
  for (let d = found; d > 0; d--) {
    const k = x - y
    const down = k === -d || (k !== d && at(d - 1, k - 1) < at(d - 1, k + 1))
    const prevK = down ? k + 1 : k - 1
    const prevX = at(d - 1, prevK)
    const snakeX = down ? prevX : prevX + 1
    while (x > snakeX) {
      x--
      y--
      matches.push([a0 + x, b0 + y])
    }
    x = prevX
    y = prevX - prevK
  }
  while (x > 0 && y > 0) {
    x--
    y--
    matches.push([a0 + x, b0 + y])
  }
  return matches.reverse()
}

/** Matched lines between `a[a0..a1)` and `b[b0..b1)`, in order, appended to
 *  `out`. Patience first: lines that occur once on each side of the whole
 *  stretch are matched as anchors and the gaps between them diffed on their
 *  own, so an unchanged sentence is never traded away to line up more blank
 *  lines. Only a stretch with nothing unique in it is trimmed and searched. */
function matchLines(a: string[], a0: number, a1: number, b: string[], b0: number, b1: number, out: Match[]): void {
  if (a0 >= a1 || b0 >= b1) return
  const fixed = anchors(a, a0, a1, b, b0, b1)
  if (fixed.length > 0) {
    let i = a0
    let j = b0
    for (const [ai, bj] of fixed) {
      matchLines(a, i, ai, b, j, bj, out)
      out.push([ai, bj])
      i = ai + 1
      j = bj + 1
    }
    matchLines(a, i, a1, b, j, b1, out)
    return
  }
  while (a0 < a1 && b0 < b1 && a[a0] === b[b0]) out.push([a0++, b0++])
  const tail: Match[] = []
  while (a1 > a0 && b1 > b0 && a[a1 - 1] === b[b1 - 1]) tail.push([--a1, --b1])
  // The shortest script, or (past MAX_EDITS) the whole stretch as one hunk.
  if (a0 < a1 && b0 < b1) out.push(...(myers(a, a0, a1, b, b0, b1) ?? []))
  out.push(...tail.reverse())
}

/** The line hunks that turn `a` into `b`: whatever lies between matches. */
function lineHunks(a: string[], b: string[]): Hunk[] {
  const matches: Match[] = []
  matchLines(a, 0, a.length, b, 0, b.length, matches)
  const hunks: Hunk[] = []
  let i = 0
  let j = 0
  for (const [mi, mj] of [...matches, [a.length, b.length] as Match]) {
    if (mi > i || mj > j) hunks.push({ a0: i, a1: mi, b0: j, b1: mj })
    i = mi + 1
    j = mj + 1
  }
  return hunks
}

/**
 * The changes that turn the editor's text into what is on disk, as several
 * small ones rather than one: a line-level diff, each hunk then trimmed to the
 * characters that differ. Dispatched together in one transaction, they move a
 * selection or cursor that sits between them onto the same words, which one
 * splice from the first difference to the last does not.
 *
 * `disk` may have any line breaks; the changes are in the editor's offsets.
 */
export function diskChanges(now: string, disk: string): ChangeSpec[] {
  const target = asEditorText(disk)
  if (now === target) return []
  /* Both texts get one more "\n", so every line ends in one and a last line
   * with and without its newline still match. That newline is never really
   * there: a change at it is moved back inside `now` below. */
  const A = now + '\n'
  const B = target + '\n'
  const a = lines(A)
  const b = lines(B)
  const starts: number[] = [0]
  for (const line of a) starts.push((starts[starts.length - 1] ?? 0) + line.length)
  const changes: ChangeSpec[] = []
  for (const h of lineHunks(a, b)) {
    let from = starts[h.a0] ?? 0
    let to = starts[h.a1] ?? A.length
    let insert = b.slice(h.b0, h.b1).join('')
    const old = A.slice(from, to)
    let pre = 0
    while (pre < old.length && pre < insert.length && old[pre] === insert[pre]) pre++
    let post = 0
    while (post < old.length - pre && post < insert.length - pre && old[old.length - 1 - post] === insert[insert.length - 1 - post])
      post++
    from += pre
    to -= post
    insert = insert.slice(pre, insert.length - post)
    if (from === A.length) {
      // Lines added after the last one: "X\n" after the extra newline is
      // "\nX" at the end of the real text.
      from = to = now.length
      insert = '\n' + insert.slice(0, -1)
    } else if (to === A.length) {
      // Lines removed through the end. Both texts end in the extra newline,
      // so what is left before the cut ends in one too (`insert` is empty
      // here: a non-empty one would end in "\n" and the trim would have kept
      // it); removing that one instead keeps the change inside `now`.
      from -= 1
      to = now.length
    }
    if (from < to || insert) changes.push({ from, to, insert })
  }
  return changes
}
