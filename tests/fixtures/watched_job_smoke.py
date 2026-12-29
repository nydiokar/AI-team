"""Prove watched jobs survive a worker restart, run once, end truthfully and can be stopped.

Real worker, runner and command processes against a scripted controller; no agent CLI,
no network. Run by pytest on Linux and as a script by CI on Windows and Linux.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psutil

ROOT = Path(__file__).resolve().parents[2]

# The job itself: one line per run, then it waits to be released.
JOB = """
import pathlib, sys, time
code, folder = int(sys.argv[1]), pathlib.Path(sys.argv[2])
with open(folder / "runs", "a") as runs: runs.write("run\\n")
print("working", flush=True)
while not (folder / "release").exists(): time.sleep(0.05)
print("finished", flush=True)
sys.exit(code)
"""

# A job that is hard to stop: a child ignores the polite request, and a second one has
# left the command's session and lost its parent. All of them write down their pid.
STUBBORN = """
import os, pathlib, signal, subprocess, sys, time
folder, role = pathlib.Path(sys.argv[1]), sys.argv[2]
me = [sys.executable, __file__, str(folder)]
if role == "middle":
    subprocess.Popen([*me, "orphan"], start_new_session=True)
    sys.exit(0)
if role != "leader":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if hasattr(signal, "SIGBREAK"): signal.signal(signal.SIGBREAK, signal.SIG_IGN)
(folder / f"{role}.pid").write_text(str(os.getpid()))
if role == "leader":
    subprocess.Popen([*me, "child"])
    subprocess.Popen([*me, "middle"]).wait()
    print("tree is up", flush=True)
time.sleep(300)
"""

# A worker reduced to its job supervisor. ``crash`` names the step it dies at.
WORKER = """
import asyncio, os, pathlib, sys, threading
root, url, state, crash = sys.argv[1:5]
sys.path.insert(0, root)
from src.worker import watched_jobs as wj
from src.worker.agent import _HTTP

wj.FETCH_INTERVAL_SEC, wj.UNSTARTED_GRACE_SEC, wj.MAX_REPORT_BACKOFF_SEC = 0.5, 1.5, 1.0
die = lambda: os._exit(1)
launch, post = wj._launch_runner, wj.JobSupervisor._post
if crash == "claimed":
    wj._launch_runner = lambda *args: die()
elif crash.startswith("launching:"):
    def launch_and_die(*args):
        threading.Timer(float(crash.split(":")[1]), die).start()
        launch(*args)
    wj._launch_runner = launch_and_die
elif crash == "launched":
    wj._launch_runner = lambda *args: (launch(*args), die())
elif crash == "before-start-report":
    wj.JobSupervisor._post = lambda self, job, action, **b: (
        die() if action == "start" else post(self, job, action, **b))
elif crash == "after-start-report":
    wj.JobSupervisor._post = lambda self, job, action, **b: (
        post(self, job, action, **b), action == "start" and die())

async def main():
    await wj.JobSupervisor(_HTTP(url, "t"), "node", pathlib.Path(state)).run(asyncio.Event())
asyncio.run(main())
"""


class Controller:
    """The three job endpoints the worker uses, with scripted outages."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.accepted: list[tuple[str, str]] = []
        self.unreachable = False
        self.drop_done_answers = 0
        controller = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _answer(self, body: object) -> None:
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if not controller.unreachable:
                    self._answer([j for j in controller.jobs.values() if j["status"] == "running"])

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if controller.unreachable:
                    return
                _, _, job_id, action = self.path.split("/")
                controller.apply(controller.jobs[job_id], action, body)
                if action == "done" and controller.drop_done_answers > 0:
                    controller.drop_done_answers -= 1
                    return
                self._answer({})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def apply(self, job: dict[str, Any], action: str, body: dict[str, Any]) -> None:
        if action == "start":
            job["pid"] = body["pid"]
        elif action == "probe" and job["status"] == "running":
            job["tail"] = body.get("tail", job["tail"])
        elif action == "done" and job["status"] == "running":
            ended = "done" if body["exit_code"] == 0 else "failed"
            job.update(
                status=body.get("status") or ended, exit_code=body["exit_code"], tail=body["tail"]
            )
            self.accepted.append((job["id"], job["status"]))

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class Bench:
    """One controller, one job folder and at most one worker process at a time."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True)
        (folder / "job.py").write_text(JOB)
        (folder / "stubborn.py").write_text(STUBBORN)
        self.controller = Controller()
        self.worker: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> Bench:
        return self

    def __exit__(self, *exc: object) -> None:
        (self.folder / "release").touch()
        self.kill_worker_tree()
        self.controller.close()

    def register(self, job_id: str, code: int = 0, command: str | None = None) -> dict[str, Any]:
        job = {
            "id": job_id,
            "label": job_id,
            "command": command
            or f'"{sys.executable}" "{self.folder / "job.py"}" {code} "{self.folder}"',
            "cwd": str(self.folder),
            "pid": None,
            "tail": "",
            "status": "running",
        }
        self.controller.jobs[job_id] = job
        return job

    def start_worker(self, crash: str = "") -> subprocess.Popen[bytes]:
        state = self.folder / "state"
        args = [str(ROOT), self.controller.url, str(state), crash]
        self.worker = subprocess.Popen([sys.executable, "-c", WORKER, *args])
        return self.worker

    def kill_worker_tree(self) -> None:
        """What PM2 does with ``treekill``: every descendant found by parent pid."""
        if self.worker is None:
            return
        if sys.platform == "win32":
            command = ["taskkill", "/pid", str(self.worker.pid), "/T", "/F"]
            subprocess.run(command, capture_output=True, check=False)
        else:
            children: dict[int, list[int]] = {}
            for process in psutil.process_iter(["pid", "ppid"]):
                children.setdefault(process.info["ppid"], []).append(process.info["pid"])
            tree = [self.worker.pid]
            for pid in tree:
                tree.extend(children.get(pid, []))
            for pid in reversed(tree):
                try:
                    os.kill(pid, 9)
                except ProcessLookupError:
                    pass
        self.worker.wait(timeout=20)
        self.worker = None

    def runs(self) -> int:
        path = self.folder / "runs"
        return len(path.read_text().split()) if path.exists() else 0


def until(ready: Callable[[], object], what: str, timeout_sec: float = 40) -> None:
    deadline = time.monotonic() + timeout_sec
    while not ready():
        assert time.monotonic() < deadline, f"timed out: {what}"
        time.sleep(0.05)


def survives_worker_restart(folder: Path, code: int) -> None:
    with Bench(folder) as bench:
        job = bench.register("job_restart", code)
        bench.start_worker()
        until(lambda: job["pid"] and bench.runs(), "job running")
        process = psutil.Process(job["pid"])
        bench.kill_worker_tree()
        time.sleep(0.5)
        assert process.is_running(), "the worker restart killed the job"
        bench.start_worker()
        time.sleep(1.5)
        assert job["status"] == "running" and process.is_running()
        (folder / "release").touch()
        until(lambda: job["status"] != "running", "result after restart")
        assert (job["status"], job["exit_code"]) == ("failed" if code else "done", code)
        assert "finished" in job["tail"]
        time.sleep(1.5)
        assert bench.runs() == 1
        assert len(bench.controller.accepted) == 1


def finishes_while_worker_and_controller_are_down(folder: Path) -> None:
    with Bench(folder) as bench:
        job = bench.register("job_outage")
        bench.start_worker()
        until(lambda: job["pid"] and bench.runs(), "job running")
        bench.kill_worker_tree()
        bench.controller.unreachable = True
        (folder / "release").touch()
        time.sleep(1)
        bench.start_worker()
        time.sleep(2)
        assert job["status"] == "running"
        bench.controller.drop_done_answers = 1  # taken, but the worker never hears it
        bench.controller.unreachable = False
        until(lambda: job["status"] != "running", "result after outage")
        until(lambda: any(folder.glob("state/watched_jobs/*/reported")), "acknowledgement")
        assert (job["status"], job["exit_code"]) == ("done", 0)
        assert bench.runs() == 1


def never_runs_twice(folder: Path, crash: str) -> None:
    """The worker dies at ``crash`` with its tree; the next one settles the job."""
    with Bench(folder) as bench:
        job = bench.register("job_once")
        (folder / "release").touch()
        worker = bench.start_worker(crash)
        worker.wait(timeout=40)
        bench.kill_worker_tree()
        bench.start_worker()
        until(lambda: job["status"] != "running", f"settled after a crash at {crash}")
        time.sleep(1.5)
        expected = {("done", 1), ("lost", 0)}
        if crash == "claimed":
            expected = {("lost", 0)}
        elif not crash.startswith("launching"):
            expected = {("done", 1)}
        assert (job["status"], bench.runs()) in expected, (crash, job, bench.runs())


def reports_a_killed_runner_as_lost(folder: Path) -> None:
    with Bench(folder) as bench:
        job = bench.register("job_killed")
        bench.start_worker()
        until(lambda: job["pid"] and bench.runs(), "job running")
        claim = folder / "state" / "watched_jobs" / "job_killed"
        psutil.Process(json.loads((claim / "runner.json").read_text())["pid"]).kill()
        until(lambda: job["status"] != "running", "killed runner reported")
        assert job["status"] == "lost" and "runner was killed" in job["tail"], job
        assert bench.runs() == 1


def _stubborn_tree(bench: Bench, **row: Any) -> tuple[dict[str, Any], list[psutil.Process]]:
    script = bench.folder / "stubborn.py"
    job = bench.register(
        "job_tree", command=f'"{sys.executable}" "{script}" "{bench.folder}" leader'
    )
    job.update(row)
    bench.start_worker()
    files = [bench.folder / f"{role}.pid" for role in ("leader", "child", "orphan")]
    until(lambda: all(file.exists() and file.read_text() for file in files), "process tree")
    return job, [psutil.Process(int(file.read_text())) for file in files]


def cancel_stops_the_whole_tree(folder: Path) -> None:
    with Bench(folder) as bench:
        job, tree = _stubborn_tree(bench)
        until(lambda: job["tail"] == "tree is up", "live output while running")
        assert job["status"] == "running"
        job["cancel_requested_at"] = "now"
        until(lambda: job["status"] != "running", "cancelled")
        assert job["status"] == "cancelled" and "could not be stopped" not in job["tail"], job
        assert not [process for process in tree if process.is_running()]
        assert len(bench.controller.accepted) == 1


def time_limit_holds_while_the_worker_is_down(folder: Path) -> None:
    with Bench(folder) as bench:
        job, tree = _stubborn_tree(bench, timeout_sec=4)
        until(lambda: job["pid"], "job running")
        bench.kill_worker_tree()
        until(lambda: not [p for p in tree if p.is_running()], "tree stopped without a worker")
        assert job["status"] == "running"
        bench.start_worker()
        until(lambda: job["status"] != "running", "time limit reported")
        assert job["status"] == "timed_out", job


def cancel_before_the_start_runs_nothing(folder: Path) -> None:
    with Bench(folder) as bench:
        job = bench.register("job_early")
        job["cancel_requested_at"] = "now"
        bench.start_worker()
        until(lambda: job["status"] != "running", "early cancel")
        assert (job["status"], bench.runs()) == ("cancelled", 0)


CRASHES = ["claimed", "launched", "before-start-report", "after-start-report"]
CRASHES += [f"launching:{delay}" for delay in (0.0, 0.03, 0.06, 0.1, 0.15, 0.25)]

if __name__ == "__main__":
    base = Path(tempfile.mkdtemp(prefix="watched-jobs-"))
    survives_worker_restart(base / "zero", 0)
    survives_worker_restart(base / "nonzero", 7)
    print("restart: same process, real exit code, one result")
    finishes_while_worker_and_controller_are_down(base / "outage")
    print("outage: true result delivered afterwards")
    for number, step in enumerate(CRASHES):
        never_runs_twice(base / f"crash{number}", step)
    print(f"one run: worker killed at {len(CRASHES)} points around the start")
    reports_a_killed_runner_as_lost(base / "killed")
    print("killed runner: reported lost")
    cancel_stops_the_whole_tree(base / "cancel")
    time_limit_holds_while_the_worker_is_down(base / "timeout")
    cancel_before_the_start_runs_nothing(base / "early")
    print("control: cancel and time limit leave no descendant behind")
    shutil.rmtree(base)
