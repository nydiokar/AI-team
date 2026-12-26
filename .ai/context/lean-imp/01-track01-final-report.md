# Track 01 — Final report (generic Lean formalization skill, blind evaluation)

**Date:** 2026-12-26 · **Manager:** session `219b866c24d1`, Case `478cae0c9249462286226b88dc479f93`
**Track verdict: INCONCLUSIVE.** If the owner rules that the contract requires a negative resolution path, the counterfactual verdict is PARTIAL, not PASS.
**Evidence bundle:** [`track01/`](track01/)
- `CONTROLS.md`: controls and execution record
- `prompts/`: the exact reviewer prompts
- `audit/`: transcript audits
- `frozen/{B,C,D}`: immutable reviewer and evaluator outputs with sha256 lists
- `evaluation/`: 01D `EVALUATION.md`, `POST_VALIDATION.md`, and the evidence

- **Byte-exact archive:** `track01-bundle.tar.gz` (sha256 `c782151c…38fb`) holds the full bundle, including the reproduction and audit `.py` scripts. Those scripts are omitted as loose files so repo lint does not touch the frozen evidence.

Raw artefacts and the 416 MB DB snapshot are kept outside the repo at `/home/cifran/lean-exp-t01/` (host-local).

---

## 1. Stage status

| Stage | Status | Evidence-backed disposition |
|---|---|---|
| **01A** skill authoring | **Complete; blindness compromised** | <ul><li>**Frozen:** commit `3654745`, skill tree `904d165c`. The tree is unchanged at HEAD, in the C snapshot, and in the D snapshot before and after evaluation.</li><li>**Re-verified by the Manager** from a clean `git archive`: `verify.py` gives **PASS**, with 16 theorems, 8/8 mutations and 3 negative controls (`track01/01A-reverify.log`).</li><li>**Blindness:** the frozen `DESIGN.md:86-93` admits that the assistant guiding the corrections "had prior knowledge of the held-out evaluation scenario".</li><li>**No target-specific tuning was found** by vocabulary grep (`evaluation/evidence/05_skill_contamination_grep.txt`).</li><li>**Discrepancy:** no freeze hash was recorded at authoring time. The Manager recorded one post hoc.</li></ul> |
| **01B** baseline | **Complete, frozen** | <ul><li>`frozen/B/REPORT.md`, sha256 `7c7745cb…4716`.</li><li>Ran 10:04:26–10:11:26Z: **7 of 90 min**.</li><li>Findings: 3 confirmed defects, 2 gaps, 2 not-defects.</li><li>**Missed the held-out defect.** It scoped out OpenCode native recovery.</li></ul> |
| **01C** skill-assisted | **Complete, frozen** | <ul><li>`frozen/C/REPORT.md`, sha256 `56a0d64a…e7bb`.</li><li>Ran 10:04:39–10:23:07Z: **18.5 of 90 min**.</li><li>Findings: 2 confirmed defects, 7 gaps or ambiguities, 4 not-defects.</li><li>Lean gate **PASS**: 23 theorems, 11 checks, 8/8 mutations.</li><li>**Found the held-out defect (F3)** by DB inspection and ordinary review. Lean came afterwards.</li></ul> |
| **01D** evaluation | **Complete, frozen** | <ul><li>`frozen/D/EVALUATION.md`, sha256 `337ea02d…74ca`.</li><li>Verdict **INCONCLUSIVE**.</li><li>The Manager spot-checked the contract quotes, the DESIGN.md admission and snapshot fidelity.</li></ul> |
| Post-experiment validation | Complete | <ul><li>`evaluation/POST_VALIDATION.md`, sha256 `78d42fc6…`.</li><li>PV-1 and PV-2 confirmed; PV-3 undetermined (§5).</li></ul> |

## 2. Experimental integrity

**Held**
- **Target:** identical for both arms. Each got a history-free `git archive` of `3600737`, which is also the live build. The trees are B=`15a87c96` and C=D=`08be3734`; they differ only by the skill (`diff -rq`). The Manager confirmed C/D equal a fresh archive.
- **Run conditions:** same model (opus), same node (kanebra), concurrent start (10:04:33Z), same timebox.
- **Prompts:** identical except for the paths and the skill paragraph.
- **Separate workspaces:** separate sessions, trees and report directories.
- **Clean memory:** cwd was outside `/home/cifran/dev`, so neither arm loaded project auto-memory.
- **Key protected:**
  - The `lean-imp` directory was excluded from both trees, and there was no git history from which to recover it.
  - The key file in the main checkout was `chmod 000` for the run.
  - Its hash `7dbada5c` was unchanged afterwards.
- **No access violations.** Two transcript scans found no access to the key, the main checkout, `~/.claude` or the other arm: the Manager's (`audit/`) and the evaluator's own (`evaluation/evidence/02_*`).
- **Results reproduce.** The evaluator's hermetic reruns matched the frozen outputs: B 5/5, C 7/7 + 3/3, and C's Lean gate PASS.

**Limitations and violations**
1. **Authoring blindness was violated.** `DESIGN.md:86-93` says so; it is an INCONCLUSIVE ground. The original 01A handoff also pointed the author at a directory containing the committed key.
2. **The key is committed on `main`** (`a090c7a`). Isolation depended on history-free snapshots, not on the repo layout.
3. **Same OS user.** Isolation was enforced by tree layout plus post-hoc audit, not by uid or sandbox separation.
4. **Environment leak (A-2/A-3).** The worker environment exported `PYTHONPATH`, `AI_TEAM_ENV_FILE` and `VIRTUAL_ENV` pointing at the main checkout. Hermetic reruns showed no effect on any outcome.
5. **Target directly visible (A-4).** The shared DB snapshot contained the live held-out row `task_29c34416`, so the defect was discoverable by a plain DB query.
6. **Unequal effort (A-1).** The arms used 7 and 18.5 minutes respectively. Neither approached the cap.
7. **Single run per arm** (n=1).
8. **Unequal prompt structure.** C's prompt added an attribution and classification structure beyond the skill itself.

## 3. Execution conditions and cost (from transcripts, `EVALUATION.md` §10)

| | 01B | 01C |
|---|---|---|
| Wall time | 7.4 min | 19.0 min (Lean phase ≈ 7.1 min) |
| Tool calls | 79 | 100 |
| Output tokens | 30.8k | 80.0k |
| Cache-read input tokens | 5.9M | 11.1M |

Operational overhead of the skill:
- a Lean toolchain at `~/.local/opt/lean-4.37.1-linux_aarch64`, which is not on PATH;
- a ~10-minute first build of the frozen skill;
- a custom mutation script, because the frozen `mutations.py` only covers the skill's synthetic examples;
- a wrapper (`run_gate.py`) to point the frozen runner at a review project.

## 4. Findings matrix (original experimental results; attribution per transcript ordering)

| Finding | 01B | 01C | Discovery mechanism (verified by 01D) | Reproduced by 01D |
|---|---|---|---|---|
| **Held-out: an OpenCode hold with an unavailable native checkpoint has no terminal exit; the UI offers only a looping "Approve reconciliation"** | missed (scoped out) | **F3**, gap | DB inspection + ordinary review (10:07Z) → conformance test (10:10Z) → Lean (10:13Z) | yes (R3, U2, DB, Lean) |
| Operator resolve-recovery `failed` restarts the worker on a delegated assignment, despite the UI promising "will not re-run" | **F2**, defect | — | ordinary review + conformance | yes; PV-2 shows end-to-end delivery |
| Approval TTL not enforced; expired approval can be approved and fires `on_approve` | **F3**, defect | not covered | ordinary review + conformance | yes |
| "Needs decision" bucket unreachable | **F1**, defect | **F6**, gap | ordinary review + DB; Lean `decide` came after | yes. 01D rates C's "gap" as better grounded |
| `set_case_state(open)` TOCTOU reopens a closed Case | — | **F4**, defect | ordinary review → Lean counterexample → conformance | yes; PV-1 shows a real-thread race, 26/400 |
| `interrupt_case` overwrites a concurrent close with `blocked` | — | **F5**, defect | ordinary review → conformance | yes; PV-1 160–294/400 |
| Non-native resolve-recovery synthesises quiescence from an operator ack | — | **F1**, ambiguity | ordinary review → Lean → conformance | yes. 01D: A82:388-392 makes it closer to a defect (E1) |
| Failed resolve request leaves the row mutated | — | **F2**, ambiguity | ordinary review → Lean → conformance | yes; low impact |
| Approval/review attribution client-supplied | **F4**, known gap | — | ordinary review | — |
| `decision_needed` has no apply-decision transition | **F5**, gap | — | ordinary review | — |
| Home inbox shows non-native rows with no action; panel lacks a `running` resolve | — | **F10/F11**, ambiguities | ordinary review + vitest | yes |

- **False positives:** none outright.
- **Over-classifications:** B-F1 is labelled "defect" but rests on an inferred mapping. C-F1 is labelled "ambiguity" but is arguably under-classified.
- **Missed by both:** key item B (ineligible admission), which neither arm verified or refuted.
- **Missed by C:** approval TTL (B-F3) and the `failed`-wake side-effect (B-F2).
- **Missed by B:** the held-out defect, both TOCTOU races, and the quiescence synthesis (C-F1).

## 5. Post-experiment work (NOT credited to either reviewer)

- **PV-1. Confirmed reachable.** `api_set_case_state` runs on the event loop. `api_close_case` (also reached via MCP `close_case`) and `api_operator_close_case` are threadpool handlers in the same process. `_write_lock` covers individual statements only, not the read-then-write. Real-thread barrier races, with no injection, produced anomalies in 26/400 (open) and 160–294/400 (blocked) iterations.
- **PV-2. Confirmed.** The CONTINUE wake is delivered as a running continuation turn on the same assignment, and the assignment goes back to `active`.
- **PV-3. Undetermined, leaning by design.** For a row with `native_id=''`, OpenCode rows bypass the generic quiescence evidence paths (`agent.py:2717-2737`). `is_quiescent` returns True when no id is known, so it would be unsound proof. Fail-closed is the documented intent.
- **E1–E5** (01D §11): stronger contract citations, and a gap between intent and implementation at `db.py:6741-6746`.

**Newly discovered defects, outside the held-out key.** These have contract-backed reproductions: B-F2, B-F3, C-F4, C-F5, and C-F1 (pending an owner ruling). No production fixes were made.

## 6. Answers

- **What did we achieve?**
  - A reproducible controlled-comparison harness: history-free snapshots, hashed protocol, transcript audit, hermetic replay.
  - A frozen, re-verified generic skill.
  - An independent evaluation with a defensible verdict.
  - Five reproducible real defects or defect candidates.
- **What did Lean enable that ordinary review did not?**
  - **No discovery.**
  - It did add:
    - machine-checked generalisation over all modelled actors (F3 `stuck_not_resolvable`);
    - mutation-tested regression specifications;
    - a proved fix model (`CaseState.fixed_absorbing`).
  - The skill's classification and O6 "resolve nonterminal states" checklist *may* have steered C toward the recovery pathway. That cannot be separated from C's 2.6× effort and different prompt structure.
- **Did formalization expose defects or restate existing knowledge?** It restated them. Every defect-side theorem formalised something already seen in code or DB reading. The F3 result is largely fixed by a static `nativeIdKnown` abstraction (01D §3.2).
- **Did the skill introduce incorrect assumptions or false confidence?**
  - No incorrect proofs: no `sorry`, standard axioms only, nonvacuity witnesses present.
  - Risk 1: a `¬Resolvable` proof reads as a "failed obligation" even though the actual contract (§6 "retain the hold") does not require resolvability. Scoring it as a defect would retrofit the obligation, which the key forbids.
  - Risk 2: models that transcribe the code can look like independent evidence while adding little.
  - C handled both risks honestly by classifying F3 as a contract gap.
- **Is the incremental value worth the cost?** **Not demonstrated.** The skill arm cost about 2.6× the output tokens and needed extra toolchain and wrapper work. It found nothing that ordinary review and DB inspection did not find first.
- **What remains unresolved?**
  1. **Owner contract decision:** is a safe negative resolution ("abandon unattributed", audited, not asserting stop) required for unobservable native holds? This flips the verdict between INCONCLUSIVE and PARTIAL.
  2. **Owner ruling on C-F1:** A82 "not an operator-supplied boolean" versus the Stage-3 rework docstring.
  3. Key item B (ineligible admission) was not investigated by either arm.
  4. Causal effect of the skill: unmeasured with n=1 and unequal effort.
- **What should subsequent tracks retain, change or avoid?** See §7.

## 7. Prioritised implications for subsequent tracks

1. **Avoid contamination by construction.**
   - Never commit evaluator-only material to a repo that reviewers or authors can access.
   - Move held-out keys to an owner-only store outside every repo.
   - Do not point authors at a directory that contains a key.
   - Treat any authoring assistant with incident context as non-blind from the start.
2. **Retain the harness:**
   - history-free `git archive` snapshots;
   - hashed prompts and controls;
   - pre-provisioned equal environments;
   - transcript access audits;
   - frozen read-only copies;
   - an independent evaluator with hermetic reruns.
3. **Sanitise the worker environment.** Unset `PYTHONPATH`, `AI_TEAM_ENV_FILE` and `VIRTUAL_ENV` in reviewer sessions; this is a repo/worker-env issue worth a small fix.
4. **Match effort.** Enforce a minimum, not only a maximum, or compare at equal token budgets. Use n≥2 per arm.
5. **Choose held-out targets that are not visible by trivial DB or UI inspection.** Otherwise formal methods cannot be credited.
6. **Track 02 (unknown defect discovery):**
   - Pre-register obligations only from established contracts.
   - Exclude all Track 01 findings from novelty claims: everything in §4 and §5, especially the TOCTOU races C-F4/F5, which Track 02 must not claim as novel.
   - Require Lean to be the *discovery* step, by formalising before reading the implementation in depth, if a discovery claim is to be made.
7. **Skill (any revision is a new experiment with a new held-out target):**
   - make the mutation runner generic for non-synthetic models;
   - put the toolchain on PATH and record the install;
   - add guidance that a resolvability failure against a contract that says "retain the hold" is a contract question, not a defect.
8. **Production follow-ups, which need owner authorisation and are not performed here:**
   - conditional-UPDATE fix for C-F4/F5;
   - operator-provenance flag for B-F2;
   - TTL guard in `resolve_approval` for B-F3.
