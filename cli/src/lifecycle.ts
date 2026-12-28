// Update with automatic rollback, and uninstall.
import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { mkdir, readdir, rename, rm, rmdir, statfs } from 'node:fs/promises'
import { join } from 'node:path'
import { waitForBuild, waitForWorker, type Gateway } from './gateway.ts'
import { compose, must, SetupError, workerUnit, type Layout } from './host.ts'
import * as install from './install.ts'
import type { Manifest } from './install.ts'
import { lowDisk } from './preflight.ts'

interface Journal {
  from: Manifest
  to: Manifest
  snapshot: string | null
}

type Step = <T>(title: string, work: () => Promise<T>) => Promise<T>

const CHECK_DATABASES = `
import pathlib, sqlite3, sys
for path in pathlib.Path(sys.argv[1]).rglob("*.db"):
    with sqlite3.connect(path) as db:
        result = db.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        sys.exit(f"{path}: {result}")
`

const stamp = () => new Date().toISOString().replace(/[:.]/g, '-')

export function interruptedUpdate(at: Layout): Journal | undefined {
  return existsSync(at.journal) ? (JSON.parse(readFileSync(at.journal, 'utf8')) as Journal) : undefined
}

async function stopAll(at: Layout): Promise<void> {
  await must('Stopping the worker', 'systemctl', ['--user', 'stop', 'ai-team-worker'])
  await must('Stopping the services', 'docker', compose(at, 'stop'))
}

async function startAll(at: Layout, manifest: Manifest, gateway: Gateway): Promise<void> {
  await install.startServices(at)
  await install.startWorker(at)
  await waitForWorker(gateway)
  await waitForBuild(gateway, manifest.git_sha)
}

/** A complete copy of the data. Everything that writes to it must be stopped. */
export async function snapshot(at: Layout, from: Manifest): Promise<string> {
  // Left by a backup that was cut off. Its space may be needed now.
  const cutOff = existsSync(at.backups) ? readdirSync(at.backups).filter((name) => name.endsWith('.partial')) : []
  for (const name of cutOff) await rm(join(at.backups, name), { recursive: true, maxRetries: 5 })
  const size = Number((await must('Measuring the data', 'du', ['-sb', at.data])).split('\t')[0])
  const disk = await statfs(at.home)
  if (disk.bavail * disk.bsize < size * 1.2) {
    throw new SetupError(`A backup of the data needs ${Math.ceil((size * 1.2) / 1e9)} GB of free disk space.`)
  }
  await mkdir(at.backups, { recursive: true, mode: 0o700 })
  const target = join(at.backups, `${stamp()}-${from.version}`)
  await must('Copying the data', 'cp', ['-a', '--reflink=auto', at.data, `${target}.partial`])
  const python = join(at.releases, from.version, '.venv/bin/python')
  if (existsSync(python)) await must('Checking the backup', python, ['-Ic', CHECK_DATABASES, `${target}.partial`])
  await rename(`${target}.partial`, target)
  return target
}

async function rollBack(at: Layout, journal: Journal, gateway: Gateway): Promise<string> {
  await stopAll(at)
  let kept = ''
  // Old code does not notice a newer database, so the data has to go back with it.
  if (journal.snapshot && journal.to.schema_version > journal.from.schema_version) {
    const restored = `${at.data}.${process.pid}.new`
    await must('Restoring the data', 'cp', ['-a', '--reflink=auto', journal.snapshot, restored])
    const failed = join(at.home, `data-failed-${stamp()}`)
    await rename(at.data, failed)
    await rename(restored, at.data)
    kept = ` Anything written during the attempt, such as new messages, is only in ${failed}.`
  }
  await install.activate(at, journal.from)
  await startAll(at, journal.from, gateway)
  await rm(at.journal)
  return `Version ${journal.from.version} is running again.${kept}`
}

export async function update(
  at: Layout,
  to: Manifest,
  gateway: Gateway,
  { step, idle, folder }: { step: Step; idle: () => Promise<void>; folder: string | undefined },
): Promise<string> {
  const interrupted = interruptedUpdate(at)
  if (interrupted) {
    await step('Undoing an update that was interrupted', () => rollBack(at, interrupted, gateway))
  }
  const from = install.lastRelease(at)
  if (!from || !install.installedVersion(at)) throw new SetupError('AI-Team is not installed. Run: ai-team setup')
  if (from.version === to.version) return `Version ${to.version} is already installed.`
  if (to.schema_version < from.schema_version) {
    throw new SetupError(
      `Version ${to.version} cannot read the data of version ${from.version}. Nothing was changed.`,
    )
  }
  const disk = await lowDisk(at.home)
  if (disk) throw new SetupError(`${disk.problem} Nothing was changed. ${disk.fix}`)
  // Everything slow happens first, while the old version still runs.
  await step(`Downloading version ${to.version}`, () => install.unpack(at, to, folder))
  await step('Installing the worker packages', () => install.syncPackages(at, to))
  await step('Downloading the image', () => install.pullImage(to))
  await idle()

  const journal: Journal = { from, to, snapshot: null }
  const save = () => install.writePrivate(at.journal, JSON.stringify(journal))
  await save()
  try {
    await step('Stopping AI-Team', () => stopAll(at))
    journal.snapshot = await step('Backing up the data', () => snapshot(at, from))
    await save()
    await step(`Starting version ${to.version}`, async () => {
      await install.activate(at, to)
      await startAll(at, to, gateway)
    })
  } catch (error) {
    const reason = (error as Error).message
    const result = await step('The update failed. Going back', () => rollBack(at, journal, gateway)).catch(
      (second: Error) => {
        throw new SetupError(
          `The update failed: ${reason}\nGoing back failed too: ${second.message}\n` +
            `Your data is safe in ${journal.snapshot ?? at.data}. Run the update again to retry going back.`,
        )
      },
    )
    throw new SetupError(`The update failed: ${reason}\n${result}`)
  }
  await rm(at.journal)
  await removeOldReleases(at, [from.version, to.version])
  await install.removeImages(from, to.image)
  return (
    `Updated from ${from.version} to ${to.version}. A backup of the data is in ${journal.snapshot}.\n` +
    'Backups are never deleted. Remove old ones yourself when you no longer need them.'
  )
}

/** Keeps the previous release: jobs that an agent started may still use its files. */
async function removeOldReleases(at: Layout, keep: string[]): Promise<void> {
  for (const name of await readdir(at.releases)) {
    if (!keep.includes(name)) await rm(join(at.releases, name), { recursive: true })
  }
}

export function personalPaths(at: Layout): string[] {
  const failed = existsSync(at.home) ? readdirSync(at.home).filter((name) => name.startsWith('data-failed-')) : []
  return [join(at.config, '..'), at.data, at.backups, at.journal, ...failed.map((name) => join(at.home, name))].filter(
    (path) => existsSync(path),
  )
}

/** Removes the software. Settings, data and backups stay unless `purge` is set. */
export async function uninstall(at: Layout, step: Step, purge: boolean): Promise<void> {
  const unit = workerUnit()
  if (unit.folder === at.current) {
    await step('Removing the worker service', async () => {
      await must('Stopping the worker', 'systemctl', ['--user', 'disable', '--now', 'ai-team-worker'])
      await rm(unit.path, { force: true })
      await must('Reloading systemd', 'systemctl', ['--user', 'daemon-reload'])
    })
  }
  if (existsSync(at.current)) {
    await step('Removing the containers', () => must('Removing the containers', 'docker', compose(at, 'down')))
  }
  await step('Removing the program files', async () => {
    const last = install.lastRelease(at)
    if (last) await install.removeImages(last)
    await rm(at.current, { force: true })
    await rm(at.releases, { recursive: true, force: true })
  })
  if (!purge) return
  await step('Deleting settings, data and backups', async () => {
    for (const path of personalPaths(at)) await rm(path, { recursive: true })
    // Only when empty: the user may have put something else there.
    await rmdir(at.home).catch(() => undefined)
  })
}
