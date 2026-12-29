# Watched-job latency observation

Issue [#389](https://github.com/nydiokar/AI-team/issues/389) uses a seven-day production window
starting after the updated Linux worker is verified. The collector reads the controller database
with SQLite `mode=ro` and the local worker's `watched_jobs/<job_id>/result.json` receipts. It
runs hourly, carries forward exit timestamps after receipt pruning, and atomically saves samples
and statistics. It records job IDs, nodes, statuses and timing metadata. It saves no commands,
output, session IDs, prompts or bot tokens.

## Compare the stages

- **Registration → process start** measures dispatch to the runner. **Runner-observed exit →
  report** adds worker detection and transport. Only the local receipt directory supplies an
  exact exit observation. Legacy workers and remote workers without receipts remain visible
  in controller-side stages.
- **Report → wake admission** is the historic #389 comparison. Split it at the
  2026-12-28 04:06 UTC gateway deployment. The production pilot reconstructed a median of
  15.845 s (p95 28.907 s, n=38) before and 0.024 s (p95 0.260 s, n=36) after, before
  the worker rollout. These are observational cohorts.
- **Admission → claim → turn start** shows queue and worker scheduling time. Report it
  separately for sessions with and without other unfinished managed work at report time.
  This queue classification is a proxy for an idle session. It cannot see untracked backend
  work or brief activity between process exit and report.
- **Runner-observed exit → wake admission** is the primary outcome. Use local jobs registered
  after the verified rollout with wake requested, no consumption, and no competing queued
  work at report time. A nearest-rank p95 under 5 s with at least 30 valid samples meets the
  descriptive target. Surface missing receipts, missing wakes, and negative clock deltas.
  A short sample is inconclusive. The campaign estimates performance on observed production
  traffic and does not infer a confidence interval or Windows exit-to-admission latency.
  Jobs labeled `A127 study probe …` are reported in the canary cohort and excluded
  from the primary comparison.

## Run on the controller host

Store observations under a private directory on the controller data volume. Give the CLI the
verified worker rollout file, containing a UTC `verified_at` timestamp, build and incarnation.
Create that file only after confirming a fresh heartbeat from the new process. Pass the receipt
directory from `WORKER_STATE_DIR`, or the worker's `logs/carrier_state/<node>/watched_jobs`
directory when that variable is unset.

Run the following command hourly from a persistent systemd user timer. An initial run before
the rollout file exists produces the controller-side pilot. A completed campaign freezes
`final.json` after the seven-day window and a one-hour delivery grace period.
With `--env-file`, the configured gateway Telegram chat receives the 48-hour update and the
final report. The output directory records Telegram acknowledgements by message ID. A failed
delivery can be retried on the next timer tick. Omit the option for local reporting only.

```bash
uv run --locked --no-sync python scripts/observe_watched_jobs.py --db "$HOME/ai-team-data/controller/state/mesh.db" --receipts "$PWD/logs/carrier_state/kanebra/watched_jobs" --directory "$HOME/ai-team-data/controller/observations/watch-job-389" --rollout "$HOME/ai-team-data/controller/observations/watch-job-389/kanebra-rollout.json" --node kanebra --env-file "$PWD/.env"
```

Read `summary.txt` for the latest headline and `latest.json` for per-node stages, status
counts, and raw evidence. Use `final.json` for the final verdict and archive it with the issue
evidence. The timer may be disabled after the final Telegram acknowledgement. Use a fresh
directory and verified rollout marker for another campaign.
