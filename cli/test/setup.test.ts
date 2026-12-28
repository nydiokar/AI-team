// Runs the real command against stand-ins for Docker, systemd, uv, the agents and the gateway.
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, readlinkSync, writeFileSync,
} from 'node:fs'
import { createServer, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, before, beforeEach, test } from 'node:test'
import { main } from '../src/cli.ts'
import { childEnv } from '../src/host.ts'

const CHECKS = { arch: 'x64', ports: [] as number[] }
const VERSION = '1.0.0-rc.9'
let root: string
let log: string
let server: Server
let agentWrites = true
let output = ''

function script(path: string, body: string): void {
  writeFileSync(path, `#!/bin/sh\n${body}\n`)
  chmodSync(path, 0o755)
}

/** Every outside program is replaced, so a test can never reach a real install. */
function fakePrograms(changes: Record<string, string> = {}): void {
  const programs: Record<string, string> = {
    docker: `echo "docker $*" >> "${log}"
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
  for (const [name, body] of Object.entries({ ...programs, ...changes })) script(join(root, 'bin', name), body)
}

before(async () => {
  server = createServer((request, response) => {
    let body = ''
    request.on('data', (text) => (body += text))
    request.on('end', () => {
      const send = (value: object) => response.end(JSON.stringify(value))
      if (request.headers.authorization !== 'Bearer secret-dashboard') return response.writeHead(401).end()
      if (request.url === '/api/nodes') return send({ nodes: [{ node_id: 'local', live: true }] })
      if (request.url === '/api/sessions') return send({ ok: true, session: { session_id: 's1' } })
      if (request.url === '/api/sessions/s1/turn-requests') {
        const file = /hello-\w+\.txt/.exec(JSON.parse(body).body)?.[0] ?? 'none'
        if (agentWrites) writeFileSync(join(root, 'projects/ai-team-hello', file), 'Have a good day!')
        return response.writeHead(202).end(JSON.stringify({ turn_id: 't1' }))
      }
      if (request.url === '/api/turn-requests/t1') return send({ status: 'completed' })
      return response.writeHead(404).end()
    })
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
})
after(() => server.close())

beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), 'ai-team-cli-'))
  log = join(root, 'docker.log')
  output = ''
  agentWrites = true
  mkdirSync(join(root, 'bin'))
  fakePrograms()
  const name = `ai-team-${VERSION}`
  mkdirSync(join(root, 'build', name, 'scripts'), { recursive: true })
  writeFileSync(join(root, 'build', name, 'compose.yaml'), '')
  // Stands in for scripts/write_install_config.py, which has its own tests.
  script(
    join(root, 'build', name, 'fake-python'),
    `for a in "$@"; do case "$a" in --out=*) out=\${a#--out=} ;; esac; done
{ echo DASHBOARD_TOKEN=secret-dashboard; echo DASHBOARD_PORT=${(server.address() as AddressInfo).port}
for a in "$@"; do case "$a" in [A-Z]*=*) echo "$a" ;; esac; done; } > "$out"`,
  )
  script(
    join(root, 'build', name, 'scripts/prepare_docker_data_dirs.sh'),
    'for d in state logs tasks results summaries; do mkdir -p "$1/workers/$2/$d"; done',
  )
  script(join(root, 'build', name, 'scripts/install_worker_service.sh'), `echo "worker $0" >> "${log}"`)
  execFileSync('tar', ['-czf', join(root, `${name}.tar.gz`), '-C', join(root, 'build'), name])
  const digest = createHash('sha256').update(readFileSync(join(root, `${name}.tar.gz`))).digest('hex')
  const manifest = { version: VERSION, image: 'example/image@sha256:1', archive: `${name}.tar.gz`, archive_sha256: digest }
  writeFileSync(join(root, 'manifest.json'), JSON.stringify(manifest))
  process.env['PATH'] = `${join(root, 'bin')}:/usr/bin:/bin`
  process.env['AI_TEAM_HOME'] = join(root, 'home')
  process.env['XDG_CONFIG_HOME'] = join(root, 'xdg')
})

async function cli(...args: string[]): Promise<number> {
  const write = process.stdout.write
  // The test runner reports through the same stream, but in binary.
  process.stdout.write = ((data: string | Uint8Array) =>
    typeof data === 'string' ? ((output += data), true) : write.call(process.stdout, data)) as typeof write
  try {
    return await main(args, CHECKS)
  } finally {
    process.stdout.write = write
  }
}

const setup = (...flags: string[]) => cli('setup', '--from', root, '--projects', join(root, 'projects'), ...flags)

test('installs, starts, runs a task and prints the link', async () => {
  assert.equal(await setup('--accept-unprompted-agents', '--first-task', 'yes'), 0, output)
  assert.equal(readlinkSync(join(root, 'home/current')), join(root, 'home/releases', VERSION))
  const config = readFileSync(join(root, 'home/current/.env'), 'utf8')
  assert.match(config, /^WORKER_BACKENDS=claude$/m)
  assert.match(config, /^AI_TEAM_IMAGE=example\/image@sha256:1$/m)
  writeFileSync(join(root, 'home/current/state/x'), '')
  assert.ok(existsSync(join(root, 'home/data/workers/local/state/x')), 'worker state lives outside the release')
  assert.match(output, /Have a good day!/)
  assert.match(output, /#token=secret-dashboard/)
  assert.match(readFileSync(log, 'utf8'), /up -d --no-build --wait\nworker .*\/current\/scripts/)
})

test('a second run keeps the settings and changes no secret', async () => {
  assert.equal(await setup('--accept-unprompted-agents'), 0, output)
  const before = readFileSync(join(root, 'home/config/.env'), 'utf8')
  // Consent and projects are not asked again.
  assert.equal(await cli('setup', '--from', root), 0, output)
  assert.equal(readFileSync(join(root, 'home/config/.env'), 'utf8'), before)
  assert.deepEqual(readdirSync(join(root, 'home/releases')), [VERSION])
})

test('continues after a step failed', async () => {
  fakePrograms({ uv: '[ "$1" = --version ] && { echo "uv 0.14.0"; exit 0; }; echo "no network" >&2; exit 2' })
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(output, /no network/)
  assert.ok(!existsSync(join(root, 'home/config')))
  fakePrograms()
  assert.equal(await setup('--accept-unprompted-agents'), 0, output)
})

test('changes nothing without permission', async () => {
  assert.equal(await setup(), 1)
  assert.match(output, /needs this permission/)
  assert.ok(!existsSync(join(root, 'home')))
})

test('a wrong checksum installs nothing', async () => {
  const path = join(root, 'manifest.json')
  writeFileSync(path, JSON.stringify({ ...JSON.parse(readFileSync(path, 'utf8')), archive_sha256: '0' }))
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(output, /checksum/)
  assert.ok(!existsSync(join(root, 'home')))
})

test('an agent that only says it finished does not count', async () => {
  agentWrites = false
  assert.equal(await setup('--accept-unprompted-agents', '--first-task', 'yes'), 1)
  assert.match(output, /did not create/)
  assert.match(output, /#token=/, 'the link is still shown, because the install itself works')
})

test('protects another install', async () => {
  const other = `case "$*" in version*) echo 29.1.0 ;; "compose version"*) echo 5.8.1 ;;
"compose ls"*) echo '[{"Name":"ai-team","ConfigFiles":"/srv/live/compose.yaml"}]' ;; esac`
  for (const [programs, message] of [
    [{ docker: other }, /already runs here, from \/srv\/live/],
    [{ pgrep: 'echo 123' }, /worker already runs/],
  ] as const) {
    fakePrograms(programs)
    output = ''
    assert.equal(await setup('--accept-unprompted-agents'), 1)
    assert.match(output, message)
    fakePrograms()
  }
  mkdirSync(join(root, 'xdg/systemd/user'), { recursive: true })
  writeFileSync(join(root, 'xdg/systemd/user/ai-team-worker.service'), 'WorkingDirectory=/srv/live\n')
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(output, /already exists, for \/srv\/live/)
  assert.ok(!existsSync(join(root, 'home')))
})

test('reports every missing requirement at once, with a fix', async () => {
  fakePrograms({
    docker: 'echo "permission denied while trying to connect" >&2; exit 1',
    uv: 'echo "uv 0.9.0"',
    claude: 'exit 1',
  })
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(output, /usermod -aG docker/)
  assert.match(output, /uv 0\.13\.16 or newer/)
  assert.match(output, /claude auth login/)
})

test('settings of another install and npx folders do not leak into child programs', () => {
  const env = childEnv({
    PATH: '/x/_npx/1/node_modules/.bin:/usr/bin', WORKER_TOKEN: 'a', PYTHONPATH: '/b', HOME: '/h', ANTHROPIC_API_KEY: 'k',
  })
  assert.deepEqual(env, { PATH: '/usr/bin', HOME: '/h', ANTHROPIC_API_KEY: 'k' })
})
