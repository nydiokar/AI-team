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
``cancel``       created by the worker to have the running command stopped
``result.json``  how the command ended; written by whoever owns ``runner.json``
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
    import ctypes.wintypes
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
CANCEL = "cancel"
RESULT = "result.json"
# Longest time to keep trying to record a result on a full or failing disk.
_RECORD_RETRY_SEC = 3600.0
# A stopped command gets this long to clean up before it is killed.
STOP_GRACE_SEC = 5.0
_KILL_WAIT_SEC = 10.0
_MAX_POLL_SEC = 0.25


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


if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.restype = ctypes.wintypes.HANDLE
    _kernel32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
    _kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
    _tree_job: int | None = None

    class _ProcessIdList(ctypes.Structure):
        _fields_ = [
            ("assigned", ctypes.wintypes.DWORD),
            ("listed", ctypes.wintypes.DWORD),
            ("pids", ctypes.c_size_t * 4096),
        ]

    def _own_descendants() -> None:
        """Enter a job object: every process started from here on is a member of it."""
        global _tree_job
        job = _kernel32.CreateJobObjectW(None, None)
        me = ctypes.wintypes.HANDLE(_kernel32.GetCurrentProcess())
        if not job or not _kernel32.AssignProcessToJobObject(ctypes.wintypes.HANDLE(job), me):
            raise ctypes.WinError(ctypes.get_last_error())
        _tree_job = job

    def _descendants() -> list[int]:
        found = _ProcessIdList()
        # 3 = JobObjectBasicProcessIdList. More than 4096 members: the call fails with
        # ERROR_MORE_DATA but fills the list, and the caller repeats until it is empty.
        _kernel32.QueryInformationJobObject(
            ctypes.wintypes.HANDLE(_tree_job), 3, ctypes.byref(found), ctypes.sizeof(found), None
        )
        return [pid for pid in found.pids[: found.listed] if pid != os.getpid()]

    def _reap_adopted(leader: subprocess.Popen[bytes]) -> None:
        """Windows keeps no exited children."""

    def _ask_to_stop(leader: subprocess.Popen[bytes]) -> None:
        # The command shares this process's hidden console and leads its own group.
        os.kill(leader.pid, signal.CTRL_BREAK_EVENT)

    def _kill(pid: int) -> None:
        handle = _kernel32.OpenProcess(1, False, pid)  # 1 = PROCESS_TERMINATE
        if handle:
            _kernel32.TerminateProcess(ctypes.wintypes.HANDLE(handle), 1)
            _kernel32.CloseHandle(ctypes.wintypes.HANDLE(handle))

else:

    def _own_descendants() -> None:
        """Become the parent of orphaned descendants, so that daemons stay in the tree."""
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), "prctl failed")

    def _descendants() -> list[int]:
        children: dict[int, list[tuple[int, str]]] = {}
        for entry in os.listdir("/proc"):
            if entry.isdigit():
                try:
                    stat = Path(f"/proc/{entry}/stat").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                state, parent = stat.rsplit(")", 1)[1].split()[:2]
                children.setdefault(int(parent), []).append((int(entry), state))
        found: list[tuple[int, str]] = list(children.get(os.getpid(), []))
        for pid, _ in found:
            found.extend(children.get(pid, []))
        return [pid for pid, state in found if state != "Z"]

    def _reap_adopted(leader: subprocess.Popen[bytes]) -> None:
        """Collect exited orphans, but leave the leader's exit code to ``leader``."""
        while True:
            try:
                child = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                return
            if child is None or (child.si_pid == leader.pid and leader.poll() is None):
                return
            if child.si_pid != leader.pid:
                os.waitpid(child.si_pid, 0)

    def _ask_to_stop(leader: subprocess.Popen[bytes]) -> None:
        for pid in _descendants():
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                continue

    def _kill(pid: int) -> None:
        os.kill(pid, signal.SIGKILL)


def _stop_tree(leader: subprocess.Popen[bytes]) -> int:
    """Ask, wait, kill. Returns how many descendants are still alive after that."""
    try:
        _ask_to_stop(leader)
    except OSError:
        pass  # nothing left to ask, or no console: go on to the kill
    grace_ends = time.monotonic() + STOP_GRACE_SEC
    give_up = grace_ends + _KILL_WAIT_SEC
    while True:
        _reap_adopted(leader)
        leader.poll()
        alive = _descendants()
        if not alive or time.monotonic() >= give_up:
            return len(alive)
        if time.monotonic() >= grace_ends:
            for pid in alive:
                try:
                    _kill(pid)
                except OSError:
                    continue
        time.sleep(0.05)


def _supervise(
    leader: subprocess.Popen[bytes], cancel: Path, timeout_sec: float | None
) -> dict[str, Any]:
    """Wait for the command. An exit that is already there wins over a stop request."""
    deadline = None if timeout_sec is None else time.monotonic() + timeout_sec
    delay = 0.01
    while True:
        _reap_adopted(leader)
        if (code := leader.poll()) is not None:
            return {"outcome": "exited", "exit_code": code}
        if cancel.exists():
            outcome = "cancelled"
        elif deadline is not None and time.monotonic() >= deadline:
            outcome = "timed_out"
        else:
            time.sleep(delay)
            delay = min(delay * 1.5, _MAX_POLL_SEC)
            continue
        survivors = _stop_tree(leader)
        code = leader.poll()
        return {
            "outcome": outcome,
            "exit_code": -1 if code is None else code,
            "survivors": survivors,
        }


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
    result: dict[str, Any]
    try:
        _own_descendants()
        process = _start_command(spec)
    except (OSError, ValueError) as exc:
        result = {"outcome": "not_started", "error": str(exc)[:1000]}
    else:
        _record_started(job_dir, process.pid, spec["log_path"])
        result = _supervise(process, job_dir / CANCEL, spec.get("timeout_sec"))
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
