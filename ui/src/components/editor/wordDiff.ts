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
  const same = (x: string, y: string) => x.trim() === y.trim()
  const table: number[][] = Array.from({ length: a.length + 1 }, () => new Array(b.length + 1).fill(0))
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      table[i][j] = same(a[i], b[j]) ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1])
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
    if (same(a[i], b[j])) {
      // The new text's own spacing: it is what will be on the page.
      push('same', b[j])
      i++
      j++
    } else if (table[i + 1][j] >= table[i][j + 1]) push('gone', a[i++])
    else push('new', b[j++])
  }
  while (i < a.length) push('gone', a[i++])
  while (j < b.length) push('new', b[j++])
  return out
}
