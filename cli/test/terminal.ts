// Runs the command in a process of its own, for tests that need a real terminal.
import { main } from '../src/cli.ts'

process.exitCode = await main(process.argv.slice(2), { arch: 'x64', ports: [] })
