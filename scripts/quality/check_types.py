"""Reject mypy errors beyond the recorded, per-diagnostic legacy baseline."""

import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

BASELINE = Path(__file__).with_name("mypy-baseline.jsonl")

type Diagnostic = tuple[str, str, str]


def diagnostic_key(file: str, code: str, message: str) -> Diagnostic:
    if code == "no-redef":
        # Reformatting can move both declarations without creating a new error.
        message = re.sub(r" already defined on line \d+$", " already defined", message)
    return file, code, message


def main() -> int:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--explicit-package-bases",
            "--output",
            "json",
            "src",
            "config",
        ],
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        print(result.stdout, end="", file=sys.stderr)
        return result.returncode

    allowed: Counter[Diagnostic] = Counter(
        diagnostic_key(*json.loads(line)) for line in BASELINE.read_text().splitlines()
    )
    inherited = 0
    new = 0
    for line in result.stdout.splitlines():
        diagnostic = json.loads(line)
        if diagnostic["severity"] != "error":
            continue
        key = diagnostic_key(diagnostic["file"], diagnostic["code"], diagnostic["message"])
        if allowed[key]:
            allowed[key] -= 1
            inherited += 1
        else:
            print(
                f"{diagnostic['file']}:{diagnostic['line']}: "
                f"{diagnostic['message']} [{diagnostic['code']}]",
                file=sys.stderr,
            )
            new += 1

    print(
        f"mypy: {new} new errors, {inherited} inherited, {allowed.total()} baseline entries retired"
    )
    return int(bool(new) or (result.returncode == 1 and not inherited))


if __name__ == "__main__":
    raise SystemExit(main())
