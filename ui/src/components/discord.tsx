import { createContext, useContext, useEffect, useRef, useState } from 'react'

/**
 * What every pane needs to name a place in the paper for someone else: the
 * repository's short name. Provided once by `App`.
 */
export const RepoContext = createContext<string>('paper')

export function useRepo(): string {
  return useContext(RepoContext)
}

/** A revision-qualified address for a passage, the form Discord threads use:
 *  `paper://<repo>/<path>#L<start>-L<end>@<rev>`. A one-line span is still
 *  written as a range, so every anchor parses the same way. */
export function paperAnchor(repo: string, path: string, lineStart: number, lineEnd: number, rev: string): string {
  const start = Math.max(1, Math.floor(lineStart))
  const end = Math.max(start, Math.floor(lineEnd))
  return `paper://${repo}/${path}#L${start}-L${end}@${rev}`
}

/** The text a "take to Discord" copies: the anchor, then one line saying
 *  what the problem is. Newlines inside the summary are flattened, so the
 *  paste is always exactly two lines. */
export function discordText(anchor: string, summary: string): string {
  const line = summary.replace(/\s+/g, ' ').trim()
  return line ? `${anchor}\n${line}` : anchor
}

type CopyState = 'idle' | 'copied' | 'manual'

/**
 * "take to discord": copies a revision-pinned anchor and a one-line summary
 * for pasting into a Discord thread.
 *
 * The clipboard API exists only on a secure origin, and Galley is often
 * reached over plain HTTP through a tunnel. When the copy cannot be made, the
 * text is shown selected in a read-only field so it can be copied by hand;
 * the button never claims a copy it did not make.
 */
export function TakeToDiscord({
  anchor,
  summary,
  hint,
  className = 'tiny',
}: {
  anchor: string
  summary: string
  /** The key that presses this button where one does, shown beside it. */
  hint?: string
  className?: string
}) {
  const [state, setState] = useState<CopyState>('idle')
  const field = useRef<HTMLTextAreaElement>(null)
  const text = discordText(anchor, summary)

  useEffect(() => {
    if (state !== 'copied') return
    const timer = window.setTimeout(() => setState('idle'), 1800)
    return () => window.clearTimeout(timer)
  }, [state])

  useEffect(() => {
    if (state === 'manual') field.current?.select()
  }, [state])

  async function copy() {
    try {
      if (!navigator.clipboard) throw new Error('no clipboard on this origin')
      await navigator.clipboard.writeText(text)
      setState('copied')
    } catch {
      setState('manual')
    }
  }

  if (state === 'manual') {
    return (
      <span className="discord-manual">
        <textarea
          ref={field}
          readOnly
          rows={2}
          value={text}
          aria-label="Review link to copy by hand"
          onKeyDown={(e) => {
            if (e.key === 'Escape') setState('idle')
          }}
        />
        <button className="tiny" onClick={() => setState('idle')}>
          done
        </button>
      </span>
    )
  }

  return (
    <button
      className={`${className} take-discord`}
      onClick={() => void copy()}
      title={`Copy a review link for Discord:\n${text}`}
    >
      {state === 'copied' ? 'copied' : 'take to discord'}
      {hint && <kbd>{hint}</kbd>}
    </button>
  )
}
