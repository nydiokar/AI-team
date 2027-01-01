"""Cross-platform process utilities for gateway/runtime lifecycle."""

from __future__ import annotations

import contextlib
import ntpath
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None


def ensure_node_on_path(env: dict | None = None) -> dict:
    """Return an env dict with Node.js directories prepended to PATH on Windows.

    Node-based CLIs (codex, opencode) installed via npm use ``.cmd`` shims
    that invoke ``node``. If the parent process's PATH lacks the Node.js
    install directory, Windows ``cmd.exe`` fails with::

        '"node"' is not recognized as an internal or external command

    This is a well-known Windows PATH-inheritance problem: PM2 worker
    processes started via ``pm2 resurrect`` inherit a stale PATH that
    lacks the Node.js bin directories.  ``pm2-ressurect.bat`` works around
    it at the PM2 level, but children spawned by the worker still inherit
    the worker's PATH, so every backend that launches a Node-based CLI
    must call this helper to build the child's environment.

    The function is a no-op on non-Windows platforms.
    """
    if env is None:
        env = os.environ.copy()
    else:
        env = dict(env)

    if sys.platform != "win32":
        return env

    path_key = "Path" if "Path" in env else "PATH"
    path = env.get(path_key) or env.get("PATH") or env.get("Path") or ""
    appdata = env.get("APPDATA", "")
    node_dirs = []
    node_hint = env.get("CODEX_NODE_PATH") or env.get("NODE_EXE")
    if node_hint:
        # Use Windows path semantics even when this branch is unit-tested on a
        # non-Windows host. pathlib.Path would interpret backslashes as plain
        # characters and incorrectly return "." as the parent.
        node_dirs.append(ntpath.dirname(node_hint))
    node_dirs.append(r"C:\Program Files\nodejs")
    if appdata:
        node_dirs.append(ntpath.join(appdata, "npm"))

    path_parts = path.split(os.pathsep)
    additions = [d for d in node_dirs if d not in path_parts]
    if additions:
        path = os.pathsep.join(additions) + os.pathsep + path

    env["PATH"] = path
    env["Path"] = path

    return env


def resolve_codex_executable(env: dict) -> str | None:
    """Locate the codex binary: ``env`` PATH first, then the standalone installer's default
    (``%LOCALAPPDATA%\\Programs\\OpenAI\\Codex\\bin\\codex.exe``). The installer only edits the
    user PATH, which a long-lived PM2 process never re-reads — so the fallback is what keeps a
    switch from the npm package to the standalone install from breaking a running carrier."""
    found = shutil.which("codex", path=env.get("PATH") or env.get("Path"))
    if found or sys.platform != "win32":
        return found
    local_appdata = env.get("LOCALAPPDATA", "")
    if not local_appdata:
        return None
    candidate = ntpath.join(local_appdata, "Programs", "OpenAI", "Codex", "bin", "codex.exe")
    return candidate if os.path.isfile(candidate) else None


def pid_exists(pid: int) -> bool:
    """Return False only when no process has this id. An id that cannot be probed counts
    as alive: callers take over a lock when its owner is gone."""
    if pid <= 0:
        return False
    if psutil:
        try:
            return psutil.pid_exists(pid)
        except (OSError, OverflowError, psutil.Error):
            return True
    try:
        os.kill(pid, 0)
    # guard-unknown-ok: the kernel says that no process has this id
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True
    return True


def current_process_create_time() -> float:
    """Best-effort create time for the current process."""
    if psutil:
        try:
            return psutil.Process(os.getpid()).create_time()
        except Exception:
            return 0.0
    return 0.0


def process_matches_entrypoint(
    pid: int,
    *,
    started: float = 0.0,
    app_root: Path,
    entrypoint: Path | None = None,
) -> bool:
    """Check whether a live process looks like the same gateway app."""
    if not pid_exists(pid):
        return False
    if not psutil:
        return True

    try:
        proc = psutil.Process(pid)
        if started and abs(proc.create_time() - started) > 2:
            return False

        root_path = str(app_root.resolve()).lower()
        main_path = str((entrypoint or (app_root / "main.py")).resolve()).lower()
        cmdline = [str(part).lower() for part in proc.cmdline()]
        try:
            proc_cwd = str(Path(proc.cwd()).resolve()).lower()
        except Exception:
            proc_cwd = ""

        return any("main.py" in part or main_path in part for part in cmdline) and (
            proc_cwd == root_path or any(root_path in part for part in cmdline)
        )
    except Exception:
        return False


def terminate_process_tree(pid: int, timeout: float = 8.0) -> None:
    """Best-effort recursive process termination for Windows and Linux."""
    if pid <= 0:
        return

    if psutil:
        try:
            proc = psutil.Process(pid)
            children = proc.children(recursive=True)
            for child in children:
                with contextlib.suppress(Exception):
                    child.terminate()
            proc.terminate()
            _, alive = psutil.wait_procs([proc, *children], timeout=timeout)
            for item in alive:
                with contextlib.suppress(Exception):
                    item.kill()
            return
        except Exception:
            pass

    sig = signal.SIGTERM if os.name != "nt" else signal.SIGTERM
    with contextlib.suppress(Exception):
        os.kill(pid, sig)


def terminate_subprocess_tree(proc: subprocess.Popen, timeout: float = 8.0) -> None:
    """Terminate a running subprocess and any descendants."""
    if proc is None:
        return
    with contextlib.suppress(Exception):
        if proc.poll() is not None:
            return
    terminate_process_tree(proc.pid, timeout=timeout)


def terminate_many_popen(procs: Iterable[subprocess.Popen], timeout: float = 8.0) -> None:
    """Terminate a collection of subprocess handles."""
    for proc in list(procs):
        terminate_subprocess_tree(proc, timeout=timeout)


def process_tree_snapshot(pid: int) -> list:
    """psutil handles for ``pid`` and all its descendants, taken NOW.

    Take it while the root is alive: once the root exits, Windows has no way to
    find its children (no process groups, orphans are not re-parented), so an
    MCP server tree (cmd → npx → node) spawned by ``claude`` becomes unfindable.
    Empty when psutil is absent or the pid is gone.
    """
    if pid <= 0 or psutil is None:
        return []
    try:
        root = psutil.Process(pid)
        return [root, *root.children(recursive=True)]
    except Exception:
        return []


def terminate_snapshot(procs: list, timeout: float = 5.0) -> int:
    """Terminate (then kill) every member of a ``process_tree_snapshot`` still running.

    psutil re-checks each handle's identity (pid + create time) before signalling,
    so a recycled pid is never hit. Returns how many were still running.
    """
    if psutil is None:
        return 0
    alive = [p for p in procs if _is_running(p)]
    for p in alive:
        with contextlib.suppress(Exception):
            p.terminate()
    with contextlib.suppress(Exception):
        _, still = psutil.wait_procs(alive, timeout=timeout)
        for p in still:
            with contextlib.suppress(Exception):
                p.kill()
    return len(alive)


def _is_running(proc: psutil.Process) -> bool:
    try:
        return bool(proc.is_running()) and proc.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


# Env vars stamped into every worker-spawned backend child (inherited from the
# worker's os.environ). A boot reaper uses them to distinguish THIS worker
# incarnation's live children from its own prior-incarnation orphans — scoped by
# node so a co-located second worker's children are never touched.
WORKER_INCARNATION_ENV = "WORKER_INCARNATION_ID"
WORKER_NODE_ENV = "WORKER_NODE_ID"


def reap_stale_worker_children(
    current_incarnation: str,
    current_node_id: str,
    *,
    names: Iterable[str] = ("claude", "claude.exe"),
    incarnation_key: str = WORKER_INCARNATION_ENV,
    node_key: str = WORKER_NODE_ENV,
) -> list[int]:
    """Kill backend child processes left behind by a PRIOR incarnation of THIS node.

    A worker-spawned backend (e.g. the Claude SDK ``claude`` process) communicates
    over stdin/stdout pipes owned by the worker process; when that worker dies the
    pipes die with it, so the surviving child is permanently unreachable — it can
    never receive another turn. Keeping it alive preserves nothing and leaks RAM +
    an auth/token slot. On a fresh worker boot we therefore reap such orphans.

    Selection is deliberately narrow — a process is reaped ONLY if it carries BOTH
    stamps AND its node stamp EQUALS ``current_node_id`` AND its incarnation stamp
    is non-empty and != ``current_incarnation``. Consequences:
      * interactive/human ``claude`` (unstamped) — never touched;
      * a co-located gateway's children (unstamped) — never touched;
      * a DIFFERENT worker/canary on the same host (different node stamp) — never
        touched (the node scope is what makes multi-worker hosts safe);
      * only this node's own prior-incarnation orphans are reaped.

    Returns the list of reaped pids. No-op (``[]``) when psutil is absent or either
    identity is empty.
    """
    if not current_incarnation or not current_node_id or psutil is None:
        return []
    wanted = {n.lower() for n in names}
    reaped: list[int] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in wanted:
                continue
            env = proc.environ()
            if env.get(node_key, "") != current_node_id:
                continue
            stamp = env.get(incarnation_key, "")
            if not stamp or stamp == current_incarnation:
                continue
        except Exception:
            # environ() can raise (permission, process gone) — skip, never guess.
            continue
        try:
            terminate_process_tree(proc.info["pid"])
            reaped.append(int(proc.info["pid"]))
        except Exception:
            continue
    return reaped


def reap_unowned_worker_children(
    current_incarnation: str,
    current_node_id: str,
    owned_pids: Iterable[int],
    *,
    min_age_sec: float = 600.0,
    parent_pid: int | None = None,
    names: Iterable[str] = ("claude", "claude.exe"),
) -> list[int]:
    """Kill THIS worker's own backend children that no pooled session owns.

    The live-incarnation counterpart of ``reap_stale_worker_children``: a
    ``claude`` child whose session left the pool without a clean teardown (e.g.
    ``mark_lost``, a failed disconnect) is unreachable yet keeps running. Reaped
    only if it is a DIRECT child of ``parent_pid`` (default: this process),
    carries this node's AND this incarnation's stamps, is not in ``owned_pids``,
    and is older than ``min_age_sec`` (a session mid-spawn has not recorded its
    pid yet). The whole tree (MCP servers) goes with it. Returns reaped pids.
    """
    if not current_incarnation or not current_node_id or psutil is None:
        return []
    parent = os.getpid() if parent_pid is None else parent_pid
    owned = set(owned_pids)
    wanted = {n.lower() for n in names}
    cutoff = time.time() - min_age_sec
    reaped: list[int] = []
    for proc in psutil.process_iter(["pid", "name", "ppid", "create_time"]):
        try:
            info = proc.info
            if (info.get("name") or "").lower() not in wanted:
                continue
            if info.get("ppid") != parent or info["pid"] in owned:
                continue
            if (info.get("create_time") or 0.0) > cutoff:
                continue
            env = proc.environ()
            if env.get(WORKER_NODE_ENV, "") != current_node_id:
                continue
            if env.get(WORKER_INCARNATION_ENV, "") != current_incarnation:
                continue
        except Exception:
            continue
        try:
            terminate_process_tree(info["pid"])
            reaped.append(int(info["pid"]))
        except Exception:
            continue
    return reaped


# ---------------------------------------------------------------------------
# [A82 Stage 3 rework 5] Wall-clock-immune process identity + "gone" proof.
# ---------------------------------------------------------------------------
_CREATE_TIME_TOLERANCE_SEC = 2.0


def _procfs_available() -> bool:
    return os.path.isdir("/proc/self") and os.path.exists("/proc/sys/kernel/random/boot_id")


def _read_boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def _read_starttime_ticks(pid: int) -> int | None:
    """Field 22 of /proc/<pid>/stat: start time in clock ticks since boot —
    boot-relative, so immune to wall-clock steps (no-RTC boards, NTP)."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    try:
        return int(raw.rsplit(")", 1)[1].split()[19])
    except (IndexError, ValueError):
        return None


def process_identity(pid: int) -> dict:
    """Identity of a live process, recorded before a managed prompt is sent.

    Linux: ``{pid, boot_id, starttime_ticks}`` (boot-relative; no wall clock).
    Elsewhere: ``{pid, create_time, cmdline}`` via psutil when available."""
    ident: dict = {"pid": int(pid)}
    if _procfs_available():
        ticks = _read_starttime_ticks(pid)
        boot = _read_boot_id()
        if ticks is not None and boot:
            ident.update(starttime_ticks=ticks, boot_id=boot)
        return ident
    if psutil is not None:
        try:
            proc = psutil.Process(pid)
            ident["create_time"] = proc.create_time()
            ident["cmdline"] = list(proc.cmdline())[:8]
        except Exception:
            pass
    return ident


def process_gone_proof(recorded: dict) -> dict | None:
    """Proof that the recorded process no longer exists, or None (fail closed).

    Linux: absent ``/proc/<pid>`` ⇒ ``absent``; different ``boot_id`` ⇒
    ``rebooted``; different starttime ticks ⇒ ``pid_reused``. Elsewhere
    (psutil): NoSuchProcess ⇒ ``absent``; create_time differing by more than
    the tolerance AND a different cmdline ⇒ ``pid_reused``. Anything ambiguous
    (identity unrecorded, access denied, psutil missing, same process) ⇒ None."""
    pid = recorded.get("pid")
    if not isinstance(pid, int):
        return None
    if recorded.get("starttime_ticks") is not None and recorded.get("boot_id"):
        if not _procfs_available():
            return None
        boot = _read_boot_id()
        if not boot:
            return None
        if boot != recorded["boot_id"]:
            return {"pid": pid, "observed": "rebooted"}
        if not os.path.exists(f"/proc/{pid}"):
            return {"pid": pid, "observed": "absent"}
        ticks = _read_starttime_ticks(pid)
        if ticks is None:
            return None
        return (
            {"pid": pid, "observed": "pid_reused"} if ticks != recorded["starttime_ticks"] else None
        )
    if recorded.get("create_time") is None or psutil is None:
        return None
    try:
        proc = psutil.Process(pid)
        ct = proc.create_time()
        cmd = list(proc.cmdline())[:8]
    # guard-unknown-ok: psutil says that no process has this id
    except psutil.NoSuchProcess:
        return {"pid": pid, "observed": "absent"}
    except Exception:
        return None
    if abs(
        float(ct) - float(recorded["create_time"])
    ) > _CREATE_TIME_TOLERANCE_SEC and cmd != recorded.get("cmdline"):
        return {"pid": pid, "observed": "pid_reused"}
    return None
