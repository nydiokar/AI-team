---
name: engineering-code-review
description: Apply experienced engineering judgment when implementing, self-reviewing, or reviewing code, tests, interfaces, dependencies, or CI. Use this skill to choose a sound implementation and identify material defects in a diff.
---

# Engineering code review

## Establish current facts

Identify the supported runtime and dependency versions from manifests, locks, build configuration,
and the environment that will execute the change. A local install may differ from CI or deployment.
For an unfamiliar or version-sensitive API, check the installed signature, types, or source and its
supported behavior. Use authoritative documentation for that version when local evidence is
insufficient. Compare project docs and historical examples with the active caller and configuration.
Resolve material discrepancies or report the uncertainty. Prefer a current, non-deprecated API
compatible with the supported versions. Never upgrade a dependency merely to make generated code
work. For an established local pattern, the adjacent implementation and test may supply enough
evidence.

## Decisions that prevent defects

- **Find the authority before adding code.** Follow the normal entry point from input to the
  writer or decision-maker and on to its consumer. Reuse that owner. Every abstraction must
  remove demonstrated complexity. Prefer explicit inputs, named identities and units, guard clauses,
  and a clear happy path. Leave unrelated code alone.
- **Preserve contracts across seams.** Check actual boundary values, including missing versus null,
  old records, enum additions, and units. Static types and schema declarations do not validate
  runtime data. Make mutually dependent durable changes atomic. Fence stale writers with a
  revision or ownership check. Preserve supported callers and rollout order.
- **Keep failure truthful.** Unavailable, empty, stale, and partial are distinct. Catch failures
  where they can be handled or translated. Preserve causes internally and return stable, bounded
  reasons that let consumers choose the next action. Review changes that turn errors into success,
  a granted prerequisite, or a cache miss.
- **Treat identity as a security boundary.** Authentication establishes the caller's identity or
  credential scope. Check resource, action, and ownership separately at the authority. Validate
  untrusted data before use. Verify wrong-actor denial with no mutation. Keep secrets out of
  code, client bundles, logs, errors, CI output, and review excerpts.
- **Own work until it settles.** Caller cancellation does not establish termination. Hold the
  permit or claim for actual work, including any remaining thread, process, or durable effect.
  Bound bytes, concurrency, and duration at consumption. After a timeout, an effect may already
  have happened. Reconcile by stable identity before retrying and enforce idempotency at the writer.
- **Demand proof of behavior.** A regression test should fail with the defect restored. Prove the
  affected behavior through real wiring at the changed seam. Mock out-of-process dependencies and
  clocks without inventing missing methods, convenient states, or successful writes. Assert the
  observed output and durable effects. Formatter, type checker, and CI success prove only what
  they exercise.

## Apply it

1. **Before editing**, state the intended behavior, affected contract, and most plausible failure
   or interleaving. Choose the smallest change that preserves ownership. Decide which observation
   would distinguish the change from the defect. Resolve high-consequence uncertainty before
   choosing the implementation.
2. **Review the actual change.** Pin the base and head, or inspect staged, unstaged, and relevant
   untracked changes. Inspect the nearest caller and consumer. Follow the risky path across
   boundaries only as far as needed to establish the consequence. Run the cheapest discriminating
   check, starting with focused tests and check-only tooling. Compare a surprising failure at the
   base before attributing it to the change.
3. **Report actionable findings.** Lead with blocking defects in severity order, then optional
   improvements with concrete benefit. Give `path:line`, the violated contract, a reachable
   scenario, its consequence, and an observable fix. Separate confirmed findings from uncovered
   behavior and task acceptance. Report checks and limits, including when no material defect is
   found. Example: `handler.py:71` releases a work permit when the request disconnects. Its
   executor thread is still writing. Hold the writer open, cancel the waiter, and confirm the
   next request remains outside the saturated pool until the write settles.

Before running AI-Team tests, use `running-targeted-tests` to select explicit, inspected
targets. Full local Python suites, paid backends, and live e2e are prohibited in review.

## Load only relevant detail

The core applies by itself. Read only the named section of [Engineering details](references/engineering.md)
when the change triggers it. Skip the remaining sections.

- **Python** for changes to typing, imports, exceptions, or resource ownership.
- **TypeScript and UI** for wire types, hooks, event streams, or frontend state and interactions.
- **Runtime boundaries** for I/O, authorization, persisted effects, concurrency, or retries.
- **Verification** for new tests, generated output, executable examples, or an unproven
  cross-layer claim.
- **Dependencies and CI** for manifest, workflow, build, or rollout changes.

In AI-Team only, read the matching section of [AI-Team review seams](references/review-seams.md)
when touching shared state or Cases, durable or native work, external service boundaries,
frontend state, or build and rollout. Read **AI-Team verification** when choosing test commands
or checking a declared architectural invariant.

Adapted from [Anthropic's Cookbook reviewer](https://github.com/anthropics/claude-cookbooks/blob/f2de38eee4a862419700643a7b72ee6821a3155f/.claude/agents/code-reviewer.md).
See [LICENSE](LICENSE) for the upstream MIT notice.
