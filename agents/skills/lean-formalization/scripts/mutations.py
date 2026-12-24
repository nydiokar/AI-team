#!/usr/bin/env python3
"""Behavioral mutation controls using isolated Lean sources."""

import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEAN = ROOT / "lean"
POSITIVE = LEAN / "Examples/Positive.lean"
WALKTHROUGH = LEAN / "Examples/Walkthrough.lean"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def replace_once(source, old, new):
    require(source.count(old) == 1, f"Mutation anchor: {old}")
    return source.replace(old, new)


def execute(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "Mutation.lean"
        path.write_text(source)

        result = subprocess.run(
            ["lake", "env", "lean", "-DwarningAsError=true", str(path)],
            cwd=LEAN,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

        require(
            result.returncode == 0,
            f"Mutation did not compile:\n{result.stdout}",
        )

        return result.stdout


def expect(output, label, value):
    require(
        re.search(
            rf'\("{re.escape(label)}",\s*{value}\b',
            output,
        )
        is not None,
        f"Expected {label}={value}\n{output}",
    )


def main():
    before = {str(path): digest(path) for path in (POSITIVE, WALKTHROUGH)}

    report = {"status": "FAIL", "mutations": {}}

    try:
        source = POSITIVE.read_text()

        # Keep model and executable detectors, omit proof scripts.
        model = source.split("/-- O1 (guard soundness)")[0]
        detectors = source.split("-- MUTATION_EVAL_START")[1]
        detectors = detectors.split("-- MUTATION_EVAL_END")[0]

        base = model + detectors

        extra_checks = """
#eval ("requiredAccepted",
  match step .idle (.hold 7 2) with
  | .ok _ => true
  | .err _ => false)

#eval ("targetReachable",
  (FiniteEnum.reachableUpTo step finiteEvents .idle 5).contains
    (.redeemed 7 2 2))

#eval ("heldCanProgress",
  finiteEvents.any (fun e =>
    match step (.held 7 0 2) e with
    | .ok _ => true
    | .err _ => false))
"""

        base += extra_checks + "\nend SyntheticVoucher\n"

        baseline = execute(base)

        for label in (
            "invCounterexample",
            "guardSoundCounterexample",
            "guardCompleteCounterexample",
            "rejectReasonCounterexample",
            "idempotencyCounterexample",
        ):
            expect(baseline, label, "none")

        for label in (
            "requiredAccepted",
            "targetReachable",
            "heldCanProgress",
        ):
            expect(baseline, label, "true")

        report["baseline"] = baseline

        mutations = [
            (
                "O1_forbidden_acceptance",
                "| .idle, .hold _ _ => .err .badLimit",
                "| .idle, .hold a lim => .ok (.held a 0 lim)",
                {"guardSoundCounterexample": "some"},
            ),
            (
                "O1_O2_required_rejection",
                "| .idle, .hold a limit => .ok (.held a 0 limit)",
                "| .idle, .hold _ _ => .err .badLimit",
                {
                    "guardCompleteCounterexample": "some",
                    "requiredAccepted": "false",
                },
            ),
            (
                "O4_O9_resource_overflow",
                ".ok (.held a (used + amount) limit)",
                ".ok (.held a (used + amount + limit) limit)",
                {"invCounterexample": "some"},
            ),
            (
                "O5_unreachable_outcome",
                "| .held a used limit, .redeem _ => .ok (.redeemed a used limit)",
                "| .held _ _ _, .redeem _ => .err .wrongState",
                {"targetReachable": "false"},
            ),
            (
                "O6_nonterminal_dead_end",
                "| .held a used limit, .spend _ amount => .ok (.held a (used + amount) limit)",
                "| .held _ _ _, .spend _ _ => .err .wrongState",
                {"heldCanProgress": "false"},
            ),
            (
                "O7_wrong_rejection_reason",
                "| .held a _ _, .redeem b =>\n"
                "            if a = b then .err .wrongState else .err .wrongActor",
                "| .held _ _ _, .redeem _ => .err .wrongActor",
                {"rejectReasonCounterexample": "some"},
            ),
            (
                "O8_non_idempotent_close",
                "| .redeemed a used limit, .close _ => .ok (.redeemed a used limit)",
                "| .redeemed a used limit, .close _ => .ok (.redeemed a (used + 1) limit)",
                {"idempotencyCounterexample": "some"},
            ),
        ]

        for name, old, new, checks in mutations:
            mutated = replace_once(base, old, new)
            output = execute(mutated)

            for label, expected in checks.items():
                expect(output, label, expected)

            report["mutations"][name] = {
                "status": "PASS",
                "expected": checks,
                "output": output,
            }

            print(f"PASS mutation: {name}")

        # O3: compare deterministic baseline against
        # deliberately nondeterministic relation.
        bad = WALKTHROUGH.read_text()

        good = replace_once(
            bad,
            "decide (s == .ready 0 && cmd == .inc && s' == .ready 2)",
            "false",
        )

        good_output = execute(good)
        bad_output = execute(bad)

        expect(good_output, "badRelNondeterminism", "none")
        expect(bad_output, "badRelNondeterminism", "some")

        report["mutations"]["O3_competing_successors"] = {
            "status": "PASS",
            "baseline": good_output,
            "mutated": bad_output,
        }

        print("PASS mutation: O3_competing_successors")
        report["status"] = "PASS"

    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
        report["error"] = str(error)
        print(f"FAIL: {error}")

    finally:
        after = {str(path): digest(path) for path in (POSITIVE, WALKTHROUGH)}

        report["source_hashes_before"] = before
        report["source_hashes_after"] = after
        report["sources_unchanged"] = before == after

        if before != after:
            report["status"] = "FAIL"

        path = ROOT / "evidence/mutations.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2) + "\n")

        print(f"Evidence: {path}")
        print(f"Mutation verification: {report['status']}")

    return report["status"] == "PASS"


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
