// The install steps. Each one can run again after an interruption.
import { createHash } from 'node:crypto'
import { existsSync, readFileSync, readlinkSync } from 'node:fs'
import { mkdir, mkdtemp, readFile, rename, rm, symlink, writeFile } from 'node:fs/promises'
import { basename, join } from 'node:path'
import { compose, must, run, SetupError, type Layout } from './host.ts'
import type { Agent } from './preflight.ts'

export interface Manifest {
  version: string
  git_sha: string
  schema_version: number
  image: string
  archive: string
  archive_sha256: string
}

const DOWNLOADS = 'https://github.com/nydiokar/AI-team/releases/download'
const NODE_ID = 'local'
// The worker writes these next to its code. Links keep them when the release changes.
const WORKER_FOLDERS = ['state', 'logs', 'tasks', 'results', 'summaries']

/** The published package carries the manifest of its own release. `folder` replaces it. */
export function readManifest(folder?: string): Manifest {
  const path = folder ? join(folder, 'manifest.json') : new URL('../manifest.json', import.meta.url)
  if (!existsSync(path)) throw new SetupError('This copy of the installer names no release. Use --from <folder>.')
  const manifest = JSON.parse(readFileSync(path, 'utf8')) as Manifest
  if (!/^[\w.-]+$/.test(manifest.version) || basename(manifest.archive) !== manifest.archive) {
    throw new SetupError('The release manifest is not valid.')
  }
  return manifest
}

export function installedVersion(at: Layout): string | undefined {
  return existsSync(at.current) ? basename(readlinkSync(at.current)) : undefined
}

/** The release that last used the data, also after an uninstall. */
export function lastRelease(at: Layout): Manifest | undefined {
  return existsSync(at.record) ? (JSON.parse(readFileSync(at.record, 'utf8')) as Manifest) : undefined
}

/** Replaced as a whole and readable only by the user, because .env holds the tokens. */
export async function writePrivate(path: string, content: string): Promise<void> {
  const draft = `${path}.${process.pid}.new`
  await writeFile(draft, content, { mode: 0o600 })
  await rename(draft, path)
}

export async function unpack(at: Layout, manifest: Manifest, folder?: string): Promise<void> {
  const target = join(at.releases, manifest.version)
  const checksum = join(target, '.archive-sha256')
  if (existsSync(target)) {
    const saved = existsSync(checksum) ? readFileSync(checksum, 'utf8') : undefined
    const inUse = installedVersion(at) === manifest.version
    // Releases unpacked by rc.4 and older have no checksum.
    if (saved === manifest.archive_sha256 || (inUse && !saved)) return
    if (inUse) throw new SetupError(`Version ${manifest.version} is installed, but from a different archive.`)
    await rm(target, { recursive: true })
  }
  let archive: Buffer
  if (folder) {
    archive = await readFile(join(folder, manifest.archive))
  } else {
    const response = await fetch(`${DOWNLOADS}/v${manifest.version}/${manifest.archive}`)
    if (!response.ok) throw new SetupError(`The download failed with status ${response.status}.`)
    archive = Buffer.from(await response.arrayBuffer())
  }
  if (createHash('sha256').update(archive).digest('hex') !== manifest.archive_sha256) {
    throw new SetupError('The downloaded archive does not match its checksum. Nothing was installed.')
  }
  await mkdir(at.releases, { recursive: true, mode: 0o700 })
  const draft = await mkdtemp(join(at.releases, '.new-'))
  try {
    await writeFile(join(draft, manifest.archive), archive)
    await must('Unpacking', 'tar', ['-xzf', join(draft, manifest.archive), '-C', draft])
    const unpacked = join(draft, manifest.archive.replace(/\.tar\.gz$/, ''))
    await writeFile(join(unpacked, basename(checksum)), manifest.archive_sha256)
    // Renamed last, so a release folder is always complete.
    await rename(unpacked, target)
  } finally {
    await rm(draft, { recursive: true })
  }
}

export async function syncPackages(at: Layout, manifest: Manifest): Promise<void> {
  const release = join(at.releases, manifest.version)
  await must('Installing the worker packages', 'uv', ['sync', '--locked', '--no-default-groups'], release)
}

export async function configure(
  at: Layout,
  manifest: Manifest,
  answers: { projects: string; agents: Agent[] },
): Promise<void> {
  const release = join(at.releases, manifest.version)
  if (!existsSync(at.config)) {
    await mkdir(join(at.config, '..'), { recursive: true, mode: 0o700 })
    await must('Writing the configuration', join(release, '.venv/bin/python'), [
      join(release, 'scripts/write_install_config.py'),
      '--role=standalone',
      `--out=${at.config}`,
      `DOCKER_DATA_ROOT=${at.data}`,
      `AI_TEAM_IMAGE=${manifest.image}`,
      `WORKER_NODE_ID=${NODE_ID}`,
      `WORKER_BACKENDS=${answers.agents.join(',')}`,
      `WORKER_PROJECTS_ROOT=${answers.projects}`,
      `CLAUDE_BASE_CWD=${answers.projects}`,
      `CLAUDE_ALLOWED_ROOT=${answers.projects}`,
    ])
  }
  await must('Creating the data folders', join(release, 'scripts/prepare_docker_data_dirs.sh'), [at.data, NODE_ID])
  await activate(at, manifest)
}

/** Removes the images of AI-Team except `keep`. Docker refuses for one that a container uses. */
export async function removeImages(release: Manifest, keep?: string): Promise<void> {
  const repository = release.image.split('@')[0]
  const format = '{{.Repository}}@{{.Digest}}'
  const listed = await run('docker', ['image', 'ls', '--all', '--digests', '--format', format])
  const ours = listed.stdout.split('\n').filter((image) => image.startsWith(`${repository}@sha256:`))
  for (const image of new Set([release.image, ...ours])) {
    // One that stays behind does no harm.
    if (image !== keep) await run('docker', ['image', 'rm', image])
  }
}

/** Makes one unpacked release the installed one. Services must be started again after it. */
export async function activate(at: Layout, manifest: Manifest): Promise<void> {
  const release = join(at.releases, manifest.version)
  const config = await readFile(at.config, 'utf8')
  await writePrivate(at.config, config.replace(/^AI_TEAM_IMAGE=.*$/m, `AI_TEAM_IMAGE=${manifest.image}`))
  await link(at.config, join(release, '.env'))
  for (const name of WORKER_FOLDERS) await link(join(at.data, 'workers', NODE_ID, name), join(release, name))
  await writePrivate(at.record, `${JSON.stringify(manifest, null, 2)}\n`)
  await link(release, at.current)
}

/** Adds agent keys to the settings, where the worker service can see them. */
export async function saveKeys(at: Layout, keys: Record<string, string>): Promise<void> {
  const unsafe = Object.keys(keys).filter((name) => !/^[\w.:/@+=,~-]+$/.test(keys[name] ?? ''))
  if (unsafe.length > 0) throw new SetupError(`This value cannot be saved safely: ${unsafe.join(', ')}`)
  const config = await readFile(at.config, 'utf8')
  const kept = config.split('\n').filter((line) => line && !(line.slice(0, line.indexOf('=')) in keys))
  const added = Object.entries(keys).map(([name, value]) => `${name}=${value}`)
  await writePrivate(at.config, `${[...kept, ...added].join('\n')}\n`)
}

async function link(target: string, path: string): Promise<void> {
  const draft = `${path}.${process.pid}.new`
  await symlink(target, draft)
  await rename(draft, path)
}

/** A project to try the first task in. It must exist before the worker looks for projects. */
export async function createSampleProject(projects: string): Promise<string> {
  const project = join(projects, 'ai-team-hello')
  if (!existsSync(join(project, '.git'))) {
    await mkdir(project, { recursive: true })
    await must('Creating the sample project', 'git', ['init', '--quiet', '--initial-branch=main', project])
  }
  return project
}

export async function startServices(at: Layout): Promise<void> {
  await must('Starting the services', 'docker', compose(at, 'up', '-d', '--no-build', '--wait'))
}

export async function pullImage(manifest: Manifest): Promise<void> {
  await must('Downloading the image', 'docker', ['pull', '--quiet', manifest.image])
}

export async function startWorker(at: Layout): Promise<string> {
  return must('Starting the worker', join(at.current, 'scripts/install_worker_service.sh'), [])
}
