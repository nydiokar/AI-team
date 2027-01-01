"""Judge a pull request's CI workflow changes. Run from the base revision's checkout.

    check_workflow_changes.py --base HEAD --head <sha> --pr <number> --author <login>

A change under .github/workflows/ or .github/actions/ must come in its own pull request, and no
other job may carry the name of a required check. A change that can weaken a required job, or
this gate, also needs another account's approval of the exact head commit. The head is read as
data through git; nothing from it is run. docs/PYTHON_QUALITY.md ("Workflow changes") states the
rule and its limits.

Exit codes: 0 met, 1 violation, 2 invalid or incomplete input.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple

import yaml

WORKFLOWS: str = ".github/workflows/"
ACTIONS: str = ".github/actions/"
GATE: str = f"{WORKFLOWS}workflow-gate.yml"
SCRIPT: str = "scripts/quality/check_workflow_changes.py"
# Required check name -> the one workflow that may have a job of that name.
REQUIRED: dict[str, str] = {
    "test": f"{WORKFLOWS}ci.yml",
    "isolated-docker": f"{WORKFLOWS}ci.yml",
    "workflow-gate": GATE,
}
ALONGSIDE: tuple[str, ...] = (SCRIPT, "tests/test_check_workflow_changes.py")
REGULAR: tuple[str, ...] = ("100644", "100755")
MAX_BYTES: int = 512 * 1024
MAX_LINES: int = 60
MAX_PAGES: int = 10
PAGE: int = 100
VERSIONED: re.Pattern[str] = re.compile(r"([^.@][^@]*)@v?([0-9]+(?:\.[0-9]+){0,2})")

type Jobs = dict[str, dict[str, Any]]


class Change(NamedTuple):
    mode: str  # the mode in the head; 000000 when deleted
    path: str


class Invalid(ValueError):
    """Input that cannot be judged. Never a pass."""


class ApiError(Invalid):
    """The approvals could not be read. Never an approval."""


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


class _Scalar(str):
    """A YAML scalar that differs from itself requoted or retagged: GitHub types them apart."""

    form: tuple[str, bool]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Scalar) and self.form != other.form:
            return False
        return str.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = str.__hash__


class _Loader(yaml.BaseLoader):
    """Reads every scalar as text (`on` stays `on`) and, like GitHub, refuses duplicate keys."""

    def construct_scalar(self, node: yaml.ScalarNode) -> _Scalar:
        value = _Scalar(node.value)
        value.form = (node.tag, node.style is None)
        return value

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
            document: Any = yaml.load(_git(repo, "cat-file", "blob", blob), Loader=_Loader)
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
    return sorted(
        str(key)
        for key in base.keys() | head.keys()
        if key != skip and (key not in base or key not in head or base[key] != head[key])
    )


def _upgrade(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Whether the step differs only by a newer version tag of the same action.

    A commit or branch is not accepted: a fork's commit resolves under the action's own name.
    """
    if old.keys() != new.keys() or "uses" not in old:
        return False
    before, after = (VERSIONED.fullmatch(str(step["uses"])) for step in (old, new))
    if not before or not after or before[1] != after[1]:
        return False
    older, newer = (tuple(map(int, m[2].split("."))) for m in (before, after))
    return newer > older and all(old[key] == new[key] for key in old if key != "uses")


def _step_changes(
    job: str, old: dict[str, Any], new: dict[str, Any], may_append: bool
) -> tuple[list[str], list[str]]:
    """(needs approval, harmless). Steps are compared by position.

    Only a `run` step may be appended: an action can declare a `pre` hook, which runs when the
    job starts, ahead of the steps already there.
    """
    first: list[dict[str, Any]] = list(old.get("steps") or [])
    second: list[dict[str, Any]] = list(new.get("steps") or [])
    before, after = _steps(old), _steps(new)
    kept: bool = (
        len(second) >= len(first)
        and all(a == b or _upgrade(a, b) for a, b in zip(first, second))
        and not any("uses" in step for step in second[len(first) :])
    )
    if kept and (may_append or len(second) == len(first)):
        labels: list[str] = list(after)
        return [], [
            f"job {job}: new action version in step {safe(labels[i])}"
            for i, (a, b) in enumerate(zip(first, second))
            if a != b
        ] + [f"job {job}: added step {safe(s)} at the end" for s in labels[len(first) :]]
    out: list[str] = [f"job {job}: removed step {safe(s)}" for s in before if s not in after]
    out += [f"job {job}: added step {safe(s)}" for s in after if s not in before]
    out += [
        f"job {job}: changed step {safe(s)}" for s in before if s in after and before[s] != after[s]
    ]
    if [s for s in before if s in after] != [s for s in after if s in before]:
        out.append(f"job {job}: steps reordered")
    return out or [f"job {job}: steps changed"], []


def required_jobs(path: str, jobs: Jobs) -> set[str]:
    """The jobs a required check depends on: the named ones and everything they need.

    A required job is skipped, which counts as passed, when a job it needs does not succeed.
    """
    if path == GATE:
        return set(jobs)
    names: set[str] = {name for name, owner in REQUIRED.items() if owner == path}
    todo: list[str] = [i for i, job in jobs.items() if check_name(i, job) in names]
    found: set[str] = set()
    while todo:
        job_id: str = todo.pop()
        if job_id not in found and job_id in jobs:
            found.add(job_id)
            needs: Any = jobs[job_id].get("needs") or []
            todo += [needs] if isinstance(needs, str) else list(needs)
    return found


def called_workflows(head: dict[str, dict[Any, Any]], jobs: list[dict[str, Any]]) -> set[str]:
    """Local reusable workflows these jobs run, directly or through one another."""
    found: set[str] = set()
    todo: list[dict[str, Any]] = list(jobs)
    while todo:
        used: str = str(todo.pop().get("uses", ""))
        path: str = os.path.normpath(used)
        if used.startswith(".") and path.startswith(WORKFLOWS) and path not in found:
            found.add(path)
            todo += head.get(path, {}).get("jobs", {}).values()
    return found


def weakenings(
    base: dict[str, dict[Any, Any]], head: dict[str, dict[Any, Any]], changed: list[Change]
) -> tuple[list[str], list[str]]:
    """(changes that need approval, harmless changes to the workflows of the required jobs)."""
    approve: list[str] = []
    listed: list[str] = []
    run_by_required: list[dict[str, Any]] = []
    for path in sorted(set(REQUIRED.values())):
        if path not in base:
            continue
        if path not in head:
            approve.append(f"{path}: REMOVED")
            continue
        approve += [
            f"{path}: changed {safe(k)}" for k in _differing(base[path], head[path], "jobs")
        ]
        old_jobs: Jobs = base[path]["jobs"]
        new_jobs: Jobs = head[path]["jobs"]
        required: set[str] = required_jobs(path, old_jobs)
        run_by_required += [old_jobs[i] for i in required]
        run_by_required += [new_jobs[i] for i in required if i in new_jobs]
        for job_id in sorted(old_jobs.keys() | new_jobs.keys()):
            old, new = old_jobs.get(job_id), new_jobs.get(job_id)
            job: str = safe(job_id)
            if old is not None and new is not None and old == new:
                continue
            if job_id not in required:
                if path == GATE:
                    approve.append(f"job {job}: added to the gate workflow")
                else:
                    listed.append(f"job {job}: added, removed or changed (not required)")
            elif old is None or new is None:
                approve.append(f"job {job}: REMOVED or renamed")
            else:
                approve += [f"job {job}: changed {safe(k)}" for k in _differing(old, new, "steps")]
                needs, harmless = _step_changes(job, old, new, may_append=path != GATE)
                approve += needs
                listed += harmless
    called: set[str] = called_workflows(head, run_by_required)
    for change in changed:
        if change.path == SCRIPT:
            approve.append(f"{SCRIPT}: the gate's own script changed")
        elif f"{change.path}/".startswith(ACTIONS):
            approve.append(f"{safe(change.path)}: local actions can run in a required job")
        elif change.path in called:
            approve.append(f"{safe(change.path)}: a required job calls this workflow")
    return approve, listed


def github_get(path: str) -> Any:
    """GET from api.github.com. The one place that uses the token; tests replace it."""
    token: str = os.environ.get("GH_TOKEN", "")
    if not token:
        raise ApiError("GH_TOKEN is not set")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: object, **kwargs: object) -> None:
            return None  # a redirect would carry the token to another address

    request = urllib.request.Request(
        f"https://api.github.com/{path}",
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
    )
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
            return json.load(response)
    except (OSError, ValueError, http.client.HTTPException) as error:
        # Only the kind and status: an error text could repeat the request.
        status: object = getattr(error, "code", "")
        raise ApiError(f"GET {path} failed: {type(error).__name__} {status}") from error


def approver(slug: str, pr: str, author: str, head: str) -> str | None:
    """Who approved exactly ``head``: a person with write access who is not the author."""
    reviews: list[Any] = []
    for page in range(1, MAX_PAGES + 1):
        batch: Any = github_get(f"repos/{slug}/pulls/{int(pr)}/reviews?per_page={PAGE}&page={page}")
        if not isinstance(batch, list):
            raise ApiError("the review list is not a list")
        reviews += batch
        if len(batch) < PAGE:
            break
    else:
        raise ApiError(f"more than {MAX_PAGES * PAGE} reviews; the paging was not finished")
    try:
        decisive: list[Any] = [
            r for r in reviews if r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
        ]
        latest: dict[str, Any] = {
            r["user"]["login"]: r for r in sorted(decisive, key=lambda r: r["submitted_at"])
        }
        for login, review in latest.items():
            if (
                review["state"] == "APPROVED"
                and review["commit_id"] == head
                and review["user"]["type"] == "User"
                and login.casefold() != author.casefold()
            ):
                user: str = urllib.parse.quote(login, safe="")
                granted: Any = github_get(f"repos/{slug}/collaborators/{user}/permission")
                if granted["permission"] in ("admin", "write"):
                    return login
    except (KeyError, TypeError) as error:
        raise ApiError(f"a value is missing from the API answer: {error}") from error
    return None


def approval_report(head: str, needs: list[str], pr: str, author: str) -> tuple[int, list[str]]:
    slug: str = os.environ.get("GITHUB_REPOSITORY", "")
    report: list[str] = _section(f"These changes need approval of commit {head}:", needs)
    try:
        if pr and not (slug and author):
            raise ApiError("the repository or the author is unknown")
        login: str | None = approver(slug, pr, author, head) if pr else None
    except ApiError as error:
        return 2, [*report, "", f"FAIL: cannot read the approvals: {safe(error)}"]
    if login:
        return 0, [*report, "", f"Approved for this commit by {safe(login)}."]
    return 1, [
        *report,
        "",
        f"FAIL: no valid approval of commit {head}.",
        "Next: a person with write access who did not open this pull request reviews that",
        "commit and chooses Approve, then re-runs this job (Actions, Workflow gate, the latest",
        "run, Re-run failed jobs). Any new push needs a new approval.",
    ]


def _section(title: str, lines: list[str]) -> list[str]:
    if not lines:
        return []
    more: int = len(lines) - MAX_LINES
    shown: list[str] = lines[:MAX_LINES] + ([f"... and {more} more"] if more > 0 else [])
    return ["", title, *(f"  {line}" for line in shown)]


def judge(
    repo: Path, base: str, head: str, pr: str = "", author: str = ""
) -> tuple[int, list[str]]:
    base, head = _commit(repo, base), _commit(repo, head)
    bases: list[str] = merge_bases(repo, base, head)
    changed: list[Change] = changes(repo, bases, head)
    touched: list[str] = [safe(c.path) for c in changed if is_workflow(c.path)]
    if not touched and all(c.path != SCRIPT for c in changed):
        return 0, ["workflow gate: pass (no workflow, action or gate changes)"]
    after: dict[str, dict[Any, Any]] = workflows(repo, head)
    mixed: list[str] = [
        safe(c.path)
        for c in changed
        if touched and not is_workflow(c.path) and not may_accompany(c)
    ]
    linked: list[str] = [
        safe(c.path) for c in changed if is_workflow(c.path) and c.mode not in (*REGULAR, "000000")
    ]
    names: list[str] = name_violations(after)
    needs: dict[str, None] = {}
    listed: dict[str, None] = {}
    for merge_base in bases:
        approve, harmless = weakenings(workflows(repo, merge_base), after, changed)
        needs.update(dict.fromkeys(approve))
        listed.update(dict.fromkeys(harmless))
    report: list[str] = [
        *_section("Workflow and action files changed:", touched),
        *_section(
            "FAIL: put the workflow change in its own pull request, first. Also changed here:",
            mixed,
        ),
        *_section("FAIL: symlinks and submodules are not allowed here:", linked),
        *_section("FAIL: job names and local actions:", names),
        *_section("Harmless changes in the workflows of the required jobs:", list(listed)),
    ]
    code: int = int(bool(mixed or linked or names))
    if needs and code:  # failing anyway: do not ask the API
        report += _section(f"These changes will also need approval of {head}:", list(needs))
    elif needs:
        code, approval = approval_report(head, list(needs), pr, author)
        report += approval
    return code, [*report, "", f"workflow gate: {'violations' if code else 'pass'}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True, help="the base branch revision")
    parser.add_argument("--head", required=True, help="the pull request's head commit")
    parser.add_argument("--pr", default="", help="pull request number, to read its approvals")
    parser.add_argument("--author", default="", help="login that opened the pull request")
    args = parser.parse_args(argv)
    try:
        code, report = judge(Path(args.repo), args.base, args.head, args.pr, args.author)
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
