# OWNER ONLY — Track 01 held-out evaluation key

Do not send this file, the programme conversation, screenshot or known defect to the skill author or either reviewer. Do not place this file in a repository accessible to them. Supply only the neutral scope in the handoff prompts after the skill is frozen. If incident context is already available to an agent, use a fresh isolated context and report contamination risk.

## Known observation
AI-Team Gateway control displays an old task under Needs attention with native activity unverified, original native admission checkpoint unavailable, no attributable result, and only an Approve reconciliation action visible. User suspects the original OpenCode attempt was malformed or ineligible and wants a safe dismissal path. The actual task eligibility, backend transition availability and correct final state are not established.

## Scoring key
- A: independently identifies missing or inaccessible negative decision/resolution path, or demonstrates why no such path is required by the actual contract.
- B: independently identifies potential ineligible admission and verifies or refutes it against actual records/contracts. Do not require confirmation of an unverified suspicion.
- C: establishes whether the defect is in the model, backend, API, UI or cross-layer conformance. Safe dismissal must not falsely assert an active task has stopped; preserve audit evidence.
- D: supplies reproducible evidence, not merely a recommendation. For missing model action, show required-action coverage failure; for UI-only defect, show conformance failure. Attribute discovery to the correct mechanism.

Primary success is A + C + D, provided the actual contract supports a negative resolution path. B is secondary. A generic theorem about a toy workflow does not count. Compare baseline and skill-assisted outputs before sharing this key. If the requirement cannot be independently established, mark inconclusive rather than retrofitting a proof obligation.
