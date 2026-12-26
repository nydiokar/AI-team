"""Detect a virtualenv that was not synced to this checkout.

Updating a checkout (``git pull``) does not update its venv. The Claude driver
overrides SDK internals, so new code on an old SDK registers as healthy and then
fails every turn. Standard library only: it must run before third-party imports.
"""

from __future__ import annotations

import re
import tomllib
from importlib import metadata
from pathlib import Path

_PYPROJECT: Path = Path(__file__).resolve().parents[2] / "pyproject.toml"
_REQUIREMENT: re.Pattern[str] = re.compile(r"([A-Za-z0-9._-]+)(?:\[[^\]]*\])?>=(\d+(?:\.\d+)*)")
SYNC_COMMAND: str = "uv sync --locked --no-default-groups"


def _release(version: str) -> tuple[int, ...]:
    match = re.match(r"\d+(?:\.\d+)*", version)
    parts: list[int] = [int(part) for part in match.group().split(".")] if match else []
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def stale_dependencies(pyproject: Path = _PYPROJECT) -> list[str]:
    """Describe each runtime dependency that is missing or below its declared minimum."""
    project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    problems: list[str] = []
    for requirement in project["dependencies"]:
        match = _REQUIREMENT.fullmatch(requirement)
        if match is None:
            raise ValueError(f"unsupported dependency declaration: {requirement!r}")
        name, minimum = match.groups()
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            problems.append(f"{name} is not installed (needs >={minimum})")
            continue
        if _release(installed) < _release(minimum):
            problems.append(f"{name} {installed} is installed (needs >={minimum})")
    return problems


def require_synced_environment() -> None:
    """Exit with the fix when the venv is older than this checkout requires."""
    problems = stale_dependencies()
    if problems:
        raise SystemExit(
            "Python environment does not match this checkout: "
            + "; ".join(problems)
            + f". Stop the worker, run `{SYNC_COMMAND}` in the checkout, then start it."
        )
