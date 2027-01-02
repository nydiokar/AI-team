// The few gateway calls the installer needs.
import { randomUUID } from 'node:crypto'
import { existsSync } from 'node:fs'
import { join } from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'
import { SetupError } from './host.ts'
import type { Agent } from './preflight.ts'

export interface Gateway {
  url: string
  taskServer: string
  token: string
  node: string
}

const FAILED = ['failed', 'cancelled', 'failed_node_offline', 'withdrawn']

const signedIn = new Map<string, Promise<string>>()

/** The owner token signs this CLI in; every other call uses what it gets back. */
function credential(gateway: Gateway): Promise<string> {
  const key = `${gateway.url} ${gateway.token}`
  const known = signedIn.get(key)
  if (known) return known
  const asked = (async () => {
    const response = await fetch(`${gateway.url}/api/owner/session`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${gateway.token}` },
      signal: AbortSignal.timeout(30_000),
    })
    // A gateway from before sign-in existed takes the token itself.
    if (response.status === 404 || response.status === 405) return gateway.token
    if (!response.ok) throw new SetupError(`The gateway refused this sign-in (${response.status}).`)
    return ((await response.json()) as { credential: string }).credential
  })()
  signedIn.set(key, asked)
  asked.catch(() => signedIn.delete(key))
  return asked
}

async function call<T>(gateway: Gateway, path: string, body?: object): Promise<T> {
  const token = path === '/health' ? gateway.token : await credential(gateway)
  const response = await fetch(gateway.url + path, {
    method: body ? 'POST' : 'GET',
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    ...(body && { body: JSON.stringify(body) }),
    signal: AbortSignal.timeout(30_000),
  })
  if (!response.ok) {
    throw new SetupError(`The gateway answered ${response.status}: ${(await response.text()).slice(0, 300)}`)
  }
  return (await response.json()) as T
}

interface Node {
  node_id: string
  live: boolean
  activity?: { counts: { running: number } }
}

export async function runningSessions(gateway: Gateway): Promise<number> {
  const { nodes } = await call<{ nodes: Node[] }>(gateway, '/api/nodes?activity=true')
  return nodes.reduce((sum, node) => sum + (node.activity?.counts.running ?? 0), 0)
}

interface Build {
  git_sha: string
  nodes_build_mismatch: number
  nodes_build_unknown: number
}

/** Both services and the worker must run the expected commit, not only answer. */
export async function waitForBuild(gateway: Gateway, sha: string, { seconds = 60, every = 2000 } = {}): Promise<void> {
  const end = Date.now() + seconds * 1000
  let seen = ''
  while (Date.now() < end) {
    const own = await call<{ build: Build }>(gateway, '/health')
    const { build } = await call<{ build: Build }>({ ...gateway, url: gateway.taskServer }, '/health')
    if (own.build.git_sha === sha && build.git_sha === sha && !build.nodes_build_mismatch && !build.nodes_build_unknown) return
    seen = `gateway ${own.build.git_sha}, task server ${build.git_sha}, other workers ${build.nodes_build_mismatch}`
    await sleep(every)
  }
  throw new SetupError(`The new version is not running everywhere. Expected ${sha}, found: ${seen}.`)
}

export async function waitForWorker(gateway: Gateway, seconds = 60): Promise<void> {
  const end = Date.now() + seconds * 1000
  while (Date.now() < end) {
    const { nodes } = await call<{ nodes: Node[] }>(gateway, '/api/nodes')
    if (nodes.some((node) => node.node_id === gateway.node && node.live)) return
    await sleep(2000)
  }
  throw new SetupError('The worker started but did not connect. Read its log: journalctl --user -u ai-team-worker')
}

/** Runs one real agent task and checks its result on disk, not the agent's word for it. */
export async function firstTask(
  gateway: Gateway,
  project: string,
  agent: Agent,
  { seconds = 300, every = 2000 } = {},
): Promise<string> {
  const file = `hello-${randomUUID().slice(0, 8)}.txt`
  const { session } = await call<{ session: { session_id: string } }>(gateway, '/api/sessions', {
    backend: agent,
    repo_path: project,
    node_id: gateway.node,
  })
  const turn = await call<{ turn_id: string }>(gateway, `/api/sessions/${session.session_id}/turn-requests`, {
    body: `Create a file named ${file} containing one friendly sentence. Do nothing else.`,
    operation_id: randomUUID(),
  })
  const end = Date.now() + seconds * 1000
  while (Date.now() < end) {
    const { status } = await call<{ status: string }>(gateway, `/api/turn-requests/${turn.turn_id}`)
    if (status === 'completed') {
      if (existsSync(join(project, file))) return join(project, file)
      throw new SetupError(`The agent answered but did not create ${file}. Open the web UI to read its answer.`)
    }
    if (FAILED.includes(status)) {
      const { messages } = await call<{ messages: { result?: string }[] }>(
        gateway,
        `/api/sessions/${session.session_id}/messages`,
      )
      const reason = messages.at(-1)?.result?.trim().slice(0, 500) || 'Open the web UI to read why.'
      throw new SetupError(`The task ended as "${status}": ${reason}`)
    }
    await sleep(every)
  }
  throw new SetupError('The first task is still running. Follow it in the web UI.')
}
