"""A pytest run reads no ``.env`` file and inherits no managed setting from the shell.

Each case runs a child pytest over a temporary copy of the project, so the only
``.env`` files in reach are the ones written here.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MARKER = "marker-from-an-env-file"
EXPORTED = (
    "GATEWAY_TELEGRAM_BOT_TOKEN",
    "VAPID_PRIVATE_KEY",
    "CONTROLLER_URL",
    "QUOTA_DB_PATH",
    "WORKER_NODE_ID",
    "WORKER_STATE_DIR",
)

# Runs inside the child pytest: checks this process, a child that imports config,
# and the task-server entry point.
PROBE = """
import subprocess
import sys

CHECK = '''
import os
from config import config
assert config.telegram.bot_token == "", "managed key reached config"
assert config.push.vapid_private_key == "", "unmanaged key reached config"
left = [k for k, v in os.environ.items() if v == "marker-from-an-env-file"]
assert not left, left
assert os.getenv("AI_TEAM_PROBE_MARKER") is None, "an env file was read"
assert config.claude.skip_permissions
assert config.mesh.enabled is False
'''
SERVER = '''
import uvicorn
uvicorn.run = lambda *a, **k: None
import server_main
server_main.main()
'''


def test_probe():
    exec(CHECK, {})
    for code in (CHECK, SERVER + CHECK):
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
"""


def _env_file(path: Path) -> Path:
    path.write_text(
        f"GATEWAY_TELEGRAM_BOT_TOKEN={MARKER}\nAI_TEAM_PROBE_MARKER={MARKER}\n", encoding="utf-8"
    )
    return path


@pytest.mark.parametrize("route", ["AI_TEAM_ENV_FILE", "project-root", "cwd"])
def test_no_env_file_or_shell_setting_reaches_config(route: str, tmp_path: Path) -> None:
    project = tmp_path / "project"
    for package in ("config", "src"):
        shutil.copytree(
            ROOT / package, project / package, ignore=shutil.ignore_patterns("__pycache__")
        )
    (project / "tests").mkdir()
    shutil.copy(ROOT / "tests" / "conftest.py", project / "tests")
    shutil.copy(ROOT / "server_main.py", project)
    shutil.copy(ROOT / ".env.example", project)
    (project / "tests" / "test_probe.py").write_text(PROBE, encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if k not in ("AI_TEAM_ENV_FILE", "PYTEST_ADDOPTS")}
    # Exported by the shell, not read from a file: a worker passes its whole .env on.
    for name in EXPORTED:
        env[name] = MARKER
    env["PYTHONPATH"] = str(project)
    cwd = project
    if route == "AI_TEAM_ENV_FILE":
        env["AI_TEAM_ENV_FILE"] = str(_env_file(tmp_path / "live.env"))
    elif route == "project-root":
        _env_file(project / ".env")
    else:
        cwd = tmp_path / "elsewhere"
        cwd.mkdir()
        _env_file(cwd / ".env")

    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(project / "tests" / "test_probe.py"),
            f"--rootdir={project}",
            "-c",
            os.devnull,
            "-p",
            "no:cacheprovider",
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-2000:]
