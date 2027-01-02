// Stand-ins for Docker, systemd, uv, the agents and the gateway, so the real command can run.
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync,
} from 'node:fs'
import { createServer, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, afterEach, before, beforeEach } from 'node:test'
import { main } from '../src/cli.ts'

const CHECKS = { arch: 'x64', ports: [] as number[] }
export const VERSION = '1.0.0-rc.9'
const DEFAULTS = { root: '', log: '', output: '', agentWrites: true, running: 0, turnStatus: 'completed' }
/** Reset before every test. */
export const state = { ...DEFAULTS }
let server: Server

export function script(path: string, body: string): void {
  writeFileSync(path, `#!/bin/sh\n${body}\n`)
  chmodSync(path, 0o755)
}

/** Every outside program is replaced, so a test can never reach a real install. */
export function fakePrograms(changes: Record<string, string> = {}): void {
  const programs: Record<string, string> = {
    docker: `echo "docker $*" >> "${state.log}"
case "$*" in
  version*) echo 29.1.0 ;;
  "compose version"*) echo 5.8.1 ;;
  "compose ls"*) echo '[]' ;;
esac`,
    uv: `[ "$1" = --version ] && { echo "uv 0.14.0"; exit 0; }
mkdir -p .venv/bin && cp fake-python .venv/bin/python`,
    systemctl: 'case "$*" in *is-active*) exit 3 ;; esac',
    pgrep: 'exit 1',
    claude: 'exit 0',
    codex: 'exit 1',
  }
  for (const [name, body] of Object.entries({ ...programs, ...changes })) script(join(state.root, 'bin', name), body)
}

before(async () => {
  server = createServer((request, response) => {
    let body = ''
    request.on('data', (text) => (body += text))
    request.on('end', () => {
      const send = (value: object) => response.end(JSON.stringify(value))
      const caller = request.headers.authorization
      if (request.url === '/api/owner/session') {
        return caller === 'Bearer secret-dashboard' ? send({ credential: 'this-device' }) : response.writeHead(401).end()
      }
      if (request.url !== '/health' && caller !== 'Bearer this-device') return response.writeHead(401).end()
      if (request.url === '/api/nodes') return send({ nodes: [{ node_id: 'local', live: true }] })
      if (request.url === '/api/nodes?activity=true') {
        return send({ nodes: [{ node_id: 'local', live: true, activity: { counts: { running: state.running } } }] })
      }
      if (request.url === '/health') {
        const sha = JSON.parse(readFileSync(join(state.root, 'home/config/release.json'), 'utf8')).git_sha
        return send({ build: { git_sha: sha, nodes_build_mismatch: 0, nodes_build_unknown: 0 } })
      }
      if (request.url === '/api/sessions') return send({ ok: true, session: { session_id: 's1' } })
      if (request.url === '/api/sessions/s1/turn-requests') {
        const file = /hello-\w+\.txt/.exec(JSON.parse(body).body)?.[0] ?? 'none'
        if (state.agentWrites) writeFileSync(join(state.root, 'projects/ai-team-hello', file), 'Have a good day!')
        return response.writeHead(202).end(JSON.stringify({ turn_id: 't1' }))
      }
      if (request.url === '/api/turn-requests/t1') return send({ status: state.turnStatus })
      if (request.url === '/api/sessions/s1/messages') return send({ messages: [{ result: 'Claude is signed out' }] })
      return response.writeHead(404).end()
    })
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
})
after(() => server.close())

/** A release folder as the release workflow publishes it. */
export function makeRelease(folder: string, version: string, schema: number, workerSays = ''): void {
  const name = `ai-team-${version}`
  const { port } = server.address() as AddressInfo
  mkdirSync(join(folder, 'build', name, 'scripts'), { recursive: true })
  writeFileSync(join(folder, 'build', name, 'compose.yaml'), '')
  // Stands in for scripts/write_install_config.py, which has its own tests.
  script(
    join(folder, 'build', name, 'fake-python'),
    `[ "$1" = -Ic ] && exit 0
for a in "$@"; do case "$a" in --out=*) out=\${a#--out=} ;; esac; done
{ echo DASHBOARD_TOKEN=secret-dashboard; echo DASHBOARD_PORT=${port}; echo MESH_TASK_SERVER_PORT=${port}
for a in "$@"; do case "$a" in [A-Z]*=*) echo "$a" ;; esac; done; } > "$out"`,
  )
  script(
    join(folder, 'build', name, 'scripts/prepare_docker_data_dirs.sh'),
    'for d in state logs tasks results summaries; do mkdir -p "$1/workers/$2/$d"; done',
  )
  script(join(folder, 'build', name, 'scripts/install_worker_service.sh'), `echo "worker $0" >> "${state.log}"
echo "${workerSays}"`)
  execFileSync('tar', ['-czf', join(folder, `${name}.tar.gz`), '-C', join(folder, 'build'), name])
  const digest = createHash('sha256').update(readFileSync(join(folder, `${name}.tar.gz`))).digest('hex')
  const manifest = { version, git_sha: `sha-${version}`, schema_version: schema, image: `example/image@sha256:${version}`, archive: `${name}.tar.gz`, archive_sha256: digest }
  writeFileSync(join(folder, 'manifest.json'), JSON.stringify(manifest))
}

beforeEach(() => {
  const root = mkdtempSync(join(tmpdir(), 'ai-team-cli-'))
  Object.assign(state, DEFAULTS, { root, log: join(root, 'docker.log') })
  mkdirSync(join(root, 'bin'))
  fakePrograms()
  makeRelease(root, VERSION, 59)
  process.env['PATH'] = `${join(root, 'bin')}:/usr/bin:/bin`
  process.env['AI_TEAM_HOME'] = join(root, 'home')
  delete process.env['ANTHROPIC_API_KEY']
  process.env['XDG_CONFIG_HOME'] = join(root, 'xdg')
})

afterEach(() => rmSync(state.root, { recursive: true, force: true }))

export async function cli(...args: string[]): Promise<number> {
  const write = process.stdout.write
  // The test runner reports through the same stream, but in binary.
  process.stdout.write = ((data: string | Uint8Array) =>
    typeof data === 'string' ? ((state.output += data), true) : write.call(process.stdout, data)) as typeof write
  try {
    return await main(args, CHECKS)
  } finally {
    process.stdout.write = write
  }
}

export const setup = (...flags: string[]) => cli('setup', '--from', state.root, '--projects', join(state.root, 'projects'), ...flags)
