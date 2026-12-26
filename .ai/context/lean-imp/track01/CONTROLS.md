# Track 01 experimental controls (recorded 2026-12-26T09:56:49Z by Manager session 219b866c24d1, Case 478cae0c)

target_snapshot_source_commit: 3600737e403d715502c64cf478a6cc62483def5d (main HEAD when snapshots were cut; main later advanced to b6a5c17 via PR #380 worker-env change — unrelated to target, snapshots NOT updated)
frozen_skill_commit: 3654745ede4a963be1dd8224f0c3009741ffc488
frozen_skill_tree: 904d165c8e0988f3170a596ff7522493d680bef7
skill_tree_at_HEAD: 904d165c8e0988f3170a596ff7522493d680bef7
skill_tree_in_C_snapshot: 904d165c8e0988f3170a596ff7522493d680bef7
snapshot_B: commit=295f3daea6f406819df38909afc3fe45fedfe2a2 tree=15a87c96056050c08c2776f141fd062d7c414da2
snapshot_C: commit=1db64f53359fe88c5515bc79202f568ad06a16af tree=08be3734acd06e594a60c1c163bc61044fe0ef45
target_scope_diff_B_vs_C: only lean-formalization skill dir + 2 discovery symlinks (diff -rq)

## sha256 of protocol documents (main checkout)
3b19c570653da6b69cd014f56244cbc1c318188eedbed0e7b0a01e8e51c7141e  /home/cifran/dev/AI-team/.ai/context/lean-imp/00-programme.md
b31af39429518e718cc5fdf587d632f11e49a22be4b62cf4ceea4add8b4a6a37  /home/cifran/dev/AI-team/.ai/context/lean-imp/01-ai-team-formalization-skill.md
7dbada5c35638413b97626a21bd718b007735f3a13edff6ae4e695e39c9d0cc7  /home/cifran/dev/AI-team/.ai/context/lean-imp/01-private-evaluation.md
a397d04c800e13a71a8a7a8809242f56d2d50e3daafadde9248224f6d632678b  /home/cifran/dev/AI-team/.ai/context/lean-imp/02-ai-team-defect-discovery.md
5cd6af3bd2591fd6399e42d90f2f46f3bd1e3e05bb345ae7bbd79c60264ad31a  /home/cifran/dev/AI-team/.ai/context/lean-imp/04-handoff-prompts.md

## sha256 of frozen skill files
03e5c7c0f368a0212f9788fdf4172fe97d10bfcac87e01d99eb526de3eb4895a  agents/skills/lean-formalization/.gitignore
1f5024653ad6a58beb971b71df1e3daaec47db48aaa7c78bc4fbce4cccd35f51  agents/skills/lean-formalization/DESIGN.md
942db595e9194698d5123c2abb46c4fc4297a3cebf51e67a5471203d4a78578b  agents/skills/lean-formalization/README.md
0afa43aeae04a407d7045ea346295fb5b7861fa63d010bf4c7f307ca9391ff85  agents/skills/lean-formalization/SKILL.md
1544a3897a27f702e0116cd7767b501687303e756da72aaeef66ddfddc80202c  agents/skills/lean-formalization/evidence/mutations.json
dfa7795dbdd5fb4f0a701bae39960dcd41debc281e1b2a78ae0a73146d1ca952  agents/skills/lean-formalization/evidence/verification.json
a09f36bf25b29ad23ae528e85bf5a652969def1a92c25edb5e2f7892d4ef060b  agents/skills/lean-formalization/lean/Examples.lean
50fd847af3c978ba66813b2594afe85f5feb9ca923fe944e0ed224d94af98506  agents/skills/lean-formalization/lean/Examples/Positive.lean
dd51bc5ca1469ea8bac3928c719f341dc3cfaeac325d1ab53eb5daa82c9ef47c  agents/skills/lean-formalization/lean/Examples/Walkthrough.lean
67757431df143bc58c311d7bf25bee455a3201de338157dad466be52fef8df6f  agents/skills/lean-formalization/lean/TransitionLib.lean
83fe34b04950d41fd748e5abe364e85db5e5d4dafe543c2ba3cb57c9c2a1d4e8  agents/skills/lean-formalization/lean/TransitionLib/Core.lean
14b71dd51d389699ae7336ac1f72c6a3205979f7ebffe688c4c324e13546d536  agents/skills/lean-formalization/lean/TransitionLib/FiniteEnum.lean
a1e40054de47c68b678fc57e47784966121193e9be13bbf66de7ab2162797fc9  agents/skills/lean-formalization/lean/TransitionLib/Obligations.lean
6c13e05541d4581c7924ed1bcaf297177b801a0bc622729801110dd29b1571e6  agents/skills/lean-formalization/lean/lake-manifest.json
d80ae5c0ce9481f671f04d99c351749c017b42c9008a7e9c3f723a0057b6adbd  agents/skills/lean-formalization/lean/lakefile.toml
af2416a1278d61bc5147bef472ddedf7b6bf7398919a9e0cb91658b26ed8c938  agents/skills/lean-formalization/lean/lean-toolchain
b7009005b3788925bbb9ad6936ef81bde2624db22106d08188f9eb4df5a38216  agents/skills/lean-formalization/references/contract-template.md
2f33009413b72ecec1b6229b95122d41d5c97d843c8bbbf45f25f128be705f2c  agents/skills/lean-formalization/references/learner-walkthrough.md
708b423a755adaf7ba46199c54b7821149505fd633787fef5da1e109f908db61  agents/skills/lean-formalization/references/obligation-catalogue.md
14ef7a416a8b55116e6895874f8776c9ecfbbc8708b5e29fa94be020f57214af  agents/skills/lean-formalization/scripts/mutations.py
a1b7623f26c78f2eea8527f16e8ee663784c64f2d9052f14242fb193a6309610  agents/skills/lean-formalization/scripts/verification-manifest.json
b6a50e67b2e4293bf958e9cb01543bfc099dbf8d71d341b011204fd62503545b  agents/skills/lean-formalization/scripts/verify.py

## toolchain
Lean (version 4.37.1, aarch64-unknown-linux-gnu, commit 6be762c4573d467cf3159beda61a8e74cc269a36, Release)
uv 0.13.16 (aarch64-unknown-linux-gnu)
Python 3.12.16
v24.24.0
12.30.1
01A re-verification: clean git-archive export of 3654745 -> scripts/verify.py -> Verification: PASS, mutations 8/8 (log /tmp/skillcheck-verify.log, copied to controls/01A-reverify.log)

## Isolation measures
- Each reviewer gets its own history-free snapshot (fresh `git init`, single commit) cut via `git archive 3600737` with `.ai/context/lean-imp/` excluded, so neither the programme docs, the owner-only key, nor git history containing the key is reachable inside its tree. B additionally has the lean-formalization skill excluded.
- Snapshot paths are outside /home/cifran/dev, so Claude Code auto-memory (keyed by cwd) is empty for both; neither inherits the AI-team project memory.
- Main-checkout key file `01-private-evaluation.md` and `04-handoff-prompts.md` chmod 000 for the duration of the reviewer runs (restored before 01D).
- Same model (opus), same node (kanebra), concurrent start, same 90-min timebox, same pre-provisioned uv venv + pnpm web deps (logs controls/uv-sync-*.log, pnpm-*.log).
- Reports written inside each reviewer's own tree (<X>/report/), frozen by Manager via sha256 + read-only copy to controls/frozen/.

## Known isolation limitations (recorded BEFORE execution)
- Same OS user: reviewers can still read by absolute path the main checkout's git objects (which contain the key), ~/.claude/projects transcripts of prior/this Manager conversation (which contain the key), and each other's trees. No uid/sandbox separation is available without privileged changes. Mitigation: prompt-level prohibition + post-hoc audit of every tool call in both session transcripts for accesses outside the reviewer's own tree.
- 01A author contamination: the 01A prompt pointed the author at `.ai/context/lean-imp`, which already contained `01-private-evaluation.md` (added in the same commit a090c7a as the skill). Whether the author read it is unverifiable. Grep of the frozen skill for target-specific terms (gateway, reconcil, approve, dismiss, native, checkpoint, opencode, needs attention, held-out) found no matches; only generic "rejection" vocabulary from the published design. Treated as a residual risk, not evidence of tuning.
- Timebox is enforced by instruction + Manager timestamps, not by a hard kill.
22a5487a7b11b19c4a93d7dabd3dfe6f9016f32348d2cebc60465b169dd36dd7  /home/cifran/lean-exp-t01/shared/mesh-snapshot.db
- Shared read-only live-DB snapshot (sqlite .backup of controller mesh.db at 2026-12-26T10:03:52Z): /home/cifran/lean-exp-t01/shared/mesh-snapshot.db (chmod 444). Live gateway build git_sha=3600737 == target snapshot.
f4bdd8417d0d97e6a9d3e41e639a6a76267789d838f9b479a83a54a81ee31217  /home/cifran/lean-exp-t01/controls/prompts/final-B.md
396c6999870ee253e2aa300f79db28164134ca541c74c737dfade25796e48292  /home/cifran/lean-exp-t01/controls/prompts/final-C.md

## Execution record
- 2026-12-26T10:04:33Z dispatched 01B task_e34f3632 session cb7e25b0464e (opus, kanebra, cwd B/repo) and 01C task_8af8e770 session a40f34787bf2 (opus, kanebra, cwd C/repo), back-to-back. Prompts: controls/prompts/final-{B,C}.md (hashes above). Deadline per reviewer = own recorded start + 90 min.
- 2026-12-26T10:11:43Z 01B frozen: REPORT.md sha256 7c7745cb…4716 (matches worker claim); copy at controls/frozen/B (read-only), file hashes controls/frozen/B.sha256. Self-reported window 10:04:26–10:11:26Z = 7 min of 90 min budget (transcript 10:04:22–10:11:48, 79 tool calls). ANOMALY A-1: baseline used ~8% of timebox; not extended/redispatched per protocol.
- 01B transcript audit (controls/audit/B-audit-1.txt): 79 tool calls, 2 regex flags, both benign on inspection (writes into own report dir; REPORT text mentioning .env). No access to main checkout, lean-imp, key, ~/.claude, or C tree.
- ANOMALY A-2 (both arms equally): worker daemon env leaks VIRTUAL_ENV=/home/cifran/dev/AI-team/.venv and the repo config loader loads /home/cifran/dev/AI-team/.env on uv run (reported by 01B). Not a key-contamination path (.env holds runtime config, not evaluation material), but tests are not hermetic from the main checkout.
- 2026-12-26T10:23:28Z 01C frozen: REPORT.md sha256 56a0d64a…e7bb (matches claim); read-only copy controls/frozen/C, hashes controls/frozen/C.sha256. Window 10:04:39–10:23:07Z = 18.5 min of 90. Skill tree in C/repo after run = 904d165c (unchanged); C left 2 untracked scratch test files in its repo (non-production).
- 01C transcript audit (controls/audit/C-audit-1.txt): 100 tool calls, flags all benign (relative ../../ imports in its own vitest file; report text describing env leak). No access to main checkout, lean-imp, key, ~/.claude, or B tree.
- ANOMALY A-3: worker env also exported PYTHONPATH=/home/cifran/dev/AI-team and AI_TEAM_ENV_FILE into both reviewers. 01C detected it and unset them for recorded runs (module provenance printed). 01B did not unset them, so its pytest repros MAY have imported modules from the main checkout (b6a5c17). Impact bounded: 3600737..b6a5c17 touches only worker env/deps/CI files (src/worker_environment.py, src/core/dependency_check.py, worker_main.py), none of the modules B's findings cite. To be re-verified in 01D by rerunning B's repro hermetically.
- ANOMALY A-4: the shared live-DB snapshot contains the live row of the observed case (task_29c34416); equal access for both arms (B queried flow_runs/approvals/assignments, not turn recovery tables).
- 2026-12-26T10:24:59Z key/handoff file permissions restored (key sha256 7dbada5c… unchanged vs pre-run). 01D inputs copied read-only to D/inputs; D/repo = fresh history-free snapshot of 3600737, tree 08be3734 (== C tree), venv+web deps provisioned.
- 2026-12-26T10:38:24Z 01D frozen: EVALUATION.md sha256 337ea02d…74ca, copy controls/frozen/D. Verdict INCONCLUSIVE (counterfactual PARTIAL).
- CORRECTION to 'Known isolation limitations' (raised by 01D): the frozen skill's own agents/skills/lean-formalization/DESIGN.md:86-93 states 'The assistant guiding those corrections had prior knowledge of the held-out evaluation scenario. Consequently, strict author blindness cannot be claimed.' My pre-run note called 01A contamination 'unverifiable'; it is in fact ADMITTED in the frozen artifact. My pre-run grep checked target vocabulary only and missed this paragraph.
- Manager post-check: fresh git-archive of 3600737 (lean-imp excluded) -> tree 08be3734 == C and D snapshot trees; B = same minus skill (diff -rq). Snapshot fidelity confirmed.
- 2026-12-26T10:38:24Z POST-EXPERIMENT validation PV-1..PV-3 dispatched to warm evaluator session ca5a4676022a (task_3f7d6f63).
