# Formalization contract template

Copy this record per change. Keep five layers separate: requirements, executable
model, theorem statements, implementation mapping, and runtime evidence.

```markdown
# Contract: <short name>
Date: <YYYY-MM-DD>   Classification: <stateful-decision|admission|resource-arithmetic|data-transformation|algorithm|none>
Exemption reason (if none): <one line, or N/A>
Toolchain: Lean <pinned version>, core + Std only (no Mathlib)
Frozen commit of this skill: <sha>

## 1. Requirements and independent intent
- Source of truth (requirements / domain contract, not code): <path:line or document>
- Actors: <...>
- Actor-visible outcomes: <...>
- Unknowns / contradictions to escalate: <...>
- Assumptions, numeric semantics (Nat/Int, zero, overflow), excluded states,
  trusted boundaries (clock, DB, external services, UI rendering): <...>

## 2. Executable model
- Persistent state `σ`: <...>
- Events/inputs `ε`: <...>
- Rejection reasons `ρ`: <...>
- Guards: <...>
- Effects (persistent state vs external effects vs UI actions): <...>
- Exceptional cases: <...>
- Initial states and nonvacuity witness: <...>
- Finite domain lists (states, events) and closure proof/check: <...>

## 3. Selected obligations (from obligation-catalogue.md)
| ID | Obligation | Selected? | Reason / exemption | Lean theorem |
|----|------------|-----------|--------------------|--------------|
| O1 | Eligibility / guard exactness | | | |
| O2 | Required-event totality | | | |
| O3 | Determinism | | | |
| O4 | Invariant preservation (step + traces) | | | |
| O5 | Reachability / nonvacuity | | | |
| O6 | Resolution (existence vs guaranteed) | | | |
| O7 | Explicit rejection semantics | | | |
| O8 | Idempotency | | | |
| O9 | Resource arithmetic | | | |

## 4. Proof hygiene
- Command: `python3 agents/skills/lean-formalization/scripts/verify.py`
- `#print axioms` allowlist: propext, Quot.sound, Classical.choice (document any use)
- Banned: sorry, admit, sorryAx, unapproved axioms
- Mutation / broken-model checks for each selected family: <reference to evidence>
- Coverage limits of finite enumeration: <depth, state list, closure check>

## 5. Traceability matrix
| Requirement | Obligation | Lean def/theorem | Implementation (path:line) | UI/API conformance evidence |
|-------------|------------|------------------|----------------------------|-----------------------------|
| | | | | |

## 6. Verdict and findings
- Pre-implementation verdict (PASS / PARTIAL / FAIL / INCONCLUSIVE) + counterexamples:
- Post-implementation verdict + counterexamples / implementation mismatch:
- Findings register (severity, contract violated, counterexample, status):
- Report coverage limits; do not claim universal production conformance from sampled tests.
- Human decision / authorization required: <...>
```
