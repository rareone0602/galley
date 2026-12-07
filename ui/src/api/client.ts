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

/** The one place a request is made and an error is unwrapped. */
export async function json<T>(input: string, init?: RequestInit): Promise<T> {
  const res = await fetch(at(input), {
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
