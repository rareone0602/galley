/** A refusal from the server, with its status, so a caller can tell "this
 *  changed under you" (409) from "this went wrong". */
export class HttpError extends Error {
  constructor(message: string, readonly status: number) {
    super(message)
  }
}

/** The one place a request is made and an error is unwrapped. */
export async function json<T>(input: string, init?: RequestInit): Promise<T> {
  const res = await fetch(input, {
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
