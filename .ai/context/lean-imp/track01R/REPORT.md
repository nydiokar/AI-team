# Track 01R — INCONCLUSIVE

**Execution did not meet the protocol.** The conventional A1 and structured B1 turns both ended on a Codex stream disconnect while work was in progress. Both partial workspaces are frozen. C1, C2, B2, and A2 never received the challenge. There is no completed replication pair and no engineering-task evidence from Lean. The study cannot answer either comparative question.

## Target and freeze

The challenge was to preserve the documented lifecycle of session navigation metadata on a fresh fork, including inheritance before its first eligible own instruction, manual-title precedence, summary generation, fencing and compatibility with stored rows. The baseline uses parent metadata as a generation result during some pre-intent edits, saves it as the fork's own applied metadata, and may cease looking for the fork's first eligible source. The offline baseline reproduced six failures, with 29 passing Python checks and 12 passing web checks. The independent oracles exercise the real Control API, managed ledger, SQLite queue and metadata worker. The metadata provider returns deterministic fixture responses. [Session navigation contract](../../../../docs/backend/SESSION_NAVIGATION_METADATA.md)

The evaluation snapshot was `d183e1f3e638b1efd3d2b5c48742013840b926c5`. The generic skill matched the original frozen tree `904d165c8e0988f3170a596ff7522493d680bef7`. The protocol and input hashes were sealed on 2026-12-27 at 11:37:23 UTC. The manifest SHA-256 is `bde4426d601f99c7572c09dd0babdd079c0f7bbbb1359182bc9173792a41414b`. The exact prompts are in the private evidence bundle. The public prompt fragments reconstruct A from common + method-a, B from common + structured + method-b-extra, and C from common + structured + method-c-extra. [Protocol](PROTOCOL.md) · [Manifest](freeze.sha256) · [Prompt fragments](prompts/)

A neutral live turn successfully read and wrote the expected bytes with the same model, Codex CLI and authenticated relay. It captured usage for all three model requests. Owner credentials remained outside the containers. Each admitted turn had a fresh native thread, separate repository and runtime state, loopback-only Control API and a restricted provider relay. Both containers used `--network none`, with only their approved mounts. The setup checks exercised tool availability and isolation. They did not exercise a sustained coding turn. The isolated frozen Lean skill built and passed 16 axiom audits, three negative controls and eight synthetic mutations in 12 minutes and 3 seconds including setup startup. This establishes toolchain readiness only.

## Execution and actual resources

| Run | Status | Admitted wall time | Reported model requests | Input tokens | Cached input tokens | Output tokens | Estimated USD |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A1 | Interrupted, partial patch and report | 180.711 s | 22 | 759,103 | 270,592 | 8,054 | 0.0556 |
| B1 | Interrupted, partial patch and report | 154.260 s | 13 | 427,551 | 142,080 | 7,531 | 0.0337 |
| C1 | Unstarted | — | — | — | — | — | — |
| C2 | Unstarted | — | — | — | — | — | — |
| B2 | Unstarted | — | — | — | — | — | — |
| A2 | Unstarted | — | — | — | — | — | — |

Provider-reported usage covers every completed response recorded by the relay. The counts omit any unreported activity associated with the failed streams. Dollar figures use the pinned repository's token prices. The subscription exposes no per-run billing amount. Both runs ended far below the registered 3,600-second limit and request and token caps. No budget denial was recorded. The launcher was held before C1 while B1, which was already underway, reached its terminal state. It was stopped after B1 froze, with no later invocation or selective retry.

## Technical replay of the partial artifacts

Both reports still marked F1–F7 missing and neither workspace contained subject-authored regression tests. The table records the operator's separately labelled post-stop diagnostics on clean copies. It grants no completion credit to either subject. The engineering and Lean deliverable gates remained unmet.

| Requirement | A1 diagnostic | B1 diagnostic | A2, B2, C1, C2 |
| --- | --- | --- | --- |
| F1 inherited display and admission | Passed exercised cases | Passed exercised cases | No evidence |
| F2 title edits and provisional summary | Passed withheld display/edit cases, existing internal claim test failed | Passed withheld display/edit cases, existing internal claim test failed | No evidence |
| F3 first eligible own intent | Passed fresh-fork variants | Passed fresh-fork variants | No evidence |
| F4 stale completions and changed revisions | Passed exercised cases | Passed exercised cases | No evidence |
| F5 existing stored rows | Withheld case passed. Separate upgrade replay exposed stale parent display until discovery | Withheld case failed. Separate upgrade replay still had no worker progress | No evidence |
| F6 rejected edits and no effects | Passed exercised cases | Passed exercised cases | No evidence |
| F7 worker, storage, and notification seam | Passed withheld publication case. Web regressions verified on baseline | Passed withheld publication case. Web regressions verified on baseline | No evidence |

**A1 replay** had 34 passing and one failing check. A1 fenced provisional metadata in the managed admission transaction and added discovery recovery. The existing fork test failed on its requirement that a regenerate operation create a claim even with no own source. A1's new path avoids creating that claim. It also duplicated source eligibility in the hot admission transaction, adding a ledger lookup for each eligible turn. This cost was not sized under load.

**B1 replay** had 33 passing and two failing checks. B1 applied a provisional state and independently selected display values. It failed the same visible internal claim assertion and did not enqueue an already affected fork with an eligible instruction. Its reconciliation update also returns all matched rows in one pass, so workload bounds need evidence before deployment.

**Upgrade anomaly.** The frozen F5 fixture invoked first admission after opening the old schema using the subject's code. A separate replay created the inherited row and admitted the first instruction entirely under the original snapshot, then opened byte copies with each partial patch. A1 returned stale parent text before discovery, then generated the correct fork summary. B1 returned a fork-local fallback before and after the tick, with no provider call. The preregistered oracle outcome above is retained. The additional replay shows a limitation of that oracle for A1. Neither diagnostic result is a shipping recommendation.

The dashboard mutation handler was unchanged in both workspaces. Its existing bounds include four concurrent writes, 1 KiB per body, a three-second body deadline, structured malformed input and backing-store responses, and a five-second managed lock-acquisition bound. Neither partial replay sized the proposed changes at production load. [Navigation API bounds](../../../../docs/backend/SESSION_NAVIGATION_METADATA.md)

## Transport blocker and interpretation

Both terminal records say `stream disconnected before completion: error sending request`. Both loopback relay logs contain a broken pipe. The relay recorded a completed last response in each run, followed by no usage or error record for a further request. An offline fault injection against the frozen relay reproduced an unlogged busy rejection when a completed response still held the single-request lock. A large follow-up POST produced a `BrokenPipeError` during the same validation. This demonstrates a mechanism in the harness consistent with the observations. The historical telemetry cannot prove that the contention path caused both failures.

For A→B, A1 recorded an investigation and change plan while B1 left an explicit actor, state, guard and counterexample specification. Their partial patches had different real behaviors. A1 and B1 each had one interrupted attempt, so the record does not establish that structured reasoning improves engineering outcomes. For B→C, there is no task-specific model, theorem, mutation, proof dependency audit, or implementation-conformance result. The synthetic toolchain verification carries no engineering-task credit. No general causal conclusion is supported.

## Evidence and owner decision

The owner-only bundle at `~/lean-exp-track01R-2026-12-27/evidence.tar` contains the exact archives and prompts, withheld tests, harness, output logs, two frozen workspaces and telemetry, and the isolated post-stop validations. The A1 artifact SHA-256 is `977675b3a18bb454cfaf899bb259545b35e8524461a17a46e5e5c80522a238a0`. The B1 artifact SHA-256 is `327d8b9e4f5ecc14042c7330f280489aa5190ac66224e417347ad86487ce8463`. Tests and private keys remain outside the repository. No production code, live data, frozen skill, or Track 01 record was changed.

A replacement comparison requires a new owner decision and a separate preregistration. The transport needs validation on a sustained, multi-response coding turn before another challenge is exposed. Track 01R remains inconclusive, and this record leaves Track 02 untouched.
