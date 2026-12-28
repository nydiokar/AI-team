// Update, rollback and uninstall against stand-ins.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import { existsSync, mkdirSync, readdirSync, readFileSync, readlinkSync, writeFileSync } from 'node:fs'
import { syncBuiltinESMExports } from 'node:module'
import { basename, join } from 'node:path'
import { beforeEach, test } from 'node:test'
import { cli, fakePrograms, makeRelease, setup, state, VERSION } from './harness.ts'

const NEXT = '1.0.0-rc.10'
const home = (...parts: string[]) => join(state.root, 'home', ...parts)
const read = (...parts: string[]) => readFileSync(home(...parts), 'utf8')
const installed = () => basename(readlinkSync(home('current')))
const next = () => join(state.root, 'next')
const update = (...flags: string[]) => cli('update', '--from', next(), ...flags)

/** Docker that migrates the database when a version starts, and can refuse to start the new one. */
function docker(newVersionStarts: boolean): string {
  return `echo "docker $*" >> "${state.log}"
case "$*" in
  version*) echo 29.1.0 ;; "compose version"*) echo 5.8.1 ;; "compose ls"*) echo '[]' ;;
  "image ls"*) echo "example/image@sha256:1.0.0-rc.1"; echo "example/image@sha256:${NEXT}"; echo "other/image@sha256:1" ;;
  *" up "*)
    grep AI_TEAM_IMAGE= "${home('config/.env')}" > "${home('data/database')}"
    ${newVersionStarts ? '' : `grep -q "${NEXT}" "${home('config/.env')}" && { echo "unhealthy" >&2; exit 1; }`} ;;
esac; exit 0`
}

const removedImages = () =>
  [...readFileSync(state.log, 'utf8').matchAll(/^docker image rm (\S+)@sha256:(\S+)$/gm)].map(([, name, version]) => {
    assert.equal(name, 'example/image', 'images of other programs stay')
    return version
  })

beforeEach(async () => {
  mkdirSync(next())
  makeRelease(next(), NEXT, 60)
  mkdirSync(home('data'), { recursive: true })
  fakePrograms({ docker: docker(true) })
  assert.equal(await setup('--accept-unprompted-agents'), 0, state.output)
  writeFileSync(home('data/note'), 'before')
  state.output = ''
})

test('updates, backs up the data and keeps settings', async () => {
  const token = /DASHBOARD_TOKEN=.*/.exec(read('config/.env'))?.[0]
  assert.equal(await update(), 0, state.output)
  assert.equal(installed(), NEXT)
  assert.match(read('config/.env'), new RegExp(`AI_TEAM_IMAGE=.*${NEXT}`))
  assert.ok(read('config/.env').includes(token ?? 'missing'))
  const [backup] = readdirSync(home('backups'))
  assert.match(read('backups', backup ?? '', 'database'), new RegExp(VERSION))
  assert.ok(!existsSync(home('update.json')))
  assert.deepEqual(removedImages(), [VERSION, '1.0.0-rc.1'])
  assert.equal(await update(), 0)
  assert.match(state.output, /already installed/)
})

test('a version that does not start is undone, with its data', async () => {
  fakePrograms({ docker: docker(false) })
  assert.equal(await update(), 1)
  assert.match(state.output, /unhealthy/)
  assert.match(state.output, new RegExp(`Version ${VERSION} is running again`))
  assert.equal(installed(), VERSION)
  assert.match(read('data/database'), new RegExp(VERSION))
  assert.equal(read('data/note'), 'before')
  // What the failed version wrote is kept, not deleted.
  const failed = readdirSync(home()).find((name) => name.startsWith('data-failed-'))
  assert.match(read(failed ?? '', 'database'), new RegExp(NEXT))
  assert.ok(!existsSync(home('update.json')))
  assert.deepEqual(removedImages(), [])

  // A corrected archive with the same version replaces the one that failed.
  writeFileSync(join(next(), 'build', `ai-team-${NEXT}`, 'corrected'), '')
  makeRelease(next(), NEXT, 60)
  fakePrograms({ docker: docker(true) })
  assert.equal(await update(), 0, state.output)
  assert.ok(existsSync(home('current/corrected')))
})

test('without a format change, a failed update keeps the current data', async () => {
  makeRelease(next(), NEXT, 59)
  fakePrograms({ docker: docker(false) })
  assert.equal(await update(), 1)
  assert.equal(installed(), VERSION)
  assert.ok(!readdirSync(home()).some((name) => name.startsWith('data-failed-')))
})

test('an interrupted update is undone first, then repeated', async () => {
  // As left behind when the power fails after the backup and the switch.
  const from = JSON.parse(read('config/release.json'))
  const to = JSON.parse(readFileSync(join(next(), 'manifest.json'), 'utf8'))
  mkdirSync(home('backups/saved'), { recursive: true })
  mkdirSync(home('backups/cut-off.partial'))
  writeFileSync(home('backups/saved/note'), 'saved')
  writeFileSync(home('data/note'), 'half migrated')
  writeFileSync(home('update.json'), JSON.stringify({ from, to, snapshot: home('backups/saved') }))
  assert.equal(await setup('--accept-unprompted-agents'), 1)
  assert.match(state.output, /update was interrupted/)
  assert.equal(await update(), 0, state.output)
  assert.equal(installed(), NEXT)
  assert.equal(read('data/note'), 'saved')
  assert.ok(!existsSync(home('backups/cut-off.partial')))
})

test('an update never interrupts working sessions by itself', async () => {
  state.running = 2
  assert.equal(await update(), 1)
  assert.match(state.output, /2 session\(s\) are working/)
  assert.equal(installed(), VERSION)
  assert.ok(!existsSync(home('update.json')))
  assert.equal(await update('--now'), 0, state.output)
})

test('an update needs free disk space before it downloads anything', async (context) => {
  context.mock.method(fs, 'statfs', async () => ({ bavail: 300, bsize: 1e6 }))
  syncBuiltinESMExports()
  try {
    assert.equal(await update(), 1)
  } finally {
    context.mock.restoreAll()
    syncBuiltinESMExports()
  }
  assert.match(state.output, /disk space is free. Nothing was changed/)
  assert.equal(installed(), VERSION)
  assert.deepEqual(readdirSync(home('releases')), [VERSION])
})

test('a version that cannot read the data is refused', async () => {
  makeRelease(next(), NEXT, 58)
  assert.equal(await update(), 1)
  assert.match(state.output, /cannot read the data/)
  assert.equal(installed(), VERSION)
})

test('uninstall keeps personal files, and setup finds them again', async () => {
  const unit = join(state.root, 'xdg/systemd/user/ai-team-worker.service')
  mkdirSync(join(unit, '..'), { recursive: true })
  writeFileSync(unit, `WorkingDirectory=${home('current')}\n`)
  const config = read('config/.env')
  assert.equal(await cli('uninstall'), 1, 'it asks first')
  assert.ok(existsSync(home('current')))

  assert.equal(await cli('uninstall', '--yes'), 0, state.output)
  assert.deepEqual(readdirSync(home()).sort(), ['config', 'data'])
  assert.ok(!existsSync(unit))
  assert.match(readFileSync(state.log, 'utf8'), / down\n/)
  assert.deepEqual(removedImages(), [VERSION, '1.0.0-rc.1', NEXT])

  // The kept data came from the older version, so it is backed up before the new one opens it.
  assert.equal(await cli('setup', '--from', next()), 0, state.output)
  assert.equal(read('data/note'), 'before')
  assert.equal(readdirSync(home('backups')).length, 1)
  assert.equal(read('config/.env').replace(/AI_TEAM_IMAGE=.*/, ''), config.replace(/AI_TEAM_IMAGE=.*/, ''))
})

test('purge needs the exact folder and spares everything else', async () => {
  writeFileSync(home('mine.txt'), 'not from AI-Team')
  assert.equal(await cli('uninstall', '--purge', '--yes'), 1)
  assert.equal(await cli('uninstall', '--purge', '--confirm-purge', state.root), 1)
  assert.equal(read('data/note'), 'before')
  assert.equal(await cli('uninstall', '--purge', '--confirm-purge', home()), 0, state.output)
  assert.deepEqual(readdirSync(home()), ['mine.txt'])
  assert.ok(existsSync(join(state.root, 'projects/ai-team-hello')))
})

test('uninstall leaves the service of another install alone', async () => {
  const unit = join(state.root, 'xdg/systemd/user/ai-team-worker.service')
  mkdirSync(join(unit, '..'), { recursive: true })
  writeFileSync(unit, 'WorkingDirectory=/srv/live\n')
  assert.equal(await cli('uninstall', '--yes'), 0, state.output)
  assert.ok(existsSync(unit))
})
