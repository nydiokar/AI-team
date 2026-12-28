"""Host scripts of an install: data folders without root, and the worker service."""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# The service script refuses root, which is what the container test image runs as.
pytestmark = pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="Linux scripts for an ordinary user"
)


def run(script: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    inherited = {k: v for k, v in os.environ.items() if k not in {"APP_UID", "APP_GID"}}
    return subprocess.run(
        ["bash", str(script), *args],
        env={**inherited, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_data_folders_need_no_root_for_the_same_user(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "prepare_docker_data_dirs.sh"
    data = tmp_path / "data"
    assert run(script, str(data)).returncode == 0
    state = data / "controller" / "state"
    assert (state.stat().st_uid, state.stat().st_mode & 0o777) == (os.geteuid(), 0o700)

    refused = run(script, str(tmp_path / "other"), APP_UID=str(os.geteuid() + 1))
    assert refused.returncode == 1
    assert "root" in refused.stderr
    assert not (tmp_path / "other").exists()


@pytest.fixture
def install(tmp_path: Path) -> Path:
    """An install folder whose name needs care in a unit file."""
    folder = tmp_path / "my install 100%"
    (folder / "scripts").mkdir(parents=True)
    (folder / ".venv" / "bin").mkdir(parents=True)
    (folder / ".venv" / "bin" / "python").symlink_to("/bin/true")
    (folder / "worker_main.py").touch()
    (folder / ".env").touch()
    shutil.copy(ROOT / "scripts" / "install_worker_service.sh", folder / "scripts")
    return folder


def test_worker_service_unit(install: Path, tmp_path: Path) -> None:
    script = install / "scripts" / "install_worker_service.sh"
    done = run(script, "--print", PATH=f"/opt/100%/bin:{os.environ['PATH']}")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    escaped = str(install).replace("%", "%%")
    assert f"WorkingDirectory={escaped}" in lines
    assert f'ExecStart="{escaped}/.venv/bin/python" worker_main.py' in lines
    assert any(line.startswith('Environment="PATH=/opt/100%%/bin:') for line in lines)
    # Agents find the install's own tools, but keep the user's Python.
    path = next(line for line in lines if line.startswith('Environment="PATH='))
    assert path.endswith(f':{escaped}/.venv/bin"')
    # Jobs started by an agent must survive a worker restart.
    assert "KillMode=process" in lines
    assert "WantedBy=default.target" in lines

    if shutil.which("systemd-analyze"):
        unit = tmp_path / "ai-team-worker.service"
        unit.write_text(done.stdout)
        verified = subprocess.run(
            ["systemd-analyze", "--user", "verify", str(unit)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert str(unit) not in verified.stderr, verified.stderr


@pytest.mark.parametrize("missing", [".env", ".venv/bin/python"])
def test_worker_service_needs_a_finished_install(install: Path, missing: str) -> None:
    (install / missing).unlink()
    done = run(install / "scripts" / "install_worker_service.sh", "--print")
    assert done.returncode == 1
    assert missing.split("/")[0] in done.stderr


def test_worker_service_of_another_install_is_kept(install: Path, tmp_path: Path) -> None:
    unit = tmp_path / "config" / "systemd" / "user" / "ai-team-worker.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("WorkingDirectory=/somewhere/else\n")
    # A stub, so that no test can reach the real service manager.
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "systemctl").write_text("#!/bin/sh\nexit 0\n")
    (stub / "systemctl").chmod(0o755)
    done = run(
        install / "scripts" / "install_worker_service.sh",
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        PATH=f"{stub}:{os.environ['PATH']}",
    )
    assert done.returncode == 1
    assert "/somewhere/else" in done.stderr
    assert unit.read_text() == "WorkingDirectory=/somewhere/else\n"


def test_changed_settings_of_a_running_worker_are_announced(install: Path, tmp_path: Path) -> None:
    script = install / "scripts" / "install_worker_service.sh"
    stub = tmp_path / "bin"
    stub.mkdir()
    # No test may reach the real service manager, or wait for it.
    # When the worker started, as systemd reports it.
    began = tmp_path / "began"
    began.write_text(f"@{int(time.time()) + 60}")
    systemctl = f'case "$*" in *ActiveEnterTimestamp*) cat "{began}" ;; esac'
    for name, body in {"systemctl": systemctl, "loginctl": "echo yes", "sleep": "exit 0"}.items():
        (stub / name).write_text(f"#!/bin/sh\n{body}\n")
        (stub / name).chmod(0o755)
    config = str(tmp_path / "config")
    first = run(script, XDG_CONFIG_HOME=config, PATH=f"{stub}:/usr/bin:/bin")
    assert first.returncode == 0, first.stderr
    same = run(script, XDG_CONFIG_HOME=config, PATH=f"{stub}:/usr/bin:/bin")
    assert "settings changed" not in same.stdout
    began.write_text(f"@{int(time.time()) - 60}")
    # Announced until the worker has restarted, not only by the run that made the change.
    for _ in range(2):
        other = run(script, XDG_CONFIG_HOME=config, PATH=f"{stub}:/opt/new:/usr/bin:/bin")
        assert "systemctl --user restart ai-team-worker" in other.stdout
    began.write_text(f"@{int(time.time()) + 60}")
    restarted = run(script, XDG_CONFIG_HOME=config, PATH=f"{stub}:/opt/new:/usr/bin:/bin")
    assert "settings changed" not in restarted.stdout
