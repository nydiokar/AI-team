import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import type { AddressInfo } from 'node:net'
import { test } from 'node:test'
import { runningSessions } from '../src/gateway.ts'

/** A gateway whose sign-in answers `signIn`; returns what each later call authenticated with. */
async function ask(signIn: number): Promise<{ used: (string | undefined)[]; result: unknown }> {
  const used: (string | undefined)[] = []
  const server = createServer((request, response) => {
    if (request.url === '/api/owner/session') {
      return response.writeHead(signIn).end(JSON.stringify({ credential: 'this-device' }))
    }
    used.push(request.headers.authorization)
    return response.end(JSON.stringify({ nodes: [] }))
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
  const result = await runningSessions({ url, token: 'raw', taskServer: url, node: 'local' }).catch((error: unknown) => error)
  server.close()
  return { used, result }
}

test('the owner token only signs in', async () => {
  assert.deepEqual((await ask(200)).used, ['Bearer this-device'])
})

test('a gateway without sign-in takes the token itself', async () => {
  for (const status of [404, 405]) assert.deepEqual((await ask(status)).used, ['Bearer raw'])
})

test('a refused or failed sign-in never falls back to the token', async () => {
  for (const status of [401, 503]) {
    const { used, result } = await ask(status)
    assert.deepEqual(used, [])
    assert.match(String(result), new RegExp(`refused this sign-in \\(${status}\\)`))
  }
})
