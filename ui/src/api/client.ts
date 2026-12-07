/** A refusal from the server, with its status, so a caller can tell "this
 *  changed under you" (409) from "this went wrong". */
export class HttpError extends Error {
  constructor(message: string, readonly status: number) {
    super(message)
  }
}

/**
 * Where this Galley is served from: nothing when it has a port to itself,
 * `/p/<name>` when the hub serves it beside others. It is the directory of the
 * page, which is why the hub sends `/p/<name>` on to `/p/<name>/`.
 */
export const BASE = new URL('.', document.baseURI).pathname.replace(/\/$/, '')

/** The address of one of this Galley's routes. Every request, stream, socket
 *  and link goes through here, or it reaches the hub instead of the project. */
export const at = (path: string): string => BASE + path

/** The request never got an answer: the tunnel is down, the VPN dropped, the
 *  laptop has just woken. Not a refusal, and not worth a red box each time
 *  the list is polled; the toolbar says it once until an answer comes. */
export class Unreachable extends Error {
  constructor() {
    super('Galley cannot be reached just now. It will carry on when the connection is back.')
  }
}

type Listener = (reachable: boolean) => void
const listeners = new Set<Listener>()
let reachable = true

function note(now: boolean) {
  if (now === reachable) return
  reachable = now
  listeners.forEach((tell) => tell(now))
}

/** Whether the last request was answered, and a way to hear when that changes. */
export const connection = {
  get reachable() {
    return reachable
  },
  subscribe(listener: Listener): () => void {
    listeners.add(listener)
    return () => listeners.delete(listener)
  },
  note,
}

/** A hub that cannot reach the project, or the machine, answers for it. */
const NOT_THERE = new Set([502, 503, 504])

/** `fetch`, with the connection kept track of. */
export async function reach(input: string, init?: RequestInit): Promise<Response> {
  let res: Response
  try {
    res = await fetch(at(input), init)
  } catch (e) {
    if (init?.signal?.aborted) throw e
    note(false)
    throw new Unreachable()
  }
  if (NOT_THERE.has(res.status)) {
    note(false)
    throw new Unreachable()
  }
  note(true)
  return res
}

/** The one place a request is made and an error is unwrapped. */
export async function json<T>(input: string, init?: RequestInit): Promise<T> {
  const res = await reach(input, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
  })
  if (!res.ok) {
    let detail = res.statusText
    try {
      detail = (await res.json()).detail ?? detail
    } catch {
      /* the body was not JSON; the status line will do */
    }
    throw new HttpError(detail, res.status)
  }
  return res.json() as Promise<T>
}

/** `?a=1&b=2`, skipping anything undefined, null or false. */
export function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const parts = Object.entries(params)
    .filter(([, v]) => v !== undefined && v !== null && v !== false && v !== '')
    .map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`)
  return parts.length ? `?${parts.join('&')}` : ''
}
