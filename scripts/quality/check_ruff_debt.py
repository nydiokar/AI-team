"""Fail on new Ruff debt and allow the recorded baseline to shrink."""

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from pydantic import BaseModel

BASELINE = Path("scripts/quality/ruff-baseline.jsonl")
RULES = "F811,F841,DTZ,ASYNC,S110,S112,BLE001"
type Fingerprint = tuple[str, str, str, str]


class Location(BaseModel):
    row: int
    column: int


class Finding(BaseModel):
    filename: Path
    code: str
    message: str
    location: Location


def source_anchors(tree: ast.AST) -> list[tuple[ast.stmt | ast.ExceptHandler, str]]:
    anchors: list[tuple[ast.stmt | ast.ExceptHandler, str]] = []

    def visit(node: ast.AST, scope: str) -> None:
        if isinstance(node, (ast.stmt, ast.ExceptHandler)):
            anchors.append((node, scope))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = f"{scope}/{node.name}"
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, "")
    return anchors


def source_identity(
    anchors: list[tuple[ast.stmt | ast.ExceptHandler, str]], row: int, column: int
) -> str:
    node, scope = max(
        (
            (node, scope)
            for node, scope in anchors
            if (node.lineno, node.col_offset) <= (row, column) and row <= (node.end_lineno or 0)
        ),
        key=lambda item: (item[0].lineno, item[0].col_offset),
    )
    source = ast.dump(node)
    return f"{scope}\n{source}"


def scan() -> dict[Fingerprint, list[Location]]:
    paths = sorted(
        {
            name
            for name in git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split(
                "\0"
            )
            if Path(name).suffix in {".py", ".pyi"} and Path(name).is_file()
        }
    )
    if not paths:
        return {}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select",
            RULES,
            "--isolated",
            "--target-version",
            "py312",
            "--ignore-noqa",
            "--output-format",
            "json",
            "--",
            *paths,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise SystemExit(result.stderr or f"Ruff exited {result.returncode}")

    by_key: dict[Fingerprint, list[Location]] = {}
    files: dict[Path, tuple[list[str], list[tuple[ast.stmt | ast.ExceptHandler, str]]]] = {}
    for entry in json.loads(result.stdout):
        finding = Finding.model_validate(entry)
        path = finding.filename
        if path not in files:
            source = path.read_text(encoding="utf-8-sig")
            files[path] = source.splitlines(), source_anchors(ast.parse(source))
        lines, anchors = files[path]
        row = finding.location.row
        column = len(lines[row - 1][: finding.location.column - 1].encode())
        identity = source_identity(anchors, row, column)
        message = finding.message
        if finding.code == "F811":
            origin = re.search(r" from line (\d+):", message)
            if origin:
                identity += "\n" + source_identity(anchors, int(origin[1]), sys.maxsize)
                message = message.replace(origin[0], ":", 1)
        key = (
            path.relative_to(Path.cwd()).as_posix(),
            finding.code,
            message,
            hashlib.sha256(identity.encode()).hexdigest(),
        )
        by_key.setdefault(key, []).append(finding.location)
    if result.returncode == 1 and not by_key:
        raise SystemExit("Ruff failed without reporting any findings")
    return by_key


def load_baseline(data: str) -> Counter[Fingerprint]:
    return Counter(tuple(json.loads(line)) for line in data.splitlines())


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, timeout=30)


def trusted_baseline(base: str, bootstrap: str) -> Counter[Fingerprint]:
    # The immutable initial snapshot is the authority only before main has a baseline.
    paths = git("ls-tree", "--name-only", base, "--", BASELINE.as_posix())
    if not paths.strip():
        git("merge-base", "--is-ancestor", bootstrap, "HEAD")
        base = bootstrap
    return load_baseline(git("show", f"{base}:{BASELINE.as_posix()}"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="trusted base commit supplied by CI")
    parser.add_argument("--bootstrap", help="immutable initial baseline commit")
    parser.add_argument("--reduce", action="store_true", help="remove resolved entries locally")
    args = parser.parse_args()
    if bool(args.base) != bool(args.bootstrap) or (args.reduce and args.base):
        parser.error("use --base and --bootstrap together, or use --reduce locally")

    findings = scan()
    current = Counter({key: len(locations) for key, locations in findings.items()})
    allowed = load_baseline(BASELINE.read_text())
    trusted = trusted_baseline(args.base, args.bootstrap) if args.base else allowed
    expansion = allowed - trusted
    new = current - allowed
    resolved = allowed - current
    for path, rule, message, identity in sorted(new):
        for location in findings[(path, rule, message, identity)][
            allowed[(path, rule, message, identity)] :
        ]:
            print(f"{path}:{location.row}:{location.column}: {rule} {message}")
    for (path, rule, message, _identity), count in sorted(expansion.items()):
        print(f"{path}: unauthorized baseline addition ({count} × {rule}) {message}")

    if resolved and not args.reduce:
        print("Run python scripts/quality/check_ruff_debt.py --reduce to retire resolved entries.")
    if args.reduce and not new:
        BASELINE.write_text(
            "".join(
                json.dumps(key, ensure_ascii=False) + "\n" for key in sorted(current.elements())
            )
        )
    print(
        f"Ruff debt: {new.total()} new, {(trusted - current).total()} resolved, "
        f"{(allowed & current).total()} inherited, {expansion.total()} unauthorized baseline additions"
    )
    return int(bool(new or expansion or (resolved and not args.reduce)))


if __name__ == "__main__":
    raise SystemExit(main())
