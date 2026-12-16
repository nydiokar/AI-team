"""Regression coverage for the deterministic repo lifecycle audit."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import yaml


def _module():
    path = Path(__file__).parents[1] / "scripts" / "repo_lifecycle.py"
    spec = importlib.util.spec_from_file_location("repo_lifecycle_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ("git", *args), cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    _git(repo, "checkout", "-qb", "merged")
    (repo / "merged.txt").write_text("m\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "merged work")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "merged")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    _git(repo, "checkout", "-qb", "unique")
    (repo / "unique.txt").write_text("u\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "unique work")
    _git(repo, "checkout", "-q", "main")
    return repo


def _module_for(repo: Path, registry: dict) -> object:
    module = _module()
    module.ROOT = repo
    module.REGISTRY_PATH = repo / "registry.yaml"
    module.REGISTRY_PATH.write_text(yaml.safe_dump(registry), encoding="utf-8")
    module.pm2_paths = lambda: ([], True)
    return module


def test_merged_branch_is_safe_and_unique_is_not(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    module = _module_for(repo, {})

    report = module.collect()
    branches = {e.name: e for e in report.entries if e.kind == "branch"}

    assert branches["merged"].status == "merged" and branches["merged"].safe
    assert branches["unique"].status == "unique" and not branches["unique"].safe
    assert branches["main"].action == "keep"


def test_registry_retired_branch_is_deleted_but_unique_survives(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    module = _module_for(repo, {"branches": {"unique": {"status": "retired"}}})

    module.apply(module.collect())

    remaining = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
    assert "merged" not in remaining
    assert "unique" not in remaining
    assert "main" in remaining


def test_pm2_and_dirty_worktrees_are_kept(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    clean = tmp_path / "wt-clean"
    dirty = tmp_path / "wt-dirty"
    _git(repo, "worktree", "add", "-q", "--detach", str(clean), "main")
    _git(repo, "worktree", "add", "-q", "--detach", str(dirty), "main")
    (dirty / "scratch.txt").write_text("keep\n", encoding="utf-8")
    module = _module_for(repo, {})
    module.pm2_paths = lambda: ([str(clean / "worker_main.py")], True)

    entries = {e.name: e for e in module.collect().entries if e.kind == "worktree"}

    assert entries[str(clean)].status == "pm2" and not entries[str(clean)].safe
    assert entries[str(dirty)].status == "dirty" and not entries[str(dirty)].safe


def test_clean_contained_worktree_is_removed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    clean = tmp_path / "wt-clean"
    _git(repo, "worktree", "add", "-q", "--detach", str(clean), "main")
    module = _module_for(repo, {})

    module.apply(module.collect())

    assert not clean.exists()
    assert "wt-clean" not in _git(repo, "worktree", "list")


def test_missing_worktree_registration_is_pruned(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    gone = tmp_path / "wt-gone"
    _git(repo, "worktree", "add", "-q", "--detach", str(gone), "main")
    _git(repo, "worktree", "remove", str(gone))
    (repo / ".git" / "worktrees" / "wt-gone").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "worktrees" / "wt-gone" / "gitdir").write_text(
        str(gone / ".git"), encoding="utf-8"
    )
    module = _module_for(repo, {})

    report = module.collect()
    stale = [e for e in report.entries if e.name == str(gone)]
    assert stale and stale[0].status == "stale"
    module.apply(report)
    assert not (repo / ".git" / "worktrees" / "wt-gone").exists()
