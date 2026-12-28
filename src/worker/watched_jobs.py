"""Worker side of watched jobs: claim, start, observe and report (A127).

A job is claimed by creating its directory, before anything is started. A claimed job
is never started again. Its outcome comes from the runner's receipt (``job_runner``),
never from a missing pid, and is reported until the controller has answered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol

import psutil

from src.core.process_utils import WORKER_INCARNATION_ENV, ensure_node_on_path
from src.worker import job_runner as runner

logger = logging.getLogger("worker.watched_jobs")

FETCH_INTERVAL_SEC = 10.0
SWEEP_INTERVAL_SEC = 0.5  # while a claimed job is unfinished or unreported
LAUNCH_TIMEOUT_SEC = 30.0
# A claim without a runner this old belongs to a worker that died while starting it.
UNSTARTED_GRACE_SEC = 30.0
MAX_REPORT_BACKOFF_SEC = 30.0
# Reported claims stay behind so that a stale or restored "running" row cannot run again.
KEEP_REPORTED_SEC = 7 * 86400
KEEP_REPORTED_COUNT = 500
_REPORTED = "reported"
_TAIL_READ_BYTES = 64 * 1024
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


class ControllerUnreachableError(Exception):
    """No answer from the controller, so whether it took the report is unknown."""


class ControllerHTTP(Protocol):
    def get(self, path: str, params: dict[str, str] | None = None, timeout: int = 10) -> Any: ...

    def post(self, path: str, body: Any = None, timeout: int = 10) -> Any: ...


def read_log_tail(log_path: str | None, max_lines: int = 20, max_chars: int = 2000) -> str:
    """Last lines of a job log. Reads a bounded suffix, whatever the size of the log."""
    if not log_path:
        return ""
    try:
        with open(log_path, "rb") as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - _TAIL_READ_BYTES))
            text = log.read(_TAIL_READ_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""
    tail = "\n".join(text.rstrip("\r\n").splitlines()[-max_lines:])
    return "..." + tail[-max_chars:] if len(tail) > max_chars else tail


def _runner_python() -> str:
    """The base interpreter: no venv files held, no Windows launcher shim in between."""
    python = Path(getattr(sys, "_base_executable", "") or sys.executable)
    if python.name.lower() == "pythonw.exe" and python.with_name("python.exe").exists():
        python = python.with_name("python.exe")
    return str(python)


def _launch_runner(job_dir: Path, spec: dict[str, str | int | None]) -> None:
    """Hand the command to a detached runner. Raises when that is not certain."""
    env = ensure_node_on_path()
    # The boot reaper kills agent processes stamped by an earlier worker incarnation.
    # A job is meant to outlive its worker, so it must not carry that stamp.
    env.pop(WORKER_INCARNATION_ENV, None)
    script = str(Path(runner.__file__).resolve())
    subprocess.run(
        [_runner_python(), "-I", "-S", "-B", script, "launch", str(job_dir)],
        input=json.dumps(spec).encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=job_dir.parent,
        env=env,
        timeout=LAUNCH_TIMEOUT_SEC,
        check=True,
        creationflags=runner.NO_WINDOW,
    )


class JobSupervisor:
    """Runs every watched job of one node. All state that matters is on disk."""

    def __init__(
        self, http: ControllerHTTP, node_id: str, state_dir: Path, default_cwd: str = ""
    ) -> None:
        self._http = http
        self._node_id = node_id
        self._default_cwd = default_cwd
        self._root = state_dir.resolve() / "watched_jobs"
        # Set by a controller nudge: fetch now instead of at the next interval.
        self.wake = asyncio.Event()
        self._unreported: set[str] = set()
        self._scanned = False
        self._first_seen: dict[str, float] = {}
        self._start_posted: set[str] = set()
        self._probe_after: dict[str, float] = {}
        self._tail_sent: dict[str, str] = {}
        self._retry: dict[str, tuple[float, float]] = {}  # job id -> (not before, delay)
        self._fetch_after = 0.0

    # -- loop --------------------------------------------------------------

    async def run(self, shutdown: asyncio.Event) -> None:
        while not shutdown.is_set():
            woken = self.wake.is_set()
            self.wake.clear()
            try:
                delay = await asyncio.to_thread(self.tick, fetch_now=woken)
            except Exception:
                logger.error("event=job_pass_failed", exc_info=True)
                delay = FETCH_INTERVAL_SEC
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    def tick(self, *, fetch_now: bool = False) -> float:
        """One pass; returns the seconds until the next one."""
        if not self._scanned:
            self._unreported = self._scan()
            self._scanned = True
        if fetch_now or time.monotonic() >= self._fetch_after:
            self._fetch_after = time.monotonic() + FETCH_INTERVAL_SEC
            for job in self._fetch():
                self._reconcile(job)
        for job_id in sorted(self._unreported):
            try:
                self._observe(job_id)
            except ControllerUnreachableError as exc:
                logger.debug("event=job_reports_deferred err=%s", exc)
                break  # the other jobs would only time out as well
            except OSError as exc:
                logger.error("event=job_receipt_unreadable job_id=%s err=%s", job_id, exc)
        until_fetch = max(0.0, self._fetch_after - time.monotonic())
        return min(SWEEP_INTERVAL_SEC, until_fetch) if self._unreported else until_fetch

    def _scan(self) -> set[str]:
        if not self._root.is_dir():
            return set()
        self._prune()
        return {
            entry.name
            for entry in self._root.iterdir()
            if entry.is_dir() and not (entry / _REPORTED).exists()
        }

    def _fetch(self) -> list[dict[str, Any]]:
        try:
            jobs = self._http.get(
                "/jobs", {"node_id": self._node_id, "status": "running", "limit": "50"}
            )
        except (OSError, HTTPException, ValueError) as exc:
            logger.debug("event=job_watcher_fetch_failed err=%s", exc)
            return []
        self._retry.clear()  # the controller answers again
        return jobs or []

    # -- one job -----------------------------------------------------------

    def _reconcile(self, job: dict[str, Any]) -> None:
        job_id = str(job.get("id") or "")
        if not _SAFE_ID.fullmatch(job_id):
            return
        claim = self._root / job_id
        if claim.exists():
            # Every report was answered before this list was read, so a job that is
            # still "running" lost its result on the controller side. Send it again.
            (claim / _REPORTED).unlink(missing_ok=True)
            self._unreported.add(job_id)
            if job.get("cancel_requested_at"):
                (claim / runner.CANCEL).touch(mode=0o600)
        elif job.get("pid") is not None:
            self._observe_attached(job_id, job)
        elif job.get("command"):
            self._start(job_id, job, claim)

    def _start(self, job_id: str, job: dict[str, Any], claim: Path) -> None:
        cwd = job.get("cwd") or self._default_cwd or os.getcwd()
        log_path = Path(cwd).resolve() / ".ai" / f"job_{job_id.removeprefix('job_')}.log"
        try:
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            claim.mkdir(mode=0o700)
            _sync_directory(self._root)
        except FileExistsError:
            return  # another worker process of this node claimed it
        except OSError as exc:
            logger.error("event=job_claim_failed job_id=%s err=%s", job_id, exc)
            return  # not claimed, so not started; the next pass tries again
        self._unreported.add(job_id)
        if job.get("cancel_requested_at"):
            self._give_up(claim, {"outcome": "cancelled", "exit_code": -1, "never_started": True})
            return
        try:
            _launch_runner(
                claim,
                {
                    "command": job["command"],
                    "cwd": str(cwd),
                    "log_path": str(log_path),
                    "timeout_sec": job.get("timeout_sec"),
                },
            )
            logger.info("event=job_launched job_id=%s label=%s", job_id, job.get("label"))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            logger.warning("event=job_launch_failed job_id=%s err=%s", job_id, exc)
            self._give_up(claim, {"outcome": "not_started", "error": str(exc)[:1000]})

    def _give_up(self, claim: Path, result: dict[str, Any]) -> None:
        """Settle a job nobody started, unless a runner turns out to own it already."""
        if runner.create_once(claim / runner.RUNNER, {"abandoned": True}):
            runner.write_atomic(claim / runner.RESULT, result)

    def _observe(self, job_id: str) -> None:
        """Report what the runner recorded about one claimed job."""
        now = time.monotonic()
        if self._retry.get(job_id, (0.0, 0.0))[0] > now:
            return
        claim = self._root / job_id
        if not claim.is_dir():
            self._forget(job_id)  # receipt deleted: the controller's pid is all that is left
            return
        started = runner.read_json(claim / runner.STARTED)
        done = self._outcome(claim, started)
        try:
            if started is not None and job_id not in self._start_posted:
                self._post(
                    job_id,
                    "start",
                    pid=started["pid"],
                    pgid=started["pid"],
                    log_path=started["log_path"],
                    started_epoch=started["started_epoch"],
                )
                self._start_posted.add(job_id)
            if done is not None:
                self._post(job_id, "done", **done)
            elif self._probe_after.get(job_id, 0.0) <= now:
                self._probe_after[job_id] = now + FETCH_INTERVAL_SEC
                tail = read_log_tail((started or {}).get("log_path"))
                changed = tail != self._tail_sent.get(job_id, "")
                self._post(job_id, "probe", **({"tail": tail} if changed else {}))
                self._tail_sent[job_id] = tail
                return
            else:
                return
        except urllib.error.HTTPError as exc:
            if exc.code not in (403, 404):
                self._defer(job_id)
                return
            # The controller does not know this job, or not as ours: nothing to report to.
            logger.warning("event=job_unknown_to_controller job_id=%s status=%s", job_id, exc.code)
            if done is None:
                self._defer(job_id)
                return
        except ControllerUnreachableError:
            self._defer(job_id)
            raise
        logger.info(
            "event=job_reported job_id=%s status=%s exit_code=%s",
            job_id,
            done.get("status") or "exited",
            done["exit_code"],
        )
        (claim / _REPORTED).touch(mode=0o600)
        self._forget(job_id)
        self._prune()

    def _forget(self, job_id: str) -> None:
        self._unreported.discard(job_id)
        self._start_posted.discard(job_id)
        self._tail_sent.pop(job_id, None)
        for memory in (self._first_seen, self._probe_after, self._retry):
            memory.pop(job_id, None)

    def _outcome(self, claim: Path, started: dict[str, Any] | None) -> dict[str, Any] | None:
        """The ``/done`` body of a job that is over, or None while it may be running."""
        result = runner.read_json(claim / runner.RESULT)
        if result is None:
            owner = runner.read_json(claim / runner.RUNNER)
            if owner is None:
                first_seen = self._first_seen.setdefault(claim.name, time.monotonic())
                unreadable = (claim / runner.RUNNER).exists()
                if unreadable or time.monotonic() - first_seen < UNSTARTED_GRACE_SEC:
                    return None
                # Winning this file proves that no runner started, or ever will start, it.
                if not runner.create_once(claim / runner.RUNNER, {"abandoned": True}):
                    return None
                owner = {"abandoned": True}
            if owner.get("abandoned"):
                return _lost("the worker stopped while starting this job; the command never ran")
            lock = runner.try_lock(claim / runner.LOCK)
            if lock is None:
                return None
            os.close(lock)
            # The runner may have recorded its result between the two reads.
            result = runner.read_json(claim / runner.RESULT)
            if result is None:
                rebooted = owner.get("boot_id") != runner.boot_id()
                reason = "the host restarted" if rebooted else "its runner was killed"
                return _lost(
                    f"{reason} before the command's exit code was recorded",
                    read_log_tail((started or {}).get("log_path")),
                )
        outcome = result.get("outcome")
        if outcome in ("exited", "cancelled", "timed_out"):
            tail = read_log_tail((started or {}).get("log_path"))
            if result.get("never_started"):
                tail = "Cancelled before the command started."
            elif result.get("survivors"):
                tail = f"{result['survivors']} process(es) could not be stopped.\n\n{tail}"
            status = {} if outcome == "exited" else {"status": outcome}
            return {"exit_code": result["exit_code"], "tail": tail, **status}
        return {"exit_code": -1, "tail": f"Spawn failed: {result.get('error', '')}"}

    def _observe_attached(self, job_id: str, job: dict[str, Any]) -> None:
        """A process this worker did not start: visible while it lives, then ``lost``.

        Its exit code belongs to another parent and cannot be read.
        """
        gone = _attached_process_gone(int(job["pid"]), job.get("last_seen_started_epoch"))
        try:
            if gone:
                tail = read_log_tail(job.get("log_path"))
                self._post(job_id, "done", **_lost(gone, tail))
                logger.warning("event=job_lost job_id=%s reason=%s", job_id, gone)
            else:
                self._post(job_id, "probe", observed_started_epoch=_create_time(int(job["pid"])))
        except (urllib.error.HTTPError, ControllerUnreachableError) as exc:
            logger.warning("event=attached_job_report_failed job_id=%s err=%s", job_id, exc)

    # -- reporting ---------------------------------------------------------

    def _post(self, job_id: str, action: str, **body: Any) -> None:
        try:
            self._http.post(f"/jobs/{job_id}/{action}", {"node_id": self._node_id, **body})
        except urllib.error.HTTPError:
            raise
        except (OSError, HTTPException, ValueError) as exc:
            raise ControllerUnreachableError(str(exc)) from exc

    def _defer(self, job_id: str) -> None:
        delay = min(max(1.0, self._retry.get(job_id, (0.0, 0.0))[1] * 2), MAX_REPORT_BACKOFF_SEC)
        self._retry[job_id] = (time.monotonic() + delay, delay)

    def _prune(self) -> None:
        """Forget old jobs, but only those the controller has acknowledged."""
        reported: list[tuple[float, Path]] = []
        for entry in self._root.iterdir():
            try:
                reported.append(((entry / _REPORTED).stat().st_mtime, entry))
            except OSError:
                continue
        reported.sort(key=lambda item: item[0], reverse=True)
        cutoff = time.time() - KEEP_REPORTED_SEC
        for index, (reported_at, entry) in enumerate(reported):
            if index >= KEEP_REPORTED_COUNT or reported_at < cutoff:
                shutil.rmtree(entry, ignore_errors=True)


def _lost(reason: str, tail: str = "") -> dict[str, Any]:
    detail = f"{reason}\n\nLast log lines:\n{tail}" if tail else reason
    return {"exit_code": -1, "status": "lost", "tail": detail}


def _create_time(pid: int) -> float | None:
    try:
        return psutil.Process(pid).create_time()
    except psutil.Error:
        return None


def _attached_process_gone(pid: int, expected_start: float | None) -> str:
    """Why the process can no longer be observed, or an empty string while it lives."""
    if not psutil.pid_exists(pid):
        return (
            "the process has ended; its exit code is unknown because this worker did not start it"
        )
    observed = _create_time(pid)
    if expected_start is not None and observed is not None and abs(observed - expected_start) > 1.0:
        return "the process has ended and its pid now belongs to another process"
    return ""


def _sync_directory(path: Path) -> None:
    """Make a new claim survive a power loss, so that a reboot cannot run it again."""
    if sys.platform == "win32":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
