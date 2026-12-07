import { useEffect, useRef } from 'react'
import { FitAddon } from '@xterm/addon-fit'
import { Terminal } from '@xterm/xterm'
import '@xterm/xterm/css/xterm.css'
import { at } from '../api/client'

/**
 * Your shell, in the repository, on the machine Galley runs on.
 *
 * The pane stays mounted once opened and is only hidden when you look at
 * something else: unmounting it would close the socket, and closing the
 * socket hangs up whatever was running. So a build keeps going while you read
 * a file, as it would in a terminal window you had merely covered.
 *
 * Keys leave as binary frames and output arrives as binary frames, each as it
 * happens; nothing is batched, because what you are waiting for is the echo
 * of the key you just pressed.
 */
export default function TerminalPane({ hidden }: { hidden: boolean }) {
  const host = useRef<HTMLDivElement>(null)
  const refit = useRef<() => void>(() => {})

  useEffect(() => {
    const el = host.current
    if (!el) return
    const css = getComputedStyle(document.documentElement)
    const colour = (name: string, fallback: string) => css.getPropertyValue(name).trim() || fallback
    // The sixteen colours a shell prompt and `ls` use. The emulator's own are
    // chosen for a black screen and wash out on paper, so a light page gets
    // darker ones; a dark page keeps the defaults.
    const onPaper = !window.matchMedia('(prefers-color-scheme: dark)').matches
    const inks = onPaper
      ? {
          black: '#3d3c39', red: '#b3261e', green: '#2e7d32', yellow: '#8a6d00',
          blue: '#1f5fbf', magenta: '#8e3a9d', cyan: '#0f7b7b', white: '#6b6a66',
          brightBlack: '#6b6a66', brightRed: '#c62828', brightGreen: '#1b6e20', brightYellow: '#7a5d00',
          brightBlue: '#174ea6', brightMagenta: '#7b1fa2', brightCyan: '#00695c', brightWhite: '#3d3c39',
        }
      : {}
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

    const encoder = new TextEncoder()
    let socket: WebSocket | null = null
    let gone = false

    const connect = () => {
      fit.fit()
      const scheme = location.protocol === 'https:' ? 'wss://' : 'ws://'
      const ws = new WebSocket(
        `${scheme}${location.host}${at('/api/terminal')}?cols=${term.cols}&rows=${term.rows}`,
      )
      ws.binaryType = 'arraybuffer'
      ws.onmessage = (e) => term.write(new Uint8Array(e.data as ArrayBuffer))
      ws.onclose = () => {
        if (gone || socket !== ws) return
        socket = null
        term.write('\r\n\x1b[2m[the shell has ended. press Enter for a new one]\x1b[0m\r\n')
      }
      socket = ws
    }

    const send = (data: string | Uint8Array) => {
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(typeof data === 'string' ? encoder.encode(data) : data)
      } else if (!socket && data === '\r') {
        connect()
      }
    }
    term.onData(send)
    term.onBinary((data) => send(Uint8Array.from(data, (c) => c.charCodeAt(0))))
    term.onResize(({ cols, rows }) => {
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ resize: [cols, rows] }))
      }
    })

    // The pane has no size while hidden, and fitting to nothing would tell
    // the shell it is one column wide.
    refit.current = () => {
      if (el.clientWidth > 0 && el.clientHeight > 0) fit.fit()
    }
    const watcher = new ResizeObserver(() => refit.current())
    watcher.observe(el)

    connect()
    term.focus()
    return () => {
      gone = true
      watcher.disconnect()
      socket?.close()
      term.dispose()
    }
  }, [])

  useEffect(() => {
    if (hidden) return
    refit.current()
    host.current?.querySelector('textarea')?.focus()
  }, [hidden])

  // The emulator measures the element it is opened in, so the margin around
  // it belongs to a wrapper: padding on its own element is drawn as a band.
  return (
    <div className="terminal" hidden={hidden}>
      <div ref={host} className="terminal-screen" />
    </div>
  )
}
