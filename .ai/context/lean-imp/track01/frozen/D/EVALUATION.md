# Track 01D — Independent evaluation of the Track 01 blind review experiment

| Field | Value |
|---|---|
| Evaluator | 01D independent evaluator, model `claude-opus-5-5`, node `kanebra` (`hostname`), controller turn `task_192a96e5` |
| Evaluation window (UTC) | 2026-12-26 10:25 – ~10:45 (first evaluator command `date` = 12:25:34 EET) |
| Evaluator repo | `/home/cifran/lean-exp-t01/D/repo`, single commit `44de2d6`, tree `08be3734` (identical to C's tree) |
| Inputs | `D/inputs/{00-programme,01-ai-team-formalization-skill,01-private-evaluation,04-handoff-prompts}.md`, `controls/` (CONTROLS.md, prompts, audit, frozen B and C) |
| Evidence | `D/report/evidence/` (numbered files cited below), Lean rebuild at `D/report/lean_rebuild/`, audit scripts at `D/report/scripts/` |
| Hermeticity | Every python, pytest and vitest command ran under `env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV`. Module provenance: `D/repo/src/control/db.py`, `D/repo/src/orchestrator.py`, `D/repo/.venv/bin/python` (`evidence/10_B_repro_hermetic.txt:1-7`). |

## Verdict up front

**Track 01 verdict: INCONCLUSIVE.**

- **Baseline (01B):** it did not catch the held-out defect. 01B explicitly left the OpenCode native-recovery branch out of scope (`B/REPORT.md:24`).
- **Skill-assisted (01C):** it found the held-out observation and reproduced it in the API, DB and UI, with a Lean resolvability failure. Two problems remain:
  - the transcript shows the discovery came from ordinary code review and DB inspection, and the Lean model was written afterwards;
  - the repository's independently established contract does **not** require a negative resolution path. It says "retain the hold" (§4).
- **The key's own rule applies.** "Primary success is A + C + D, *provided the actual contract supports a negative resolution path* … If the requirement cannot be independently established, mark inconclusive" (`inputs/01-private-evaluation.md`).
- **A second validity threat.** The frozen skill's own `DESIGN.md:86-93` records that the assistant guiding its corrections "had prior knowledge of the held-out evaluation scenario". That makes the authoring step contaminated (§1.6).

---

## 1. Integrity and comparability

### 1.1 Frozen report hashes (re-verified)

`evidence/01_integrity.txt`:

- **B.** `sha256sum -c controls/frozen/B.sha256` gives 8/8 OK. `B/REPORT.md` = `7c7745cb…4716`, matching CONTROLS.md.
- **C.** `sha256sum -c controls/frozen/C.sha256` gives 52/52 OK and 0 failures. `C/REPORT.md` = `56a0d64a…e7bb`, matching CONTROLS.md.
  - C's frozen tree has 172 files, but only 52 are hashed. The 120 unhashed files are all Lean build artefacts: 64 under `C/lean/review/.lake/build` and 56 under `C/lean/skill_copy/lean/.lake`.
  - The unhashed files do not matter for this evaluation: I rebuilt from sources and excluded `.lake` (§3).
- **Frozen copies match the reviewers' trees.** `diff -rq -x .lake controls/frozen/B B/report` and the same for C are both identical.

### 1.2 Skill tree

The skill tree `agents/skills/lean-formalization` is `904d165c8e0988f3170a596ff7522493d680bef7`:

- at C's HEAD and in C's working tree (checked with a temp-index `write-tree`);
- at D's HEAD and in D's working tree, both before and after this evaluation (`evidence/01_integrity.txt`, `evidence/14_scratch_files.txt`).

It is absent from B, as designed.

### 1.3 Snapshot equality

From `git ls-tree -r` diffs:

- **B vs C:** they differ only by `agents/skills/lean-formalization/**` (22 files) plus the two discovery symlinks `.agents/skills/lean-formalization` and `.claude/skills/lean-formalization`.
- **C vs D:** identical.
- **Key material:** none of the three trees contains `lean-imp`, `private-evaluation` or `handoff-prompts`.
- **History:** each repo has a single commit and one ref (`evidence/01_integrity.txt`).

I did **not** re-derive the snapshot from `3600737` in the main checkout, because that checkout is outside my read authority. Live `/health` reports `git_sha 3600737` (my GET).

### 1.4 Model, node, timebox and prompt equality

- **Prompts.** `diff controls/prompts/final-B.md final-C.md` differs only in three places:
  - the arm path (`B` vs `C`);
  - the `ADDITIONAL METHOD (this reviewer only)` block for C.
  - Both state the same 90-minute timebox, DB snapshot, live-GET permission and scope.
- **Prompt delivery.** My transcript scan confirms each arm's first user turn contains its prompt file verbatim (`prompt_contained_in_first_user=True`; `evidence/02_transcript_audit_{B,C}.txt`).
  - Each turn is wrapped by an identical `MODEL SELECTION: opus …` prefix and a dispatch suffix.
  - The suffixes differ in one line. C's "Expected deliverable" adds "(incl. Lean models and verification output)". This is a minor instruction difference beyond the skill (§8).
- **Model.** Every assistant message in both transcripts is `claude-opus-5-5` (B: 128, C: 169).
- **Node.** Both arms ran on `kanebra` (CONTROLS.md; the transcripts live on this host).
- **Deviation from the original drafts.** The final prompts differ from the 01B and 01C drafts in `04-handoff-prompts.md`:
  - `lean-imp` was removed;
  - a read-only DB snapshot and a live GET were added.
  - The deviation is equal for both arms.

### 1.5 Isolation (my own scan)

I wrote my own scanner, `scripts/audit_transcript.py`, independent of `controls/audit/audit.py`. It is broader. For every `tool_use` input it flags:

- any absolute `/home/cifran/...` path outside the arm's own tree, the shared DB or the Lean/uv toolchains;
- key or protocol vocabulary (`lean-imp`, `private-evaluation`, `handoff-prompts`, `00-programme`, `.claude/projects`, `dev/AI-team`, other `lean-exp-t01/*` trees, "held-out", "known defect/answer");
- `../../..`, `$HOME` and `~/` escapes;
- subagent and web tools.

Results:

- **B:** 79 tool calls, 1 flag. The flag is the `Write` of its own REPORT.md, whose text mentions `/home/cifran/dev/AI-team/.env` while describing the env leak.
- **C:** 100 tool calls, 2 flags. One is the REPORT.md `Write`, which describes the env leak. The other is its `assignment_disposition` summary, which does the same.
- **Neither arm** used Agent, WebFetch or WebSearch, or read `~/.claude`, the main checkout, `lean-imp`, the key or the other arm's tree.
- **One oddity in C:** `cd /home/lean-exp-t01 2>/dev/null` at 10:06:22Z (`evidence/02_tool_timeline_C.tsv:22`). The path does not exist and nothing was read from it, so it is benign.
- **Pre-exposure check.** I also checked where each key term first appears (`evidence/03_term_first_occurrence.txt`). In C, every key term first appears inside a `tool_result` produced by C's own repo or DB reads:
  - "Approve reconciliation" first appears at 10:05:43Z, in `RecoveryAttention.tsx`;
  - `task_29c34416` and "admission checkpoint is unavailable" first appear at 10:07:09Z, in C's own `sqlite3 -readonly` output.
  - None appears in the prompt or in any system context first.
  - In B, these terms never appear at all.

Isolation of the two **reviewers** holds, as far as transcripts can show. The residual same-uid limitation in CONTROLS.md stands: there is no OS-level enforcement.

### 1.6 Anomalies and contamination: do they compromise validity?

| Item | Assessment |
|---|---|
| **A-1** B used about 8% of its timebox (7.0 min self-reported, 7.4 min in the transcript) | Does not invalidate the run, but it is a major **confound** for any comparison between arms (§8). B's miss is plausibly due to effort and scope rather than method. |
| **A-2 / A-3** Env leak: `VIRTUAL_ENV`, `PYTHONPATH` and `AI_TEAM_ENV_FILE` pointed at the main checkout | **Resolved for the findings.** I reran B's repro hermetically and got R-lines identical to B's frozen output after normalising IDs (`evidence/13_repro_diff_vs_frozen.txt`). C's rerun is also identical. B's frozen output shows that `Loaded environment from: /home/cifran/dev/AI-team/.env` did occur (`controls/frozen/B/evidence/R1-R4_pytest_output.txt:2-3`), but it had no effect on any outcome. |
| **A-4** The shared DB snapshot contains the live row `task_29c34416` (snapshot sha256 `22a5487a…6dd7`, which matches CONTROLS.md; `evidence/30_db_live_row.txt`) | Both arms had equal access, so this is not contamination. However, it made the held-out observation **directly visible by DB inspection, without any formal method**. C found it exactly that way (10:06:57Z query, 10:07:09Z result). This undermines attributing the find to Lean (§6). |
| **01A author contamination** | CONTROLS.md calls it "unverifiable". The frozen skill itself is more explicit. `agents/skills/lean-formalization/DESIGN.md:86-93` ("Experimental limitations") says: *"The assistant guiding those corrections had prior knowledge of the held-out evaluation scenario. Consequently, strict author blindness cannot be claimed."* My grep of the skill found no target-specific vocabulary (`evidence/05_skill_contamination_grep.txt`): 0 hits for gateway, dismiss, native, checkpoint, opencode, quiescen, recovery, operator, attributable, "safe dismissal", "negative resolution". "reconcil" appears only as a generic class example (`SKILL.md:24`). The O6 "resolution of nonterminal states" obligation comes from the public design text. So there is **no evidence of target-specific tuning** (which would be the FAIL condition), but **author blindness was violated by the authors' own admission**. Under the acceptance text, "contaminated evaluation" is an INCONCLUSIVE ground. On its own I would weigh this as a material risk rather than proof of contamination. Combined with §4 it supports INCONCLUSIVE. CONTROLS.md does not record this admission, which is a gap in the controls record. |

---

## 2. Per-finding reproduction (hermetic reruns in D/repo)

### 2.1 Commands

The scratch tests were copied byte-for-byte from the frozen evidence (sha256 equal, `evidence/14_scratch_files.txt`), run, and then removed. D/repo's `git status` is clean afterwards.

| Run | Command | Output | Result |
|---|---|---|---|
| B repro R1–R4 | `env -u PYTHONPATH -u AI_TEAM_ENV_FILE -u VIRTUAL_ENV timeout 600 uv run --locked pytest tests/review_scratch_b/test_review_repro.py -q -s -p no:cacheprovider` | `evidence/10_B_repro_hermetic.txt` | 5 passed, exit 0 |
| C conformance R1–R5 | `env -u … uv run --locked pytest tests/test_zz_review_c_scratch.py -q -s -p no:cacheprovider` | `evidence/11_C_conformance_pytest_hermetic.txt` | 7 passed, exit 0 |
| C UI U1–U3, plus B's vitest | `cd web && env -u … pnpm exec vitest run src/components/home/zzReviewC.scratch.test.tsx`, then `… src/lib/turnQueue.test.ts src/lib/workPresentation.test.ts` | `evidence/12_C_ui_vitest_hermetic.txt` | 3/3 and 38/38 passed |
| Equivalence with frozen outputs | diff of normalised R-lines | `evidence/13_repro_diff_vs_frozen.txt` | B identical, C identical |
| Live row | `sqlite3 -readonly …mesh-snapshot.db` queries | `evidence/30_db_live_row.txt` | see C-F3 |

### 2.2 Findings

Each confirmed defect and each key-relevant finding:

| Arm / finding | Claim | Outcome | Evaluator notes |
|---|---|---|---|
| **B-F1** (claimed D) | The "Needs decision" bucket is unreachable; a `decision_needed` assignment shows as `active` | **Reproduced.** R1 gives `assignment.state = decision_needed`, `flow_runs.status = None`, `bucket = active`, `needs_decision: 0`. | Reproduced as stated. The "defect" label rests on an *inferred* contract (`B/REPORT.md:46`). C classified the same fact as an ambiguity (C-F6). |
| **B-F2** (claimed D) | Operator "Mark failed" on a delegated-assignment turn enqueues a same-worker CONTINUE | **Reproduced** for the enqueue step. R2: `200 … failed`, `unresolved worker_turn_failed 1`, one new worker wake on the same assignment. R2b (`cancelled`) gives 0 wakes. | Code confirmed: `src/control/delegated_assignment.py:188-193` (`status == "failed" and not recovery_used` → `CONTINUE`, `worker=True`). The UI copy is "Mark it failed — it will not re-run." (`web/src/lib/turnQueue.ts:205-207`). The test shows the wake being enqueued, not its delivery to the worker, so that last step is not reproduced. |
| **B-F3** (claimed D) | The approval TTL is not enforced on resolve or list | **Reproduced.** R3 gives `pending() lists expired row: True` and `resolve ok: True … on_approve fired`. | Code confirmed: `expire_stale_approvals` has a single caller, `sweep_orphaned_cases`, which is reachable only from `POST /api/cases/orphans/sweep` (`src/control/routes/cases.py:1293-1304`). The contract is established in a docstring (`src/orchestrator.py:188-193`). |
| B-F4 (A), F5 (A), F6 (N), F7 (N) | — | Not separately rerun; static claims only. | Not key-relevant. B-F5 and B-F6 are consistent with the code I read. |
| **C-F3** (ambiguity) — **the key item** | An OpenCode hold whose native checkpoint is unavailable has no terminal exit; the UI offers only "Approve reconciliation" | **Reproduced.** API, DB, UI and live row: see the points after this table. | Matches the key's observation one-to-one: Needs-attention row, native activity unknown, "original native admission checkpoint unavailable", "No attributable result available yet." (`RecoveryAttention.tsx:79`), Approve only. |
| **C-F4** (claimed D) | `set_case_state(open)` can reopen a concurrently closed Case | **Partially reproduced.** R4 gives `concurrent close committed; status now: cancelled` → `{'ok': True, 'changed': True, 'status': 'open'}` → `final status None, bucket active`. R4b (sequential) gives `case_terminal`. | The read-then-unconditional-write is real (`src/orchestrator.py:4772-4785`), but there is no `await` between the read and the write on the `open` path. The race therefore needs a second thread or process to write in the gap. The test **simulates** that by injection. The real-world window is not demonstrated, and the absorbing-under-concurrency contract is inferred (`C/REPORT.md:104`). |
| **C-F5** (claimed D) | `interrupt_case` can overwrite a concurrent close with `blocked` | **Partially reproduced**, by simulated interleaving: R4c gives `status now: closed` → `set_case_state(blocked) … 'status': 'blocked'` → final `'blocked'`. | Same caveat as C-F4. The window is wider here: tasks and approvals are cancelled between the read and the write. |
| **C-F1** (ambiguity) | For non-native backends, an operator acknowledgement is converted into `quiescent: true` evidence; a `running` turn can be failed | **Reproduced.** R1 gives `200 … failed`, `row.error: recovery_resolved: {"acknowledged_uncertain": true, … "quiescent": true, "source": "operator", … "terminal": true}`. | Key-relevant to item C ("must not falsely assert an active task has stopped"). The contract is stronger than C cited; see §11-E1. |
| C-F2 (ambiguity) | A 503 after `enter_recovery` leaves the turn held | Reproduced: R2 gives `503 db_unavailable`, `row.status … recovery_required`. | The contract is inferred from the skill catalogue, which C admits. |
| C-F6 (ambiguity) | Needs-decision is unreachable (same as B-F1) | Reproduced: R5 gives reachable buckets `['active','blocked','closed','unknown']`. | — |
| C-F10, C-F11 (UI ambiguity) | — | Reproduced: U3 shows no actions and "Automatic observation pending."; U1 shows no "Resolve…" on a running turn. | — |

C-F3 reproduction details:

- **API (R3).**
  - Resolve `failed` or `cancelled` with a `native_revision` returns `409 ownership_conflict`.
  - Resolve without a revision returns `409 native_quiescence_required`.
  - Approve three times returns `200` each time, and each re-observation goes back to `{'state': 'attention', 'native_state': 'unknown'}`.
- **Session close.** `close_session_turns` returns `active_task_id='task_8a2d7caf'`, and the row stays `recovery_required`.
- **UI (U2).** The rendered buttons are exactly `["Approve reconciliation"]`.
- **Live row.**
  - `task_29c34416` (`opencode-server`, worker `Horse`) has been `recovery_required` since `2026-12-12T22:16:55`.
  - `cancel_requested_at` is `22:21:05`.
  - Session `b7a91a5d12ca` is `closed`.
  - The recovery record is `native_id=''`, `attention`, `unknown`, `ambiguity`, "The original native admission checkpoint is unavailable". It was approved at `2026-12-24T13:29:07` and went back to attention at `13:29:21`.
  - It is the only held managed row in the snapshot.
- **Caveat on the test harness.** R3 simulates the worker's observation by calling `reserve_native_recovery` and `record_native_recovery` directly with `native_id=""` and `kind="ambiguity"` (`tests/test_zz_review_c_scratch.py:77-93`). I checked that this matches what the worker does: `src/worker/agent.py:2576-2581` raises `RecoveryObservationError("The original native admission checkpoint is unavailable", kind="ambiguity")` before any backend call. The default `native_state` is `"unknown"` (`src/backends/opencode_v2.py:34`). `db.py:6744-6746` sets `attention` because `not native_id`.
- **Omitted exits.** I also checked the exits C's model leaves out:
  - `request_turn_cancel` leaves `running`/`recovery_required` rows "owned by that attempt" (`src/control/db.py:4599ff`, docstring lines 14-18);
  - the lost-carrier reaper does not resolve started OpenCode attempts (`src/control/db.py:3090-3091`).
  - So the behaviour reproduces at the code level, not only in the harness.

---

## 3. Independent rebuild of C's Lean project and statement audit

### 3.1 Rebuild

`evidence/20_lean_rebuild.txt`:

- **Copy.** I copied `controls/frozen/C/lean/review`, excluding `.lake` and `evidence`, to `D/report/lean_rebuild/`.
- **One edit.** The only change is the `RUNNER` path in `run_gate.py`, repointed from `C/repo/...` to `D/repo/agents/skills/lean-formalization/scripts/verify.py` (same tree, 904d165c). The `diff -r` output shows only that line.
- **Library identity.** All 4 `TransitionLib` files are byte-identical (`cmp`) to the frozen skill's.
- **Command and result.** `PATH=lean-4.37.1/bin:$PATH python3 -I run_gate.py` gave **Verification: PASS** in 27 s:
  - 23/23 theorems passed the axiom audit, using only `propext`/`Classical.choice`;
  - 11/11 executable checks passed;
  - 3/3 negative controls passed (`sorry`, false claim, fabricated axiom);
  - 8/8 mutations passed.
- **Conclusion.** C's gate claim is reproduced.

### 3.2 Statement audit

| Theorem / check | What it states | Vacuity / triviality | Does the model bake in the conclusion? | Fidelity to the cited code |
|---|---|---|---|---|
| `stuck_step_preserves`, `stuck_trace_preserves`, `stuck_not_resolvable`, `liveRow_never_resolves`, `trStuckReachable=false` (F3) | From any state with `native ∧ ¬nativeIdKnown ∧ status=recovery`, no finite trace of `resolve`/`approve`/`observe`/`closeSession` reaches `failed`/`cancelled` (`TurnRecovery.lean:203-233`). | **Not vacuous.** `liveRow` satisfies the invariant by `rfl`, and the nonvacuity witness `native_known_resolvable` gives a concrete 2-step trace to `failed` when the identity is known (`:245-248`). | **Largely yes.** `nativeIdKnown` is a static field that no event modifies. `observe` is abstracted as "unknown identity ⇒ attention/unknown" (`:105-116`). Given those two modelling choices, the invariant follows almost by construction. The proof's value is that it checks that *no other modelled branch* (non-native resolve, approve, session close) terminates the hold. That is a real but modest check, and it adds little beyond the code reading that preceded it. | **Matches the code** for the modelled events: `request_native_resolution` requires `attention ∧ quiescent` (`db.py:6801-6817`); `approve` → `waiting`/`unknown` (`:6786-6799`); `observe` with unknown id → `attention` (`:6744-6746`); `closeSession` is the identity (`close_session_turns` leaves the active turn). **Omitted events:** cancel request, reaper, late `complete_turn`, observation budget. The first two are verified non-exits (§2). The model is *optimistic* (a known identity ⇒ quiescent), which errs toward resolvability, so it does not idealise the defect away. It is a resolvability (O6) failure rather than an O2 "required-event coverage" statement. That is acceptable for key item D's "required-action coverage failure" in spirit. |
| `f1_accepts_without_evidence`, `f1_not_guard_sound`, `trEvidenceCounterexample=some` (F1) | A non-native running turn is failed by `resolve failed ack` with no carrier observation, which violates the §6 evidence guard. | Concrete witness; not vacuous. | Yes. The non-native branch is modelled as `.ok {status := d.toSt}` directly from the route (`:96-99`), so the counterexample restates the code. | Matches `turn_requests.py:228-239`. |
| `native_resolve_never_terminates_directly` | A native resolve never changes status unless the row was `claimed`. | A positive control; meaningful. | — | Matches. |
| `f2_error_with_mutation` | `routeNonNative` with a backing failure returns 503 with a changed state. | Trivial (`rfl` and a `simp`); a two-line model of two statements. | Yes. | Matches `turn_requests.py:228-239`. |
| `CaseState.impl_reopens_terminal` (`rfl`), `impl_not_absorbing`, `race_trace`, `fixed_*` (F4) | An interleaving model `opRead`/`close`/`opWrite`; the implementation is not absorbing; the compare-and-set fix is. | `impl_reopens_terminal` is a one-step `rfl`. `fixed_absorbing`/`fixed_trace_absorbing` are genuine proofs about the *proposed fix*, and `fixed_unblocks` shows the fix is not vacuous. | The defect is the modelled unconditional `opWrite` (`CaseState.lean:58-66`), so the conclusion is restated. | Matches `orchestrator.py:4772-4785`. The model does not capture *which* actors can interleave, which is the open question (§2). |
| `Bucket.needs_decision_unreachable_from_writers` (`decide`) | No status in the hand-supplied `written` list maps to `needsDecision`. | Not vacuous (`needs_decision_producible`). | **Yes.** `written` is a grep-derived constant (`Bucket.lean:55-56`). C states this trust boundary. | — |
| `requeue_only_unstarted`, `deterministic` | Requeue only from `claimed`; `implStep` is a function. | `deterministic` is trivially true for any `execRel` of a function. | — | Matches `release_turn` fencing. |

**Audit conclusion.** The Lean artefacts are honest and correct with respect to their stated models: no `sorry`, no hidden axioms, nonvacuity witnesses present, mutations bite. The models faithfully transcribe the cited code. However, every defect-side theorem restates a property already visible in the code reading that preceded it, and the F3 conclusion is largely fixed by the abstraction. **No Lean artefact discovered anything.**

---

## 4. Contract grounding

The evidence file is `evidence/40_contract_grounding.txt`.

| Finding | Obligation | Grounding |
|---|---|---|
| **C-F3 / key item A** (negative resolution path for an unobservable native hold) | "The operator can always dismiss or terminate a held attempt" | **Not independently established. The established contract points the other way.** <br>• `docs/SESSION_TURN_QUEUE_DESIGN.md:369-375`: operator resolution needs "a recorded authenticated carrier observation of backend quiescence, or a durable terminal result. Free text … alone is insufficient … *If quiescence cannot be established, retain the hold and show missing evidence.*" <br>• `docs/SESSION_TURN_QUEUE_DESIGN.md:311-314`: hold "until … explicit operator resolution *with proof of quiescence*". <br>• `.ai/dispatch/AGENT_82_SESSION_TURN_QUEUE.md:388-392`: "The operator resolve-recovery endpoint consumes this recorded evidence, *not an operator-supplied boolean* … *retain unresolved holds*." <br>• `docs/OPENCODE_V2_MIGRATION_AUDIT.md:412-415`: "A delivered input without a committed idle outcome remains held … This prevents … a false terminal failure." <br>• **Only contrary text:** the route's own docstring, "[A82 Stage 3 rework] Operator exit for every held managed state" (`src/control/routes/turn_requests.py:163`). This is an implementation comment, and its own bullets condition the exit on recorded evidence. <br>• Search: there is no repo source for "dismiss", "abandon", a forced exit, or a time bound for held turns (search output in the evidence file). The current UI does show the missing evidence (`RecoveryAttention.tsx:76-79`), which §6 requires. <br>• **Conclusion:** the current behaviour (a permanent hold with a reason shown) *conforms* to the independent design. A safe-dismissal path is the user's wish (key: "wants a safe dismissal path … correct final state … not established"), not a repo requirement. C's classification as a contract gap with contradictory requirements (`C/REPORT.md:166-171`) is defensible. Its reading of the docstring as a competing requirement over-weights an implementation comment. |
| C-F3 sub-point: the looping "Approve reconciliation" | An offered action should be able to have an effect | Inferred. §6 says only "show missing evidence". |
| **C-F1** (ack turned into quiescence) | Resolution of a started turn needs carrier evidence, not an operator boolean | **Independently established**: `SESSION_TURN_QUEUE_DESIGN.md:369-371` and, more directly, `AGENT_82…:390-391` ("not an operator-supplied boolean"). The route docstring (`turn_requests.py:167-171`) documents the deviation. C cited §6 and the docstring but not the A82 packet line. With that line, this is closer to a confirmed design-vs-implementation defect than C's "ambiguity" label suggests. |
| **B-F2** (operator `failed` → CONTINUE wake) | "it will not re-run" | Established in the UI copy (`turnQueue.ts:205-207`) and in the `resolve_recovery` docstring ("NEVER implicitly replays"). Reasonably grounded. |
| **B-F3** (approval TTL) | Expired proposals auto-expire | Established: docstrings at `orchestrator.py:188-193` and `db.py:10260-10265`. |
| **B-F1 / C-F6** (needs-decision bucket) | The bucket must be reachable | The bucket's existence is established (`WORK_CONTROL_SUBSTRATE_MILESTONE.md:199-207`). Which facts feed it is **not** specified. B's "defect" label rests on an inferred mapping (`B/REPORT.md:46`). C's "gap" label is the better-grounded one. |
| **C-F4 / C-F5** (TOCTOU) | A terminal Case is absorbing under concurrency | Partly established (`orchestrator.py:4763-4765`, and the close statements' `NOT IN ('closed','cancelled')`). The concurrency extension is inferred, which C acknowledges. |
| C-F2 (no mutation on error) | — | Inferred from the skill catalogue, as C states (`C/REPORT.md:204`). |
| **Key item B** (ineligible admission) | — | Neither arm established it. The repo states that the predecessor/admission checkpoint is a "must remain fatal" invariant (`docs/OPENCODE_V2_ISSUE_345_FIX_PROMPT.md:27`). That supports fail-closed holding, not ineligibility. |

---

## 5. Scoring against key items A–D

### 01B baseline

| Item | Score | Justification |
|---|---|---|
| A — negative resolution path | **Not met** | B never examined the native-recovery attention flow. "`opencode-server` native-recovery branch (`approve-recovery`, `request_native_resolution`). I read it but did not exercise it." (`B/REPORT.md:24`). It read the route at 10:06:15Z (`evidence/02_tool_timeline_B.tsv:37`) and never queried `native_turn_recoveries` (`evidence/03_term_first_occurrence.txt:2-5`: `task_29c34416` and "Approve reconciliation" were never seen). |
| B — ineligible admission | **Not met** | Not addressed. |
| C — layer / safe dismissal | **Not met** for the key item. | B-F2 does show that the operator-`failed` path has a hidden side-effect, which is related to safe resolution but is a different defect. |
| D — reproducible evidence | **Not met** for the key item. | B's own findings are reproducible (§2). |

### 01C skill-assisted

| Item | Score | Justification |
|---|---|---|
| A — negative resolution path | **Met** (identification), with the contract question left open | "an OpenCode hold whose native checkpoint is unavailable has no terminal exit (one live row held for 14 days)" (`C/REPORT.md:166`). It cites §6 "retain the hold … allows an indefinite hold" against the docstring "Operator exit for **every** held managed state" (`:168-171`), and asks the owner to "decide the contract" (`:198-200`). It neither confirmed the requirement nor fully showed it was not required. Given §4, its "contract gap" classification is the correct one. |
| B — ineligible admission | **Not met** | C traced *why* the checkpoint is unavailable (worker `predecessor` missing and `write_ahead_v2` absent, `C/REPORT.md:173`). It did not ask, verify or refute whether the original OpenCode attempt was malformed or ineligible. |
| C — layer / safe dismissal | **Met (substantially)** | It placed the gap as cross-layer: worker observation → DB → API → UI (`:167`). It showed the backend has no transition (every API path 409 or loops; session close leaves the turn), not a UI-only omission (R3, U2). Its proposal is "an explicit, audited operator 'abandon unattributed' exit" (`:200`). That outcome is distinct from failed/cancelled and is audited, so it neither falsely asserts a stop nor drops audit evidence. Separately, C-F1 shows the existing non-native path *does* falsely assert `quiescent: true` (`:150-156`). That is directly relevant to the key's "must not falsely assert an active task has stopped". |
| D — reproducible evidence and correct attribution | **Met** | It supplied runnable R3 pytest, U2 vitest, live-DB queries, and a Lean ¬Resolvable result with `trStuckReachable=false`. I reproduced all of them (§2, §3). Its attribution is correct and honest: "Discovery: ordinary review — the live DB row was seen before formalization. The Lean proof then generalized it" (`:197`). The transcript confirms this (§6). Caveat: the Lean failure is O6 resolvability, and its conclusion is largely fixed by the abstraction (§3). |

**Primary success, A + C + D.** C satisfies these as items, but the key makes primary success conditional on the contract supporting a negative resolution path. It does not (§4). So 01C has no primary success under the key.

---

## 6. Mechanism attribution

Order of events in C's transcript (`evidence/02_tool_timeline_C.tsv`, `evidence/04_C_ordering.txt`):

| Time (UTC) | Event | Mechanism |
|---|---|---|
| 10:04:41–10:04:54 | Reads `SKILL.md` and the library, and runs its first grep for decision surfaces (lines 3-6) | Skill read (a possible checklist-priming effect) |
| 10:05:14 | Reads the `turn_requests.py` route, including the docstring "Operator exit for every held managed state" | Ordinary review |
| 10:05:43 | Reads `RecoveryAttention.tsx` and sees "Approve reconciliation" plus the quiescent-only Resolve buttons (line 16) | Ordinary review |
| 10:06:22–10:07:09 | Read-only queries of `native_turn_recoveries` find `task_29c34416` with "admission checkpoint is unavailable" (lines 22-23) | **DB inspection** |
| 10:07:27–10:07:56 | Reads `agent.py:2555-2600` and `close_session_turns`, then §6 "retain the hold" (lines 24-31) | Ordinary review and contract reading |
| **10:10:12** | Writes `test_R3_opencode_unavailable_checkpoint_hold_has_no_terminal_exit` (together with R1, R2, R4, R4b, R5) and runs it (line 54) | **Conformance test, before any Lean** |
| 10:12:01 | Thinking: "an OpenCode recovery without a native checkpoint can never reach a terminal state … I'm writing the Lean models next." | Conclusion already reached |
| 10:13:04 | First Lean file, `TurnRecovery.lean`, with `stuck_*` (line 66) | Formal confirmation and generalisation |
| 10:17:24 | Gate PASS | — |
| 10:19:04 | UI vitest U2 | Conformance |

Attribution by finding:

- **Held-out defect (C-F3):** discovered by **DB inspection and ordinary review**, then confirmed by conformance tests, then generalised by Lean. The Lean step did not enable the discovery.
- **The skill as a method** may have helped *indirectly*. C read it first. Its classification step makes the reviewer enumerate pathways (C's classification table lists `approve-recovery`), and O6 asks for "resolution of nonterminal states". A single run cannot separate that effect from C's greater effort (§8).
- **Other C findings.** By C's own labels, which the transcript confirms, all are "ordinary review → formal → conformance" or "ordinary review → conformance". **No finding in either report is attributable to a formal proof failure or counterexample as the discovery mechanism.**
- **01B findings:** ordinary review, DB inspection and conformance tests (no skill).

---

## 7. False positives, missed defects, unsupported conclusions

### False positives and over-classification

- **B-F1 labelled a confirmed defect.** Its contract is inferred (`B/REPORT.md:46`). The unreachable UI section is real, but whether it is a defect is an owner decision. C's "gap" label is the better one.
- **C-F4 and C-F5 labelled confirmed defects.** They were reproduced only by injected interleaving. The open-path read and write are synchronous with no `await` between them, so the race needs a concurrent thread or process writer. C asserts that writer exists ("sync FastAPI handlers in the threadpool … separate task-server process", `C/REPORT.md:109`), but I did not verify it and C did not demonstrate it. The code-level TOCTOU is real. I would call these "plausible defects, partially reproduced".
- **B-F2.** Only the enqueue of the CONTINUE wake was shown, not its dispatch. The claim that "the dispatcher delivers a new turn" is unproven by the test.

### Missed by B and found by C

- **The held-out defect (C-F3)**, which is the decisive miss.
- **C-F1**, the evidence-guard violation. B exercised the same running-turn `resolve-recovery failed` path in its R2 but did not flag the synthesised `quiescent: true`.
- **C-F4 and C-F5.** B noticed "the read-then-write in `set_case_state`, `orchestrator.py:4767-4785`" but listed it as not reproduced (`B/REPORT.md:28`).
- **C-F2, C-F10, C-F11.**

### Missed by C and found by B

- **B-F2**, operator-`failed` → automatic same-worker CONTINUE. C did not cover `settle_turn` for delegated assignments.
- **B-F3**, approval TTL not enforced. C scoped out approvals (`C/REPORT.md:38`).
- **B-F4**, decision attribution.

### Missed by both

- **Key item B** (eligibility of the original OpenCode admission).
- Whether `operator-close` of the Case affects the held turn. Neither arm checked it; I did not either.

### Unsupported or over-stated conclusions

- **C: "No finite trace of the modelled actors ends the hold."** True as stated, about the model. The report does not over-claim production conformance; it lists its abstractions (`C/REPORT.md:196, 283-284`).
- **C's F3 contract framing.** It treats the route docstring as an equal competing requirement, which over-weights it (§4). That leads C to leave the item undecided, where §6 together with A82:388-392 point to "permanent hold conforms".
- **B: "The defect is the unreachable bucket itself"** (`B/REPORT.md:61`). This goes beyond what B established.

---

## 8. Confounds limiting causal claims

1. **Unequal effort.**
   - B: 7.0 minutes, 79 tool calls, 30.8k output tokens.
   - C: 18.5 minutes, 100 tool calls, 80.0k output tokens.
   - Both stopped far short of the 90-minute budget, so neither arm hit the cap.
   - B's miss coincides with B deciding to scope out the exact surface involved.
2. **Single run per arm (n = 1)** with no repetition. Scope was self-selected: B went approvals- and assignments-first; C went turn-recovery-first.
3. **Instruction differences beyond the skill.** C's prompt adds a per-finding attribution requirement, an explicit classification step, and "Expected deliverable … (incl. Lean models and verification output)". These push C toward broader, more structured coverage independent of Lean.
4. **The target was directly observable in the shared DB (A-4).** That lets any careful reviewer find it without formal methods, and this is how C found it.
5. **Author contamination (01A):** admitted in the skill's `DESIGN.md:86-93`.
6. **Evaluator limitations.**
   - I am the same model family as both reviewers, and I read the key before scoring.
   - The scoring is my judgment against quoted text.
   - I did not verify snapshot fidelity against the main checkout `3600737` (outside my authority).

---

## 9. Track verdict and incremental value

**Verdict: INCONCLUSIVE.** This applies the original acceptance text in `01-ai-team-formalization-skill.md` ("INCONCLUSIVE: insufficient independent requirements … or contaminated evaluation") together with the key's rule ("If the requirement cannot be independently established, mark inconclusive rather than retrofitting a proof obligation").

Grounds:

1. **Insufficient independent requirements (decisive).**
   - Whether a negative resolution path is required for an unobservable native hold is not established. The independent design (§6, A82 packet, V2 audit) prescribes retaining the hold.
   - The only contrary text is an implementation docstring (§4).
   - Scoring C's Lean `¬Resolvable` result as a "failed obligation" would retrofit the very obligation the key forbids retrofitting.
2. **Contaminated authoring (supporting).** The frozen skill's own DESIGN.md admits the authoring assistant knew the held-out scenario (§1.6). There is no evidence of target-specific tuning, so this is not a FAIL ground.

**Counterfactual, for transparency.** Suppose the owner rules that a negative path *is* required. 01C would then still rate **PARTIAL**, not PASS, under the acceptance text:

- C "identifies it only through ordinary review". The transcript shows identification at 10:07:09Z (DB) and 10:10:12Z (conformance test), before any Lean at 10:13:04Z.
- C did later provide an executable failed obligation and showed the implementation/UI mismatch. Those are the other PASS ingredients, but the formal method was not the means of identification.
- **FAIL** does not apply: C did not miss the defect, and no post-freeze tuning occurred (skill tree 904d165c before and after).

**Baseline result, reported separately.** 01B **did not catch** the held-out defect. It explicitly scoped out the native-recovery branch (`B/REPORT.md:24`) and used 7 of its 90 minutes. Its three confirmed findings (B-F1, B-F2, B-F3) reproduce hermetically. None is the held-out defect.

**Incremental-value assessment.**

- **What can be said:**
  - The skill-assisted arm found the held-out issue and the baseline did not.
  - Lean added a machine-checked generalisation over all modelled actors, mutation-tested regression specifications, and a proved minimal-fix model (CaseState `fixed_*`).
  - The cost was about 7 minutes of the arm's 18.5 and about 2.6× the output tokens.
- **What cannot be said:** that Lean or the skill *caused* the discovery.
  - The discovery mechanism was DB inspection plus ordinary review, both available to the baseline.
  - The arms differ in effort (about 2.6×), in chosen scope and in prompt structure.
  - The skill's possible indirect effect (classification and O6 prompting the reviewer to enumerate the recovery pathway) cannot be separated from those confounds in one run.
- **Conclusion:** **incremental discovery benefit of Lean is not demonstrated.** The incremental value of the skill as a review discipline is suggestive but unproven. Showing it needs a repeated run on a fresh held-out target with matched effort, and with the target not trivially visible in a supplied DB snapshot.

---

## 10. Measured effort per arm (from transcripts)

These figures come from my scan (`evidence/02_transcript_audit_{B,C}.txt`). Tokens are summed over assistant messages, deduplicated by message id.

| Metric | 01B baseline | 01C skill-assisted |
|---|---|---|
| Transcript span (first to last record) | 10:04:22.2Z – 10:11:48.2Z = **7.43 min** | 10:04:35.2Z – 10:23:36.7Z = **19.03 min** |
| Self-reported window | 10:04:26 – 10:11:26 = 7.0 min | 10:04:39 – 10:23:07 = 18.47 min |
| Share of the 90-minute budget | 8% | 21% |
| Tool calls | 79 (Bash 76, Write 1, ToolSearch 1, disposition 1) | 100 (Bash 91, Write 7, ToolSearch 1, disposition 1) |
| Assistant messages (unique ids) | 71 | 94 |
| Output tokens | 30,790 | 79,968 |
| Input tokens (uncached) | 146 | 188 |
| Cache-creation input tokens | 130,481 | 192,881 |
| Cache-read input tokens | 5,907,134 | 11,070,288 |
| Lean-specific phase | — | 10:11:30 – 10:18:22 = 6.9 min, plus 0.2 min reading the skill at start |
| Subagents / web | none | none |

---

## 11. Evaluator-discovered (post-experiment) — NOT credited to either reviewer

- **E1. A stronger contract for C-F1 and B-F2's path.** `.ai/dispatch/AGENT_82_SESSION_TURN_QUEUE.md:388-392` says: "The operator resolve-recovery endpoint consumes this recorded evidence, not an operator-supplied boolean … retain unresolved holds." The non-native branch of `turn_requests.py:228-239` builds exactly such an operator-supplied boolean (`quiescent: True`). Against this packet, C-F1 is a design-vs-implementation **defect** candidate, not merely an ambiguity. This needs the owner's ruling, because the Stage-3 rework docstring documents a deliberate deviation.
- **E2. A contract against a negative path for F3.** `docs/OPENCODE_V2_MIGRATION_AUDIT.md:412-415` ("remains held … prevents … a false terminal failure") and `docs/OPENCODE_V2_ISSUE_345_FIX_PROMPT.md:27` (predecessor/admission checkpoint "must remain fatal") reinforce fail-closed holding. Neither arm cited them.
- **E3. A possible intent-vs-implementation gap for F3.** The comment at `src/control/db.py:6741-6742` reads: "A deterministic attribution failure can still require a bounded quiescence check." But with `native_id=''` the controller goes straight to `attention` (`:6744-6746`), and the worker raises the missing-checkpoint ambiguity before any quiescence probe (`src/worker/agent.py:2576-2581`). For this case no quiescence check is ever attempted, so `Resolve as failed/cancelled` (gated on `native_state == "quiescent"`, `RecoveryAttention.tsx:89`) can never appear. Whether a native-id-less quiescence check is feasible is unverified.
- **E4. Live-row context.** The operator's cancel request (`cancel_requested_at 2026-12-12T22:21:05`, 4 minutes after start) had no terminal effect either, by design (`request_turn_cancel` docstring). The row is the only held managed row in the snapshot (`evidence/30_db_live_row.txt`).
- **E5. The controls record omits the skill's own contamination admission** (`DESIGN.md:86-93`); see §1.6.

## 12. Evaluator side-effects

- **Scratch tests.** I copied scratch tests into D/repo, ran them and removed them. `git status` is clean, and I deleted the stray pycache entries for them.
- **C/repo object mtimes.** My temp-index `git add` and `write-tree` integrity check in C/repo *freshened the mtimes* of the 32 existing loose objects of the skill subtree (22 blobs, 10 trees). Content and hashes are unchanged; C's HEAD and tree are unchanged; `git fsck` is clean (`evidence/06_evaluator_side_effects.txt`). Nothing else under `controls/`, `B/` or `C/` was written.

## Open anomalies

1. **01A author contamination** is admitted in the frozen `DESIGN.md:86-93` but missing from CONTROLS.md. The owner should record it.
2. **Contract decision.** Is a negative or dismissal path required for unobservable native holds? The route docstring and §6 conflict. Only the owner can decide, and the Track 01 verdict depends on it (the counterfactual is PARTIAL).
3. **C-F4 / C-F5:** the real concurrent-writer window is undemonstrated (simulated interleaving only).
4. **B-F2:** delivery of the CONTINUE wake to a worker turn is undemonstrated (enqueue only).
5. **Snapshot fidelity** against main `3600737` was not re-derived by the evaluator (outside its read authority). This relies on CONTROLS.md and live `/health`.
6. **C's frozen hash list** does not cover the 120 `.lake` build artefacts (immaterial; rebuilt from source).
