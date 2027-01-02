# Control API

The gateway exposes a single HTTP control plane (default `http://127.0.0.1:9003`).
This folder is the **self-describing map** of that surface — generated from the
running application, not hand-maintained, so it mirrors the code.

| File | What it is |
| ---- | ---------- |
| [`openapi.json`](./openapi.json) | OpenAPI 3.1 schema, emitted from the live app + a metadata overlay (auth scheme, resource tags, servers, error contract). |
| [`index.html`](./index.html) | Browsable, try-it reference ([Scalar](https://scalar.com)) rendering the spec above. |
| [`ERRORS.md`](./ERRORS.md) | Error catalog — every `reason` code and its HTTP status, generated from `_REASON_STATUS`. |

## Explore the surface

Open the reference in a browser:

```bash
python -m http.server -d docs/api 8080
# → http://127.0.0.1:8080
```

Each endpoint advertises its request body (typed Pydantic models), the resource
group it belongs to, and the uniform error responses it can return. Reading
*payload in → response out* is enough to understand what an endpoint does.

## Your first request (60 seconds)

The gateway's `DASHBOARD_TOKEN` signs a device in; every other call uses the credential that
`POST /api/owner/session` returns. Agents call as themselves with `scripts/agent_api.py`. See
[Caller identity](../RUNBOOKS/CALLER_IDENTITY.md). Mesh discovery
(`GET /api/agent/peers`) uses the carrier-issued `AITeamSender` session credential.
The same credential authorizes peer instructions on the managed turn endpoint and
requests for a new agent (`/api/agent/capacity-requests`).
`GET /health` needs none — start there:

```bash
# 1. Liveness — no auth
curl -s http://127.0.0.1:9003/health

# 2. An authenticated read
CREDENTIAL=$(curl -s -X POST http://127.0.0.1:9003/api/owner/session \
  -H "Authorization: Bearer $DASHBOARD_TOKEN" | jq -r .credential)
curl -s http://127.0.0.1:9003/api/sessions -H "Authorization: Bearer $CREDENTIAL"
```

Failed calls come back as a stable envelope — map the `reason`, not the prose:

```json
{ "ok": false, "reason": "session_not_found", "detail": "..." }
```

See [`ERRORS.md`](./ERRORS.md) for the full code → status table.

## App runs

An app asks for one answer with its own key (`Authorization: Bearer aitk_…`), which works on
these three routes and nowhere else. The owner creates keys with `scripts/app_keys.py`
([scope and handling](../backend/MESH_SECURITY.md#app-keys)).

| Call | Does |
|---|---|
| `POST /api/runs` with `Idempotency-Key` | Admits a run and answers `202` with `run_id` |
| `GET /api/runs/{run_id}?wait=30` | Returns status, output, model and usage |
| `POST /api/runs/{run_id}/cancel` | Cancels it |

`status` is `queued` (waiting for a free slot), `running` (also while the answer is being
checked), `completed`, `failed` or `cancelled`. `output` and `model_used` are set only on
`completed`. With an `output_schema` the output satisfies it; without one it is text. A
`failed` run carries one `error_code`:

| `error_code` | Meaning |
|---|---|
| `access_unavailable` | No worker could enforce the requested access, or the key was revoked before the run started |
| `policy_not_enforced` | The engine broke the access level, or another model answered |
| `invalid_output` | The answer did not satisfy the request, was over 1 MiB, or took over 2 s to check |
| `engine_error` | The engine failed (sign-in, quota, rate limit, upstream, request) |
| `timed_out` | It waited over 60 minutes for a slot, or the engine stopped making progress |
| `node_lost` | The worker was lost twice, or once with no other worker to take it |

A run whose worker is lost is tried once more, as a second entry in `attempts`. A cancelled
run never becomes `completed`. Each app may have 50 runs waiting, all apps together 200
(`429 run_queue_full`). After 30 days the content and output are deleted; status, usage and
the idempotency key stay, so a repeat still returns the same run. A worker counts as lost
after about six and a half minutes of silence.

Two answers to `POST /api/runs` are temporary: send the same request, with the same
`Idempotency-Key`, again after a short pause.

| Status `reason` | When |
|---|---|
| `429 too_many_admissions` | Two requests of this app are already being checked |
| `429 concurrency_limit_reached` | Two of this app's bodies over 256 KiB are already being read |

A `422` lists at most 20 errors and never repeats the input.

`output_schema` is draft-07 with local `$ref` only; `patternProperties`, `$id` and recursion
are refused (`422 invalid_schema`). `pattern` is an unanchored search over strings, in the
syntax of [Rust's regex engine](https://docs.rs/regex/latest/regex/#syntax), not ECMA-262:

- no look-around and no back-references; a literal `{` is written `\{`; no `x` flag;
- `\d`, `\w` and `\b` also match non-ASCII digits and letters (write `[0-9]` for ASCII only);
- one pattern has at most 256 characters and 1,000 parts after `{m,n}` is written out, and a
  schema at most 32 different patterns, built within 1 s;
- a string of more than 10,000 characters does not satisfy a `pattern`.

For `claude` the schema also has to fit a command line: at most 30,000 characters as one
quoted argument, where every `"` counts twice.

## Live "try it" console

The static reference above is for browsing offline. For an authenticated
request console served **same-origin** by the gateway itself, start it with
Swagger enabled:

```bash
CONTROL_API_DOCS=true python main.py
# → http://127.0.0.1:9003/docs
```

Docs are **off by default** on purpose: `/docs`, `/redoc` and `/openapi.json`
would otherwise expose the full API shape to anyone who can reach the port, with
no authentication (defense in depth). The committed spec in this folder is the
thing you browse without exposing a live surface.

## Regenerating

Whenever the routers or the reason map change, regenerate so the docs stay true:

```bash
uv run --locked --no-sync python scripts/api_docs/generate_api_docs.py
```

The required `test` job runs `scripts/quality/check_openapi.py`, which fails when the committed
`openapi.json` differs from what the application serves. It does not check `ERRORS.md`.

## Known gap (deliberate)

Request bodies are fully modelled; the shared error contract is attached to
every operation. Success **response** bodies are mostly un-modelled today
(handlers return raw `JSONResponse`) and are documented via the shared
`CommandResult` envelope rather than per-endpoint schemas. Hand-inventing those
schemas would drift from the code — adding `response_model=` to the handlers is
the honest next pass. The gap is tracked here rather than hidden.
