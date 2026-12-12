import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createServer } from 'vite'

test('file mutations share a session token and refresh only on a CSRF refusal', async (t) => {
  const server = await createServer({
    configFile: false,
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  })
  t.after(async () => {
    await server.close()
    delete globalThis.document
  })
  globalThis.document = { baseURI: 'http://localhost:8231/p/draft/' }
  const { filesApi } = await server.ssrLoadModule('/src/api/files.ts')
  const calls = []
  let sessions = 0
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (url === '/p/draft/api/csrf') {
      assert.equal(init.cache, 'no-store')
      return Response.json({ token: 'token-' + ++sessions })
    }
    const headers = new Headers(init.headers)
    calls.push([url, init.method, headers.get('X-Galley-CSRF'), headers.get('Content-Type'), init.body])
    if (init.method === 'DELETE' && sessions === 1) {
      return new Response(null, { status: 403, headers: { 'X-Galley-CSRF': 'required' } })
    }
    return Response.json({ ok: true })
  })
  const file = new File(['binary'], 'plot.pdf', { type: 'application/pdf' })
  await filesApi.tree()
  assert.equal(sessions, 0)
  await Promise.all([filesApi.writeFile('plot%20A.pdf', 'text'), filesApi.uploadFile('', file)])
  assert.equal(sessions, 1)
  await filesApi.deleteFile('plot A.pdf')
  assert.equal(sessions, 2)
  assert.deepEqual(calls.slice(1), [
    ['/p/draft/api/files/plot%2520A.pdf', 'PUT', 'token-1', 'application/json', '{"content":"text"}'],
    ['/p/draft/api/files/upload?name=plot.pdf', 'POST', 'token-1', 'application/octet-stream', file],
    ['/p/draft/api/files/plot%20A.pdf', 'DELETE', 'token-1', 'application/json', undefined],
    ['/p/draft/api/files/plot%20A.pdf', 'DELETE', 'token-2', 'application/json', undefined],
  ])
})
