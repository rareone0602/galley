/** What changed between two versions of a passage, a word at a time. */
export type Piece = { kind: 'same' | 'gone' | 'new'; text: string }

/** Words, each with the space or line break that follows it, so the pieces
 *  put back together are the text exactly. */
function words(text: string): string[] {
  return text.match(/\S+\s*|\s+/g) ?? []
}

/**
 * The longest run of words the two share, and what is left over on each side.
 *
 * A suggestion is read for what it changed, and a reworded sentence shown
 * whole asks you to find that by eye. Passages are a paragraph or two, so the
 * quadratic table is a few thousand cells; a passage long enough for that to
 * matter is shown as old and new instead.
 *
 * The table is one flat typed array indexed by `i * width + j`, which keeps
 * every read in range by construction rather than by assertion.
 */
export function wordDiff(before: string, after: string): Piece[] {
  const a = words(before)
  const b = words(after)
  if (a.length * b.length > 400_000) {
    return [
      { kind: 'gone', text: before },
      { kind: 'new', text: after },
    ]
  }
  const width = b.length + 1
  const table = new Uint32Array((a.length + 1) * width)
  const cell = (i: number, j: number): number => table[i * width + j] ?? 0
  const wordA = (i: number): string => a[i] ?? ''
  const wordB = (j: number): string => b[j] ?? ''
  const same = (i: number, j: number) => wordA(i).trim() === wordB(j).trim()

  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      table[i * width + j] = same(i, j) ? cell(i + 1, j + 1) + 1 : Math.max(cell(i + 1, j), cell(i, j + 1))
    }
  }

  const out: Piece[] = []
  const push = (kind: Piece['kind'], text: string) => {
    const last = out[out.length - 1]
    if (last && last.kind === kind) last.text += text
    else out.push({ kind, text })
  }
  let i = 0
  let j = 0
  while (i < a.length && j < b.length) {
    if (same(i, j)) {
      // The new text's own spacing: it is what will be on the page.
      push('same', wordB(j))
      i++
      j++
    } else if (cell(i + 1, j) >= cell(i, j + 1)) push('gone', wordA(i++))
    else push('new', wordB(j++))
  }
  while (i < a.length) push('gone', wordA(i++))
  while (j < b.length) push('new', wordB(j++))
  return out
}
