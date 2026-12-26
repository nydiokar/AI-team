"""``git pull`` + ``pm2 restart`` must leave a worker on the locked packages or not running."""

import subprocess
import sys
from pathlib import Path

import pytest

import worker_main
from src import worker_environment as env

LOCK = """
[[package]]
name = "demo"
version = "2.0"
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project locked to demo 2.0, with an empty venv the test can populate."""
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies = ["demo[extra]>=1.0"]\n')
    (tmp_path / "uv.lock").write_text(LOCK)
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.syspath_prepend(site)
    monkeypatch.setattr(env.sysconfig, "get_path", lambda _name: str(site))
    monkeypatch.setattr(env.sys, "prefix", str(tmp_path / "venv"))
    monkeypatch.setattr(env, "_find_uv", lambda: "uv")
    monkeypatch.delenv("WORKER_CANARY", raising=False)
    return tmp_path


def _install(project: Path, version: str) -> None:
    folder = project / "site" / f"demo-{version}.dist-info"
    folder.mkdir()
    (folder / "METADATA").write_text(f"Metadata-Version: 2.1\nName: demo\nVersion: {version}\n")


def _fake_uv(monkeypatch: pytest.MonkeyPatch, action, returncode: int = 0) -> list[dict]:
    calls: list[dict] = []

    def run(cmd, **kwargs):
        calls.append({"cmd": cmd, **kwargs})
        action()
        return subprocess.CompletedProcess(cmd, returncode, "", "Access is denied")

    monkeypatch.setattr(env.subprocess, "run", run)
    return calls


def test_restart_installs_the_locked_version_into_this_venv(project, monkeypatch) -> None:
    calls = _fake_uv(monkeypatch, lambda: _install(project, "2.0"))
    env.prepare_environment(project)
    assert calls[0]["cmd"][:3] == ["uv", "sync", "--frozen"]
    assert calls[0]["cwd"] == project
    assert calls[0]["env"]["UV_PROJECT_ENVIRONMENT"] == str(project / "venv")


def test_damaged_metadata_is_repaired(project, monkeypatch) -> None:
    """2026-12-26: a version-less leftover crashed the worker and survived ``uv sync``."""
    leftover = project / "site" / "demo-1.0.dist-info"
    leftover.mkdir()
    assert env.environment_problems(project) == ["demo is missing or damaged, needs 2.0"]
    _fake_uv(monkeypatch, lambda: _install(project, "2.0"))
    env.prepare_environment(project)
    assert not leftover.exists()


def test_failed_sync_refuses_old_packages(project, monkeypatch) -> None:
    _install(project, "1.0")
    _fake_uv(monkeypatch, lambda: None, returncode=2)
    with pytest.raises(SystemExit, match=r"(?s)demo is 1\.0, needs 2\.0.*Access is denied"):
        env.prepare_environment(project)


def test_missing_uv_does_not_stop_a_matching_worker(project, monkeypatch) -> None:
    _install(project, "2.0")
    monkeypatch.setattr(env, "_find_uv", lambda: None)
    env.prepare_environment(project)


def test_canary_never_changes_the_live_workers_venv(project, monkeypatch) -> None:
    _install(project, "1.0")
    monkeypatch.setenv("WORKER_CANARY", "true")
    calls = _fake_uv(monkeypatch, lambda: None)
    with pytest.raises(SystemExit, match="demo is 1.0"):
        env.prepare_environment(project)
    assert calls == []


def test_worker_prepares_its_environment_before_starting(monkeypatch) -> None:
    def refuse() -> None:
        raise SystemExit("refused")

    monkeypatch.setattr(env, "prepare_environment", refuse)
    monkeypatch.setattr("src.worker.agent.main", lambda: pytest.fail("worker started"))
    with pytest.raises(SystemExit, match="refused"):
        worker_main.main()


def test_bootstrap_loads_no_installed_package() -> None:
    """Windows cannot replace the files of a package this process has imported."""
    code = (
        "import sys, worker_main, src.worker_environment\n"
        "print([n for n, m in sys.modules.items()"
        " if 'site-packages' in (getattr(m, '__file__', None) or '')])"
    )
    root = Path(worker_main.__file__).parent
    clean = [sys.executable, "-c", code]
    done = subprocess.run(clean, cwd=root, capture_output=True, text=True, check=True, timeout=30)
    assert done.stdout.strip() == "[]"


def test_repo_environment_matches_its_lock() -> None:
    assert env.environment_problems() == []


def test_deploy_preflight_refuses_mismatched_packages(monkeypatch) -> None:
    from scripts import safe_worker_deploy

    monkeypatch.setattr(env, "environment_problems", lambda: ["demo is 1.0, needs 2.0"])
    monkeypatch.setattr(
        safe_worker_deploy, "_run", lambda *a, **k: pytest.fail("preflight continued")
    )
    with pytest.raises(RuntimeError, match=r"demo is 1\.0"):
        safe_worker_deploy._preflight(["claude"])
