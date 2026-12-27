```yaml
job_id: A115_AGENT_DISCOVERY_FOR_DELEGATION
created_at: "2026-11-15T12:38:20.483147+00:00"        # CANONICAL — set once at dispatch, never derive again
status: ready              # ready | active | blocked | done | dead
owner: ""
depends_on: []
results_ref: DISPATCH_LOG.md#A115             # -> DISPATCH_LOG.md section with the verdict prose
evidence: []                  # artifact paths that PROVE it ran (checked to exist)
updated_at: "2026-11-15T12:39:34.390315+00:00"
```

# A115 · Mesh discovery and collaboration

[A115 on GitHub](https://github.com/nydiokar/AI-team/issues/305) follows the
[scope correction on PR #287](https://github.com/nydiokar/AI-team/pull/287#issuecomment-7188636694).
The operator clarified that an agent can discover peers, send an instruction,
and receive the result with any Case affiliation, including none. Case
operations still enforce their own authority.

## Existing-peer collaboration

1. A current managed carrier claim provides the session a mesh credential.
   Previous Case-scoped credentials require a fresh grant from a managed claim.
2. An agent pages its peers through the gateway. The roster uses session
   ownership, enrollment and lifecycle state. It shows the session's title,
   project name, saved role, backend and model, session state, pending workload,
   queue hold, update time, and whether its carrier is live for that backend now.
   Admission checks the carrier again. Discovery excludes task contents, Case
   identities, host paths and credentials.
3. The sender selects a peer and submits an instruction with a stable
   operation ID. The gateway revalidates the sender and recipient inside
   managed admission. Each new instruction requires an active sending turn.
   The same receipt is available on a retry while the credential is valid.
4. The recipient executes the turn through the existing managed carrier.
   The turn has no implicit Case lineage. Its origin is shown as a peer
   request. Completion uses the existing requester inbox and includes a
   bounded reply excerpt in the normal coalesced wake. Standalone wakes select
   only standalone messages, so Case pause and closure rules still apply to
   their own messages.
5. The existing per-session and fleet queue bounds apply. The gateway caps
   agent instructions at 30 per sender per 10 minutes and four nested mesh
   hops, including follow-ons from a completion wake. The existing Case
   assignment and approval paths keep their distinct authority.

## New capacity

1. An agent running a managed turn asks with `request_capacity`: a self-contained
   objective, backend and explicit model, and optionally effort, carrier and an
   advertised repository. A session without a Case can ask. The request carries no
   Case field, because enrollment is a separate operation with its own authority.
2. The gateway qualifies the request against the carrier's own registration and
   model catalogue before anyone is asked, then stores it as an `approvals` row
   keyed by (session, operation ID). A retry returns the first decision.
3. The operator decides on the Approvals screen, which shows the model, carrier,
   repository and full objective. Only the dashboard credential can decide. The
   `AGENT_CAPACITY_AUTO_APPROVE` flag (default off) approves without asking, only
   for models in `AGENT_CAPACITY_AUTO_MODELS` and only while the last 24 hours of
   spend by requested sessions is fully priced and below `AGENT_CAPACITY_AUTO_MAX_USD`.
4. The wake dispatcher carries out each decision. Approval creates one session with
   an ID derived from the request, checks that the database holds it as approved,
   and admits one managed turn. That admission transaction also completes the
   request, so a crash at any point resumes without a second session or turn.
   Twenty failed attempts close the session and report the failure.
5. The reply returns through the requester's inbox. A refusal, an expiry (24 hours)
   and a failure do too, at the delegation depth of the request.

Limits: 2 open requests or sessions per requester and 4 in the fleet
(`AGENT_CAPACITY_MAX_OPEN_PER_SOURCE`, `AGENT_CAPACITY_MAX_OPEN`), 10 requests per
requester per hour, a 16 KiB objective, and four mesh hops. A session stays open, and
stays a reusable peer, until it is closed.

The spend ceiling decides whether to ask the operator. It does not stop a running turn.

## OpenCode identity

One OpenCode server is shared by all of a worker's sessions, so its configuration
holds only the address of a loopback endpoint in the worker. OpenCode stamps each MCP
call with the calling native session, outside the model's arguments. The worker maps
that session to its active managed turn and uses the credential it holds in memory.
The endpoint accepts connections only from its own OpenCode server process. Idle,
held, closed and native child sessions have no identity.

## Boundary checks

- Discovery admits four concurrent DB operations through the same admission
  permit pool and returns 429 when saturated. The callback keeps the permit
  until SQLite actually exits. An indexed page reads up to 21 rows. At 100
  concurrent requests, at most four such reads can be in flight.
- Discovery has no request body. Its cursor is validated and capped at 256
  characters. The session credential is capped at 256 characters. SQLite has
  a one-second cooperative read budget and bounded busy wait, and MCP requests
  have a transport timeout. Native I/O that disregards the SQLite budget holds
  its permit until return.
- Instructions use the existing streamed request cap, validated arguments,
  managed admission deadline and queue caps. Missing credentials fail closed,
  DB failures return 503, and carrier unavailability uses the managed queue's
  existing assignment and retry rules.
- Capacity requests use the same body cap, four concurrent reads and mutation
  permits. The credential is checked before the body is parsed. A failed insert
  returns 503 and never a receipt. The sweep handles ten decisions per pass.
- The OpenCode endpoint listens on loopback, checks the peer process before
  reading the body, caps a body at 256 KiB, reads for at most 15 seconds and runs
  eight gateway calls at once. Connection threads are bounded only by its one
  permitted peer, the OpenCode server. Garbage gets a 4xx or a JSON-RPC error.
  If the gateway is down the tool reports failure.

## Closure evidence

Prove each journey on the deployed SHA with low-cost models, including a
standalone requester, a peer in a different Case, terminal execution and reply
delivery. Targeted integration tests exercise real route, claim, queue and inbox
code with model execution simulated.

- [#383](https://github.com/nydiokar/AI-team/issues/383) tracks governed capacity requests.
- [#384](https://github.com/nydiokar/AI-team/issues/384) tracks OpenCode caller isolation.
