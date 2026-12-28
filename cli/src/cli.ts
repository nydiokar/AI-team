#!/usr/bin/env node
import { readFileSync, realpathSync } from 'node:fs'
import { homedir } from 'node:os'
import { isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'
import * as ui from '@clack/prompts'
import { setTimeout as sleep } from 'node:timers/promises'
import { firstTask, runningSessions, waitForWorker, type Gateway } from './gateway.ts'
import { agentKeys, layout, readConfig, run, serviceEnv, SetupError, stopRunning, type Layout } from './host.ts'
import * as install from './install.ts'
import * as lifecycle from './lifecycle.ts'
import { AGENTS, loggedIn, preflight, type Agent } from './preflight.ts'

const HELP = `Usage: ai-team <command> [options]

Commands
  setup     Install AI-Team on this machine, start it and check that it works
  update    Update to the version of this command. Goes back by itself if the new version fails
  uninstall Remove the software. Settings, data and backups stay unless you use --purge
  link      Print the link to the web UI. It gives full control
  verify    Run one small agent task and check its result (uses your agent account)
  doctor    Check the settings, the services, the worker and the agent login

Options for setup
  --projects <folder>          Folder that holds your projects (default: ~/projects)
  --agents <list>              claude, codex or both (default: every one you are logged in to)
  --accept-unprompted-agents   Accept that agents act without asking first
  --save-agent-keys            Save a Claude key from this shell in the settings, for the worker
  --first-task <yes|no>        Run one small agent task at the end
  --from <folder>              Use release files from a folder instead of downloading them

Options for update
  --now                        Do not wait for working sessions. They are interrupted
  --from <folder>              As above

Options for uninstall
  --yes                        Do not ask
  --purge                      Also delete settings, data and backups
  --confirm-purge <folder>     Without a terminal: the install folder, to confirm --purge

Without a terminal, setup asks nothing: it needs --accept-unprompted-agents and runs no task
unless --first-task yes is given.`

const OPTIONS = {
  projects: { type: 'string' },
  agents: { type: 'string' },
  'accept-unprompted-agents': { type: 'boolean' },
  'first-task': { type: 'string' },
  'save-agent-keys': { type: 'boolean' },
  from: { type: 'string' },
  now: { type: 'boolean' },
  yes: { type: 'boolean' },
  purge: { type: 'boolean' },
  'confirm-purge': { type: 'string' },
  help: { type: 'boolean', short: 'h' },
  version: { type: 'boolean' },
} as const

type Checks = Parameters<typeof preflight>[1]
type Flags = ReturnType<typeof parseArgs<{ options: typeof OPTIONS; allowPositionals: true }>>['values']

const interactive = Boolean(process.stdin.isTTY && process.stdout.isTTY)

const STOPPED = 'Stopped before the end. Run the same command again to continue.'

/** A cancelled prompt ends the program. Nothing is half done at that point. */
function answer<T>(value: T): Exclude<T, symbol> {
  if (ui.isCancel(value)) {
    ui.cancel(STOPPED)
    process.exit(130)
  }
  return value as Exclude<T, symbol>
}

async function step<T>(title: string, work: () => Promise<T>): Promise<T> {
  if (!interactive) {
    ui.log.step(title)
    return work()
  }
  // On Ctrl+C the spinner ends the program itself, and with exit code 0.
  const interrupted = (): void => {
    stopRunning()
    process.exitCode = 130
    console.log(`\n${STOPPED}`)
  }
  process.once('exit', interrupted)
  const spinner = ui.spinner({ onCancel: () => process.exit(130) })
  spinner.start(title)
  try {
    const result = await work()
    spinner.stop(title)
    return result
  } catch (error) {
    spinner.error(title)
    throw error
  } finally {
    process.removeListener('exit', interrupted)
  }
}

function gatewayOf(at: Layout): Gateway {
  const config = readConfig(at.config)
  const token = config['DASHBOARD_TOKEN']
  const node = config['WORKER_NODE_ID']
  if (!token || !node) throw new SetupError(`No finished install was found in ${at.home}. Run: ai-team setup`)
  return {
    url: `http://127.0.0.1:${config['DASHBOARD_PORT'] || 9003}`,
    taskServer: `http://127.0.0.1:${config['MESH_TASK_SERVER_PORT'] || 9002}`,
    token,
    node,
  }
}

async function chooseProjects(at: Layout, flag: string | undefined): Promise<string> {
  const standard = join(homedir(), 'projects')
  const given =
    flag ??
    (interactive
      ? answer(
          await ui.text({
            message: 'Which folder holds your projects? Agents work on the folders inside it.',
            initialValue: standard,
          }),
        )
      : standard)
  const path = given.replace(/^~(?=\/|$)/, homedir())
  const projects = isAbsolute(path) ? resolve(path) : resolve(process.cwd(), path)
  if (projects === homedir() || projects === '/') {
    throw new SetupError('Choose a folder for projects, not your whole home folder or the root folder.')
  }
  if (`${projects}/`.startsWith(`${at.home}/`)) {
    throw new SetupError(`Choose a folder outside ${at.home}, so that uninstalling never touches your projects.`)
  }
  return projects
}

async function chooseAgents(flag: string | undefined): Promise<Agent[]> {
  const available = await loggedIn()
  if (!flag) return available
  const wanted = flag.split(',').map((name) => name.trim())
  const usable = AGENTS.filter((agent) => wanted.includes(agent) && available.includes(agent))
  if (usable.length !== wanted.length) {
    throw new SetupError(`--agents must name agents you are logged in to. Found: ${available.join(', ')}`)
  }
  return usable
}

/** The worker does not see this shell. Returns the keys that it needs from it, if any. */
async function keysForWorker(at: Layout, agents: Agent[], flags: Flags): Promise<Record<string, string>> {
  const visible = await loggedIn(await serviceEnv(readConfig(at.config)))
  const missing = agents.filter((agent) => !visible.includes(agent))
  if (missing.length === 0) return {}
  const keys = missing.includes('claude') ? agentKeys(process.env) : {}
  const names = Object.keys(keys).join(', ')
  if (missing.includes('codex') || !names) {
    throw new SetupError(`${missing.join(' and ')} is logged in only inside this shell. Log in with its own command.`)
  }
  const save =
    flags['save-agent-keys'] ??
    (interactive &&
      answer(
        await ui.confirm({
          message: `Claude is logged in only through ${names} in this shell, which the worker cannot see.\nSave it in ${at.config}, readable only by you?`,
        }),
      ))
  if (!save) {
    throw new SetupError(
      `The worker cannot use Claude yet. Run "claude auth login", or allow setup to save ${names} (--save-agent-keys).`,
    )
  }
  return keys
}

async function setup(flags: Flags, checks: Checks): Promise<void> {
  if (flags['first-task'] && !['yes', 'no'].includes(flags['first-task'])) {
    throw new SetupError('--first-task must be yes or no.')
  }
  const at = layout()
  const manifest = install.readManifest(flags.from)
  ui.intro(`AI-Team ${manifest.version} setup`)

  const installed = install.installedVersion(at)
  if (lifecycle.interruptedUpdate(at)) throw new SetupError('An update was interrupted. Run "update" again first.')
  if (installed && installed !== manifest.version) {
    throw new SetupError(`Version ${installed} is installed in ${at.home}. Use "update" instead of "setup".`)
  }
  // Data that an uninstall left behind.
  const last = installed ? undefined : install.lastRelease(at)
  if (last && last.schema_version > manifest.schema_version) {
    throw new SetupError(`The data in ${at.home} was used by version ${last.version}. Install that version or a newer one.`)
  }
  const problems = await step('Checking this machine', () => preflight(at, checks))
  if (problems.length > 0) {
    for (const { problem, fix } of problems) ui.log.error(`${problem}\n${fix}`)
    throw new SetupError('Nothing was changed. Fix the points above and run setup again.')
  }

  const existing = readConfig(at.config)
  const kept = Object.keys(existing).length > 0
  if (kept) ui.log.info(`Continuing with the settings in ${at.config}`)
  const projects = existing['WORKER_PROJECTS_ROOT'] ?? (await chooseProjects(at, flags.projects))
  const agents = (existing['WORKER_BACKENDS']?.split(',') as Agent[]) ?? (await chooseAgents(flags.agents))

  if (!kept) {
    ui.note(
      [
        `Agents:   ${agents.join(', ')}`,
        `Projects: ${projects}`,
        `Install:  ${at.home}`,
        '',
        'Agents can edit files and run any command as your user, without asking first.',
        'They are not limited to the projects folder.',
      ].join('\n'),
      'Before you continue',
    )
    const accepted =
      flags['accept-unprompted-agents'] ??
      (interactive && answer(await ui.confirm({ message: 'Allow agents to act without asking?', initialValue: false })))
    if (!accepted) {
      throw new SetupError(
        'Nothing was changed. Setup needs this permission to continue. Run the same command again to allow it' +
          (interactive ? '.' : ', with --accept-unprompted-agents.'),
      )
    }
  }

  const keys = await keysForWorker(at, agents, flags)

  await step('Downloading the release', () => install.unpack(at, manifest, flags.from))
  await step('Installing the worker packages', () => install.syncPackages(at, manifest))
  if (last && last.schema_version < manifest.schema_version) {
    const backup = await step('Backing up the existing data', () => lifecycle.snapshot(at, last))
    ui.log.info(`The new version changes the format of your data. A backup is in ${backup}`)
  }
  await step('Writing the configuration', () => install.configure(at, manifest, { projects, agents }))
  if (Object.keys(keys).length > 0) {
    await install.saveKeys(at, keys)
    if (kept) ui.log.warn('A worker that already runs sees the new key after: systemctl --user restart ai-team-worker')
  }
  const project = await install.createSampleProject(projects)
  await step('Downloading the image. This can take several minutes', () => install.pullImage(manifest))
  await step('Starting the gateway and task server', () => install.startServices(at))
  const gateway = gatewayOf(at)
  const started = await step('Starting the worker', async () => {
    const output = await install.startWorker(at)
    await waitForWorker(gateway)
    return output
  })
  const notice = started.indexOf('Its service settings changed.')
  if (notice >= 0) ui.log.warn(started.slice(notice).trim())

  const task =
    flags['first-task'] === 'yes' ||
    (!flags['first-task'] &&
      interactive &&
      answer(await ui.confirm({ message: `Run a first small task now? It uses your ${agents[0]} account once.` })))
  let failure = ''
  if (task) {
    try {
      await runFirstTask(gateway, project, agents[0] as Agent)
    } catch (error) {
      if (!(error instanceof SetupError)) throw error
      failure = error.message
    }
  }

  // Without a terminal the output often ends up in a log, where the token must not be.
  if (interactive) printLink(gateway)
  else ui.log.success('Print the link to the web UI with the command: link')
  if (failure) throw new SetupError(`AI-Team is installed and running, but the first task did not work.\n${failure}`)
  ui.outro('Setup is finished.')
}

async function runFirstTask(gateway: Gateway, project: string, agent: Agent): Promise<void> {
  const file = await step(`Running a first task with ${agent}`, () => firstTask(gateway, project, agent))
  ui.log.success(`The agent wrote ${file}:\n${readFileSync(file, 'utf8').trim().slice(0, 300)}`)
}

async function verify(): Promise<void> {
  const at = layout()
  const config = readConfig(at.config)
  const gateway = gatewayOf(at)
  await waitForWorker(gateway)
  const project = await install.createSampleProject(config['WORKER_PROJECTS_ROOT'] ?? '')
  await runFirstTask(gateway, project, (config['WORKER_BACKENDS'] ?? 'claude').split(',')[0] as Agent)
}

async function update(flags: Flags): Promise<void> {
  const at = layout()
  const manifest = install.readManifest(flags.from)
  const gateway = gatewayOf(at)
  ui.intro(`AI-Team update to ${manifest.version}`)
  const idle = async (): Promise<void> => {
    if (flags.now) return
    let working = await runningSessions(gateway)
    if (working > 0 && !interactive) {
      throw new SetupError(`${working} session(s) are working. Try again later, or use --now to interrupt them.`)
    }
    if (working === 0) return
    await step(`Waiting until ${working} working session(s) finish. Ctrl+C stops the update`, async () => {
      while (working > 0) {
        await sleep(5000)
        working = await runningSessions(gateway)
      }
    })
  }
  ui.log.success(await lifecycle.update(at, manifest, gateway, { step, idle, folder: flags.from }))
  ui.outro('Finished.')
}

async function uninstall(flags: Flags): Promise<void> {
  const at = layout()
  const personal = lifecycle.personalPaths(at)
  if (personal.length === 0 && !install.installedVersion(at)) throw new SetupError(`Nothing is installed in ${at.home}.`)
  ui.intro('AI-Team uninstall')
  const list = personal.join('\n')
  ui.note(
    `Removed: the worker service, the containers, the image and ${at.releases}\n` +
      `${flags.purge ? 'ALSO DELETED, and it cannot be undone:' : 'Kept:'}\n${list}\n\n` +
      'Working sessions stop. Your projects and your agent logins are not touched.',
    'Before you continue',
  )
  let confirmed: boolean
  if (flags.purge) {
    // A path cannot be typed by accident, and names what is about to go.
    const typed = interactive
      ? answer(await ui.text({ message: `To delete everything, type the folder: ${at.home}` }))
      : flags['confirm-purge']
    confirmed = typed === at.home
  } else {
    confirmed = flags.yes ?? (interactive && answer(await ui.confirm({ message: 'Uninstall?', initialValue: false })))
  }
  if (!confirmed) throw new SetupError('Nothing was changed. This was not confirmed.')
  await lifecycle.uninstall(at, step, flags.purge ?? false)
  ui.outro(flags.purge ? 'Everything was removed.' : 'Removed. Run setup again to continue with the same data.')
}

function printLink(gateway: Gateway): void {
  const remote = process.env['SSH_CONNECTION']
    ? '\n\nFrom another computer, first run this there and keep it open:\nssh -L 9003:127.0.0.1:9003 <this machine>'
    : ''
  ui.log.success(
    `Open this link to use AI-Team. It gives full control, so treat it like a password.\n${gateway.url}/#token=${gateway.token}${remote}`,
  )
}

async function doctor(): Promise<number> {
  const at = layout()
  if (!install.installedVersion(at)) throw new SetupError(`AI-Team is not installed in ${at.home}. Run: ai-team setup`)
  const done = await run(join(at.current, '.venv/bin/python'), [join(at.current, 'main.py'), 'doctor'], at.current)
  process.stdout.write(done.stdout)
  if (done.code !== 0 && !done.stdout) process.stderr.write(done.stderr)
  return done.code
}

function describe(error: unknown): string {
  if (!(error instanceof Error)) return String(error)
  const wrongOption = 'code' in error && String(error.code).startsWith('ERR_PARSE_ARGS')
  if (error instanceof SetupError || wrongOption) return error.message
  if (error.message === 'fetch failed' || error.name === 'TimeoutError') {
    const cause = error.cause instanceof Error ? ` (${error.cause.message})` : ''
    return `The connection failed${cause}. Check it and run the same command again.`
  }
  return `Unexpected error: ${error.stack}`
}

/** `checks` lets a test replace the ports and the processor type. */
export async function main(args: string[], checks: Checks = {}): Promise<number> {
  try {
    const { values, positionals } = parseArgs({ args, options: OPTIONS, allowPositionals: true })
    const command = positionals[0]
    if (values.version) {
      console.log(install.readManifest(values.from).version)
      return 0
    }
    if (values.help || !command || positionals.length > 1) {
      console.log(HELP)
      return values.help ? 0 : 2
    }
    if (command === 'setup') await setup(values, checks)
    else if (command === 'update') await update(values)
    else if (command === 'uninstall') await uninstall(values)
    else if (command === 'verify') await verify()
    else if (command === 'link') printLink(gatewayOf(layout()))
    else if (command === 'doctor') return await doctor()
    else throw new SetupError(`Unknown command: ${command}. Try: ai-team --help`)
    return 0
  } catch (error) {
    ui.log.error(describe(error))
    return 1
  }
}

if (process.argv[1] && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exitCode = await main(process.argv.slice(2))
}
