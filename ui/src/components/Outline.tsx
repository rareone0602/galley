import { useMemo } from 'react'

/** The sectioning commands, outermost first. */
const LEVELS = ['part', 'chapter', 'section', 'subsection', 'subsubsection', 'paragraph'] as const
type Level = (typeof LEVELS)[number]

type Heading = { level: number; title: string; line: number }

const HEADING = /^\s*\\(part|chapter|section|subsection|subsubsection|paragraph)\*?\s*(?:\[[^\]]*\])?\s*\{(.*)\}/

/** Strip the commonest markup from a heading so the outline reads as words.
 *  The source keeps its LaTeX; this is only what the outline prints. */
function plain(title: string): string {
  return title
    .replace(/\\(?:emph|textbf|textit|texttt|textsc|mathrm)\{([^}]*)\}/g, '$1')
    .replace(/\\label\{[^}]*\}/g, '')
    .replace(/[{}]/g, '')
    .replace(/\s+/g, ' ')
    .trim()
}

/** Every heading in a LaTeX file, with its line. A commented-out heading is
 *  skipped; one split over several lines is read up to its first line. */
export function outline(text: string): Heading[] {
  const found: Heading[] = []
  text.split('\n').forEach((raw, i) => {
    const line = raw.replace(/(^|[^\\])%.*$/, '$1')
    const match = HEADING.exec(line)
    if (!match || !match[1]) return
    found.push({ level: LEVELS.indexOf(match[1] as Level), title: plain(match[2] ?? ''), line: i + 1 })
  })
  return found
}

/**
 * The open file's outline: its headings, indented by depth, each a jump to
 * its line. Read from the text on screen, so it follows typing.
 */
export default function Outline({
  path,
  text,
  onJump,
}: {
  path: string | null
  text: string | null
  onJump: (path: string, line: number) => void
}) {
  const headings = useMemo(() => (text && path?.endsWith('.tex') ? outline(text) : []), [path, text])
  const top = headings.reduce<number>((min, h) => Math.min(min, h.level), LEVELS.length)

  if (!path || !path.endsWith('.tex')) return <p className="empty small">open a .tex file to see its outline.</p>
  if (headings.length === 0) return <p className="empty small">no sections in this file.</p>
  return (
    <nav className="outline" aria-label={`Outline of ${path}`}>
      <ol>
        {headings.map((h) => (
          <li key={`${h.line}`} style={{ paddingLeft: `${(h.level - top) * 14 + 16}px` }}>
            <button className="outline-item" onClick={() => onJump(path, h.line)} title={`Line ${h.line}`}>
              <span className="outline-title">{h.title || '(untitled)'}</span>
              <span className="outline-line">{h.line}</span>
            </button>
          </li>
        ))}
      </ol>
    </nav>
  )
}
