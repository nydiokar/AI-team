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
   ownership, enrollment and lifecycle state. It shows saved role, model,
   session state, pending workload, queue hold and update time. Carrier readiness is decided at
   admission from the existing scheduler registry. Discovery excludes task
   contents, Case identities, host paths and credentials.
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

## Closure evidence

Prove each journey on the deployed SHA with low-cost models, including a
standalone requester, a peer in a different Case, terminal execution and reply
delivery. Targeted integration tests exercise real route, claim, queue and inbox
code with model execution simulated. Also verify the documented backend
support and the governed path to request new capacity, with bounded and
observable admission, before closing #305. OpenCode server shares MCP
configuration across sessions, so mesh caller identity there requires an
isolated invocation mechanism.

- [#383](https://github.com/nydiokar/AI-team/issues/383) tracks governed capacity requests.
- [#384](https://github.com/nydiokar/AI-team/issues/384) tracks OpenCode caller isolation.
