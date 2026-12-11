import { type ReactNode, useEffect, useRef } from 'react'

/**
 * A question that needs an answer before anything happens: "delete this?".
 *
 * Instead of `window.confirm`, which cannot say which file or how much work
 * goes with it in anything but one grey paragraph, and which freezes every
 * other tab of the page while it is up. Escape and the backdrop cancel; the
 * safe button has the focus, so Enter cannot delete by accident.
 */
export default function Dialog({
  title,
  children,
  confirm,
  danger,
  onConfirm,
  onCancel,
}: {
  title: string
  children: ReactNode
  confirm: string
  danger?: boolean
  onConfirm: () => void
  onCancel: () => void
}) {
  const cancel = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    cancel.current?.focus()
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onCancel()
    }
    window.addEventListener('keydown', key)
    return () => window.removeEventListener('keydown', key)
  }, [onCancel])

  return (
    <div className="dialog-backdrop" onMouseDown={onCancel}>
      <div
        className="dialog"
        role="alertdialog"
        aria-modal="true"
        aria-label={title}
        onMouseDown={(e) => e.stopPropagation()}
      >
        <h3>{title}</h3>
        <div className="dialog-body">{children}</div>
        <div className="row">
          <span className="grow" />
          <button ref={cancel} className="tiny" onClick={onCancel}>
            cancel
          </button>
          <button className={`primary tiny${danger ? ' danger' : ''}`} onClick={onConfirm}>
            {confirm}
          </button>
        </div>
      </div>
    </div>
  )
}
