"""A checkout updated without its venv must be refused before it takes work."""

from importlib import metadata
from pathlib import Path

import pytest

import worker_main
from src.core import dependency_check


def _install(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    real = metadata.version
    monkeypatch.setattr(
        dependency_check.metadata,
        "version",
        lambda name: overrides.get(name.replace("-", "_")) or real(name),
    )


def test_repo_requirements_are_all_checked_and_satisfied() -> None:
    assert dependency_check.stale_dependencies() == []


def test_worker_refuses_the_sdk_that_broke_horse(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-26: new driver code on SDK <0.2.181 failed every Claude turn."""
    _install(monkeypatch, claude_agent_sdk="0.2.180")
    monkeypatch.setenv("AI_TEAM_ENV_FILE", "/nonexistent")
    monkeypatch.setattr(
        "src.worker.agent.main", lambda: pytest.fail("worker started on a stale environment")
    )
    with pytest.raises(SystemExit, match=r"claude-agent-sdk 0\.2\.180 .*uv sync --locked"):
        worker_main.main()


def test_deploy_preflight_refuses_a_stale_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts import safe_worker_deploy

    _install(monkeypatch, claude_agent_sdk="0.2.180")
    monkeypatch.setattr(
        safe_worker_deploy, "_run", lambda *a, **k: pytest.fail("preflight continued")
    )
    with pytest.raises(RuntimeError, match=r"claude-agent-sdk 0\.2\.180"):
        safe_worker_deploy._preflight(["claude"])


@pytest.mark.parametrize(
    ("installed", "stale"),
    [("1.9.9", True), ("1.10", False), ("1.10.0", False), ("1.10.0.post1", False), ("2", False)],
)
def test_versions_compare_numerically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: str, stale: bool
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\ndependencies = ["demo[extra]>=1.10.0"]\n')
    _install(monkeypatch, demo=installed)
    assert bool(dependency_check.stale_dependencies(pyproject)) is stale


def test_missing_package_is_reported(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\ndependencies = ["ai-team-no-such-package>=1.0"]\n')
    assert dependency_check.stale_dependencies(pyproject) == [
        "ai-team-no-such-package is not installed (needs >=1.0)"
    ]
