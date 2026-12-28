"""The generated .env: complete, private, valid, and never overwritten."""

import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

from src.core.install_check import validate_config

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "write_install_config.py"
ANSWERS = [
    "DOCKER_DATA_ROOT=/home/u/.ai-team/data",
    "WORKER_PROJECTS_ROOT=/home/u/my projects",
    "CLAUDE_BASE_CWD=/home/u/my projects",
    "CLAUDE_ALLOWED_ROOT=/home/u/my projects",
    "WORKER_BACKENDS=claude,codex",
]


def write(out: Path, *answers: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(SCRIPT), "--role", "standalone", "--out", str(out), *answers]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def test_new_config_is_valid_private_and_kept(tmp_path: Path) -> None:
    out = tmp_path / ".env"
    done = write(out, *ANSWERS)
    assert done.returncode == 0, done.stderr
    values = {name: value or "" for name, value in dotenv_values(out).items()}
    assert [check.status for check in validate_config(values, "standalone")] == ["ok"]
    assert values["WORKER_PROJECTS_ROOT"] == "/home/u/my projects"
    assert values["WORKER_BACKENDS"] == "claude,codex"
    assert len(values["WORKER_TOKEN"]) == 64
    assert values["WORKER_TOKEN"] != values["DASHBOARD_TOKEN"]
    assert values["WORKER_TOKEN"] not in done.stdout + done.stderr
    if sys.platform != "win32":
        assert out.stat().st_mode & 0o777 == 0o600

    before = out.read_bytes()
    again = write(out, *ANSWERS)
    assert again.returncode == 1
    assert "not changed" in again.stderr
    assert out.read_bytes() == before
    assert list(tmp_path.iterdir()) == [out]


@pytest.mark.parametrize(
    "answers",
    [
        ANSWERS[:-2],
        [*ANSWERS, "DOCKER_DATA_ROOT=/home/$USER/data"],
        [*ANSWERS, "MESH_LOCAL_CARRIER_NODE_ID=other"],
    ],
)
def test_a_config_that_cannot_work_is_refused(tmp_path: Path, answers: list[str]) -> None:
    done = write(tmp_path / ".env", *answers)
    assert done.returncode == 1
    assert done.stderr
    assert list(tmp_path.iterdir()) == []
