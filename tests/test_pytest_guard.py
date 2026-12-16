"""The Claude command guard must see pytest through uv and shell wrappers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

GUARD = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "pytest_guard.py"


def _guard(command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps({"tool_input": {"command": command}}),
        text=True,
        capture_output=True,
        check=False,
    )


def test_targeted_uv_pytest_commands_are_allowed() -> None:
    commands: list[str] = [
        "uv run --locked pytest tests/test_pytest_guard.py",
        "uv run --locked python -m pytest tests/test_pytest_guard.py",
        "env AI_TEAM_TEST_MODE=1 uv run --locked --group test pytest tests/test_pytest_guard.py",
        "bash -lc 'uv run --locked python -m pytest tests/test_pytest_guard.py'",
        "uvx pytest tests/test_pytest_guard.py",
    ]
    for command in commands:
        result = _guard(command)
        assert result.returncode == 0, (command, result.stderr)


def test_bare_and_full_suite_uv_pytest_commands_are_blocked() -> None:
    commands: list[str] = [
        "uv run --locked pytest",
        "uv run --locked python -m pytest",
        "uv run --locked pytest tests/",
        "bash -lc 'uv run --locked pytest .'",
        "uvx pytest",
    ]
    for command in commands:
        result = _guard(command)
        assert result.returncode == 2, command
        assert "FULL suite" in result.stderr


def test_paid_e2e_remains_blocked_through_uv() -> None:
    result = _guard("uv run --locked pytest tests/test_example.py --run-e2e")
    assert result.returncode == 2
    assert "operator-only" in result.stderr


def test_paid_e2e_environment_remains_blocked_through_shell_wrapper() -> None:
    result = _guard("bash -lc 'AI_TEAM_ALLOW_OPENCODE_E2E=1 uv run pytest tests/test_example.py'")
    assert result.returncode == 2
    assert "operator-only" in result.stderr
