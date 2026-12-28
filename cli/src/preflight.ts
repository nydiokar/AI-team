// Read-only checks before anything is downloaded or changed.
import { existsSync, realpathSync } from 'node:fs'
import { statfs } from 'node:fs/promises'
import { createServer } from 'node:net'
import { homedir } from 'node:os'
import { readConfig, run, serviceEnv, workerUnit, type Layout } from './host.ts'

export interface Problem {
  problem: string
  fix: string
}

export type Agent = 'claude' | 'codex'
const LOGIN: Record<Agent, { status: string[]; fix: string }> = {
  claude: { status: ['auth', 'status'], fix: 'claude auth login' },
  codex: { status: ['login', 'status'], fix: 'codex login' },
}
export const AGENTS = Object.keys(LOGIN) as Agent[]
const MIN_UV = [0, 13, 16]
const MIN_FREE_GB = 3

function atLeast(text: string, minimum: number[]): boolean {
  const found = /(\d+)\.(\d+)\.(\d+)/.exec(text)?.slice(1).map(Number)
  if (!found) return false
  for (const [i, want] of minimum.entries()) {
    const have = found[i] ?? 0
    if (have !== want) return have > want
  }
  return true
}

export async function loggedIn(env?: NodeJS.ProcessEnv): Promise<Agent[]> {
  const results = await Promise.all(AGENTS.map((agent) => run(agent, LOGIN[agent].status, undefined, env)))
  // The output can name the account, so only the exit code is used.
  return AGENTS.filter((_, i) => results[i]?.code === 0)
}

async function dockerProblem(): Promise<Problem | undefined> {
  const docker = await run('docker', ['version', '--format', '{{.Server.Version}}'])
  if (docker.code === 127) {
    const fix = 'Install Docker Engine: https://docs.docker.com/engine/install/'
    return { problem: 'Docker is not installed.', fix }
  }
  if (docker.code !== 0) {
    return /permission denied/i.test(docker.stderr)
      ? {
          problem: 'Your user may not use Docker.',
          fix:
            'An administrator can run: sudo usermod -aG docker <your user>\n' +
            'Then log out and in again. Members of that group have full control of the machine.',
        }
      : { problem: 'Docker is not running.', fix: 'sudo systemctl start docker' }
  }
  if (!atLeast((await run('docker', ['compose', 'version', '--short'])).stdout, [2, 0, 0])) {
    const fix = 'Install it: https://docs.docker.com/compose/install/linux/'
    return { problem: 'Docker Compose v2 is not installed.', fix }
  }
  return undefined
}

function inside(folder: string, path: string): boolean {
  const roots = existsSync(folder) ? [folder, realpathSync(folder)] : [folder]
  return roots.some((root) => path.startsWith(`${root}/`))
}

/** Another AI-Team on this machine. Setup would replace its containers or its worker. */
async function otherInstall(at: Layout): Promise<{ problems: Problem[]; ours: boolean }> {
  const problems: Problem[] = []
  const advice =
    'Setup stops here to protect it. Use another machine. Only if you no longer need that install, stop it with:\n' +
    'docker compose -p ai-team down\n' +
    'systemctl --user disable --now ai-team-worker\n' +
    `rm ${workerUnit().path}\n` +
    'Its data folder stays, but setup does not take the data over.'
  const listed = await run('docker', ['compose', 'ls', '--all', '--format', 'json'])
  let projects: { Name: string; ConfigFiles: string }[] = []
  try {
    projects = JSON.parse(listed.stdout)
  } catch {
    if (listed.code === 0) problems.push({ problem: 'Could not list the Docker projects.', fix: advice })
  }
  const running = projects.find((project) => project.Name === 'ai-team')
  const ours = running !== undefined && inside(at.home, running.ConfigFiles)
  if (running && !ours) {
    problems.push({ problem: `AI-Team already runs here, from ${running.ConfigFiles}.`, fix: advice })
  }

  const owner = workerUnit().folder
  if (owner && owner !== at.current) {
    problems.push({ problem: `A worker service already exists, for ${owner}.`, fix: advice })
  } else if (!owner || (await run('systemctl', ['--user', '--quiet', 'is-active', 'ai-team-worker'])).code !== 0) {
    const worker = await run('pgrep', ['-f', 'python[0-9.]* ([^ ]*/)?worker_main\\.py'])
    if (worker.code === 0) {
      problems.push({ problem: 'An AI-Team worker already runs on this machine.', fix: advice })
    }
  }
  return { problems, ours }
}

function portIsFree(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const server = createServer()
    server.once('error', () => resolve(false))
    server.listen(port, '127.0.0.1', () => server.close(() => resolve(true)))
  })
}

export async function preflight(
  at: Layout,
  { ports = [9001, 9002, 9003], arch = process.arch as string } = {},
): Promise<Problem[]> {
  if (process.platform !== 'linux' || arch !== 'x64') {
    const fix = 'Releases support Linux on x86_64 only. Build from source instead, see the Quick Start.'
    return [{ problem: `This machine is ${process.platform} ${arch}.`, fix }]
  }
  if (process.getuid?.() === 0) {
    return [{ problem: 'This is the root user.', fix: 'Run setup as the user that will use the agents, without sudo.' }]
  }
  const problems: Problem[] = []
  const docker = await dockerProblem()
  if (docker) problems.push(docker)

  const uv = await run('uv', ['--version'])
  if (uv.code !== 0 || !atLeast(uv.stdout, MIN_UV)) {
    problems.push({
      problem: `uv ${MIN_UV.join('.')} or newer is needed.`,
      fix: 'Install or update it: https://docs.astral.sh/uv/getting-started/installation/',
    })
  }
  for (const tool of ['git', 'tar']) {
    if ((await run(tool, ['--version'])).code !== 0) {
      problems.push({ problem: `${tool} is not installed.`, fix: `sudo apt install ${tool}` })
    }
  }
  if ((await run('systemctl', ['--user', 'show-environment'])).code !== 0) {
    problems.push({
      problem: 'Your systemd user session is not available, so the worker cannot run as a service.',
      fix: 'Log in directly as this user, not through su or sudo.',
    })
  }
  // A key saved by an earlier run counts, even when this shell does not have it.
  const saved = await serviceEnv(readConfig(at.config))
  if ((await loggedIn()).length === 0 && (await loggedIn(saved)).length === 0) {
    problems.push({
      problem: 'No agent is installed and logged in.',
      fix: `Install Claude Code (https://code.claude.com/docs/en/setup) and run: ${LOGIN.claude.fix}`,
    })
  }
  const other = await otherInstall(at)
  problems.push(...other.problems)
  if (!other.ours && other.problems.length === 0) {
    for (const port of ports) {
      if (!(await portIsFree(port))) {
        problems.push({
          problem: `Port ${port} is in use by another program.`,
          fix: `Find it with: ss -ltnp 'sport = :${port}'`,
        })
      }
    }
  }
  const disk = await lowDisk(homedir())
  if (disk) problems.push(disk)
  return problems
}

/** A disk that fills up during an install leaves files that are cut off, without an error. */
export async function lowDisk(folder: string): Promise<Problem | undefined> {
  const disk = await statfs(folder)
  if (disk.bavail * disk.bsize >= MIN_FREE_GB * 1e9) return undefined
  return { problem: `Less than ${MIN_FREE_GB} GB of disk space is free.`, fix: 'Free some space.' }
}
