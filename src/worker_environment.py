"""Make the worker's venv match ``uv.lock`` before the worker loads any package.

``git pull`` moves the code but not the venv, and new code on old packages can
register as healthy and then fail every turn. Running the sync here makes a plain
``pm2 restart`` sufficient. Standard library only, and outside ``src.core``: on
Windows an imported package's files are locked and could not be replaced.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from importlib import invalidate_caches, metadata
from pathlib import Path

_ROOT: Path = Path(__file__).resolve().parents[1]
_SYNC_TIMEOUT_SEC: int = 900  # a cold sync downloads a ~150 MB SDK wheel
_SYNC_ARGS: tuple[str, ...] = (
    "sync",
    "--frozen",
    "--inexact",  # a shared checkout keeps its development tools
    "--no-default-groups",
    "--no-install-project",  # its launchers may be running in agent sessions
    "--no-python-downloads",
)


def _find_uv() -> str | None:
    """Find uv even when PM2 was started with a shorter PATH than the login shell."""
    base = Path(sys.base_prefix)
    candidates: list[Path] = [
        Path.home() / ".local" / "bin",
        Path.home() / ".cargo" / "bin",
        base / "Scripts",
        base / "bin",
    ]
    if local_app_data := os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(local_app_data) / "Microsoft" / "WinGet" / "Links")
    return shutil.which("uv") or shutil.which("uv", path=os.pathsep.join(map(str, candidates)))


def environment_problems(root: Path = _ROOT) -> list[str]:
    """Describe each runtime dependency whose installed version is not the locked one."""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    locked: dict[str, str] = {p["name"]: p["version"] for p in lock["package"] if "version" in p}
    problems: list[str] = []
    for requirement in project["dependencies"]:
        name = re.split(r"[^A-Za-z0-9._-]", requirement, maxsplit=1)[0]
        try:
            # None when an interrupted uninstall left metadata without a version.
            installed: str | None = metadata.metadata(name).get("Version")
        except metadata.PackageNotFoundError:
            installed = None
        if installed != locked[name]:
            problems.append(f"{name} is {installed or 'missing or damaged'}, needs {locked[name]}")
    return problems


def _remove_damaged_metadata() -> None:
    """Drop ``*.dist-info`` folders left without METADATA; uv does not repair them."""
    for folder in Path(sysconfig.get_path("purelib")).glob("*.dist-info"):
        if not (folder / "METADATA").is_file():
            shutil.rmtree(folder, ignore_errors=True)


def _sync(root: Path) -> str:
    """Run the locked sync into this interpreter's venv; return an error or ''."""
    uv = _find_uv()
    if uv is None:
        return "uv was not found; install it from https://docs.astral.sh/uv/"
    _remove_damaged_metadata()
    try:
        done = subprocess.run(
            [uv, *_SYNC_ARGS],
            cwd=root,
            env={**os.environ, "UV_PROJECT_ENVIRONMENT": sys.prefix},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SYNC_TIMEOUT_SEC,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"uv sync did not finish: {exc}"
    invalidate_caches()
    return "" if done.returncode == 0 else f"uv sync failed: {done.stderr.strip()[-2000:]}"


def prepare_environment(root: Path = _ROOT) -> None:
    """Sync the venv to the lock, and refuse to start if it still does not match."""
    # A canary shares its venv with the live worker, so it only checks.
    in_venv = sys.prefix != sys.base_prefix
    canary = os.environ.get("WORKER_CANARY", "").lower() == "true"
    error = _sync(root) if in_venv and not canary else ""
    if problems := environment_problems(root):
        raise SystemExit(
            "\n".join(["Worker not started: packages do not match uv.lock.", *problems, error])
        )
    if error:
        print(f"Packages match uv.lock, but: {error}", file=sys.stderr)
