"""[A127] Process exit to admitted wake, across the real worker, routes and poller."""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from pathlib import Path

import pytest
import uvicorn

from config import config
from src.control import task_server
from src.control import turn_admission as ta
from src.worker.agent import _HTTP
from src.worker.watched_jobs import JobSupervisor
from tests.test_turn_queue_4d import _env, _kind
from tests.test_turn_queue_producer1 import _no_cli_spawn  # noqa: F401

JOBS = 20


@pytest.mark.asyncio
async def test_p95_from_process_exit_to_wake_is_under_five_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())
    monkeypatch.setattr(config.mesh, "jobs_read_mode", "controller")
    monkeypatch.setattr(config.mesh, "worker_token", "latency-test")
    db, orch = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    server = uvicorn.Server(
        uvicorn.Config(task_server.app, port=0, log_level="error", lifespan="off")
    )
    serving = asyncio.create_task(server.serve())
    async with asyncio.timeout(10):
        while True:
            if server.started:
                break
            await asyncio.sleep(0.02)
    url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    supervisor = JobSupervisor(_HTTP(url, "latency-test"), "worker-a", tmp_path / "state")
    shutdown = asyncio.Event()
    tasks = [
        asyncio.create_task(orch._job_completion_poller()),
        asyncio.create_task(supervisor.run(shutdown)),
    ]
    job_ids = [f"job_{uuid.uuid4().hex[:12]}" for _ in range(JOBS)]
    for index, job_id in enumerate(job_ids):
        db.register_job(
            job_id=job_id,
            session_id="sess-1",
            node_id="worker-a",
            label=f"latency {index}",
            command=f"sleep {1 + index * 0.3}",
            cwd=str(tmp_path),
            notify_agent=True,
        )
    supervisor.wake.set()
    woken: dict[str, float] = {}
    try:
        async with asyncio.timeout(60):
            while len(woken) < JOBS:
                for row in _kind(db, "watched_job"):
                    woken.setdefault(row["idempotency_key"].removeprefix("watched:"), time.time())
                await asyncio.sleep(0.05)
    finally:
        shutdown.set()
        supervisor.wake.set()
        await asyncio.wait_for(tasks[1], 20)
        tasks[0].cancel()
        server.should_exit = True
        await asyncio.gather(*tasks, serving, return_exceptions=True)
    receipts = tmp_path / "state" / "watched_jobs"
    delays = sorted(
        woken[job_id]
        - json.loads((receipts / job_id / "result.json").read_text())["finished_epoch"]
        for job_id in job_ids
    )
    p95 = delays[math.ceil(0.95 * JOBS) - 1]
    print(
        f"exit to wake: median {delays[JOBS // 2]:.2f} s, p95 {p95:.2f} s, max {delays[-1]:.2f} s"
    )
    assert len(_kind(db, "watched_job")) == JOBS
    assert {db.get_job(job_id)["status"] for job_id in job_ids} == {"done"}
    assert p95 < 5
