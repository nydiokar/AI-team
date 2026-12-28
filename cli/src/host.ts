// Everything that touches the machine: commands, folders and the settings file.
import { spawn, type ChildProcess } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

export interface Result {
  code: number
  stdout: string
  stderr: string
}

export interface Layout {
  home: string
  config: string
  /** The manifest of the release that last used the data. It outlives an uninstall. */
  record: string
  /** Exists only while an update is under way. */
  journal: string
  data: string
  backups: string
  releases: string
  current: string
}

/** One folder holds everything, so it is easy to find, back up and remove. */
export function layout(home = process.env['AI_TEAM_HOME'] || join(homedir(), '.ai-team')): Layout {
  return {
    home,
    config: join(home, 'config', '.env'),
    record: join(home, 'config', 'release.json'),
    journal: join(home, 'update.json'),
    data: join(home, 'data'),
    backups: join(home, 'backups'),
    releases: join(home, 'releases'),
    current: join(home, 'current'),
  }
}

// Exported variables win over .env in Compose and in the worker. A value from another
// install must not reach this one.
const FOREIGN =
  /^(AI_TEAM_|CLAUDE_(ALLOWED|BASE|SKIP|DRIVER)|COMPOSE_|CONTROLLER_|CONTROL_API_|DASHBOARD_|DOCKER_DATA_ROOT|GATEWAY_|JOBS_|MESH_|PYTHON|SESSION_|UV_PROJECT|VIRTUAL_ENV|WORKER_)/

export function childEnv(env: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  const kept = Object.fromEntries(Object.entries(env).filter(([name]) => !FOREIGN.test(name)))
  // npx adds its own temporary folders. The worker service would remember them.
  const path = (env['PATH'] ?? '').split(':').filter((entry) => !entry.includes('/node_modules/'))
  return { ...kept, PATH: path.join(':') }
}

const AGENT_KEY = /^(ANTHROPIC_|CLAUDE_CODE_(OAUTH_TOKEN|USE_))/

/** Variables that sign an agent in or choose its provider. */
export function agentKeys(env: NodeJS.ProcessEnv): Record<string, string> {
  return Object.fromEntries(
    Object.entries(env).filter((entry): entry is [string, string] => AGENT_KEY.test(entry[0]) && Boolean(entry[1])),
  )
}

/** What the worker service will see: systemd's variables and the settings file, not this shell. */
export async function serviceEnv(config: Record<string, string>): Promise<NodeJS.ProcessEnv> {
  const basic = ['HOME', 'LANG', 'LOGNAME', 'PATH', 'USER', 'XDG_RUNTIME_DIR']
  const env = Object.fromEntries(Object.entries(childEnv()).filter(([name]) => basic.includes(name)))
  const manager = (await run('systemctl', ['--user', 'show-environment'])).stdout
  return { ...env, ...agentKeys(parseSettings(manager)), ...agentKeys(config) }
}

const running = new Set<ChildProcess>()

/** Ctrl+C does not reach child programs while a spinner reads the keyboard. */
export function stopRunning(): void {
  for (const child of running) child.kill('SIGINT')
}

/** Runs a program without a shell. Never throws: a missing program is code 127. */
export function run(command: string, args: string[], cwd?: string, env = childEnv()): Promise<Result> {
  return new Promise((resolve) => {
    const child = spawn(command, args, { cwd, env, stdio: ['ignore', 'pipe', 'pipe'] })
    running.add(child)
    let stdout = ''
    let stderr = ''
    child.stdout.setEncoding('utf8').on('data', (text: string) => (stdout += text))
    child.stderr.setEncoding('utf8').on('data', (text: string) => (stderr += text))
    const finish = (result: Result) => {
      running.delete(child)
      resolve(result)
    }
    child.on('error', (error) => finish({ code: 127, stdout, stderr: error.message }))
    child.on('close', (code) => finish({ code: code ?? 1, stdout, stderr }))
  })
}

/** A step that cannot continue. The message is what the user reads. */
export class SetupError extends Error {}

export async function must(what: string, command: string, args: string[], cwd?: string): Promise<string> {
  const done = await run(command, args, cwd)
  if (done.code !== 0) {
    const output = (done.stderr || done.stdout).trim().split('\n').slice(-15).join('\n')
    throw new SetupError(`${what} failed.\n${output}`)
  }
  return done.stdout
}

export function readConfig(path: string): Record<string, string> {
  return existsSync(path) ? parseSettings(readFileSync(path, 'utf8')) : {}
}

function parseSettings(text: string): Record<string, string> {
  const values: Record<string, string> = {}
  for (const line of text.split('\n')) {
    const at = line.indexOf('=')
    if (at > 0 && !line.startsWith('#')) values[line.slice(0, at).trim()] = line.slice(at + 1).trim()
  }
  return values
}

/** The user unit of the worker, and the folder it runs. */
export function workerUnit(): { path: string; folder: string | undefined } {
  const config = process.env['XDG_CONFIG_HOME'] || join(homedir(), '.config')
  const path = join(config, 'systemd/user/ai-team-worker.service')
  if (!existsSync(path)) return { path, folder: undefined }
  const folder = /^WorkingDirectory=(.*)$/m.exec(readFileSync(path, 'utf8'))?.[1] ?? 'an unknown folder'
  return { path, folder: folder.replaceAll('%%', '%') }
}

export function compose(at: Layout, ...args: string[]): string[] {
  return ['compose', '--project-directory', at.current, '-f', join(at.current, 'compose.yaml'), ...args]
}
