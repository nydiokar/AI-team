"""Run one watched job outside the worker's process tree and record its true result.

[A127] The worker starts ``launch``, which starts ``run`` and exits. ``run`` is then
no descendant of the worker, so the tree kill of a worker restart does not reach it.

Standard library only, started with the base interpreter: a running job must neither
hold files of the worker venv that a restart may replace, nor import from them.

One directory per job is the whole protocol between worker and runner:

``lock``         held by the runner while it lives; the OS frees it on any death
``runner.json``  created once: the runner that may start the command, or the worker's
                 decision that none ever will. The loser does nothing.
``started.json`` pid and log of the running command
``result.json``  how the command ended; written by the runner only
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import msvcrt

    NO_WINDOW = subprocess.CREATE_NO_WINDOW
    _BREAKAWAY = subprocess.CREATE_BREAKAWAY_FROM_JOB
    _COMMAND_FLAGS = subprocess.CREATE_NEW_PROCESS_GROUP
else:
    import fcntl

    NO_WINDOW = _BREAKAWAY = _COMMAND_FLAGS = 0

LOCK = "lock"
RUNNER = "runner.json"
STARTED = "started.json"
RESULT = "result.json"
# Longest time to keep trying to record a result on a full or failing disk.
_RECORD_RETRY_SEC = 3600.0


def _write_temp(path: Path, body: dict[str, Any]) -> Path:
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(body, handle)
        handle.flush()
        os.fsync(handle.fileno())
    return temp


def write_atomic(path: Path, body: dict[str, Any]) -> None:
    os.replace(_write_temp(path, body), path)


def create_once(path: Path, body: dict[str, Any]) -> bool:
    """Create ``path`` with its full content; False when it already exists."""
    temp = _write_temp(path, body)
    try:
        if sys.platform == "win32":
            os.rename(temp, path)  # refuses an existing target on Windows
        else:
            os.link(temp, path)
        return True
    except FileExistsError:
        return False
    finally:
        temp.unlink(missing_ok=True)


def read_json(path: Path) -> dict[str, Any] | None:
    """None when absent, or while Windows still has the writer's rename in flight."""
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def try_lock(path: Path) -> int | None:
    """Take the lock without waiting; the descriptor keeps it. None when it is held."""
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        return None
    return descriptor


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _launch(job_dir: Path) -> int:
    spec = sys.stdin.buffer.read()
    command = [sys.executable, "-I", "-S", "-B", str(Path(__file__).resolve()), "run", str(job_dir)]
    options: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": job_dir.parent,
    }
    try:
        runner = subprocess.Popen(
            command, start_new_session=True, creationflags=NO_WINDOW | _BREAKAWAY, **options
        )
    except PermissionError:
        if not _BREAKAWAY:
            raise
        # The enclosing Windows job object forbids an explicit breakaway.
        runner = subprocess.Popen(command, creationflags=NO_WINDOW, **options)
    assert runner.stdin is not None
    runner.stdin.write(spec)
    runner.stdin.close()
    runner.returncode = 0  # deliberately left running: no ResourceWarning at exit
    return 0


def _start_command(spec: dict[str, Any]) -> subprocess.Popen[bytes]:
    log_path = Path(spec["log_path"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "wb") as log:
        # Watched jobs accept shell command strings, including pipelines.
        return subprocess.Popen(  # noqa: S602
            spec["command"],
            shell=True,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=spec["cwd"],
            start_new_session=True,
            creationflags=_COMMAND_FLAGS,
        )


def _record(path: Path, body: dict[str, Any]) -> bool:
    deadline = time.monotonic() + _RECORD_RETRY_SEC
    delay = 0.1
    while True:
        try:
            write_atomic(path, body)
            return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(delay)
            delay = min(delay * 2, 30.0)


def _run(job_dir: Path) -> int:
    spec = json.loads(sys.stdin.buffer.read())
    # A stop signal sent to everything on the host also ends the command. Outlive it
    # and record how. A handler, unlike SIG_IGN, is not inherited by the command.
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: None)
    if try_lock(job_dir / LOCK) is None:
        return 1
    if not create_once(job_dir / RUNNER, {"pid": os.getpid(), "boot_id": boot_id()}):
        return 1
    try:
        process = _start_command(spec)
    except (OSError, ValueError) as exc:
        result: dict[str, Any] = {"outcome": "not_started", "error": str(exc)[:1000]}
    else:
        _record_started(job_dir, process.pid, spec["log_path"])
        result = {"outcome": "exited", "exit_code": process.wait()}
    return 0 if _record(job_dir / RESULT, {**result, "finished_epoch": time.time()}) else 1


def _record_started(job_dir: Path, pid: int, log_path: str) -> None:
    try:
        write_atomic(
            job_dir / STARTED, {"pid": pid, "log_path": log_path, "started_epoch": time.time()}
        )
    except OSError:
        pass  # display data only; the command is already running and must be waited for


if __name__ == "__main__":
    sys.exit({"launch": _launch, "run": _run}[sys.argv[1]](Path(sys.argv[2])))
