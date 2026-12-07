import { type ReactNode, useEffect, useRef, useState } from 'react'

/**
 * Where you write to an agent: a new chat's first message, or the next one.
 *
 * Enter sends and Shift+Enter starts a new line, the way every chat does it.
 * Not while an input method is composing — Enter there picks the characters,
 * and sending half a sentence of Chinese because the IME used the key would
 * be the worst way to learn the rule.
 */
export default function Composer({
  placeholder,
  sendLabel = 'send',
  disabled,
  disabledWhy,
  onSend,
  running = false,
  onStop,
  hint,
  before,
  autoFocus,
}: {
  placeholder: string
  sendLabel?: string
  /** Nothing can be sent right now; `disabledWhy` says why. */
  disabled?: boolean
  disabledWhy?: string | null
  /** Resolves once the message is with the server. Throws to keep the text. */
  onSend: (text: string) => Promise<void>
  /** The agent is working: Stop sits beside Send. */
  running?: boolean
  onStop?: () => Promise<void>
  /** One quiet line under the box: what happens to what you send. */
  hint?: ReactNode
  /** Controls on the left of the buttons, such as which agent to ask. */
  before?: ReactNode
  autoFocus?: boolean
}) {
  const [text, setText] = useState('')
  const [sending, setSending] = useState(false)
  const [stopping, setStopping] = useState(false)
  const box = useRef<HTMLTextAreaElement>(null)

  /* The box grows with what you write, up to a point, so a long instruction
   * can be read back before it goes. */
  useEffect(() => {
    const el = box.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 240)}px`
  }, [text])

  async function send() {
    const said = text.trim()
    if (!said || sending || disabled) return
    setSending(true)
    try {
      await onSend(said)
      setText('')
    } catch {
      /* The caller shows what went wrong; the text stays, to send again. */
    } finally {
      setSending(false)
      box.current?.focus()
    }
  }

  async function stop() {
    if (!onStop) return
    setStopping(true)
    try {
      await onStop()
    } finally {
      setStopping(false)
    }
  }

  return (
    <div className="composer">
      <textarea
        ref={box}
        rows={2}
        value={text}
        autoFocus={autoFocus}
        placeholder={placeholder}
        aria-label={placeholder}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing) return
          e.preventDefault()
          void send()
        }}
      />
      <div className="composer-row">
        {before}
        <span className="grow" />
        {running && onStop && (
          <button
            className="tiny"
            onClick={stop}
            disabled={stopping}
            title="End the turn now. Whatever it has already changed is kept on its copy, to review."
          >
            {stopping ? 'stopping…' : 'stop'}
          </button>
        )}
        <button
          className="primary tiny"
          onClick={send}
          disabled={!text.trim() || sending || disabled}
          title={disabled ? (disabledWhy ?? undefined) : 'Enter to send, Shift+Enter for a new line'}
        >
          {sending ? 'sending…' : sendLabel}
        </button>
      </div>
      {disabled && disabledWhy ? (
        <div className="composer-hint bad">{disabledWhy}</div>
      ) : (
        hint && <div className="composer-hint">{hint}</div>
      )}
    </div>
  )
}
