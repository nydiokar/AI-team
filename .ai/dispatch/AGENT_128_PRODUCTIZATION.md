```yaml
job_id: AGENT_128_PRODUCTIZATION
created_at: "2026-12-28T12:57:51.947492+00:00"        # CANONICAL — set once at dispatch, never derive again
status: active              # ready | active | blocked | done | dead
owner: claude-5d441b7ad867
depends_on: []
results_ref: null             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-12-28T12:57:54.984215+00:00"
```

# DISPATCH — 128 · Productization: a new user installs AI-Team and finishes a first task in ten minutes

**Level:** 3 (deployment, security defaults, release pipeline) · **Type:** code and docs
**Authored:** 2026-12-28 · **Spec:** [Productization plan](../../docs/PRODUCTIZATION_PLAN.md)
**Depends on:** none
**Branch:** one `feat/` or `fix/` branch and PR per slice, in a worktree.
**Authorization:** on 2026-12-28 the operator approved autonomous work on everything unblocked. Escalate only for credentials, host access, expenditure or irreversible changes.

> **Read this first.** The plan holds the findings, design, work packages and gates. This packet holds
> only who owns what, the current state and the evidence. Do not copy the plan here.

## State on 2026-12-28, and who acts next

| Part | State |
|---|---|
| WP0, WP1, WP2 | Done and accepted in the VM, with stand-in AI replies |
| WP3 setup command | Passed in the VM with `v1.0.0-rc.5` (`0d5caf98`), with stand-in AI replies. Gate A waits for #419 |
| WP4 update and uninstall | Passed in the VM with `rc.4` and `rc.5`, including a full disk. Gate B also asks for a **real** schema change, which no release has yet |
| Real Claude and Codex | **Not tested by anyone.** The checklist and its result live in [#419](https://github.com/nydiokar/AI-team/issues/419) |
| WP6 public docs, one machine | Written: Quick Start, manual install, update and removal, troubleshooting, `SECURITY.md`, changelog. The recording and Gate D are open |
| WP5 other machines | Not started |

**Read [#419](https://github.com/nydiokar/AI-team/issues/419) before doing anything here.** A ticked box is accepted by a person and is not
repeated. A comment about a failure is the next work. Without either, it is not tested.

**Next for an agent, in this order:** act on failures in #419; test the first release that changes the schema with a
real update before it is published; then WP5. **Waits for the operator:** the run with real accounts (#419), a person for
Gate D, and whether to turn on private vulnerability reporting, which `SECURITY.md` points to.

**Operator decision, 2026-12-28 (closes the A98 question for this release):** after a worker restart an agent gets a
**summary**, not a full resume of its conversation. Better compaction is out of scope. Built for `rc.4`: the summary is no
longer empty after 24 hours, and is also there when a message arrives before a crashed worker is back
([#413](https://github.com/nydiokar/AI-team/issues/413)). That case still has to be repeated with a real SIGKILL in the VM.

## Ownership

| Role | Session | Owns | Does not touch |
|---|---|---|---|
| Implementation | `5d441b7ad867` on kanebra | All product code, templates and docs. Opens and merges PRs. | VMs |
| Validation | `bcf2220acdba` on Horse | VM creation, snapshots and reset. Clean installs, gate runs, independent verdicts. Scripts under `scripts/validation/` only. | Product files. Defects go to implementation. |

The two sessions coordinate with `send_instruction`. A test request always names a commit SHA and exact
steps. A verdict names the same SHA, the VM snapshot, the commands and their output.

## Work and dependencies

| Item | Owner | Needs | Accepted when |
|---|---|---|---|
| WP0 public corrections | Implementation | none | Validation completes a session turn from a fresh clone using only the corrected guide |
| VM environment | Validation | none | Ubuntu 24.04 x86_64 VM runs commands unattended and resets to `bare` and `prereqs` snapshots |
| WP1 presets and doctor | Implementation | WP0 merged | Each conflict has a failing-case test, presets pass, doctor output holds no secret |
| WP2 packaging | Implementation | WP1 | A pre-release installs in the VM without a clone or build |
| WP3 CLI and Gate A | Both | WP2, VM | Gate A verdict from validation |
| WP4 lifecycle and Gate B | Both | Gate A | Gate B verdict from validation |
| WP5 distributed and Gate C | Both | Gate B, A71 for leaving beta | Gate C verdict from validation |
| WP6 public docs and Gate D | Both | Gate B, named tester | Gate D result |

## Limits

- Existing deployments are not changed. Nothing destructive runs outside a disposable VM.
- The Windows host runs a live worker and is the operator's own computer: no reboot, no worker restart.
- No host credentials are copied into a VM.
- No new orchestration infrastructure and no added product scope.

## Before the next gateway deploy

WP0 removes the private default for `SESSION_METADATA_BASE_URL`. If the live controller has
`SESSION_METADATA_ENABLED=1` and relies on that default, metadata generation stops after the deploy.
**Do not deploy until the operator confirms the URL is set in the controller's `.env`.** The live file was
not inspected, because reading it was denied. On 2026-12-28 a test run on kanebra inherited
`SESSION_METADATA_ENABLED` as on, with the URL or key missing, so the controller probably uses the default.

## Needs the operator

- The hands-on test in [#419](https://github.com/nydiokar/AI-team/issues/419), by the operator or a tester. Sections 1 to 3 close Gate A.
- npm name and account (deferred), and a Gate D tester.

## Validation environment

Reported ready by `bcf2220acdba` on 2026-12-28. KVM guests inside a dedicated WSL2 distro, `vmlab`, on Horse.
Hyper-V needs admin rights that the session does not have. The guests run their own kernel and systemd.

- **`ctl`:** Ubuntu 24.04.5 x86_64, 4 vCPU, 4 GB RAM, 24 GB disk. Used for Gates A and B.
- **`worker`:** exists but is shut off, and will be rebuilt to match for Gate C.
- **Snapshots:** `bare`, and `prereqs` with Docker 29.10.2, Compose 5.8.1, Node 22.24.0 and Claude Code 2.1.358, not
  logged in. `wsl.exe -d vmlab -u root -- lab revert ctl <snapshot>` takes 11 s.
- **Network:** internet and the other VM only. The LAN, the tailnet and the live gateway are blocked.
- **Limits:** the user has passwordless sudo and Docker access, so other setups need their own test. The VMs do
  not start by themselves after a Windows reboot. Timings are for nested virtualization.

## Evidence

Filled in as each item is accepted.

- **WP0 first run, `ba7608ae`, snapshot `prereqs`, 2026-12-28:** the Quick Start worked from a fresh clone. Both services were
  healthy after 2 min 18 s and the first reply came after 2 min 55 s. Inference was a stub, so this is not Gate A.
  Defects: the web UI offered a machine that cannot work (fixed in `b261a4b2`), context is lost when a message arrives
  before a crashed worker re-registers ([#413](https://github.com/nydiokar/AI-team/issues/413), older than this job), and node
  `status` can stay `online` without a worker (the guide now checks `live`).
  **Retest at `b261a4b2`: PASS**, including the browser flow, two workers and a reboot.

- **WP1 doctor, `688b2d54`, 2026-12-28:** found every one of six deliberate breaks, leaked no token in 45 output files and
  answered within 2.4 s. The validator reported six wording and accuracy findings, including a fix text that did not
  work and a line that suggested agents ask for permission. All six were changed.
  **Retest at `d6399184`: PASS**, from a fresh install. One advice text was incomplete and is corrected in #414.
- **WP2 pre-release `v1.0.0-rc.1`, `eef5ca1c`, 2026-12-28:** the release workflow passed on its first run. All files and the image
  download without a login and the checksums match. The x86_64 image is 118 MB compressed.
  **VM verdict: PASS** on all six required items. The published files installed with no clone and no build: services
  healthy after 41 s and the first reply after 48 s (stub inference). A reboot and access through `ssh -L` from the second VM
  also worked. Found, and addressed for `v1.0.0-rc.2`: the archive had no way to keep the worker running, a user without `sudo` or
  Docker access got no usable advice, and a release worker did not report its build. #413 stays open and blocks
  the full public release.
- **WP2 pre-release `v1.0.0-rc.2`, `96f44929`, 2026-12-28:** published with the worker service, install without `sudo`
  and release identity. Files, checksums, `release.json` and image identity verified without a login. **VM verdict: PASS**
  for install (healthy 45 s, first reply 58 s), worker service, users without `sudo` or Docker access, and release identity;
  stub inference. The worker is back 14.7 s after a reboot with nobody logged in, and 10 s after SIGKILL.
  **Conversation after a worker restart: PARTIAL.** The agent gets a recap of at most three turns instead of its conversation, so
  earlier "context kept" results in this packet mean "recent turns kept". Whether to resume the native session is reserved
  for the owner by A98 and is open, see #413. Fixed for `rc.3`: the recap dropped the newest turns first, the containers never
  stopped cleanly, the jobs tool was not found, a changed service was not announced, and doctor's order.
  Left open: an interrupted turn shows raw `recovery_resolved` text as its result (low).
- **`v1.0.0-rc.3`, `e1b75e5d`, 2026-12-28:** published. Checksums match and the installer carries the release manifest. npm 12
  refuses to run a package from a URL, so the guide now downloads it first; that form was run on kanebra up to its refusal of arm64.
  **VM, first two items: PASS.** Interactive setup took 63 s including the image and a first task (stub inference), and sessions
  answered after a reboot with nobody logged in. Snapshot `rc3-installed`. Found: a Claude key that exists only in the shell passes
  the checks, but the worker cannot see it, and `doctor` reported no problem. Fixed for `rc.4`.
  Final verdict: all eight items pass. Smaller gaps, fixed in PR #421: Ctrl+C reported success and left the download running;
  the link with the token was printed without a terminal; several refusals and `doctor` fixes did not say what to do.
- **`v1.0.0-rc.4`, `d6c25dda`, 2026-12-28:** published, checksums match.
  **VM, items 1 to 4: PASS** (stub inference): update from `rc.3` in 32 s with the gateway down 5.3 s; waits for or refuses
  working sessions; a failed update goes back by itself, with and without a data format change; an update killed at three
  points is undone and then finishes. Snapshot `rc4-updated`. Gaps, fixed on `fix/rc4-findings`: old images stayed, also after an
  uninstall; cut-off backups stayed; a corrected archive with the same version was ignored; raw recovery text as a result.
  **Items 5 to 8: PASS.** The summary reaches the agent after a real SIGKILL, also when the message arrives first and
  after 24 hours (#413); a shell-only key is handled; the `rc.3` gaps are closed; npm 12 works.
  **Serious gap found:** an update with 300 MB free filled the disk, reported success, and left an AI-Team that could not run
  agents while `doctor` passed. Fixed on the same branch: `update` needs 3 GB before it downloads; a worker registration that
  could not be saved fails, so the worker repeats it; the real start error is shown instead of a timeout; `doctor` reports a
  damaged Claude package. A request that a crash cut off is now in the summary. Not tested by anyone: a real schema change, a
  failure while going back, power loss during an update.
- **`v1.0.0-rc.5`, `0d5caf98`, 2026-12-28:** published, checksums match. **VM: PASS on all seven items** (stub inference):
  update from `rc.3` and `rc.4` in about 30 s with the gateway down under 4 s; a full disk is refused before the download, and
  a worker registers again by itself 26 s after space is free; a damaged package is named and its printed fix works; a request
  that a crash cut off reaches the agent once; a failed release can be replaced; fresh setup with the first task in 56 s.
  Snapshot `rc5-updated`. Open, low: after two crashes in a row only the last request that was cut off is in the summary.
- **WP3 setup command and WP4 update and uninstall, 2026-12-28:** `cli/`, tested against stand-ins only, including a
  failed start that restores the old version and its data. Later the same day setup and uninstall passed in the VM (`rc.3`); `update` had not run there yet. Known limit for WP5:
  an update expects every connected worker to run the new version, so it fits a standalone install only.
- **WP2 image, arm64 build on kanebra, 2026-12-28:** 357 MB unpacked and 126 MB with gzip, against 983 MB unpacked for
  the current image. No layer holds the bundled Claude binary, and the gateway answers `/health`. The same check
  fails on the current image, as it should. x86_64 is covered by CI. Not yet published or installed in the VM.

---
## Milestone (burndown)

- [x] WP0 public corrections merged and proven from a fresh clone (stub inference)
- [x] VM environment ready
- [x] WP1 presets and doctor
- [x] WP2 packaged pre-release (stub inference)
- [ ] WP3 and Gate A
- [ ] WP4 and Gate B
- [ ] WP5 and Gate C
- [ ] WP6 and Gate D

## Closure (fill on completion)
