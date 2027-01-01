"""Judge a pull request's CI workflow changes. Run from the base revision's checkout.

    check_workflow_changes.py --base HEAD --head <sha>

A change under .github/workflows/ or .github/actions/ must come in its own pull request, and no
other job may carry the name of a required check. The head is read as data through git; nothing
from it is run. docs/PYTHON_QUALITY.md ("Workflow changes") states the rule and its limits.

Exit codes: 0 met, 1 violation, 2 invalid or incomplete input.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

import yaml

WORKFLOWS: str = ".github/workflows/"
ACTIONS: str = ".github/actions/"
# Required check name -> the one workflow that may have a job of that name.
REQUIRED: dict[str, str] = {
    "test": f"{WORKFLOWS}ci.yml",
    "isolated-docker": f"{WORKFLOWS}ci.yml",
    "workflow-gate": f"{WORKFLOWS}workflow-gate.yml",
}
ALONGSIDE: tuple[str, ...] = (
    "scripts/quality/check_workflow_changes.py",
    "tests/test_check_workflow_changes.py",
)
REGULAR: tuple[str, ...] = ("100644", "100755")
MAX_BYTES: int = 512 * 1024
MAX_LINES: int = 60

type Jobs = dict[str, dict[str, Any]]


class Change(NamedTuple):
    mode: str  # the mode in the head; 000000 when deleted
    path: str


class Invalid(ValueError):
    """Input that cannot be judged. Never a pass."""


def safe(text: object) -> str:
    """Untrusted text for the log and the summary: no workflow command or markup survives."""
    return re.sub(r"[^A-Za-z0-9 ._/()+,=@'-]", "?", str(text))[:200]


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if done.returncode:
        raise Invalid(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout.decode(errors="surrogateescape")


def _commit(repo: Path, rev: str) -> str:
    return _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").strip()


def merge_bases(repo: Path, base: str, head: str) -> list[str]:
    if _git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise Invalid("no merge base can be trusted: the checkout is shallow")
    try:
        return _git(repo, "merge-base", "--all", base, head).split()
    except Invalid as error:
        raise Invalid("no merge base between the base and the head") from error


def changes(repo: Path, bases: list[str], head: str) -> list[Change]:
    """Every path the head changes. A rename is a deletion and an addition."""
    found: set[Change] = set()
    for base in bases:
        fields: list[str] = _git(
            repo,
            "diff-tree",
            "-r",
            "-z",
            "--raw",
            "--no-renames",
            "--ignore-submodules=none",
            base,
            head,
        ).split("\0")
        found.update(Change(meta.split()[1], path) for meta, path in zip(*[iter(fields)] * 2))
    return sorted(found, key=lambda change: change.path)


def is_workflow(path: str) -> bool:
    return path == ".github" or f"{path}/".startswith((WORKFLOWS, ACTIONS))


def may_accompany(change: Change) -> bool:
    """Whether a file may change in the same pull request as a workflow."""
    if change.mode not in (*REGULAR, "000000"):
        return False  # a symlink or submodule can stand for anything
    path: str = change.path
    return path.startswith(".github/") or path.endswith(".md") or path in ALONGSIDE


class _UniqueKeys(yaml.SafeLoader):
    """GitHub refuses a duplicated key; PyYAML would silently keep the last one."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys: list[str] = [k.value for k, _ in node.value if isinstance(k, yaml.ScalarNode)]
        if len(keys) != len(set(keys)):
            raise yaml.constructor.ConstructorError(None, None, "duplicate key", node.start_mark)
        return super().construct_mapping(node, deep)


def workflows(repo: Path, rev: str) -> dict[str, dict[Any, Any]]:
    """The workflows GitHub would read at ``rev``: the YAML files directly in the directory."""
    out: dict[str, dict[Any, Any]] = {}
    for entry in _git(repo, "ls-tree", "-r", "-l", "-z", rev, "--", WORKFLOWS).split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, _, blob, size = meta.split()
        if "/" in path.removeprefix(WORKFLOWS) or not path.endswith((".yml", ".yaml")):
            continue
        if mode not in REGULAR or int(size) > MAX_BYTES:
            raise Invalid(f"{path} is not a regular file within the size limit")
        try:
            document: Any = yaml.load(_git(repo, "cat-file", "blob", blob), Loader=_UniqueKeys)
        except yaml.YAMLError as error:
            raise Invalid(f"{path} cannot be parsed") from error
        jobs: Any = document.get("jobs") if isinstance(document, dict) else None
        if not isinstance(jobs, dict) or not all(isinstance(j, dict) for j in jobs.values()):
            raise Invalid(f"{path} has no readable jobs")
        out[path] = document
    return out


def check_name(job_id: str, job: dict[str, Any]) -> str:
    return str(job.get("name", job_id)).strip()


def name_violations(head: dict[str, dict[Any, Any]]) -> list[str]:
    """Jobs that could report a required check in place of the job that owns it.

    A called workflow reports as "caller / job", except that a skipped caller reports its own
    name, so the calling job is judged like any other.
    """
    out: list[str] = []
    holders: dict[str, list[str]] = {name: [] for name in REQUIRED}
    for path, document in sorted(head.items()):
        for job_id, job in document["jobs"].items():
            name: str = check_name(job_id, job)
            where: str = f"{safe(path)} job {safe(job_id)}"
            if "${{" in name:
                out.append(f"{where}: its name is computed by an expression")
            elif name.casefold() in REQUIRED:
                holders[name.casefold()].append(where)
                if path != REQUIRED[name.casefold()]:
                    out.append(f"{where}: uses the required check name {safe(name)}")
            steps: Any = job.get("steps") or []
            if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
                raise Invalid(f"{path} has unreadable steps")
            for used in (str(entry["uses"]) for entry in [job, *steps] if "uses" in entry):
                if used.startswith(".") and not is_workflow(os.path.normpath(used)):
                    out.append(f"{where}: uses local code outside {ACTIONS}: {safe(used)}")
    out += [
        f"{len(found)} jobs are named {name}: {', '.join(found)}"
        for name, found in holders.items()
        if len(found) > 1
    ]
    return out


def _steps(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for step in job.get("steps") or []:
        run: str = str(step.get("run", "")).strip()
        label: str = str(
            step.get("name")
            or str(step.get("uses", "")).partition("@")[0]
            or (run.splitlines()[0] if run else "unnamed")
        )
        unique: str = label
        count: int = 1
        while unique in out:
            count += 1
            unique = f"{label} ({count})"
        out[unique] = step
    return out


def _differing(base: dict[Any, Any], head: dict[Any, Any], skip: str) -> list[str]:
    # YAML 1.1 reads the workflow key `on` as True.
    return sorted(
        "on" if key is True else str(key)
        for key in base.keys() | head.keys()
        if key != skip and (key not in base or key not in head or base[key] != head[key])
    )


def required_changes(base: dict[str, dict[Any, Any]], head: dict[str, dict[Any, Any]]) -> list[str]:
    """What the head removes from or changes in the required jobs and their workflows."""
    out: list[str] = []
    for path in sorted(set(REQUIRED.values())):
        if path not in base:
            continue
        if path not in head:
            out.append(f"{path}: REMOVED")
            continue
        out += [f"{path}: changed {safe(k)}" for k in _differing(base[path], head[path], "jobs")]
        for name, owner in REQUIRED.items():
            if owner != path:
                continue
            old, new = (
                next((j for i, j in d[path]["jobs"].items() if check_name(i, j) == name), None)
                for d in (base, head)
            )
            if old is None:
                continue
            if new is None:
                out.append(f"job {name}: REMOVED or renamed")
                continue
            out += [f"job {name}: changed {safe(k)}" for k in _differing(old, new, "steps")]
            before, after = _steps(old), _steps(new)
            out += [f"job {name}: removed step {safe(s)}" for s in before if s not in after]
            out += [f"job {name}: added step {safe(s)}" for s in after if s not in before]
            out += [
                f"job {name}: changed step {safe(s)}"
                for s in before
                if s in after and before[s] != after[s]
            ]
            if [s for s in before if s in after] != [s for s in after if s in before]:
                out.append(f"job {name}: steps reordered")
    return out


def _section(title: str, lines: list[str]) -> list[str]:
    if not lines:
        return []
    more: int = len(lines) - MAX_LINES
    shown: list[str] = lines[:MAX_LINES] + ([f"... and {more} more"] if more > 0 else [])
    return ["", title, *(f"  {line}" for line in shown)]


def judge(repo: Path, base: str, head: str) -> tuple[int, list[str]]:
    base, head = _commit(repo, base), _commit(repo, head)
    bases: list[str] = merge_bases(repo, base, head)
    changed: list[Change] = changes(repo, bases, head)
    touched: list[str] = [safe(c.path) for c in changed if is_workflow(c.path)]
    if not touched:
        return 0, ["workflow gate: pass (no workflow or action changes)"]
    after: dict[str, dict[Any, Any]] = workflows(repo, head)
    mixed: list[str] = [
        safe(c.path) for c in changed if not is_workflow(c.path) and not may_accompany(c)
    ]
    linked: list[str] = [
        safe(c.path) for c in changed if is_workflow(c.path) and c.mode not in (*REGULAR, "000000")
    ]
    names: list[str] = name_violations(after)
    report: list[str] = [
        *_section("Workflow and action files changed:", touched),
        *_section(
            "FAIL: put the workflow change in its own pull request, first. Also changed here:",
            mixed,
        ),
        *_section("FAIL: symlinks and submodules are not allowed here:", linked),
        *_section("FAIL: job names and local actions:", names),
        *_section(
            "Review these: changes to the required jobs and their workflows:",
            required_changes(workflows(repo, bases[0]), after),
        ),
    ]
    failed: bool = bool(mixed or linked or names)
    return int(failed), [*report, "", f"workflow gate: {'violations' if failed else 'pass'}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True, help="the base branch revision")
    parser.add_argument("--head", required=True, help="the pull request's head commit")
    args = parser.parse_args(argv)
    try:
        code, report = judge(Path(args.repo), args.base, args.head)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
        code, report = 2, [f"workflow gate: cannot judge this change: {safe(error)}"]
    text: str = "\n".join(report)
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"```\n{text}\n```\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
