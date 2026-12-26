# Execution prompts

Copy only the relevant prompt and referenced design files into each fresh agent context. Do not provide the owner-only key to agents. Use the existing repository-native skills and conventions. The programme file contains track names but no held-out defect details.

## 01A — Skill author (isolated workspace)

Execute the authoring phase of `01-ai-team-formalization-skill.md` under the shared protocol in `00-programme.md`. You are building a generic Lean 4 formalization skill and reusable transition-verification library, not reviewing a target application. Do not inspect AI-Team implementation or incident history. Use synthetic examples only. Implement the actual skill, Lean source, runner, proof dependency checks, mutation demonstrations and learner walkthrough. Run them and preserve outputs. Freeze the deliverables with a commit/hash and report exact installation/use instructions. Stop before evaluation. Do not request or infer the held-out target. Everything needed can be found in .ai/context/lean-imp

## 01B — Baseline reviewer (fresh AI-Team context)

Review the existing AI-Team Gateway human-decision and task-resolution workflows end to end, including domain eligibility, backend transitions, API and user-visible actions. Use normal repository instructions and existing review/testing tools only. Inspect the current implementation and independently established contracts. Identify and reproduce logical inconsistencies or missing outcomes; distinguish confirmed defects from ambiguities. Do not change production code. Record commit, commands, findings and evidence. Timebox to 90 minutes. Freeze report before seeing any other review. Everything needed can be found in .ai/context/lean-imp

## 01C — Skill-assisted reviewer (separate fresh AI-Team context)

Review the existing AI-Team Gateway human-decision and task-resolution workflows end to end, including domain eligibility, backend transitions, API and user-visible actions. Use normal repository instructions plus the frozen generic formalization skill and library supplied by the owner. Apply the skill without modifying its generic obligations. Formalize the relevant actual behavior and independently established contracts, execute Lean verification and conformance checks, and reproduce any defects. Attribute findings to formal proof/counterexample, conformance testing or ordinary review. Do not change production code. Record commit, commands, findings and evidence. Timebox to 90 minutes. Freeze report before seeing any other review. Everything needed can be found in .ai/context/lean-imp

## 01D — Owner evaluation (after both reports frozen)

Compare both reports against the owner-only key in `01-private-evaluation.md`. This step may be delegated to a separate evaluator only after both reviewers have finished. Verify skill hash, equal snapshot and time budgets, isolation, contract evidence, counterexample and replay. Assign track verdict and incremental-value assessment. Do not revise the skill to improve the recorded result; any revision is a new experiment with a new held-out target. Everything needed can be found in .ai/context/lean-imp

## 02 — AI-Team unknown defect discovery

Execute `02-ai-team-defect-discovery.md` under `00-programme.md` in an isolated AI-Team worktree. Inspect actual contracts and implementation, rank candidate surfaces, freeze conventional-review baseline, then preregister meaningful obligations and formalize the selected surface in Lean 4. Seek concrete counterexamples or prove the obligations; replay counterexamples against production code using isolated tests. Exclude previously known findings from novelty claims; owner will provide exclusions or adjudicate novelty after reports are frozen. Do not manufacture defects or weaken specifications. Deliver runnable verification, evidence, attribution, learner walkthrough and verdict. Stop at acceptance or budget; no production fixes or deployment. Everything needed can be found in .ai/context/lean-imp

## 03 — Flow Markets verified foundations

Execute `03-flow-markets-foundations.md` under `00-programme.md` in an isolated Flow Markets worktree. Inspect actual ingestion, persistence, snapshot and research contracts. Implement and execute bounded Lean 4 verification of temporal integrity and partition/merge integrity; add a backtesting arithmetic primitive only if its contract is sufficiently defined and budget remains. Reuse mathematical lemmas across operations. Establish conformance with current code where possible, reproduce any existing defects, and distinguish proposed future specifications from verified current behavior. Produce a reusable repository-native skill, pinned verification runner, mutation evidence, proof/assumption inventory and learner walkthrough. Do not implement the backtester, replace runtime logic, modify production behavior or deploy. Stop at acceptance or budget.
