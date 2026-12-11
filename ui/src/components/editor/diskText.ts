import type { ChangeSpec } from '@codemirror/state'

/* The editor and the disk do not spell a line break the same way.
 *
 * CodeMirror keeps every line break as "\n", whatever the file had; a file on
 * disk may have "\r\n", a lone "\r", or a mix of the three. Every comparison
 * and every diff between the two is made on the editor's spelling, and a write
 * puts each line's own break back, so a one-character edit changes one
 * character on disk and opening a file is not a change. `FileBuffer.saved`
 * keeps the raw disk text: it is what the write guard's fingerprint is taken
 * of, and where each line's break is read back from.
 */

export type LineBreak = '\n' | '\r\n' | '\r'

/** Text as the editor holds it: every line break a "\n". */
export function asEditorText(text: string): string {
  return text.includes('\r') ? text.replace(/\r\n?/g, '\n') : text
}

/** Whether editor text and disk text say the same thing. */
export function sameText(editor: string, disk: string): boolean {
  return editor === asEditorText(disk)
}

/** Each line break in disk text, in order. The same split as `asEditorText`
 *  and CodeMirror's own: "\r\n" is one break, "\r\r\n" two. */
function breaksOf(disk: string): LineBreak[] {
  return (disk.match(/\r\n|\r|\n/g) ?? []) as LineBreak[]
}

/** The break a file uses most, the first one in it on a tie; "\n" for a
 *  file of one line. A line with no old break to keep is given this one. */
function commonBreak(breaks: LineBreak[]): LineBreak {
  const counts = new Map<LineBreak, number>()
  for (const br of breaks) counts.set(br, (counts.get(br) ?? 0) + 1)
  let best: LineBreak = '\n'
  let most = 0
  for (const [br, n] of counts) {
    if (n > most) {
      best = br
      most = n
    }
  }
  return best
}

/**
 * Editor text spelled for the file whose raw text is `saved`.
 *
 * Every line keeps the break it ends with on disk, so in a CR-only or a mixed
 * LF/CRLF file a one-character edit writes one character, not every break in
 * the file respelled. Which editor line was which disk line comes from a line
 * diff of the two. A line that was rewritten keeps the break of the line it
 * replaced; a line that is new takes the break of the line it follows (the
 * one Enter was pressed at the end of), or at the top of the file of the line
 * after it.
 */
export function asDiskText(text: string, saved: string): string {
  const breaks = breaksOf(saved)
  const common = commonBreak(breaks)
  if (breaks.every((br) => br === common)) return common === '\n' ? text : text.replace(/\n/g, common)
  /* As in `diskChanges`, both sides get one more "\n" so every line ends in
   * one; line i of the saved text then ends in `breaks[i]`, and the extra
   * line at the end in none. That extra newline is never written. */
  const a = lines(asEditorText(saved) + '\n')
  const b = lines(text + '\n')
  const breakOf = (i: number): LineBreak => breaks[i] ?? common
  const out: string[] = []
  let last: LineBreak | null = null
  const put = (j: number, br: LineBreak) => {
    const line = (b[j] ?? '').slice(0, -1)
    out.push(line)
    if (j === b.length - 1) return
    // A "\r" then a "\n" would read back as one "\r\n", a line lost. Lines
    // brought together by an edit can meet that way (a disk file cannot): an
    // empty line after a CR line ends in a CR too.
    last = line === '' && br === '\n' && last === '\r' ? '\r' : br
    out.push(last)
  }
  let i = 0
  let j = 0
  for (const h of [...lineHunks(a, b), { a0: a.length, a1: a.length, b0: b.length, b1: b.length }]) {
    // Between hunks the lines match one for one.
    while (j < h.b0) put(j++, breakOf(i++))
    for (let k = 0; k < h.b1 - h.b0; k++) {
      const old = h.a1 > h.a0 ? Math.min(h.a0 + k, h.a1 - 1) : h.a0 > 0 ? h.a0 - 1 : h.a0
      put(h.b0 + k, breakOf(old))
    }
    i = h.a1
    j = h.b1
  }
  return out.join('')
}

/** Lines with their own "\n" kept on, so they join back to the text. */
function lines(text: string): string[] {
  return text === '' ? [] : text.split(/(?<=\n)/)
}

/** The edit distance, in lines (or, inside a changed stretch, in words), past
 *  which Myers' search stops and replaces that stretch as one hunk. Each step
 *  costs O(lines), so this bounds the work on a long paper; past it the text
 *  is still exactly right, but a selection inside the rewritten stretch
 *  collapses. */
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

/** Scripts written with no space between words. */
const UNSPACED = '\\p{sc=Han}\\p{sc=Hiragana}\\p{sc=Katakana}'

/* The pieces the word-level diff compares, so a part of a word the edit left
 * alone is a piece of its own and stays put: "pre_temperature_raw" is "pre",
 * "_", "temperature", "_", "raw". By code point, so no piece is half a
 * character; a line break is a piece of its own. */
const TOKEN = new RegExp(
  [
    `[${UNSPACED}]`, // one Han or kana character
    '\\p{Lu}?[\\p{Ll}\\p{M}]+', // "pre", "Temperature": cut at a camelCase hump
    '\\p{Lu}+(?![\\p{Ll}\\p{M}])', // "HTTP" in "HTTPHeader"
    `(?:(?![${UNSPACED}])[\\p{L}\\p{M}])+`, // letters of other scripts
    '\\p{N}+', // digits, apart from the letters around them
    '[^\\S\\n]+', // a run of space other than a line break
    '[^]', // anything else, "_" included, one at a time
  ].join('|'),
  'gu',
)

function tokens(text: string): string[] {
  return text.match(TOKEN) ?? []
}

/** Where each token starts, and one past the end. */
function offsets(toks: string[]): number[] {
  const at = [0]
  for (const t of toks) at.push((at[at.length - 1] ?? 0) + t.length)
  return at
}

type Change = { from: number; to: number; insert: string }

const isHigh = (code: number) => code >= 0xd800 && code <= 0xdbff
const isLow = (code: number) => code >= 0xdc00 && code <= 0xdfff

/** `old`, at `from`, becoming `insert`, less what both start and end with,
 *  never cutting a surrogate pair in two. Null when they are the same. */
function trimmed(old: string, insert: string, from: number): Change | null {
  const most = Math.min(old.length, insert.length)
  let pre = 0
  while (pre < most && old[pre] === insert[pre]) pre++
  if (pre > 0 && isHigh(old.charCodeAt(pre - 1))) pre--
  let post = 0
  while (post < most - pre && old[old.length - 1 - post] === insert[insert.length - 1 - post]) post++
  if (post > 0 && isLow(old.charCodeAt(old.length - post))) post--
  if (pre + post === old.length && pre + post === insert.length) return null
  return { from: from + pre, to: from + old.length - post, insert: insert.slice(pre, insert.length - post) }
}

/** Past this many cells (characters of one side times the other) a changed
 *  run is not searched for a shared middle, only trimmed at its ends: words
 *  are short, and the search is quadratic. As in `wordDiff`. */
const MAX_CELLS = 400_000

/** Whether a stretch two rewritten words share is the same word part and not
 *  a letter or two in common by chance: three letters ("the", the
 *  "temperature" in "\oldtemperatureavg"), or four characters of anything.
 *  "it" and "them" share a "t", which is not kept. */
function worthKeeping(shared: string[]): boolean {
  return shared.length >= 4 || (shared.length >= 3 && shared.every((ch) => /\p{L}/u.test(ch)))
}

/** The longest stretch `old` and `insert` share, as UTF-16 offsets into each
 *  and its length, if `worthKeeping`; by code point, so never half a pair. */
function sharedMiddle(old: string, insert: string): { i: number; j: number; length: number } | null {
  const a = Array.from(old)
  const b = Array.from(insert)
  if (a.length === 0 || b.length === 0 || a.length * b.length > MAX_CELLS) return null
  // Longest common substring, one row of the table at a time.
  const row = new Int32Array(b.length + 1)
  let best = 0
  let endA = 0
  let endB = 0
  for (let x = 1; x <= a.length; x++) {
    let diagonal = 0
    for (let y = 1; y <= b.length; y++) {
      const above = row[y] ?? 0
      const run = a[x - 1] === b[y - 1] ? diagonal + 1 : 0
      row[y] = run
      diagonal = above
      if (run > best) {
        best = run
        endA = x
        endB = y
      }
    }
  }
  if (!worthKeeping(a.slice(endA - best, endA))) return null
  const sa = offsets(a)
  const sb = offsets(b)
  const i = sa[endA - best] ?? 0
  return { i, j: sb[endB - best] ?? 0, length: (sa[endA] ?? 0) - i }
}

/** A changed run, `old` at `from` becoming `insert`, kept around the longest
 *  stretch the two share when it is `worthKeeping`, and the same again on
 *  each side of it; what is left is trimmed at its ends. So "temperature"
 *  stays put when "\oldtemperatureavg" becomes "\newtemperaturemax", one
 *  token each with no boundary to cut at. */
function aroundShared(old: string, insert: string, from: number, out: Change[]): void {
  const shared = sharedMiddle(old, insert)
  if (!shared) {
    const change = trimmed(old, insert, from)
    if (change) out.push(change)
    return
  }
  const { i, j, length } = shared
  aroundShared(old.slice(0, i), insert.slice(0, j), from, out)
  aroundShared(old.slice(i + length), insert.slice(j + length), from + i + length, out)
}

/** The changes inside one changed stretch of lines, `old` at `from` becoming
 *  `insert`: a diff of words and parts of words (TOKEN), then each changed
 *  run kept around what its two sides share (`aroundShared`) and trimmed to
 *  the characters that differ. What the edit left alone is not replaced,
 *  even on a line, in an identifier or in a word it changed on both sides.
 *  Past MAX_EDITS word edits the stretch is one run. */
function refine(old: string, insert: string, from: number, out: Change[]): void {
  const a = tokens(old)
  const b = tokens(insert)
  const matches = (a.length > 0 && b.length > 0 ? myers(a, 0, a.length, b, 0, b.length) : null) ?? []
  const sa = offsets(a)
  const sb = offsets(b)
  let i = 0
  let j = 0
  for (const [mi, mj] of [...matches, [a.length, b.length] as Match]) {
    if (mi > i || mj > j) {
      const oldFrom = sa[i] ?? 0
      aroundShared(old.slice(oldFrom, sa[mi]), insert.slice(sb[j], sb[mj]), from + oldFrom, out)
    }
    i = mi + 1
    j = mj + 1
  }
}

/**
 * The changes that turn the editor's text into what is on disk, as several
 * small ones rather than one: a line-level diff, then a word-level diff inside
 * each changed stretch of lines, each changed run then kept around what its
 * two sides share and trimmed to the characters that differ. Dispatched
 * together in one transaction, they move a selection or cursor that sits
 * between them onto the same words, which one splice from the first
 * difference to the last does not, on one line or across many.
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
  const starts = offsets(a)
  const found: Change[] = []
  for (const h of lineHunks(a, b)) {
    const from = starts[h.a0] ?? 0
    refine(A.slice(from, starts[h.a1] ?? A.length), b.slice(h.b0, h.b1).join(''), from, found)
  }
  const changes: ChangeSpec[] = []
  for (const change of found) {
    let { from, to, insert } = change
    if (from === A.length) {
      // Added after the extra newline, so ending in "\n" as B does: "X\n"
      // there is "\nX" at the end of the real text.
      from = to = now.length
      insert = '\n' + insert.slice(0, -1)
    } else if (to === A.length) {
      // Removed through the end. Both texts end in the extra newline, so
      // `insert` is empty (a non-empty one would end in "\n" and the trim
      // would have kept it) and what is left before the cut ends in a newline
      // no other change touches; removing that one instead keeps the change
      // inside `now`.
      from -= 1
      to = now.length
    }
    changes.push({ from, to, insert })
  }
  return changes
}
