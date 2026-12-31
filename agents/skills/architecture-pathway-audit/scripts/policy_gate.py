"""Run every binding ownership contract against one revision.

    policy_gate.py                                  # this checkout, judged by its own contracts
    policy_gate.py --policy-rev origin/main         # judged by the contracts main has

Binding contracts are all ``contracts/*.yaml`` and the ``arch-contract`` block of each dispatch
packet that is done or says ``enforce: true``.

``--policy-rev`` takes contracts and the dynamic SQL list from the merge base with that revision
and reports what the checked revision changes in the policy. CI runs the base revision's copy of
this script that way, so a pull request cannot relax the rules that judge its code. Loosening a
rule and changing governed code in one pull request is a violation: loosen it first, on its own.

Files are read as data through git. The application is never imported.
Exit codes: 0 all contracts met, 1 violations, 2 invalid or incomplete input.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict

sys.path.insert(0, str(Path(__file__).resolve().parent))
from contract_check import (  # noqa: E402
    BLOCK,
    INPUT_ERRORS,
    Contract,
    FactCache,
    SqlSite,
    _excluded,
    _files,
    _git,
    check,
    load_sql_baseline,
    parse_contract,
    violation_lines,
)
from run_result import atomic_json  # noqa: E402

SKILL: str = "agents/skills/architecture-pathway-audit"
CONTRACTS: str = f"{SKILL}/contracts"
PACKETS: str = ".ai/dispatch"
# Changes here can switch a check off. They are reported; see README.md for what enforces them.
WATCHED: tuple[str, ...] = (f"{SKILL}/scripts/*", ".github/workflows/*", "scripts/quality/*.py")
_PACKET: re.Pattern[str] = re.compile(rf"{re.escape(PACKETS)}/AGENT_[^/]+\.md")
_DONE: re.Pattern[str] = re.compile(r"^status:[ \t]*done\b", re.M)
MAX_LINES: int = 40


class Policy(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    contracts: dict[str, Contract] = {}
    sql_lists: dict[str, Counter[SqlSite]] = {}

    def sql_list(self, path: str) -> Counter[SqlSite] | None:
        name: str | None = self.contracts[path].dynamic_sql
        if name is None:
            return None
        listed: str = (PurePosixPath(path).parent / name).as_posix()
        if listed not in self.sql_lists:
            raise ValueError(f"{path}: dynamic SQL list {listed} is missing")
        return self.sql_lists[listed]


def load_policy(repo: Path, rev: str | None) -> Policy:
    policy = Policy()
    for path, blob in _files(repo, rev, [CONTRACTS, PACKETS]):
        packet: bool = _PACKET.fullmatch(path) is not None
        if not packet and not path.startswith(f"{CONTRACTS}/"):
            continue
        if blob is None:
            raise ValueError(f"{path}: not a regular file within the size limit")
        if path.endswith(".jsonl"):
            policy.sql_lists[path] = load_sql_baseline(blob)
        elif packet:
            text: str = blob.decode("utf-8")
            if BLOCK.search(text):
                contract: Contract = parse_contract(Path(path), blob)
                if contract.enforce or _DONE.search(text):
                    policy.contracts[path] = contract
        elif path.endswith((".yaml", ".yml")):
            policy.contracts[path] = parse_contract(Path(path), blob)
        else:
            raise ValueError(f"{path}: unknown contract format")
    if not any(path.startswith(f"{CONTRACTS}/") for path in policy.contracts):
        raise ValueError(f"no contracts under {CONTRACTS}")
    for path in policy.contracts:
        policy.sql_list(path)  # a declared list must exist
    return policy


def _rules(c: Contract) -> set[str]:
    """What the contract demands, one string per demand."""
    return (
        {f"scope {x}" for x in c.scope}
        | {f"retired {x}" for x in [*c.retired, *c.retired_patterns]}
        | {
            f"forbidden_in {area}: {rule.pattern} as {kind}"
            for area, rules in c.forbidden_in.items()
            for rule in rules
            for kind in rule.kinds
        }
        | ({f"constructor {x}" for x in c.connections.constructors} if c.connections else set())
        | ({"dynamic_sql list"} if c.dynamic_sql else set())
    )


def _exceptions(c: Contract) -> set[str]:
    return {f"exclude {x}" for x in c.exclude} | {
        f"waiver {w.match} in {w.path}" for w in c.waivers
    }


def _allowances(c: Contract) -> dict[str, frozenset[str]]:
    """Who each rule allows. A missing key means the rule does not exist."""
    out: dict[str, frozenset[str]] = {f"caller {k}": frozenset(v) for k, v in c.callers.items()}
    for table, store in c.stores.items():
        for role, globs in (("writers", store.writers), ("readers", store.readers)):
            if globs is not None:
                out[f"store {role} {table}"] = frozenset(globs)
    for table, field in c.fields.items():
        out[f"field any_column {table}"] = frozenset(field.any_column)
        for column, globs in field.columns.items():
            out[f"field {table} {column}"] = frozenset(globs)
    if c.connections:
        out["connection owners"] = frozenset(owner.at for owner in c.connections.owners)
        out["connection read_only"] = frozenset(c.connections.read_only)
    return out


def _effective(allowed: dict[str, frozenset[str]], key: str) -> frozenset[str] | None:
    """Owners for a key, falling back to the rule's ``*`` entry."""
    return allowed.get(key, allowed.get(f"{key.rsplit(' ', 1)[0]} *"))


def loosened(base: Contract, head: Contract) -> list[str]:
    """What ``head`` stops demanding or newly allows."""
    out: list[str] = [f"removed: {x}" for x in sorted(_rules(base) - _rules(head))]
    out += [f"added: {x}" for x in sorted(_exceptions(head) - _exceptions(base))]
    before: dict[str, frozenset[str]] = _allowances(base)
    after: dict[str, frozenset[str]] = _allowances(head)
    for key in sorted(before.keys() | after.keys()):
        old: frozenset[str] | None = _effective(before, key)
        new: frozenset[str] | None = _effective(after, key)
        if old is not None and new is None:
            out.append(f"removed: {key}")
        elif old is not None and new is not None:
            out += [f"added: {key} -> {glob}" for glob in sorted(new - old)]
    return out


def _new_entries(base: Counter[SqlSite], head: Counter[SqlSite]) -> list[str]:
    """Added list entries. An entry that only moved to another function is not an addition."""
    gone: Counter[tuple[str, str]] = Counter()
    for (_, _, detail, sql), count in (base - head).items():
        if not sql.startswith("unknown table"):
            gone[(detail, sql)] += count
    added: list[str] = []
    for file, function, detail, sql in sorted((head - base).elements()):
        if gone[(detail, sql)] > 0:
            gone[(detail, sql)] -= 1
        else:
            added.append(f"added: dynamic SQL {file}::{function}: {sql or detail}")
    return added


def policy_changes(base: Policy, head: Policy) -> list[str]:
    """Every loosening between two policies, one line each."""
    out: list[str] = []
    for path, contract in sorted(base.contracts.items()):
        if path in head.contracts:
            out += [f"{path}: {x}" for x in loosened(contract, head.contracts[path])]
        elif contract not in head.contracts.values():
            out.append(f"{path}: removed or no longer binding")
    for path, sites in sorted(base.sql_lists.items()):
        out += [f"{path}: {x}" for x in _new_entries(sites, head.sql_lists.get(path, Counter()))]
    return out


def changed_files(repo: Path, base: str, rev: str | None) -> list[str]:
    names: bytes = _git(
        repo, "diff", "--name-only", "--no-renames", "-z", base, *([rev] if rev else []), "--"
    )
    if rev is None:
        names += _git(repo, "ls-files", "-z", "-o", "--exclude-standard")
    return sorted({name for name in names.decode("utf-8").split("\0") if name})


def governed(policy: Policy, paths: Iterable[str]) -> list[str]:
    """Changed files the standing contracts apply to. Checkers and tests are not governed code."""
    scopes: list[str] = [
        area
        for path, c in policy.contracts.items()
        if path.startswith(CONTRACTS)
        for area in c.scope
    ]
    return [p for p in paths if _excluded(p, scopes) and not p.startswith("scripts/quality/")]


def _bounded(lines: list[str]) -> list[str]:
    more: int = len(lines) - MAX_LINES
    return lines[:MAX_LINES] + ([f"... +{more} more"] if more > 0 else [])


def _announce(title: str, lines: list[str], level: str, say: Callable[[str], None]) -> None:
    if not lines:
        return
    shown: list[str] = _bounded(lines)
    say(f"\n{title}")
    for line in shown:
        say(f"  {line}")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        text: str = "\n".join([title, *shown]).replace("%", "%25")
        text = text.replace("\r", "%0D").replace("\n", "%0A")
        say(f"::{level} title=Ownership policy::{text}")


def run_gate(
    repo: Path, rev: str | None, policy_rev: str | None, say: Callable[[str], None]
) -> dict[str, Any]:
    checked: str | None = (
        _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}")
        .decode()
        .strip()
        if rev
        else None
    )
    head: Policy = load_policy(repo, checked)
    policy: Policy = head
    base: str | None = None
    if policy_rev:
        base = _git(repo, "merge-base", policy_rev, checked or "HEAD").decode().strip()
        policy = load_policy(repo, base)
    say(f"policy:   {base or checked or 'working tree'}\nrevision: {checked or 'working tree'}")

    cache = FactCache(policy.contracts.values())
    results: dict[str, dict[str, Any]] = {}
    for path, contract in sorted(policy.contracts.items()):
        result: dict[str, Any] = check(
            contract, repo, checked, sql_baseline=policy.sql_list(path), cache=cache
        )
        results[path] = result
        say(
            f"{result['status']:>10}  {path}  ({result['coverage']['files']} files, "
            f"{len(result['waived'])} waived, {len(result['unused_allowances'])} unused allowances)"
        )
        for error in result["analysis_errors"]:
            say(f"  cannot certify: {error}")
        for line in violation_lines(result["violations"], MAX_LINES):
            say(line)

    loosening: list[str] = policy_changes(policy, head)
    mixed: list[str] = []
    watched: list[str] = []
    if base:
        changed: list[str] = changed_files(repo, base, checked)
        watched = [p for p in changed if any(fnmatch(p, w) for w in WATCHED)]
        mixed = governed(policy, changed) if loosening else []
    _announce("POLICY CHANGE: these rules get looser", loosening, "warning", say)
    _announce("POLICY CHANGE: checker or workflow files differ", watched, "warning", say)
    _announce(
        "Rules get looser in the same change as governed code. Merge the policy change alone "
        "first, then this code. Code changed here:",
        mixed,
        "error",
        say,
    )
    statuses: set[str] = {r["status"] for r in results.values()}
    status: str = (
        "incomplete"
        if "incomplete" in statuses
        else "violations"
        if "violations" in statuses or mixed
        else "pass"
    )
    say(f"\nownership policy: {status}")
    return {
        "ok": status == "pass",
        "status": status,
        "policy_rev": base,
        "rev": checked,
        "loosened": loosening,
        "watched_files": watched,
        "mixed_with": mixed,
        "contracts": results,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--rev", default=None, help="revision to check (default: working tree)")
    ap.add_argument("--policy-rev", default=None, help="take the contracts from this base revision")
    ap.add_argument("--json", default=None, help="write the full result as JSON here")
    args = ap.parse_args(argv)
    try:
        result: dict[str, Any] = run_gate(
            Path(args.repo).resolve(), args.rev, args.policy_rev, print
        )
        if args.json:
            atomic_json(Path(args.json), result)
    except INPUT_ERRORS as e:
        stderr: bytes = getattr(e, "stderr", None) or b""
        print(f"policy gate error: {e} {stderr.decode(errors='replace')}".strip(), file=sys.stderr)
        return 2
    return {"pass": 0, "violations": 1, "incomplete": 2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
