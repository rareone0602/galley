import { useCallback, useEffect, useRef, useState } from 'react'
import { FitAddon } from '@xterm/addon-fit'
import { Terminal } from '@xterm/xterm'
import '@xterm/xterm/css/xterm.css'
import { api } from '../api'
import { at } from '../api/client'

type Tab = { id: string }

const fresh = (): Tab => ({
  id: `t${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`,
})

/**
 * Your shells, under whatever you are working on.
 *
 * A dock rather than a view of its own, because a terminal is used with
 * something: the figure script you are about to run, the TeX error you are
 * chasing. It sits below the middle column and Ctrl+` puts it away. Every
 * shell runs in the paper's own repository on this machine.
 *
 * The shells belong to the server, not to this pane. Hiding the dock,
 * reloading the page or losing the connection leaves them running, and what
 * they printed meanwhile is shown when the pane attaches again. So the tabs
 * are read from the server when the dock first opens: they are the shells
 * you left, on whichever computer you left them from.
 */
export default function TerminalDock({
  shown,
  onEmpty,
}: {
  shown: boolean
  /** The last shell has ended; the dock has nothing left to show. */
  onEmpty: () => void
}) {
  const [tabs, setTabs] = useState<Tab[] | null>(null)
  const [active, setActive] = useState<string | null>(null)
  /* Drawn once looked at: a tab never opened need not attach, nor be sent
   * a screenful it will not show. */
  const [looked, setLooked] = useState<Set<string>>(new Set())
  const enders = useRef(new Map<string, () => void>())
  const now = useRef({ tabs: [] as Tab[], active })
  now.current = { tabs: tabs ?? [], active }

  const show = useCallback((id: string) => {
    setActive(id)
    setLooked((seen) => (seen.has(id) ? seen : new Set(seen).add(id)))
  }, [])

  const add = useCallback(() => {
    const tab = fresh()
    setTabs((all) => [...(all ?? []), tab])
    show(tab.id)
  }, [show])

  useEffect(() => {
    let gone = false
    api
      .terminals()
      .catch(() => [])
      .then((rows) => {
        if (gone) return
        const left: Tab[] = rows.map((row) => ({ id: row.id }))
        setTabs((all) => [...left, ...(all ?? [])])
        const newest = left[left.length - 1]
        if (newest) {
          setActive((id) => id ?? newest.id)
          setLooked((seen) => new Set(seen).add(newest.id))
        }
      })
    return () => {
      gone = true
    }
  }, [])

  /* Open with nothing in it, the dock starts a shell: that is what opening a
   * terminal means. */
  useEffect(() => {
    if (shown && tabs !== null && tabs.length === 0) add()
  }, [shown, tabs, add])

  const ended = useCallback(
    (id: string) => {
      enders.current.delete(id)
      const left = now.current.tabs.filter((tab) => tab.id !== id)
      setTabs(left)
      const newest = left[left.length - 1]
      if (!newest) {
        // The last shell has gone, and an empty dock is nothing to look at.
        setActive(null)
        onEmpty()
      } else if (now.current.active === id) show(newest.id)
    },
    [onEmpty, show],
  )

  const register = useCallback((id: string, end: () => void) => {
    enders.current.set(id, end)
  }, [])

  return (
    <div className="dock">
      <nav className="tabs dock-tabs shells">
        <span className="view-title">shells</span>
        {(tabs ?? []).map((tab, i) => {
          return (
            <span key={tab.id} className="dock-tab">
              <button
                className={tab.id === active ? 'on' : ''}
                onClick={() => show(tab.id)}
                title={`Shell ${i + 1}, in the paper's repository. It keeps running while the dock is hidden.`}
              >
                {i + 1}
              </button>
              <button
                className="end"
                aria-label={`Close terminal ${i + 1}`}
                title="Close it, and hang up whatever is running in it"
                onClick={() => (enders.current.get(tab.id) ?? (() => ended(tab.id)))()}
              >
                ×
              </button>
            </span>
          )
        })}
        <button onClick={add} title="Another shell in the repository">
          +
        </button>
      </nav>
      <div className="dock-body">
        {(tabs ?? [])
          .filter((tab) => looked.has(tab.id))
          .map((tab) => (
            <TerminalView
              key={tab.id}
              id={tab.id}
              hidden={!shown || tab.id !== active}
              onEnded={ended}
              register={register}
            />
          ))}
      </div>
    </div>
  )
}

/**
 * One shell. Keys leave as binary frames and output arrives as binary frames,
 * each as it happens; nothing is batched, because what you are waiting for is
 * the echo of the key you just pressed.
 *
 * A socket that closes without the server saying the shell ended is a
 * connection that dropped, and is opened again; the server then sends what
 * the shell printed in between.
 */
function TerminalView({
  id,
  hidden,
  onEnded,
  register,
}: {
  id: string
  hidden: boolean
  onEnded: (id: string) => void
  register: (id: string, end: () => void) => void
}) {
  const host = useRef<HTMLDivElement>(null)
  const refit = useRef<() => void>(() => {})
  /* Read when they are called: the emulator is built once for the life of
   * the tab, and must not be rebuilt because a parent drew itself again. */
  const told = useRef({ onEnded, register })
  told.current = { onEnded, register }

  useEffect(() => {
    const el = host.current
    if (!el) return
    const { onEnded, register } = {
      onEnded: (which: string) => told.current.onEnded(which),
      register: (which: string, end: () => void) => told.current.register(which, end),
    }
    const css = getComputedStyle(document.documentElement)
    const colour = (name: string, fallback: string) => css.getPropertyValue(name).trim() || fallback
    // The sixteen colours a shell prompt and `ls` use, read from the
    // stylesheet's `--ansi-*` tokens, which are the kit's inks. The emulator's
    // own are chosen for a black screen and wash out on paper; these follow
    // the sheet, light or dark.
    const ansi = (name: string) => css.getPropertyValue(`--ansi-${name}`).trim()
    const inks = Object.fromEntries(
      (
        [
          ['black', 'black'], ['red', 'red'], ['green', 'green'], ['yellow', 'yellow'],
          ['blue', 'blue'], ['magenta', 'magenta'], ['cyan', 'cyan'], ['white', 'white'],
          ['brightBlack', 'bright-black'], ['brightRed', 'red'], ['brightGreen', 'green'],
          ['brightYellow', 'yellow'], ['brightBlue', 'blue'], ['brightMagenta', 'magenta'],
          ['brightCyan', 'cyan'], ['brightWhite', 'bright-white'],
        ] as const
      )
        .map(([key, token]) => [key, ansi(token)] as const)
        .filter(([, value]) => value !== ''),
    )
    const term = new Terminal({
      fontFamily: colour('--mono', 'ui-monospace, Menlo, Consolas, monospace'),
      fontSize: 13,
      cursorBlink: true,
      scrollback: 10000,
      // A real terminal's Alt, so readline's word motions work on a Mac.
      macOptionIsMeta: true,
      theme: {
        background: colour('--paper', '#fbf9f3'),
        foreground: colour('--ink', '#3d3c39'),
        cursor: colour('--ink', '#3d3c39'),
        selectionBackground: colour('--selection', 'rgba(61,60,57,.16)'),
        ...inks,
      },
    })
    const fit = new FitAddon()
    term.loadAddon(fit)
    term.open(el)

    /* Copy and paste as a browser does them. Ctrl+C with something selected
     * copies it, and with nothing selected is the interrupt it always was;
     * Ctrl+V is left to the browser, whose paste the emulator hears. */
    term.attachCustomKeyEventHandler((e) => {
      if (e.type !== 'keydown' || !(e.ctrlKey || e.metaKey) || e.altKey) return true
      const key = e.key.toLowerCase()
      if (key === 'c' && (term.hasSelection() || e.shiftKey)) {
        if (term.hasSelection()) void navigator.clipboard?.writeText(term.getSelection())
        term.clearSelection()
        e.preventDefault()
        return false
      }
      if (key === 'v') return false
      // The workbench's own: put the dock away.
      if (key === '`') return false
      return true
    })

    const encoder = new TextEncoder()
    let socket: WebSocket | null = null
    let gone = false
    let over = false
    let wait = 500
    let warned = false
    let retry = 0

    const reconnect = (attached: boolean) => {
      if (gone) return
      if (over) return onEnded(id)
      if (attached) term.write('\r\n\x1b[2m[connection lost; the shell is still running. reconnecting…]\x1b[0m\r\n')
      else if (!warned) term.write('\x1b[2m[no shell could be opened here yet. trying again…]\x1b[0m\r\n')
      warned = true
      retry = window.setTimeout(connect, wait)
      wait = Math.min(wait * 2, 8000)
    }

    const connect = async () => {
      let ticket: string
      try {
        ticket = await api.terminalTicket()
      } catch {
        return reconnect(false)
      }
      if (gone) return
      if (el.clientWidth > 0 && el.clientHeight > 0) fit.fit()
      const scheme = location.protocol === 'https:' ? 'wss://' : 'ws://'
      const query = `id=${encodeURIComponent(id)}&cols=${term.cols}&rows=${term.rows}`
      const ws = new WebSocket(`${scheme}${location.host}${at('/api/terminal')}?${query}`, ticket)
      ws.binaryType = 'arraybuffer'
      let attached = false
      ws.onopen = () => {
        attached = true
        warned = false
        wait = 500
        // What follows is everything the shell has on its screen, sent
        // again from the start.
        term.reset()
      }
      ws.onmessage = (e) => {
        if (typeof e.data !== 'string') return term.write(new Uint8Array(e.data as ArrayBuffer))
        try {
          over = over || JSON.parse(e.data).ended === true
        } catch {
          /* not a message about the terminal */
        }
      }
      ws.onclose = () => {
        if (gone || socket !== ws) return
        socket = null
        reconnect(attached)
      }
      socket = ws
    }

    const send = (data: string | Uint8Array) => {
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(typeof data === 'string' ? encoder.encode(data) : data)
      }
    }
    term.onData(send)
    term.onBinary((data) => send(Uint8Array.from(data, (c) => c.charCodeAt(0))))
    term.onResize(({ cols, rows }) => {
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ resize: [cols, rows] }))
      }
    })
    register(id, () => {
      if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ end: true }))
      else onEnded(id)
    })

    // The pane has no size while hidden, and fitting to nothing would tell
    // the shell it is one column wide.
    refit.current = () => {
      if (el.clientWidth > 0 && el.clientHeight > 0) fit.fit()
    }
    const watcher = new ResizeObserver(() => refit.current())
    watcher.observe(el)

    void connect()
    return () => {
      gone = true
      window.clearTimeout(retry)
      watcher.disconnect()
      // Closing the socket only stops watching; the shell runs on.
      socket?.close()
      term.dispose()
    }
  }, [id])

  useEffect(() => {
    if (hidden) return
    refit.current()
    host.current?.querySelector('textarea')?.focus()
  }, [hidden])

  // The emulator measures the element it is opened in, so the margin around
  // it belongs to a wrapper: padding on its own element is drawn as a band.
  return (
    <div className="shell-pane" hidden={hidden}>
      <div ref={host} className="terminal-screen" />
    </div>
  )
}
