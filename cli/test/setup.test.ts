// Runs the real setup command against stand-ins.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { existsSync, mkdirSync, readdirSync, readFileSync, readlinkSync, statSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { test } from 'node:test'
import { setTimeout as sleep } from 'node:timers/promises'
import { childEnv } from '../src/host.ts'
import { cli, fakePrograms, makeRelease, setup, state, VERSION } from './harness.ts'

test('installs, starts, runs a task and prints the link', async () => {
  assert.equal(await setup('--accept-unprompted-agents', '--first-task', 'yes'), 0, state.output)
  assert.equal(readlinkSync(join(state.root, 'home/current')), join(state.root, 'home/releases', VERSION))
  const config = readFileSync(join(state.root, 'home/current/.env'), 'utf8')
  assert.match(config, /^WORKER_BACKENDS=claude$/m)
  assert.match(config, /^AI_TEAM_IMAGE=example\/image@sha256:1\.0\.0-rc\.9$/m)
  writeFileSync(join(state.root, 'home/current/state/x'), '')
  assert.ok(existsSync(join(state.root, 'home/data/workers/local/state/x')), 'worker state lives outside the release')
  assert.match(state.output, /Have a good day!/)
  assert.ok(!state.output.includes('secret-dashboard'), 'without a terminal the output may be a log')
  assert.equal(await cli('link'), 0)
  assert.match(state.output, /#token=secret-dashboard/)
  assert.match(readFileSync(state.log, 'utf8'), /up -d --no-build --wait\nworker .*\/current\/scripts/)
})

test('a second run keeps the settings and changes no secret', async () => {
  assert.equal(await setup('--accept-unprompted-agents'), 0, state.output)
  const before = readFileSync(join(state.root, 'home/config/.env'), 'utf8')
  // Consent and projects are not asked again.
  assert.equal(await cli('setup', '--from', state.root), 0, state.output)
  assert.equal(readFileSync(join(state.root, 'home/config/.env'), 'utf8'), before)
  assert.deepEqual(readdirSync(join(state.root, 'home/releases')), [VERSION])
})

test('continues after a step failed', async () => {
  fakePrograms({ uv: '[ "$1" = --version ] && { echo "uv 0.14.0"; exit 0; }; echo "no network" >&2; exit 2' })
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(state.output, /no network/)
  assert.ok(!existsSync(join(state.root, 'home/config')))
  fakePrograms()
  assert.equal(await setup('--accept-unprompted-agents'), 0, state.output)
})

test('changes nothing without permission', async () => {
  assert.equal(await setup(), 1)
  assert.match(state.output, /needs this permission.*--accept-unprompted-agents/s)
  assert.ok(!existsSync(join(state.root, 'home')))
})

test('a wrong checksum installs nothing', async () => {
  const path = join(state.root, 'manifest.json')
  writeFileSync(path, JSON.stringify({ ...JSON.parse(readFileSync(path, 'utf8')), archive_sha256: '0' }))
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(state.output, /checksum/)
  assert.ok(!existsSync(join(state.root, 'home')))
})

test('an agent that only says it finished does not count', async () => {
  state.agentWrites = false
  assert.equal(await setup('--accept-unprompted-agents', '--first-task', 'yes'), 1)
  assert.match(state.output, /did not create/)
  assert.match(state.output, /with the command: link/, 'still shown, because the install itself works')
})

test('protects another install', async () => {
  const other = `case "$*" in version*) echo 29.1.0 ;; "compose version"*) echo 5.8.1 ;;
"compose ls"*) echo '[{"Name":"ai-team","ConfigFiles":"/srv/live/compose.yaml"}]' ;; esac`
  for (const [programs, message] of [
    [{ docker: other }, /already runs here, from \/srv\/live/],
    [{ pgrep: 'echo 123' }, /worker already runs/],
  ] as const) {
    fakePrograms(programs)
    state.output = ''
    assert.equal(await setup('--accept-unprompted-agents'), 1)
    assert.match(state.output, message)
    assert.match(state.output, /docker compose -p ai-team down/)
    fakePrograms()
  }
  mkdirSync(join(state.root, 'xdg/systemd/user'), { recursive: true })
  writeFileSync(join(state.root, 'xdg/systemd/user/ai-team-worker.service'), 'WorkingDirectory=/srv/live\n')
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(state.output, /already exists, for \/srv\/live/)
  assert.ok(!existsSync(join(state.root, 'home')))
})

test('reports every missing requirement at once, with a fix', async () => {
  fakePrograms({
    docker: 'echo "permission denied while trying to connect" >&2; exit 1',
    uv: 'echo "uv 0.9.0"',
    claude: 'exit 1',
  })
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(state.output, /usermod -aG docker/)
  assert.match(state.output, /uv 0\.13\.16 or newer/)
  assert.match(state.output, /claude auth login/)
})

test('settings of another install and npx folders do not leak into child programs', () => {
  const env = childEnv({
    PATH: '/x/_npx/1/node_modules/.bin:/usr/bin', WORKER_TOKEN: 'a', PYTHONPATH: '/b', HOME: '/h', ANTHROPIC_API_KEY: 'k',
  })
  assert.deepEqual(env, { PATH: '/usr/bin', HOME: '/h', ANTHROPIC_API_KEY: 'k' })
})

test('a failed first task shows its cause', async () => {
  state.turnStatus = 'failed'
  assert.equal(await setup('--accept-unprompted-agents', '--first-task', 'yes'), 1)
  assert.match(state.output, /ended as "failed": Claude is signed out/)
})

test('a key that only this shell has is never lost silently', async () => {
  fakePrograms({ claude: '[ -n "$ANTHROPIC_API_KEY" ]' })
  process.env['ANTHROPIC_API_KEY'] = 'sk-from-the-shell'
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(state.output, /claude auth login/)
  assert.ok(!existsSync(join(state.root, 'home')), 'nothing was changed')

  assert.equal(await setup('--accept-unprompted-agents', '--save-agent-keys'), 0, state.output)
  const path = join(state.root, 'home/config/.env')
  assert.match(readFileSync(path, 'utf8'), /^ANTHROPIC_API_KEY=sk-from-the-shell$/m)
  assert.equal(statSync(path).mode & 0o777, 0o600)
  assert.ok(!state.output.includes('sk-from-the-shell'))
  // The saved key is enough from now on, without the shell.
  delete process.env['ANTHROPIC_API_KEY']
  assert.equal(await cli('setup', '--from', state.root), 0, state.output)
})

test('a key that systemd gives the worker needs no copy', async () => {
  fakePrograms({
    claude: '[ -n "$ANTHROPIC_API_KEY" ]',
    systemctl: 'case "$*" in *is-active*) exit 3 ;; *show-environment*) echo ANTHROPIC_API_KEY=sk-from-systemd ;; esac',
  })
  assert.equal(await setup('--accept-unprompted-agents'), 0, state.output)
  assert.ok(!readFileSync(join(state.root, 'home/config/.env'), 'utf8').includes('ANTHROPIC'))
})

test('says when a running worker still has old service settings', async () => {
  const text = 'The worker is running.\nIts service settings changed. They apply after: systemctl --user restart ai-team-worker'
  makeRelease(state.root, VERSION, 59, text)
  assert.equal(await setup('--accept-unprompted-agents'), 0, state.output)
  assert.match(state.output, /Its service settings changed/)
})

test('commands that need an install say so when there is none', async () => {
  assert.equal(await setup('--accept-unprompted-agents'), 0, state.output)
  assert.equal(await cli('uninstall', '--yes'), 0, state.output)
  for (const command of ['doctor', 'verify', 'link']) {
    state.output = ''
    assert.equal(await cli(command), 1)
    assert.match(state.output, /not installed/)
    assert.ok(!state.output.includes('secret-dashboard'))
  }
})

test('Ctrl+C during a step stops its program and says how to continue', async () => {
  const stopped = join(state.root, 'stopped')
  const pulling = join(state.root, 'pulling')
  fakePrograms({
    docker: `case "$*" in version*) echo 29.1.0 ;; "compose version"*) echo 5.8.1 ;; "compose ls"*) echo '[]' ;;
pull*) trap '' HUP; trap 'touch "${stopped}"; exit 1' INT; touch "${pulling}"; while :; do sleep 0.1; done ;; esac`,
  })
  const args = ['setup', '--from', state.root, '--projects', join(state.root, 'projects'), '--agents', 'claude', '--accept-unprompted-agents']
  const command = [process.execPath, join(import.meta.dirname, 'terminal.ts'), ...args].join(' ')
  // `script` gives the command a real terminal, and passes its exit code on.
  const child = spawn('script', ['-qefc', command, '/dev/null'], { stdio: ['pipe', 'pipe', 'inherit'] })
  let output = ''
  child.stdout.setEncoding('utf8').on('data', (text: string) => (output += text))
  const closed = once(child, 'close')
  while (!existsSync(pulling) && child.exitCode === null) await sleep(50)
  child.stdin.write('\x03')
  const [code] = await closed
  assert.equal(code, 130, output)
  assert.match(output, /Run the same command again/)
  for (let i = 0; i < 40 && !existsSync(stopped); i++) await sleep(50)
  assert.ok(existsSync(stopped), 'the download does not go on in the background')
})
