# Caller identity

The control API (`:9003`) and the task server (`:9002`) record who made each change. There are
four kinds of caller:

| Kind | Credential | Recorded as |
|---|---|---|
| `owner` | A device credential from `POST /api/owner/session` (90 days; the Web UI renews it) | `owner:<your name>` |
| `agent` | The session's own credential, in the file that `AI_TEAM_AGENT_CREDENTIAL_FILE` names | `agent:<name>:<session id>` |
| `node` | The shared `WORKER_TOKEN` | the name it sent, marked `(unverified)`, else `unidentified:node` |
| `owner_token` | The raw `DASHBOARD_TOKEN` | `unidentified:owner_token` |

An agent's recorded name comes from its credential. A different name in the request is ignored.
Only the owner's messages are stored as written by a person. A message from an agent or with the
shared token is stored as automation. On an install that sets no `DASHBOARD_TOKEN`, the shared
token is the owner's too, and the two cannot be told apart.
Agents keep their freedom to act: they can change flags and call the other routes. Only these stay
with the owner: signing devices in, setting the owner's name, protected Cases, approving an
agent's own capacity request (another agent may approve it), and rewriting the owner's queued turn.

This tells callers apart. It does not contain an agent that sets out to pose as another one:
agents on a host share one OS user and can read each other's files and `.env`.

## Your name

Set it in the Web UI under **System**, or with `PUT /api/owner/name {"name": "..."}`. Agents get
a random two-word name when their session first runs, and keep it. No name is used twice.

## Call the API as an agent

```bash
python scripts/agent_api.py GET /api/identity/me
python scripts/agent_api.py PUT /api/flags/NAME '{"value": true}'
```

Outside an agent session the script uses the shared `WORKER_TOKEN`.

## Who changed something

```bash
python scripts/agent_api.py GET '/api/identity/audit?path=/api/flags&limit=20'
python scripts/agent_api.py GET '/api/identity/audit?caller=brisk-otter'
```

Every request that can change something is kept for 90 days, also when the route refused it. Not
kept: a request whose credential was not accepted, and the wake-up hints that the gateway's own
processes send each other (`/internal/`).

## The owner token watch

The gateway counts each use of the raw `DASHBOARD_TOKEN` and brings it to zero:

1. On the first day it only collects.
2. Then you get at most one message a day, by Telegram and app push, and only about a source
   that was not reported before. No new source means no message.
3. After 7 days of watching without a use other than sign-ins (time in which the gateway was down
   does not count), `OWNER_TOKEN_RETIRED` turns on and you get a
   final message. From then on the token only signs devices in.
4. Later messages mean that something new tried the token and was refused.

### When a message names something you do not recognise

```bash
python scripts/agent_api.py GET /api/identity/owner-token
```

Each entry says which program called which route from which machine, and which agents were working
at that moment. Those agents are who to ask first, not proof. Then:

- **`curl` or `Python-urllib` on a worker machine:** an agent read the token from `.env`, or a
  script still uses it. Search with `git grep -n DASHBOARD_TOKEN -- scripts src`, and make the
  script use `src/core/agent_credential.py` or `scripts/agent_api.py`.
- **A session id is shown:** the caller sent it. Open that session, or read its audit entries.
- **A browser:** an old tab still holds the token. Reload the page.
- **`POST /api/owner/session` from a program you do not know:** it signed in as you. Rotate the
  token.

### Undo, or finish sooner

```bash
scripts/ops_flag.sh unset OWNER_TOKEN_RETIRED   # accept the token again; the watch will not retire it twice
scripts/ops_flag.sh on OWNER_TOKEN_RETIRED      # refuse it now
```

Rotating `DASHBOARD_TOKEN` in `.env` and recreating the gateway signs every device out at once.

## An agent shows up as `(unverified)`

It used the shared token, because its own credential was missing or refused:

- The worker on that machine still runs code from before this feature. Restart it when it is idle.
- It is an OpenCode shell. One OpenCode server is shared by the sessions of a repository, so its
  shells have no credential of their own. Its MCP tools on other backends are not affected.
- The worker logged `event=agent_credentials_unavailable` or `event=agent_credential_not_stored`.
