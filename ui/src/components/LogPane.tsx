import { useEffect, useMemo, useRef, useState } from 'react'
import { AGENT_NAMES, api, at as address, type LogEvent, type Session } from '../api'
import Composer from './chat/Composer'
import Markdown from './preview/Markdown'

/** Event kinds that are written down. Each arrives once, with an id, and is
 *  replayed from the log when a tab reconnects. */
const KEPT = [
  'prompt', 'text', 'thinking', 'tool_use', 'tool_result',
  'session', 'compact', 'result', 'rate_limit', 'error', 'turn_end', 'other',
] as const

/** Tokens, the way you would say them: 152531 is "153k", 1871 is "1.9k". */
const tokens = (n: number) =>
  n >= 10000 ? `${Math.round(n / 1000)}k` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n)

/** Where the next word will appear. A character, not an element — see `Live`. */
const CARET = '▌'

/**
 * What the agent writes is Markdown, so it is drawn as Markdown.
 *
 * The same renderer as the preview pane, and for the same reason: it turns
 * the text into React elements rather than into an HTML string, so a `<script>`
 * in something the agent quoted back is shown as the text it is. Galley's page
 * is same-origin with the paper and can write to it, so that is not a nicety.
 */
function Prose({ text }: { text: string }) {
  const drawn = useMemo(() => <Markdown text={text} path="" />, [text])
  return drawn
}

/** A block the agent is still writing. It has no id and is in no log: the
 *  finished version arrives a moment later as an ordinary `text` event, and
 *  replaces it. `index` is which block of the current reply this is, so a
 *  reply that thinks first and then writes shows as two, not one run-on. */
type LiveBlock = { index: number; role: 'text' | 'thinking'; text: string; agent: string | null }

/** One block's address while it is being written. A helper writing at the same
 *  time as the agent starts at index 0 too, so the index alone is not enough. */
const at = (agent: string | null, index: number) => `${agent ?? 'you'}:${index}`

/**
 * A conversation with an agent, and the box to say the next thing.
 *
 * You can write while it works. Claude reads what you send after the step it
 * is on — a command finishing, a file written — and carries on with it in
 * mind; until then the message waits at the bottom of the log, marked as
 * waiting, and moves into place when Claude has read it. Codex cannot be told
 * anything mid-turn, so sending stops its turn first, and the box says so
 * before you send rather than after.
 */
export default function LogPane({
  session,
  onChanged,
  onShowChanges,
}: {
  session: Session
  /** Something here changed the session — it was stopped, told something,
   *  or folded. The rail polls anyway; this saves waiting for it. */
  onChanged?: () => void
  /** Open this chat's changes, from the line a turn leaves when it wrote some. */
  onShowChanges?: () => void
}) {
  const [events, setEvents] = useState<LogEvent[]>([])
  const [live, setLive] = useState<LiveBlock[]>([])
  /** Sent mid-turn and not yet read by the agent, oldest first. */
  const [waiting, setWaiting] = useState<string[]>([])
  const [compacting, setCompacting] = useState(false)
  const [trouble, setTrouble] = useState<string | null>(null)
  const scroller = useRef<HTMLDivElement>(null)
  /** Whether the log is following the agent. True while you are at the
   *  bottom; false the moment you scroll up to read something. */
  const [following, setFollowing] = useState(true)
  /** Something arrived while you were reading further up. */
  const [behind, setBehind] = useState(false)
  const name = AGENT_NAMES[session.provider ?? 'claude']

  useEffect(() => {
    setEvents([])
    setLive([])
    setWaiting([])
    setFollowing(true)
    setBehind(false)
    setTrouble(null)
    const source = new EventSource(address(`/api/sessions/${session.id}/events`))

    // A finished block lands here. It supersedes whatever was being streamed,
    // so the half-written copy goes at the same moment the whole one arrives.
    const keep = (e: Event) => {
      const next = JSON.parse((e as MessageEvent).data)
      // Only the speaker's own half-written text is superseded. A helper
      // finishing a tool call used to wipe the main agent's sentence mid-word,
      // and the rest of it then streamed in as a new block. The end of a turn
      // supersedes everyone's.
      const who = next.payload?.agent ?? null
      setLive((prev) =>
        next.kind === 'turn_end' || next.kind === 'result' || next.kind === 'error'
          ? []
          : prev.filter((b) => (b.agent ?? null) !== who),
      )
      if (next.kind === 'prompt' && next.payload?.while_working) {
        // Read at last: it leaves the waiting line and takes its place in
        // the conversation, where the agent read it.
        setWaiting((prev) => {
          const i = prev.indexOf(next.payload.text)
          return i < 0 ? prev : [...prev.slice(0, i), ...prev.slice(i + 1)]
        })
      }
      if (next.kind === 'turn_end') setWaiting([])
      setEvents((prev) => (prev.some((p) => p.id === next.id) ? prev : [...prev, next]))
    }
    source.onmessage = keep
    // Named events arrive with their kind; the default handler misses those.
    for (const kind of KEPT) source.addEventListener(kind, keep)

    source.addEventListener('delta', (e) => {
      const { index, role, text, agent = null } = JSON.parse((e as MessageEvent).data).payload
      setLive((prev) => {
        const found = prev.findIndex((b) => at(b.agent, b.index) === at(agent, index))
        if (found < 0) return [...prev, { index, role, text, agent }]
        const next = prev.slice()
        next[found] = { ...next[found], text: next[found].text + text }
        return next
      })
    })

    return () => source.close()
  }, [session.id])

  /* What each helper was started as, and each tool call's result, by the id
   * of the call. A call and its result are drawn as one line: two rows for
   * every `ls` made the log a wall of "input" and "tool result". */
  const { helpers, results } = useMemo(() => {
    const helpers = new Map<string, string>()
    const results = new Map<string, LogEvent>()
    for (const e of events) {
      if (e.kind === 'tool_use' && e.payload?.id && e.payload?.input?.subagent_type) {
        helpers.set(e.payload.id, String(e.payload.input.subagent_type))
      }
      if (e.kind === 'tool_result' && e.payload?.id) results.set(e.payload.id, e)
    }
    return { helpers, results }
  }, [events])
  const calls = useMemo(
    () => new Set(events.filter((e) => e.kind === 'tool_use').map((e) => e.payload?.id)),
    [events],
  )

  /* Follow the agent, unless you are reading.
   *
   * Scrolling up is the whole of the gesture: the log stops moving, and a
   * button appears saying there is more below. The jump is instant rather
   * than smooth on purpose: a smooth scroll is still animating when the next
   * fragment arrives, and the handler below would take that for you
   * scrolling away. */
  const toBottom = (behavior: ScrollBehavior = 'auto') => {
    const el = scroller.current
    if (el) el.scrollTo({ top: el.scrollHeight, behavior })
  }

  const written = live.reduce((n, b) => n + b.text.length, 0)
  useEffect(() => {
    if (following) toBottom()
    else if (events.length || written) setBehind(true)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [events.length, written, waiting.length])

  /** At the bottom, near enough. */
  const NEAR = 40
  function watchScroll() {
    const el = scroller.current
    if (!el) return
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= NEAR
    setFollowing(atBottom)
    if (atBottom) setBehind(false)
  }

  function catchUp() {
    setFollowing(true)
    setBehind(false)
    toBottom('smooth')
  }

  async function send(text: string) {
    setTrouble(null)
    try {
      const { how } = await api.message(session.id, text)
      if (how === 'steered') setWaiting((prev) => [...prev, text])
      catchUp()
      onChanged?.()
    } catch (e) {
      setTrouble(String(e))
      throw e
    }
  }

  /* Stop ends the turn: the CLI is shut down, and whatever the agent had
   * already written is committed to its branch, so a half-finished patch is
   * still there to review. */
  async function stop() {
    setTrouble(null)
    try {
      await api.stopSession(session.id)
      onChanged?.()
    } catch (e) {
      setTrouble(String(e))
    }
  }

  /* Folding the conversation so far into a summary. The session carries on
   * from it, and every call after this pays for the summary instead of the
   * whole transcript. */
  const canCompact =
    session.provider !== 'codex' && !session.running && !!session.claude_session_id
  async function compact() {
    setCompacting(true)
    setTrouble(null)
    try {
      await api.compact(session.id)
      onChanged?.()
    } catch (e) {
      setTrouble(String(e))
    } finally {
      setCompacting(false)
    }
  }

  const removed = session.status === 'removed'
  const hint = session.running
    ? session.provider === 'codex'
      ? `${name} cannot read messages mid-turn: sending stops its turn, keeps what it changed, and starts again with your message.`
      : `${name} is working. It reads what you send after its current step.`
    : null

  return (
    <div className="chat">
      <div className="log-scroll grow">
        <div className="log" ref={scroller} onScroll={watchScroll}>
          {events.length === 0 && live.length === 0 && (
            <div className="empty">waiting for {name}…</div>
          )}
          {events.map((e) =>
            e.kind === 'tool_result' && calls.has(e.payload?.id) ? null : (
              <Event
                key={e.id}
                event={e}
                name={name}
                helper={helpers.get(e.payload?.agent)}
                result={e.kind === 'tool_use' ? results.get(e.payload?.id) : undefined}
                onShowChanges={onShowChanges}
              />
            ),
          )}
          {live.map((b) => (
            <Live key={at(b.agent, b.index)} block={b} name={name} helper={helpers.get(b.agent ?? '')} />
          ))}
          {session.running && live.length === 0 && (
            <div className="ev working">{name} is working…</div>
          )}
          {waiting.map((text, i) => (
            <div key={i} className="ev text you waiting">
              <div className="who">you · waiting for {name} to finish its current step</div>
              <p>{text}</p>
            </div>
          ))}
        </div>
        {behind && (
          <button className="tiny catch-up" onClick={catchUp}>
            ↓ more below
          </button>
        )}
      </div>
      {trouble && <div className="notice bad">{trouble}</div>}
      <Composer
        placeholder={removed ? 'This chat was deleted.' : `Message ${name}`}
        disabled={removed}
        onSend={send}
        running={session.running}
        onStop={stop}
        hint={hint}
        before={
          <span className="muted small" title="What the next message pays for again, and what the chat has cost">
            {[
              session.context_tokens != null ? `${tokens(session.context_tokens)} tokens in context` : null,
              session.cost_usd ? `$${session.cost_usd.toFixed(2)}` : null,
            ]
              .filter(Boolean)
              .join(' · ')}
            {canCompact && (
              <button
                className="tiny"
                onClick={compact}
                disabled={compacting}
                title="Fold the conversation so far into a short summary. The chat carries on from it, and every message after costs the summary instead of the whole transcript."
              >
                {compacting ? 'compacting…' : 'compact'}
              </button>
            )}
          </span>
        }
      />
    </div>
  )
}

/** A block as it is being written. Same shape as the finished one, so nothing
 *  jumps when the two swap over — only the caret goes away. */
function Live({ block, name, helper }: { block: LiveBlock; name: string; helper?: string }) {
  const sub = block.agent ? ' sub' : ''
  if (block.role === 'thinking') {
    return (
      <div className={`ev thinking${sub}`}>
        <details open>
          <summary className="who">{helper ? `${helper} · thinking` : 'thinking'}</summary>
          <p>
            {block.text}
            <span className="caret" />
          </p>
        </details>
      </div>
    )
  }
  /* The caret goes into the text rather than beside it. Markdown renders as
   * blocks, so a caret element after one would sit on a line of its own; a
   * character on the end lands where the next word will. */
  return (
    <div className={`ev text assistant${sub}`}>
      <div className="who">{helper ?? name}</div>
      <Prose text={block.text + CARET} />
    </div>
  )
}

/** The one thing worth reading about a tool call without opening it: the
 *  command, the file, the search. */
function gist(input: any): string {
  if (!input || typeof input !== 'object') return ''
  for (const key of ['command', 'file_path', 'path', 'pattern', 'query', 'url', 'description', 'prompt']) {
    const value = input[key]
    if (typeof value === 'string' && value.trim()) return value.trim().split('\n')[0]
  }
  if (Array.isArray(input.changes)) return input.changes.join(', ')
  if (Array.isArray(input.items)) return `${input.items.length} items`
  return ''
}

function Event({
  event,
  name,
  helper,
  result,
  onShowChanges,
}: {
  event: LogEvent
  name: string
  helper?: string
  result?: LogEvent
  onShowChanges?: () => void
}) {
  const p = event.payload ?? {}
  // A block a helper produced sits indented under the agent you asked, so a
  // fanned-out turn reads as one conversation with asides rather than three.
  const sub = p.agent ? ' sub' : ''
  switch (event.kind) {
    case 'prompt':
      return (
        <div className="ev text you">
          <div className="who">{p.while_working ? `you · while ${name} worked` : 'you'}</div>
          <p>{p.text}</p>
        </div>
      )
    case 'text':
      return (
        <div className={`ev text ${p.role === 'user' ? 'you' : 'assistant'}${sub}`}>
          <div className="who">{helper ?? (p.role === 'user' ? 'you' : name)}</div>
          <Prose text={String(p.text ?? '')} />
        </div>
      )
    case 'thinking':
      return (
        <div className={`ev thinking${sub}`}>
          <details>
            <summary className="who">{helper ? `${helper} · thinking` : 'thinking'}</summary>
            <p>{p.text}</p>
          </details>
        </div>
      )
    case 'tool_use': {
      const r = result?.payload
      const failed = !!r?.is_error
      return (
        <div className={`ev tool${sub}${failed ? ' err' : ''}`}>
          <details>
            <summary>
              <span className="tool-name">
                {p.name}
                {p.input?.subagent_type ? ` → ${p.input.subagent_type}` : ''}
              </span>
              <span className="tool-gist">{gist(p.input)}</span>
              {!r && <span className="tool-state">…</span>}
              {failed && <span className="tool-state">failed</span>}
            </summary>
            <pre>{JSON.stringify(p.input, null, 2)}</pre>
            {r && <pre className="tool-out">{String(r.content).slice(0, 4000) || '(no output)'}</pre>}
          </details>
        </div>
      )
    }
    case 'tool_result':
      // Only reached for a result whose call is not in the log.
      return (
        <div className={`ev tool${sub}${p.is_error ? ' err' : ''}`}>
          <details>
            <summary>
              <span className="tool-name">{p.is_error ? 'tool error' : 'tool result'}</span>
            </summary>
            <pre className="tool-out">{String(p.content).slice(0, 4000)}</pre>
          </details>
        </div>
      )
    case 'result': {
      const refused: { tool: string; input: any }[] = p.permission_denials ?? []
      return (
        <>
          {refused.map((d, i) => (
            <div key={i} className="ev err">
              refused before it ran: {d.tool} {gist(d.input)}
            </div>
          ))}
          <div className="ev done">
            done
            {p.duration_ms ? ` · ${(p.duration_ms / 1000).toFixed(0)}s` : ''}
            {p.total_cost_usd ? ` · $${Number(p.total_cost_usd).toFixed(2)}` : ''}
          </div>
        </>
      )
    }
    case 'compact':
      /* The conversation above this line is now a summary. */
      return (
        <div className="ev compact">
          {p.trigger === 'auto' ? 'the context filled up, so it was folded' : 'folded'}
          {p.pre_tokens ? ` from ${tokens(p.pre_tokens)} tokens` : ''}
          {p.post_tokens ? ` into a ${tokens(p.post_tokens)}-token summary` : ' into a summary'}
        </div>
      )
    case 'rate_limit':
      return <RateLimit info={p} />
    case 'error':
      return <div className="ev err">{p.error}</div>
    case 'turn_end': {
      const review = p.committed && onShowChanges && (
        <button className="tiny" onClick={onShowChanges}>
          review its changes
        </button>
      )
      if (p.steered)
        return (
          <div className="ev compact">
            stopped to read your message{p.committed ? '; what it had changed is kept' : ''} {review}
          </div>
        )
      if (p.stopped)
        return (
          <div className="ev compact">
            stopped by you{p.committed ? '; what it had changed is kept' : ', before it changed anything'}{' '}
            {review}
          </div>
        )
      if (p.failed)
        return p.committed ? (
          <div className="ev compact">the turn broke off; what it had changed is kept {review}</div>
        ) : null
      return review ? <div className="ev compact">{review}</div> : null
    }
    default:
      return null
  }
}

/** How much of the subscription window is gone.
 *
 *  Shown only when it is not simply fine, because this is the one failure that
 *  looks like Galley breaking and is not: the agent stops answering, and the
 *  reason is a clock nothing else on the screen shows. */
function RateLimit({ info }: { info: any }) {
  if (!info?.status || info.status === 'allowed') return null
  const share = typeof info.used === 'number' ? ` (${Math.round(info.used * 100)}% used)` : ''
  const back = info.resets_at ? new Date(info.resets_at * 1000).toLocaleTimeString() : null
  const window = String(info.window ?? 'usage').replace(/_/g, ' ')
  return (
    <div className="ev err">
      {info.status === 'rejected'
        ? `Your ${window} limit is reached${share}.`
        : `Approaching your ${window} limit${share}.`}
      {back ? ` It resets at ${back}.` : ''}
    </div>
  )
}
