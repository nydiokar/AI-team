"""[A127] Worker side of watched jobs: one run, a true result, reported until answered."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import time
import urllib.error
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psutil
import pytest

from src.core.process_utils import WORKER_INCARNATION_ENV
from src.worker import job_runner, watched_jobs
from src.worker.watched_jobs import JobSupervisor, read_log_tail
from tests.fixtures import watched_job_smoke as smoke


class _Controller:
    """In-process stand-in for the worker's HTTP client."""

    def __init__(self) -> None:
        self.jobs: list[dict[str, Any]] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.fail: Callable[[str], Exception | None] = lambda path: None

    def get(self, path: str, params: dict[str, str] | None = None, timeout: int = 10) -> Any:
        return [dict(job) for job in self.jobs]

    def post(self, path: str, body: Any = None, timeout: int = 10) -> Any:
        if (error := self.fail(path)) is not None:
            raise error
        self.posts.append((path, body))
        if path.endswith("/done"):
            self.jobs = [job for job in self.jobs if f"/jobs/{job['id']}/done" != path]
        return {}

    def sent(self, action: str) -> list[dict[str, Any]]:
        return [body for path, body in self.posts if path.endswith(f"/{action}")]


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://controller", code, "refused", None, None)  # type: ignore[arg-type]


@pytest.fixture
def controller() -> _Controller:
    return _Controller()


@pytest.fixture
def supervisor(controller: _Controller, tmp_path: Path) -> JobSupervisor:
    return JobSupervisor(controller, "node-1", tmp_path / "state", default_cwd=str(tmp_path))


def _job(job_id: str, command: str, **extra: Any) -> dict[str, Any]:
    return {"id": job_id, "label": job_id, "command": command, "pid": None, **extra}


def _tick_until(supervisor: JobSupervisor, ready: Callable[[], object]) -> None:
    deadline = time.monotonic() + 20
    while not ready():
        assert time.monotonic() < deadline, "timed out"
        supervisor.tick(fetch_now=True)
        time.sleep(0.02)


# -- process level: the same scenarios CI runs on Windows ----------------------


@pytest.mark.parametrize("code", [0, 7])
def test_job_survives_a_worker_restart(tmp_path: Path, code: int) -> None:
    smoke.survives_worker_restart(tmp_path / "bench", code)


def test_true_result_arrives_after_a_controller_outage(tmp_path: Path) -> None:
    smoke.finishes_while_worker_and_controller_are_down(tmp_path / "bench")


@pytest.mark.parametrize("crash", smoke.CRASHES)
def test_worker_death_around_the_start_never_runs_a_job_twice(tmp_path: Path, crash: str) -> None:
    smoke.never_runs_twice(tmp_path / "bench", crash)


def test_killed_runner_is_reported_lost(tmp_path: Path) -> None:
    smoke.reports_a_killed_runner_as_lost(tmp_path / "bench")


@pytest.mark.parametrize(
    "scenario",
    [
        smoke.cancel_stops_the_whole_tree,
        smoke.time_limit_holds_while_the_worker_is_down,
        smoke.cancel_before_the_start_runs_nothing,
    ],
)
def test_control(tmp_path: Path, scenario: Callable[[Path], None]) -> None:
    scenario(tmp_path / "bench")


# -- one supervisor in this process ---------------------------------------------


def test_job_reports_start_then_exit_code_and_output(controller, supervisor, tmp_path) -> None:
    controller.jobs = [_job("job_a", "echo hello; exit 3")]
    _tick_until(supervisor, lambda: controller.sent("done"))
    actions = [path.rsplit("/", 1)[1] for path, _ in controller.posts if "probe" not in path]
    assert actions == ["start", "done"]
    assert controller.sent("start")[0]["log_path"] == str(tmp_path / ".ai" / "job_a.log")
    assert controller.sent("done") == [{"node_id": "node-1", "exit_code": 3, "tail": "hello"}]


def test_command_that_cannot_start_fails_with_its_reason(controller, supervisor, tmp_path) -> None:
    controller.jobs = [_job("job_b", "true", cwd=str(tmp_path / "file" / "missing"))]
    (tmp_path / "file").touch()
    _tick_until(supervisor, lambda: controller.sent("done"))
    done = controller.sent("done")[0]
    assert done["exit_code"] == -1 and "Spawn failed" in done["tail"]
    assert "status" not in done


def test_runner_that_cannot_launch_fails_and_is_never_retried(
    controller, supervisor, tmp_path, monkeypatch
) -> None:
    launches: list[Path] = []

    def refuse(claim: Path, spec: dict[str, str | None]) -> None:
        launches.append(claim)
        raise subprocess.TimeoutExpired("launch", 30)

    monkeypatch.setattr(watched_jobs, "_launch_runner", refuse)
    controller.jobs = [_job("job_c", "true")]
    controller.fail = lambda path: _http_error(503) if path.endswith("/done") else None
    for _ in range(3):
        supervisor.tick(fetch_now=True)
    controller.fail = lambda path: None
    _tick_until(supervisor, lambda: controller.sent("done"))
    assert len(launches) == 1
    assert "Spawn failed" in controller.sent("done")[0]["tail"]
    # A launcher that was only slow finds the job taken and starts nothing.
    assert not job_runner.create_once(launches[0] / job_runner.RUNNER, {"pid": 1})


def test_runner_that_comes_late_starts_nothing(tmp_path) -> None:
    """The worker gave the job up and reported it; a slow runner must respect that."""
    claim = tmp_path / "job_late"
    claim.mkdir()
    assert job_runner.create_once(claim / job_runner.RUNNER, {"abandoned": True})
    script = [watched_jobs._runner_python(), "-I", "-S", job_runner.__file__, "run", str(claim)]
    spec = {"command": "echo ran > ran", "cwd": str(tmp_path), "log_path": str(tmp_path / "log")}
    late = subprocess.run(script, input=json.dumps(spec).encode(), timeout=20, check=False)
    assert late.returncode == 1
    assert not (tmp_path / "ran").exists() and not (claim / job_runner.RESULT).exists()


def test_job_is_not_started_without_a_durable_claim(controller, supervisor, monkeypatch) -> None:
    monkeypatch.setattr(watched_jobs, "_launch_runner", lambda *a: pytest.fail("started"))
    monkeypatch.setattr(watched_jobs.Path, "mkdir", _raise(OSError("disk full")))
    controller.jobs = [_job("job_d", "true")]
    supervisor.tick(fetch_now=True)
    assert controller.posts == []


def _raise(error: Exception) -> Callable[..., Any]:
    def raiser(*args: Any, **kwargs: Any) -> Any:
        raise error

    return raiser


def test_refused_report_is_repeated_and_does_not_hold_up_other_jobs(controller, supervisor) -> None:
    controller.jobs = [_job("job_1", "exit 0"), _job("job_2", "exit 0")]
    controller.fail = lambda path: _http_error(500) if path == "/jobs/job_1/done" else None
    _tick_until(supervisor, lambda: ("/jobs/job_2/done") in dict(controller.posts))
    assert "/jobs/job_1/done" not in dict(controller.posts)
    controller.fail = lambda path: None
    _tick_until(supervisor, lambda: "/jobs/job_1/done" in dict(controller.posts))
    assert dict(controller.posts)["/jobs/job_1/done"]["exit_code"] == 0


def test_result_the_controller_does_not_know_is_not_retried_forever(controller, supervisor) -> None:
    controller.jobs = [_job("job_gone", "exit 0")]
    attempts: list[str] = []

    def unknown(path: str) -> Exception | None:
        attempts.append(path)
        return _http_error(404)

    controller.fail = unknown
    _tick_until(supervisor, lambda: "/jobs/job_gone/start" in attempts)
    controller.jobs = []
    _tick_until(supervisor, lambda: not supervisor._unreported)


def test_running_row_of_a_reported_job_gets_the_result_again(
    controller, supervisor, tmp_path
) -> None:
    """A controller restored from a backup asks again; the command must not."""
    job = _job("job_again", f"echo run >> {tmp_path / 'runs'}")
    controller.jobs = [job]
    _tick_until(supervisor, lambda: len(controller.sent("done")) == 1)
    controller.jobs = [job]
    _tick_until(supervisor, lambda: len(controller.sent("done")) == 2)
    assert controller.sent("done")[0] == controller.sent("done")[1]
    assert (tmp_path / "runs").read_text().split() == ["run"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_receipts_are_private_and_hold_no_command_or_environment(
    controller, supervisor, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("WORKER_TOKEN", "secret-token")
    controller.jobs = [_job("job_private", "true secret-argument")]
    _tick_until(supervisor, lambda: controller.sent("done"))
    root = tmp_path / "state" / "watched_jobs"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    files = [path for path in (root / "job_private").iterdir()]
    assert {path.name for path in files} >= {"runner.json", "started.json", "result.json"}
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert "secret" not in path.read_text()


def test_job_environment_is_the_workers_without_its_reaper_stamp(
    controller, supervisor, monkeypatch
) -> None:
    """The boot reaper kills agent processes stamped by an earlier incarnation."""
    monkeypatch.setenv(WORKER_INCARNATION_ENV, "old-worker")
    monkeypatch.setenv("JOB_TEST_VALUE", "inherited")
    controller.jobs = [_job("job_env", f"echo [${WORKER_INCARNATION_ENV}][$JOB_TEST_VALUE]")]
    _tick_until(supervisor, lambda: controller.sent("done"))
    assert controller.sent("done")[0]["tail"] == "[][inherited]"


def test_only_reported_jobs_are_pruned(controller, supervisor, tmp_path, monkeypatch) -> None:
    root = tmp_path / "state" / "watched_jobs"
    for name, reported in (("old", True), ("new", True), ("unreported", False)):
        (root / name).mkdir(parents=True)
        if reported:
            (root / name / "reported").touch()
    os.utime(root / "old" / "reported", (1, 1))
    assert supervisor._scan() == {"unreported"}
    assert {path.name for path in root.iterdir()} == {"new", "unreported"}
    monkeypatch.setattr(watched_jobs, "KEEP_REPORTED_COUNT", 0)
    supervisor._prune()
    assert {path.name for path in root.iterdir()} == {"unreported"}


def test_attached_process_is_watched_and_ends_as_lost(controller, supervisor) -> None:
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        started = psutil.Process(process.pid).create_time()
        attached = {"id": "job_att", "command": None, "pid": process.pid}
        controller.jobs = [{**attached, "last_seen_started_epoch": started}]
        supervisor.tick(fetch_now=True)
        assert controller.sent("probe") and not controller.sent("done")
        # The same pid, but a process that started at another time.
        controller.jobs = [{**attached, "last_seen_started_epoch": started - 100}]
        supervisor.tick(fetch_now=True)
        assert "belongs to another process" in controller.sent("done")[0]["tail"]
    finally:
        process.kill()
        process.wait()
    controller.jobs = [attached]
    supervisor.tick(fetch_now=True)
    assert controller.sent("done")[1]["status"] == "lost"


def test_unsafe_job_id_touches_nothing(controller, supervisor, tmp_path) -> None:
    controller.jobs = [_job("../escape", "true")]
    supervisor.tick(fetch_now=True)
    assert controller.posts == [] and not (tmp_path / "state").exists()


def test_log_tail_reads_a_bounded_suffix(tmp_path: Path) -> None:
    log = tmp_path / "big.log"
    with open(log, "wb") as handle:
        handle.truncate(200 * 1024 * 1024)
        handle.seek(0, os.SEEK_END)
        handle.write(b"\nlast but one\nlast\n")
    assert read_log_tail(str(log), max_lines=2) == "last but one\nlast"
    assert read_log_tail(str(tmp_path / "missing.log")) == ""


@pytest.mark.asyncio
async def test_nudge_starts_a_job_without_waiting_for_the_interval(
    controller, supervisor, monkeypatch
) -> None:
    from src.worker.agent import _mark_nudge_received

    monkeypatch.setattr(watched_jobs, "FETCH_INTERVAL_SEC", 3600)
    shutdown = asyncio.Event()
    task = asyncio.create_task(supervisor.run(shutdown))
    try:
        await asyncio.sleep(0.2)
        controller.jobs = [_job("job_nudged", "exit 0")]
        await asyncio.sleep(0.2)
        assert controller.posts == []
        _mark_nudge_received(asyncio.Event(), None, supervisor.wake)
        async with asyncio.timeout(10):
            while True:
                if controller.sent("done"):
                    break
                await asyncio.sleep(0.05)
    finally:
        shutdown.set()
        supervisor.wake.set()
        await asyncio.wait_for(task, 10)


def test_receipts_are_plain_json_with_the_runner_as_only_writer(
    controller, supervisor, tmp_path
) -> None:
    controller.jobs = [_job("job_receipt", "exit 5")]
    _tick_until(supervisor, lambda: controller.sent("done"))
    claim = tmp_path / "state" / "watched_jobs" / "job_receipt"
    result = json.loads((claim / "result.json").read_text())
    assert result["outcome"] == "exited" and result["exit_code"] == 5
    runner = json.loads((claim / "runner.json").read_text())
    assert runner["pid"] not in (
        os.getpid(),
        json.loads((claim / "started.json").read_text())["pid"],
    )
