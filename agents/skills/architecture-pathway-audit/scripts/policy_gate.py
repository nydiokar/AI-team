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
    CHANGE_HELP,
    INPUT_ERRORS,
    Contract,
    FactCache,
    SqlSite,
    _files,
    _git,
    check,
    load_sql_baseline,
    may_move,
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


# What `loosened` compares. Everything else in a contract, including a key added to the
# model later, counts as loosened as soon as it differs.
COMPARED: dict[str, Any] = {
    **dict.fromkeys(("scope", "exclude", "retired", "retired_patterns", "forbidden_in"), True),
    **dict.fromkeys(("callers", "named_in", "waivers", "dynamic_sql"), True),
    "enforce": True,  # load_policy has already decided which contracts bind
    "stores": {"__all__": {"writers", "readers"}},
    "fields": {"__all__": {"any_column", "columns"}},
    "connections": {
        "constructors": True,
        "read_only": True,
        "owners": {"__all__": {"at", "store", "reason"}},  # `at` decides, the others explain
    },
}


def _uncompared(value: Any, compared: Any, path: str = "") -> set[str]:
    """Every value for which no comparison is defined, including an empty container."""
    if compared is True:
        return set()
    if isinstance(compared, set):
        compared = dict.fromkeys(compared, True)
    if isinstance(value, dict) and isinstance(compared, dict):
        return {
            entry
            for key, item in value.items()
            for entry in _uncompared(
                item, compared.get(key, compared.get("__all__")), f"{path}.{key}"
            )
        }
    if isinstance(value, list) and isinstance(compared, dict) and "__all__" in compared:
        return {
            entry
            for i, item in enumerate(value)
            for entry in _uncompared(item, compared["__all__"], f"{path}[{i}]")
        }
    if isinstance(compared, dict) and value is None:
        return set()
    return {f"{path.lstrip('.')} = {value!r}"}


def _demands(c: Contract) -> set[str]:
    """What must hold, one line per demand. Demanding more is never looser."""
    return (
        {f"retired {x}" for x in c.retired}
        | {f"retired pattern {x}" for x in c.retired_patterns}
        | {
            f"forbidden_in {area}: {rule.model_dump(exclude={'kinds'})} as {kind}"
            for area, rules in c.forbidden_in.items()
            for rule in rules
            for kind in rule.kinds
        }
        | ({f"constructor {x}" for x in c.connections.constructors} if c.connections else set())
        | ({"dynamic_sql list"} if c.dynamic_sql else set())
    )


def _exceptions(c: Contract) -> set[str]:
    """What is let through without an owner. Letting less through is never looser."""
    return {f"exclude {x}" for x in c.exclude} | {
        f"waiver {w.model_dump(exclude={'reason'})}" for w in c.waivers
    }


type Owners = dict[str, tuple[list[str] | None, list[str]]]


def _owners(c: Contract, tables: set[str], columns: set[str], names: set[str]) -> Owners:
    """Rule -> (who it allows, who a wider rule allows anyway). None is anybody.

    ``*`` stands for every table or column that neither contract names. Lookups are the ones
    the check itself uses.
    """
    out: Owners = {f"caller {name}": (c.callers.get(name), []) for name in names}
    out["named_in"] = (c.named_in, [])
    for table in tables:
        for role in ("writers", "readers"):
            out[f"store {table} {role}"] = (c.store_owners(table, role), [])
        rule = c.fields.get(table)
        whole: list[str] | None = rule.any_column if rule else None
        out[f"field {table} any column"] = (whole, [])
        for column in columns:
            out[f"field {table}.{column}"] = (c.column_owners(table, column), whole or [])
    rules = c.connections
    any_mode: list[str] | None = [owner.at for owner in rules.owners] if rules else None
    out["connection owners"] = (any_mode, [])
    out["connection read_only"] = (rules.read_only if rules else None, any_mode or [])
    return out


def _covered(glob: str, owner: str) -> bool:
    """Whether everything ``glob`` allows is proven to be allowed by ``owner`` already."""
    fixed: str = re.split(r"[*?\[]", glob, maxsplit=1)[0]
    if glob == owner or (fixed == glob and fnmatch(glob, owner)):
        return True
    if owner.endswith("*") and not re.search(r"[*?\[]", owner[:-1]):
        return fixed.startswith(owner[:-1])
    file, inside, _ = glob.partition("::")
    return bool(inside) and fixed.startswith(f"{file}::") and fnmatch(file, owner)


def _inside(path: str, areas: list[str]) -> bool:
    return any(a == "." or path == a or path.startswith(f"{a.rstrip('/')}/") for a in areas)


def loosened(base: Contract, head: Contract) -> list[str]:
    """Every difference that is not proven to demand as much as before."""
    out: list[str] = [f"removed: scope {x}" for x in base.scope if not _inside(x, head.scope)]
    out += [f"removed: {x}" for x in sorted(_demands(base) - _demands(head))]
    out += [f"added: {x}" for x in sorted(_exceptions(head) - _exceptions(base))]
    tables: set[str] = {"*", *base.stores, *head.stores, *base.fields, *head.fields}
    columns: set[str] = {"*"} | {
        column for c in (base, head) for rule in c.fields.values() for column in rule.columns
    }
    names: set[str] = {*base.callers, *head.callers}
    after: Owners = _owners(head, tables, columns, names)
    for rule, (old, wider) in sorted(_owners(base, tables, columns, names).items()):
        new: list[str] | None = after[rule][0]
        if old is not None and new is None:
            out.append(f"removed: {rule}")
        elif old is not None and new is not None:
            out += [
                f"added: {rule} -> {glob}"
                for glob in sorted(set(new))
                if not any(_covered(glob, owner) for owner in [*old, *wider])
            ]
    rest: list[set[str]] = [_uncompared(c.model_dump(mode="json"), COMPARED) for c in (base, head)]
    return out + [f"changed: {x}" for x in sorted(rest[0] ^ rest[1])]


def _new_entries(base: Counter[SqlSite], head: Counter[SqlSite]) -> list[str]:
    """Added list entries. An entry that only moved to another function is not an addition."""
    gone: Counter[tuple[str, str]] = Counter()
    for (_, _, detail, sql), count in (base - head).items():
        if may_move(sql):
            gone[(detail, sql)] += count
    added: list[str] = []
    for file, function, detail, sql in sorted((head - base).elements()):
        if gone[(detail, sql)] > 0:
            gone[(detail, sql)] -= 1
        else:
            added.append(f"added: dynamic SQL {file}::{function}: {sql or detail}")
    return added


def policy_changes(base: Policy, head: Policy) -> list[str]:
    """Every difference between two policies that is not proven harmless, one line each."""
    out: list[str] = []
    for path, contract in sorted(base.contracts.items()):
        same: list[str] = [p for p, c in head.contracts.items() if c == contract]
        heir: str | None = path if path in head.contracts else min(same, default=None)
        if heir is None:
            out.append(f"{path}: removed or no longer binding")
            continue
        out += [f"{path}: {x}" for x in loosened(contract, head.contracts[heir])]
        listed, now = base.sql_list(path), head.sql_list(heir)
        if listed is not None and now is not None:
            out += [f"{path}: {x}" for x in _new_entries(listed, now)]
    for path in sorted(head.contracts.keys() - base.contracts.keys()):
        if (listed := head.sql_list(path)) is not None and listed:
            if not any(
                head.contracts[path] == contract
                and listed == base.sql_list(former)
                and former not in head.contracts
                for former, contract in base.contracts.items()
            ):
                out += [f"{path}: {x}" for x in _new_entries(Counter(), listed)]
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
    aside: list[str] = [SKILL, PACKETS, "scripts/quality", "tests"]
    return [p for p in paths if _inside(p, scopes) and not _inside(p, aside)]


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
    _announce(
        "POLICY CHANGE: these rules get looser, or change in a way not proven harmless",
        loosening,
        "warning",
        say,
    )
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
    if status != "pass":
        say(f"\n{CHANGE_HELP}")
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
        print(CHANGE_HELP, file=sys.stderr)
        return 2
    return {"pass": 0, "violations": 1, "incomplete": 2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
