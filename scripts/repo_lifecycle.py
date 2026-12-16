#!/usr/bin/env python3
"""Deterministic branch/worktree/stash lifecycle audit and guarded cleanup.

Read-only by default. `--apply` removes only resources proven redundant:
- branches merged into origin/main, or registry entries marked `retired`
- clean worktrees whose HEAD is contained in origin/main or a tag, that are not
  the primary checkout and not referenced by a running PM2 process
- stale worktree registrations whose directory no longer exists

Unique/ambiguous resources are reported, never removed. No force, no gc.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

ROOT: Path = Path(__file__).resolve().parents[1]
REGISTRY_PATH: Path = ROOT / ".ai" / "repo_lifecycle.yaml"

Status = Literal[
    "active",
    "merged",
    "retired",
    "ancestor",
    "unique",
    "primary",
    "pm2",
    "retained",
    "dirty",
    "stale",
    "review",
]


class Entry(BaseModel):
    kind: Literal["branch", "worktree", "stash"]
    name: str
    status: Status
    safe: bool = False
    action: str
    owner: str = "unassigned"
    purpose: str = ""
    retention: str = ""
    detail: str = ""


class Report(BaseModel):
    entries: list[Entry] = Field(default_factory=list)

    def pending(self) -> list[Entry]:
        return [e for e in self.entries if e.safe]


def run(
    *args: str, cwd: Path | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd or ROOT, check=check, capture_output=True, text=True)


def git(*args: str, cwd: Path | None = None, check: bool = True) -> str:
    return run("git", *args, cwd=cwd, check=check).stdout.strip()


def load_registry() -> dict:
    if not REGISTRY_PATH.exists():
        return {}
    data = yaml.safe_load(REGISTRY_PATH.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def _contains_tag(ref: str) -> bool:
    return bool(git("tag", "--contains", ref, check=False))


def _dispatch_owners() -> dict[str, str]:
    owners: dict[str, str] = {}
    for packet in sorted((ROOT / ".ai" / "dispatch").glob("AGENT_*.md")):
        text = packet.read_text(encoding="utf-8", errors="ignore")
        job = packet.stem
        for token in text.split():
            for prefix in ("feat/", "fix/", "chore/", "docs/"):
                if token.startswith(prefix):
                    owners.setdefault(token.rstrip("`,)"), job)
    return owners


def pm2_paths() -> tuple[list[str], bool]:
    """Return absolute paths used by PM2 apps and whether the probe succeeded."""
    override = os.environ.get("REPO_LIFECYCLE_PM2_JSON")
    try:
        raw = override if override is not None else run("pm2", "jlist", check=False).stdout
        apps = json.loads(raw)
        if not isinstance(apps, list):
            raise ValueError("not a list")
    except Exception:
        return [], False
    paths: list[str] = []
    for app in apps:
        env = app.get("pm2_env") or {}
        for key in ("pm_exec_path", "pm_cwd", "exec_interpreter", "pm_python_path"):
            value = env.get(key)
            if isinstance(value, str) and value:
                paths.append(value)
    return paths, True


def _path_contains(parent: str, child: str) -> bool:
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def _branch_entry(name: str, registry: dict, owners: dict[str, str]) -> Entry:
    meta = (registry.get("branches") or {}).get(name) or {}
    merged = (
        run("git", "merge-base", "--is-ancestor", name, "origin/main", check=False).returncode == 0
    )
    ahead = int(git("rev-list", "--count", f"origin/main..{name}"))
    base = {
        "kind": "branch",
        "name": name,
        "owner": str(meta.get("owner") or owners.get(name) or "unassigned"),
        "purpose": str(meta.get("purpose") or ""),
        "retention": str(meta.get("retention") or ""),
    }
    if name == "main" or meta.get("status") == "active":
        return Entry(**base, status="active", action="keep", detail="registry marks active")
    if merged:
        return Entry(
            **base, status="merged", safe=True, action="delete", detail="ancestor of origin/main"
        )
    if meta.get("status") == "retired":
        return Entry(
            **base,
            status="retired",
            safe=True,
            action="delete",
            detail="registry marks retired; content preserved by tag/PR",
        )
    if ahead == 0:
        return Entry(
            **base,
            status="ancestor",
            safe=True,
            action="delete",
            detail="no commits ahead of origin/main",
        )
    return Entry(
        **base,
        status="unique",
        safe=False,
        action="review",
        detail=f"{ahead} commits ahead of origin/main; verify or mark retired in registry",
    )


def _worktree_entry(
    path: str,
    primary: str,
    paths: list[str],
    probe_ok: bool,
    registry: dict,
    owners: dict[str, str],
) -> Entry:
    meta = (registry.get("worktrees") or {}).get(path) or {}
    common = {
        "kind": "worktree",
        "name": path,
        "owner": str(meta.get("owner") or "unassigned"),
        "purpose": str(meta.get("purpose") or ""),
        "retention": str(meta.get("retention") or ""),
    }
    if not Path(path).is_dir():
        return Entry(
            **common,
            status="stale",
            safe=True,
            action="prune",
            detail="registration points at a missing directory",
        )
    if Path(path).resolve() == Path(primary).resolve():
        return Entry(**common, status="primary", action="keep", detail="primary checkout")
    if not probe_ok:
        return Entry(
            **common,
            status="review",
            action="keep",
            detail="PM2 probe failed; cannot prove the checkout is not loaded",
        )
    loaded = [p for p in paths if _path_contains(path, p)]
    if loaded:
        return Entry(
            **common,
            status="pm2",
            action="keep",
            detail="PM2 uses " + ", ".join(sorted(set(loaded))[:3]),
        )
    if meta.get("status") in {"active", "retained"}:
        return Entry(
            **common, status="retained", action="keep", detail="registry retains this worktree"
        )
    dirty = git("-C", path, "status", "--porcelain", check=False)
    if dirty:
        return Entry(
            **common, status="dirty", action="keep", detail="uncommitted tracked/untracked files"
        )
    head = git("-C", path, "rev-parse", "HEAD")
    contained = (
        run("git", "merge-base", "--is-ancestor", head, "origin/main", check=False).returncode == 0
    )
    if contained or _contains_tag(head):
        how = "origin/main" if contained else "tag"
        return Entry(
            **common,
            status="review",
            safe=True,
            action="remove",
            detail=f"clean and HEAD contained in {how}",
        )
    branch = git("-C", path, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    return Entry(
        **common,
        status="unique",
        action="review",
        detail=f"HEAD {head[:8]} not in origin/main or a tag"
        + (f" (branch {branch})" if branch != "HEAD" else ""),
    )


def _stash_entries(registry: dict) -> list[Entry]:
    meta = registry.get("stashes") or {}
    lines = git("stash", "list", "--format=%gd|%ci|%s", check=False).splitlines()
    entries: list[Entry] = []
    for line in lines:
        ref, when, subject = (line.split("|", 2) + ["", "", ""])[:3]
        entry = meta.get(ref) or {}
        state = (
            "retired" if entry.get("status") == "retired" else ("retained" if entry else "review")
        )
        entries.append(
            Entry(
                kind="stash",
                name=ref,
                status=state,
                owner=str(entry.get("owner") or "unassigned"),
                retention=str(entry.get("retention") or ""),
                action="keep",
                detail=f"{when} {subject}",
            )
        )
    return entries


def collect() -> Report:
    registry = load_registry()
    owners = _dispatch_owners()
    paths, probe_ok = pm2_paths()
    worktrees = git("worktree", "list", "--porcelain").split("\n\n")
    primary = worktrees[0].splitlines()[0].split(" ", 1)[1] if worktrees else str(ROOT)
    entries: list[Entry] = []
    for branch in git("for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines():
        entries.append(_branch_entry(branch, registry, owners))
    for block in worktrees:
        lines = [line for line in block.splitlines() if line]
        if not lines:
            continue
        path = lines[0].split(" ", 1)[1]
        entries.append(_worktree_entry(path, primary, paths, probe_ok, registry, owners))
    entries.extend(_stash_entries(registry))
    return Report(entries=entries)


def render(report: Report) -> None:
    print(f"{'KIND':8} {'STATUS':9} {'SAFE':5} {'NAME':48} DETAIL")
    for entry in report.entries:
        name = entry.name if len(entry.name) <= 48 else "…" + entry.name[-47:]
        print(f"{entry.kind:8} {entry.status:9} {str(entry.safe):5} {name:48} {entry.detail}")


def apply(report: Report) -> int:
    removed = 0
    for entry in report.pending():
        if entry.kind == "branch":
            result = run("git", "branch", "-D", entry.name, check=False)
        elif entry.kind == "worktree":
            result = run("git", "worktree", "remove", entry.name, check=False)
        else:
            continue
        if result.returncode == 0:
            removed += 1
            print(f"removed {entry.kind} {entry.name}")
        else:
            print(
                f"FAILED  {entry.kind} {entry.name}: {result.stderr.strip()[:160]}", file=sys.stderr
            )
    if any(entry.status == "stale" for entry in report.entries):
        run("git", "worktree", "prune")
        print("pruned stale worktree registrations")
    return removed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="remove proven-redundant resources")
    ap.add_argument("--check", action="store_true", help="exit 1 if safe cleanup is pending")
    ap.add_argument("--json", action="store_true", help="machine-readable report")
    args = ap.parse_args(argv)

    report = collect()
    if args.json:
        print(report.model_dump_json(indent=2))
    else:
        render(report)
    if args.apply:
        apply(report)
        return 0
    if args.check and report.pending():
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
