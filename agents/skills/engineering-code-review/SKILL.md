---
name: engineering-code-review
description: Review an AI-Team code, configuration, migration, test or CI change for material engineering defects. Use for worker self-review, the implementation-quality pass on a delivery, or a standalone diff review. Route packet critique and delivery acceptance to their existing harness workflows.
---

# Engineering code review

Assess whether the implementation behaves correctly and safely under its supported conditions. A delivery can satisfy its acceptance items while introducing a regression. Record engineering findings independently of the delivery verdict.

## Review the change

1. **Fix the review boundary.** Use the requested files or base and head. For a Manager or standalone PR review, resolve the committed head and compare it with the agreed base or its merge base for a branch diff. For a local review without a specified revision, include staged, unstaged and relevant untracked files. Record the revisions or worktree scope. Start with the diff and open callers, consumers and contracts only as needed to establish an affected behavior.
2. **Follow the behavior at risk.** For a local change, check the normal entry point, changed outcomes, edge cases and the nearest regression assertion. Consider type and error handling, resource cleanup and whether abstractions obscure an existing contract. For a change crossing a state, process, trust, async, protocol or release boundary, select the relevant row in [AI-Team review seams](references/review-seams.md). Trace input and identity through the owner and side effect to the observable result. Inspect the failure or interleaving that could break it, including old callers or stored data where supported. Prioritize material correctness, security, compatibility and resource failures over style.
3. **Use the cheapest discriminating check.** A clear source trace can establish a finding. Prefer a deterministic contract or focused assertion when it can resolve uncertainty. Use [running-targeted-tests](../running-targeted-tests/SKILL.md) for affected targets and inspect what the assertion actually observes. Keep historical or third-party diffs out of live services and use only inspected, hermetic checks. The repo prohibits local full suites, paid backend calls and e2e runs. When a cutover declares a retirement, layer or store invariant, use [architecture-pathway-audit](../architecture-pathway-audit/SKILL.md) against the reviewed revision. For competing paths, scope its graph pass to the implicated roots and confirm candidate findings in source. Use [checking-live-state](../checking-live-state/SKILL.md) only when an authorized review requires a deployment claim.
4. **Stop when the scoped evidence is sufficient.** Expand only to confirm or dismiss a concrete risk introduced or exposed by the change. Reuse matching verification evidence when its revision and coverage are demonstrable. State unverified seams and why they matter. Keep pre-existing issues outside the findings unless the change introduces a new consequence.

## Report

List confirmed findings in severity order. Use this format for each finding.

- **Critical · Blocking** for confirmed risks such as cross-boundary access, data loss or failure of a core path. **High · Blocking** for material regressions, contract breaks or uncontrolled resource use under supported conditions. **Medium · Blocking** for a bounded but real defect that should be corrected before shipping. **Optional** for a concrete improvement with no blocking defect.
- **Location and evidence** — changed file and line, plus the relevant caller, consumer, contract or check result.
- **Principle and consequence** — the violated invariant and a specific supported input, state or ordering that produces the wrong outcome.
- **Observable resolution** — the behavior or assertion that would demonstrate the fix.

Omit unsupported findings and preference-only suggestions. Return “No material findings in the reviewed scope” when appropriate, along with checks run and material coverage limits. Keep optional improvements separate. Self-review may fix within the worker's assignment and recheck the changed path. Manager review feeds engineering evidence into [reviewing-worker-deliveries](../reviewing-worker-deliveries/SKILL.md), which owns the acceptance workflow. Standalone review returns findings and evidence and requires a separate request to edit or publish. Packet and checkpoint governance remains in [adversarial review](../../../docs/harness/generators/adversarial_review.md).
