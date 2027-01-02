# Add a workflow

A workflow is your script, timer, or automation tool. It collects input and asks
AI-Team for one answer. AI-Team queues the run, selects an eligible worker, and
returns text or checked JSON. Your workflow decides when to run and what to do
with the result.

## Create an app key

Ask the operator of a running AI-Team gateway to create a key. On a Compose
installation, the operator runs this from the gateway's checkout:

```sh
docker compose exec --user "$(id -u):$(id -g)" gateway \
  python scripts/app_keys.py create daily-triage \
  --access none --engine claude:haiku --max-parallel 1 --max-per-day 10
```

The command prints the key once. Store it as `AI_TEAM_APP_KEY` in your secret
store or a file readable only by the workflow account. Never put it in a URL
or commit it. The key can only use the run API for its own app. The operator can
list keys with `scripts/app_keys.py list` and revoke one with
`scripts/app_keys.py revoke <key_id>`, run in the same way: as the account that
owns the gateway's data directory.
Revoking a key makes queued runs that have not started fail with
`access_unavailable`; a run that is already working may finish. Lost runs for
the revoked key are not retried.

## Run it from Python

Copy [`app_runs_client.py`](../scripts/app_runs_client.py) into your workflow
directory. It uses Python 3.10 or later and the standard library. Save the
following as `daily_triage.py` next to it. Set `AI_TEAM_URL` to the gateway origin
if it runs on another machine. Use HTTPS for a remote gateway. The client
verifies the certificate and refuses redirects. For cleartext HTTP, it allows
`localhost` and loopback or private IP literals by default. A gateway on a VPN
address in `100.64.0.0/10` requires explicit opt-in for HTTP. For example, use
`RunsClient("http://100.64.1.2:9003", allow_insecure_http=True)` on a trusted
connection. HTTP exposes the key and content to anyone who can observe that
connection.

```python
import json
import os
from datetime import datetime, timezone

from app_runs_client import Engine, RunRequest, RunsClient

client = RunsClient(os.getenv("AI_TEAM_URL", "http://127.0.0.1:9003"))
day = datetime.now(timezone.utc).date()
request = RunRequest(
    engine=Engine("claude", "haiku"),
    access="none",
    instructions="Classify the note. Decide whether it needs a human response.",
    text="The nightly report arrived with no errors and no follow-up requests.",
    output_schema={
        "type": "object",
        "properties": {
            "needs_response": {"type": "boolean"},
            "summary": {"type": "string"},
        },
        "required": ["needs_response", "summary"],
        "additionalProperties": False,
    },
)
result = client.run(
    request,
    idempotency_key=f"daily-triage:{day.isoformat()}",
    timeout=120,
)
print(json.dumps(result.output, ensure_ascii=False))
```

A scheduled job should supply its own idempotency key, such as the job name and
UTC date. With the same body, the key always returns its first run, even if
that run failed or was cancelled. A different body returns
`409 idempotency_key_reused`. To start another run after a confirmed failure or
cancellation, give it a new key such as `daily-triage:2027-01-02:attempt-2`.
Keep that key fixed across retries of that attempt. Never use a new key just
because a create reply was lost. Without a supplied key, the client generates
one before the first send and reuses it across that call's retries.

Use `client.create(request, idempotency_key=...)` to submit without waiting,
`client.wait(run_id, timeout=120)` to wait separately, and
`client.cancel(run_id)` to request cancellation. Standalone create has a
90-second budget. `run(..., timeout=120)` shares one 120-second budget across
create and wait, with at most 90 seconds for create. An active run may still report
`running` while it stops. For images, pass
`images=(Image("image/png", Path("chart.png")),)` or use image bytes instead of
the path. Import `Image` and `Path` from `app_runs_client` and `pathlib` respectively.

## Schedule it

Place both Python files in `/opt/daily-triage`. Put `AI_TEAM_APP_KEY` and
`AI_TEAM_URL` in `/etc/daily-triage.env` as `NAME=value` assignments. Give
the workflow account read access and keep the file private. The examples below
use 07:00 in the scheduler's local time zone. The idempotency key still uses UTC.

For a systemd user timer, save these units under `~/.config/systemd/user/`.
Use the user account that has access to the files.

```ini
# daily-triage.service
[Service]
Type=oneshot
WorkingDirectory=/opt/daily-triage
EnvironmentFile=/etc/daily-triage.env
ExecStart=/usr/bin/python3 /opt/daily-triage/daily_triage.py
```

```ini
# daily-triage.timer
[Timer]
OnCalendar=*-*-* 07:00:00
Persistent=true

[Install]
WantedBy=timers.target
```

Run `systemctl --user daemon-reload` and
`systemctl --user enable --now daily-triage.timer`. On a server, also run
`loginctl enable-linger <user>` for that account (`sudo` may be needed).
Without it, the timer runs only while the user is logged in.

For cron, place this line in the workflow account's crontab instead:

```cron
0 7 * * * set -a; . /etc/daily-triage.env && cd /opt/daily-triage && /usr/bin/python3 daily_triage.py
```

The script prints the result. Scheduler logs or mail can keep whatever the
script prints, so remove that line if the output is private.

## Choose access

A level works only after an operator has offered it on an eligible worker.
If no online worker can enforce the chosen combination, the gateway returns
`409 access_unavailable`. The app key must allow the level, engine, and model.

| Level | Use it for |
|---|---|
| `none` | Answers about data you supply. Send private data here. |
| `web` | Public research with web search. A search query is a way out for data. There is no WebFetch. |
| `read` | Reading one folder approved by the operator. Supply that exact path as `folder`. The run can follow hard links, so the folder must not be writable by others. |

For research plus private data, use two runs. First use `web` with public input
only. Then use `none` with the research result and the private data. Pass the
research result as input data, treat it as untrusted, and keep it out of the
instructions.

Codex offers only `none`. Claude `read` and Codex `none` are offered by Linux
workers only; they have not been tested on Windows. Hooks that an administrator manages on the host still
run where configured by the engine. Restricted runs do not inherit Bedrock or
Vertex credentials.

## Handle errors

| Client error | What it means |
|---|---|
| `Refused` | Read `status`, `reason`, and the bounded `message`. For example, `409 access_unavailable` means the operator needs to offer the requested level on a worker. `429 daily_limit_reached` is a daily cap. |
| `RunFailed` | The run ended with `error_code`. Documented codes include `policy_not_enforced`, `invalid_output`, `engine_error`, `timed_out`, `node_lost`, and `access_unavailable`. A new code still raises this error and sets `known_code` to false. |
| `Cancelled` | The run ended in the cancelled state. |
| `StillRunning` | The gateway confirmed that the run was pending when the wait budget ran out. Call `wait(error.run_id, timeout=...)` later. |
| `Unreachable` | A usable reply did not arrive within the budget. The run may still exist. Resume waiting with `run_id` if available. If create lost its answer, resubmit the same body with `idempotency_key` from the error. |
| `ProtocolError` | A reply could not be understood, such as a future run status or a reply larger than 8 MiB. |

The client retries connection loss, HTTP `502`, `503`, and `504`, and the
temporary `429` reasons `run_queue_full`, `too_many_waiters`,
`too_many_admissions`, and `concurrency_limit_reached`. It sends the same body
and `Idempotency-Key` again until the applicable deadline, with backoff capped
at five seconds. `daily_limit_reached` is final. A definite refusal ends the
call. If the gateway has no stable refusal reason,
the client reports `unknown_refusal` and keeps the HTTP status. Neither a
wait deadline nor a lost response cancels a run.

A `RunFailed` run is stored. The same `Idempotency-Key` returns that same failed
run for good, whatever its `error_code`, including `access_unavailable`. To try
again, use a new key.

A `Refused` request with status `409` or `429` stored nothing. If your app handles
each event only once, don't drop the event: `409 access_unavailable` (no suitable
worker is online right now, for example during a restart) and
`429 daily_limit_reached` can pass later. Send the same body with the same
`Idempotency-Key` again on a later run of your app. The same is true for `401` and
`403`, after the operator fixes the key. Status `422`, and
`409 idempotency_key_reused`, will not change until you change the request.

## Request limits and retention

- The HTTP body limit is **4 MiB**, including base64 images. Send at most 64
  parts, including up to 16 PNG, JPEG, WebP or GIF images.
- The whole body must arrive within **5 seconds**. If not, the gateway answers
  `408 body_read_timeout` and the client does not retry. Send large images over a
  fast connection: 4 MiB needs about 7 Mbit/s.
- Instructions, text, and schema share a **262,144-character** limit.
- Use JSON Schema draft-07 or omit `$schema`. Use local, non-recursive
  references. Remote references, `patternProperties`, `$id`, `$dynamicRef`, and
  `$recursiveRef` are unavailable. `pattern` is supported with Rust regular
  expression syntax; look-around and back-references are unsupported. Each
  pattern can have at most 256 characters and 1,000 parts after repetitions
  expand. A schema can have at most 32 different patterns, built within a
  1-second limit, and strings longer than 10,000 characters do not satisfy a
  pattern. The schema also has limits of 64 KiB, 24 levels of nesting, and
  5,000 expanded schema nodes. Claude has a lower schema limit of 30,000
  characters because its schema is passed as one command-line argument. Do not
  put private data in a schema: a Claude schema can be visible in the worker's
  process list while the run executes.
  With Codex, every object must set `additionalProperties` to `false` and
  require all its properties.
- AI-Team keeps instructions, input, images, schema, and output for **30 days**.
  It then clears the content and removes the run's sessions. It keeps status,
  token counts, model names, and the idempotency record. Cost is not stored. The
  operator sees an estimate made from tokens and model. Repeating an old key does
  not recreate an answer that has been cleared. Daily database backups can keep
  cleared content for about **60 days after the run ends**. Pinned backups and
  manually made copies remain until someone removes them.

## Use HTTP steps in n8n or Make

1. Store the app key as a secret. In the create HTTP step, send
   `POST /api/runs` with `Authorization: Bearer <app key>`,
   `Content-Type: application/json`, and `Idempotency-Key: daily-triage:<UTC-date>`.
   Disable redirects on requests carrying the key. Use a body such as:

   ```json
   {
     "access": "none",
     "engine": {"backend": "claude", "model": "haiku"},
     "instructions": "Summarize the note in one sentence.",
     "input": [{"type": "text", "text": "The report arrived without errors."}]
   }
   ```

2. Save `run_id` from the `202` reply. With the same bearer header, send
   `GET /api/runs/{run_id}?wait=30`. Give the HTTP step more than 30 seconds to
   receive the reply. Repeat while status is `queued` or `running`, up to
   your workflow's deadline. A wait deadline leaves the run in place.
3. On `completed`, take `output`. On `failed`, check `error_code`. On
   `cancelled`, stop. To request cancellation, send
   `POST /api/runs/{run_id}/cancel` with the same bearer header.
4. Retry a lost create with the same key and body. Use the same bounded retry
   rules described above. For HTTP refusals, read `detail.reason` when present.
