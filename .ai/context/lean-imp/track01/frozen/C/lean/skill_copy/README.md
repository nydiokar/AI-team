# Lean Formalization

Generic formalization skill for agent-assisted software development.

## Installation

Requirements:
- Lean 4.37.1 and Lake
- Python 3
- Lean and Lake available on PATH

The toolchain is pinned in lean/lean-toolchain.
Install the corresponding official Lean release or use Elan.

No Mathlib or third-party Python dependencies are required.

## Verification

From the repository root:

    python3 agents/skills/lean-formalization/scripts/verify.py

From the skill directory:

    python3 scripts/verify.py

## Components

- SKILL.md: agent workflow and formalization instructions.
- lean/TransitionLib/: reusable transition and obligation library.
- lean/Examples/: synthetic demonstrations.
- references/: obligation catalogue, contract template and learner guide.
- scripts/verification-manifest.json: registered verification targets.
- scripts/verify.py: unified verification gate.
- scripts/mutations.py: isolated behavioral mutation controls.
- evidence/: generated verification results.

## Extending verification

Register new model imports, theorem names and executable checks
in the verification manifest. Include new libraries in the Lake
configuration where necessary.

Add independent contract statements, nonvacuity witnesses,
counterexamples, mutation controls and implementation conformance
evidence for the new model.

The runner does not automatically discover unregistered obligations.

## Experimental status

The initial synthetic verification suite covers:
- 16 registered universal theorems.
- 6 positive executable checks.
- 1 expected relational counterexample.
- 3 negative proof/dependency controls.
- 8 behavioral mutations across 9 obligation families.

Production effectiveness remains untested.
