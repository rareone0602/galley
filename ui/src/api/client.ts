import type { paths } from './schema'

/** A refusal from the server, with its status, so a caller can tell "this
 *  changed under you" (409) from "this went wrong". */
export class HttpError extends Error {
  /** The parsed JSON body of the refusal, or null when it was not JSON. A
   *  409 carries the state the request was refused against, which the caller
   *  needs in order to say what moved. */
  readonly body: unknown
  constructor(message: string, readonly status: number, body: unknown = null) {
    super(message)
    this.body = body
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

const CSRF_HEADER = 'X-Galley-CSRF'
let sessionToken: Promise<string> | undefined
let resolvedCsrfToken: string | null = null

/** Synchronous access to the most recently fetched session token for page-exit keepalive flushes. */
export function peekCsrfToken(): string | null {
  return resolvedCsrfToken
}

/** Share the first session request between concurrent saves and uploads. */
function csrfToken(): Promise<string> {
  sessionToken ??= reach('/api/csrf', { cache: 'no-store' })
    .then(async (response) => {
      if (!response.ok) throw new HttpError(response.statusText, response.status)
      const { token } = (await response.json()) as { token: string }
      if (!token) throw new Error('Missing Galley session token')
      resolvedCsrfToken = token
      return token
    })
    .catch((error: unknown) => {
      sessionToken = undefined
      resolvedCsrfToken = null
      throw error
    })
  return sessionToken
}

/** `fetch`, with the connection kept track of. */
export async function reach(input: string, init?: RequestInit): Promise<Response> {
  const mutation = !['GET', 'HEAD', 'OPTIONS'].includes((init?.method ?? 'GET').toUpperCase())
  const token = mutation ? await csrfToken() : null
  const send = (value: string | null) => {
    if (!value) return fetch(at(input), init)
    const headers = new Headers(init?.headers)
    headers.set(CSRF_HEADER, value)
    return fetch(at(input), { ...init, headers, mode: 'same-origin' })
  }
  let res: Response
  try {
    res = await send(token)
    // Only replay an explicit middleware refusal, before the handler ran.
    if (token && res.status === 403 && res.headers.get(CSRF_HEADER) === 'required') {
      if ((await sessionToken) === token) sessionToken = undefined
      res = await send(await csrfToken())
    }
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
    let body: unknown = null
    try {
      body = await res.json()
    } catch {
      /* the body was not JSON; the status line will do */
    }
    throw new HttpError(detailOf(body) ?? res.statusText, res.status, body)
  }
  return res.json() as Promise<T>
}

/** FastAPI's `detail`, when it is a sentence. A structured detail (a 422's
 *  list, a 409's model) is left to the caller, which reads `HttpError.body`. */
function detailOf(body: unknown): string | null {
  if (typeof body !== 'object' || body === null || !('detail' in body)) return null
  const detail = (body as { detail: unknown }).detail
  if (typeof detail === 'string') return detail
  if (typeof detail === 'object' && detail !== null && 'detail' in detail) {
    const inner = (detail as { detail: unknown }).detail
    if (typeof inner === 'string') return inner
  }
  return null
}

// -- typed routes, read off the OpenAPI schema --------------------------------

type HttpMethod = 'get' | 'post' | 'put' | 'delete'

/** The paths in `schema.ts` that define an operation for `M`. */
export type PathsWith<M extends HttpMethod> = {
  [P in keyof paths]: paths[P] extends { [K in M]: object } ? P : never
}[keyof paths]

type OperationOf<P extends keyof paths, M extends HttpMethod> = paths[P] extends { [K in M]: infer O } ? O : never

/** The JSON body an operation takes. */
export type RequestBodyOf<P extends keyof paths, M extends HttpMethod> =
  OperationOf<P, M> extends { requestBody?: infer RB }
    ? [NonNullable<RB>] extends [never]
      ? never
      : NonNullable<RB> extends { content: { 'application/json': infer B } }
        ? B
        : never
    : never

/** The JSON an operation answers with on success. */
export type ResponseOf<P extends keyof paths, M extends HttpMethod> =
  OperationOf<P, M> extends { responses: { 200: { content: { 'application/json': infer R } } } } ? R : never

/** The query parameters an operation declares, or `never` when it takes none. */
export type QueryOf<P extends keyof paths, M extends HttpMethod> =
  OperationOf<P, M> extends { parameters: { query?: infer Q } } ? Q : never

/** GET a schema route. The path is checked against `schema.ts`, and so are
 *  its query parameters and the shape of the answer. */
export function getRoute<P extends PathsWith<'get'>>(
  path: P,
  query?: QueryOf<P, 'get'>,
  init?: RequestInit,
): Promise<ResponseOf<P, 'get'>> {
  const search = query ? qs(query as Record<string, string | number | boolean | null | undefined>) : ''
  return json<ResponseOf<P, 'get'>>(path + search, init)
}

/** The body argument a POST takes: none, an optional one, or a required one,
 *  exactly as the operation declares its request body. */
type BodyArgs<P extends keyof paths> = [RequestBodyOf<P, 'post'>] extends [never]
  ? []
  : OperationOf<P, 'post'> extends { requestBody: object }
    ? [body: RequestBodyOf<P, 'post'>]
    : [body?: RequestBodyOf<P, 'post'>]

/** POST to a schema route. A route that declares a body requires one of
 *  exactly that shape, an optional body may be left out, and a route that
 *  declares none takes none. */
export function postRoute<P extends PathsWith<'post'>>(
  path: P,
  ...body: BodyArgs<P>
): Promise<ResponseOf<P, 'post'>> {
  const [payload] = body
  return json<ResponseOf<P, 'post'>>(path, {
    method: 'POST',
    ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
  })
}

/** `?a=1&b=2`, skipping anything undefined, null or false. */
export function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const parts = Object.entries(params)
    .filter(([, v]) => v !== undefined && v !== null && v !== false && v !== '')
    .map(([k, v]) => `${k}=${encodeURIComponent(String(v))}`)
  return parts.length ? `?${parts.join('&')}` : ''
}
