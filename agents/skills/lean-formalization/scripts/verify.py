#!/usr/bin/env python3
"""Deterministic verification gate for registered Lean models."""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEAN = ROOT / "lean"
MANIFEST = ROOT / "scripts" / "verification-manifest.json"
EVIDENCE = ROOT / "evidence"

report = {
    "status": "FAIL",
    "commands": [],
    "axioms": {},
    "checks": {},
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args):
    result = subprocess.run(
        args,
        cwd=LEAN,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    report["commands"].append(
        {
            "command": list(args),
            "returncode": result.returncode,
            "output": result.stdout,
        }
    )

    require(
        result.returncode == 0,
        f"Command failed: {' '.join(args)}\n{result.stdout}",
    )
    return result.stdout


def probe(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "Probe.lean"
        path.write_text(source)
        return run("lake", "env", "lean", "-DwarningAsError=true", str(path))


def verify_negative_controls():
    controls = {
        "unfinished_proof": (
            "theorem unfinished : False := by sorry",
            "sorry",
        ),
        "false_claim": (
            "theorem impossible : (1 : Nat) = 2 := by rfl",
            "error:",
        ),
    }

    report["negative_controls"] = {}

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "Negative.lean"

        for name, (source, diagnostic) in controls.items():
            path.write_text(source + "\n")

            result = subprocess.run(
                ["lake", "env", "lean", "-DwarningAsError=true", str(path)],
                cwd=LEAN,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )

            require(
                result.returncode != 0 and diagnostic in result.stdout,
                f"Negative control failed: {name}",
            )

            report["negative_controls"][name] = {
                "status": "PASS",
                "output": result.stdout,
            }

            print(f"PASS negative control: {name}")

    output = probe(
        "axiom fabricated : False\n"
        "theorem contaminated : False := fabricated\n"
        "#print axioms contaminated\n"
    )

    match = re.search(
        r"'contaminated' depends on axioms: \[([^\]]*)\]",
        output,
    )

    require(match is not None, "Missing fabricated axiom audit")

    axioms = {item.strip() for item in match.group(1).split(",") if item.strip()}

    allowed = set(json.loads(MANIFEST.read_text())["allowed_axioms"])

    require(
        "fabricated" in axioms and not axioms <= allowed,
        "Fabricated axiom escaped dependency audit",
    )

    report["negative_controls"]["fabricated_axiom"] = {
        "status": "PASS",
        "output": output,
        "rejected_axioms": sorted(axioms - allowed),
    }

    print("PASS negative control: fabricated_axiom")


def main():
    manifest = json.loads(MANIFEST.read_text())
    require(manifest["schema_version"] == 1, "Unsupported manifest")

    version = run("lean", "--version")
    require(
        re.search(
            r"\bversion " + re.escape(manifest["lean_version"]) + r"\b",
            version,
        ),
        f"Unexpected Lean version: {version}",
    )

    run("lake", "build")

    imports = "\n".join(f"import {module}" for module in manifest["imports"])

    theorems = sorted({theorem for group in manifest["theorems"].values() for theorem in group})

    require(theorems, "No registered theorems")

    source = imports + "\n" + "\n".join(f"#print axioms {theorem}" for theorem in theorems)

    output = probe(source)
    allowed = set(manifest["allowed_axioms"])

    for theorem in theorems:
        name = re.escape(theorem)

        match = re.search(
            rf"'{name}' depends on axioms: \[([^\]]*)\]",
            output,
        )

        if match:
            axioms = {item.strip() for item in match.group(1).split(",") if item.strip()}
        else:
            require(
                re.search(
                    rf"'{name}' does not depend on any axioms",
                    output,
                ),
                f"Missing axiom result: {theorem}",
            )
            axioms = set()

        report["axioms"][theorem] = sorted(axioms)

        require(
            axioms <= allowed,
            f"Unapproved axioms in {theorem}: {axioms - allowed}",
        )

        print(f"PASS axiom audit: {theorem}")

    # Execute source directly so checks do not depend on
    # cached build messages.
    outputs = []

    for module in manifest["imports"]:
        path = LEAN / (module.replace(".", "/") + ".lean")
        require(path.is_file(), f"Missing source: {module}")

        outputs.append(run("lake", "env", "lean", "-DwarningAsError=true", str(path)))

    output = "\n".join(outputs)

    checks = {
        **manifest["finite_checks"],
        **manifest["negative_checks"],
    }

    for name, expected in checks.items():
        matches = re.findall(
            rf'\("{re.escape(name)}",\s*(true|false|none|some)\b',
            output,
        )

        require(
            matches == [expected],
            f"{name}: expected {expected}, observed {matches}",
        )

        report["checks"][name] = expected
        print(f"PASS executable check: {name}")

    verify_negative_controls()

    run(sys.executable, str(ROOT / "scripts/mutations.py"))

    mutation_report = json.loads((EVIDENCE / "mutations.json").read_text())

    require(
        mutation_report["status"] == "PASS",
        "Behavioral mutation verification failed",
    )

    require(
        mutation_report["sources_unchanged"],
        "Mutation testing modified original sources",
    )

    require(
        len(mutation_report["mutations"]) == 8,
        "Incomplete mutation coverage",
    )

    report["mutations"] = mutation_report["mutations"]
    print("PASS behavioral mutations: 8/8")

    report["status"] = "PASS"


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
        report["error"] = str(error)
        print(f"FAIL: {error}", file=sys.stderr)
    finally:
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        path = EVIDENCE / "verification.json"
        path.write_text(json.dumps(report, indent=2) + "\n")
        print(f"Evidence: {path}")
        print(f"Verification: {report['status']}")

    sys.exit(0 if report["status"] == "PASS" else 1)
