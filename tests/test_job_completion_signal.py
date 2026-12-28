"""[A127] A finished job is delivered on the turn signal; the timer is the fallback."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from config import config
from src.control import turn_admission as ta
from src.control import turn_scheduler as ts
from src.control.db import MeshDB
from tests.test_turn_queue_4d import _env, _kind
from tests.test_turn_queue_producer1 import _no_cli_spawn  # noqa: F401


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())
    monkeypatch.setattr(config.mesh, "jobs_read_mode", "controller")


def _register(db: MeshDB, job_id: str) -> None:
    db.register_job(
        job_id=job_id,
        session_id="sess-1",
        node_id="worker-a",
        label="offline job",
        command="true",
        notify=True,
        notify_agent=True,
    )


@asynccontextmanager
async def _poller(orch: Any, interval_sec: float) -> AsyncIterator[AsyncMock]:
    """Run the real loop; wait until its first (full) pass has finished."""
    original = orch._poll_job_completions_once
    passes = AsyncMock(side_effect=original)
    orch._poll_job_completions_once = passes
    task = asyncio.create_task(orch._job_completion_poller(interval_sec))
    try:
        await _until(lambda: passes.await_count >= 1)
        await asyncio.sleep(0.1)
        yield passes
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _until(ready: Any, timeout_sec: float = 5) -> None:
    async with asyncio.timeout(timeout_sec):
        while True:
            if ready():
                return
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_done_report_admits_the_wake_without_waiting_for_the_timer(
    tmp_path, monkeypatch
) -> None:
    """Real ``/jobs/{id}/done`` route → shared signal → poller → managed wake."""
    from src.control import task_server

    db, orch = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    monkeypatch.setattr(config.mesh, "worker_token", "signal-test")
    orch.notifier.notify_task_outcome = AsyncMock()
    _register(db, "fast")
    async with (
        _poller(orch, 3600),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(task_server.app), base_url="http://task-server"
        ) as carrier,
    ):
        assert _kind(db, "watched_job") == []
        started = time.monotonic()
        response = await carrier.post(
            "/jobs/fast/done",
            headers={"Authorization": "Bearer signal-test"},
            json={"node_id": "worker-a", "exit_code": 0, "tail": "ok"},
        )
        assert response.status_code == 200, response.text
        await _until(lambda: _kind(db, "watched_job"))
        assert time.monotonic() - started < 2
    assert len(_kind(db, "watched_job")) == 1


@pytest.mark.asyncio
async def test_lost_signal_is_recovered_by_the_timer(tmp_path, monkeypatch) -> None:
    db, orch = _env(tmp_path, monkeypatch)
    orch.notifier.notify_task_outcome = AsyncMock()
    _register(db, "silent")
    async with _poller(orch, 0.3):
        db.complete_job("silent", 0)
        await _until(lambda: _kind(db, "watched_job"))


@pytest.mark.asyncio
async def test_signals_never_spend_the_retry_budget_nor_postpone_the_timer(
    tmp_path, monkeypatch
) -> None:
    db, orch = _env(tmp_path, monkeypatch)
    orch.notifier.notify_task_outcome = AsyncMock(side_effect=RuntimeError("telegram down"))
    _register(db, "retrying")
    async with _poller(orch, 1.0) as passes:
        db.complete_job("retrying", 0)
        ts.notify_turn_queue_changed()
        await _until(lambda: orch.notifier.notify_task_outcome.await_count == 1)
        before = passes.await_count
        for _ in range(10):
            ts.notify_turn_queue_changed()
            await asyncio.sleep(0.02)
        assert passes.await_count > before
        assert orch.notifier.notify_task_outcome.await_count == 1
        # Signals keep arriving, yet the timer still gets its retry pass.
        async with asyncio.timeout(5):
            while orch.notifier.notify_task_outcome.await_count < 2:
                ts.notify_turn_queue_changed()
                await asyncio.sleep(0.02)
    assert db.get_job_completion("retrying")["notification_state"] == "pending"
    assert len(_kind(db, "watched_job")) == 1


@pytest.mark.asyncio
async def test_idle_signal_reads_local_state_only(tmp_path, monkeypatch) -> None:
    """Federated mode: a signal starts no remote scan, and an idle one writes nothing."""
    db, orch = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(config.mesh, "jobs_read_mode", "federated")
    remote = Mock(return_value={"jobs": [], "next_cursor": None})
    orch._remote_job_completion_page = remote
    async with _poller(orch, 3600) as passes:
        assert remote.call_count == 1
        writes = Mock(side_effect=AssertionError("idle signal wrote"))
        monkeypatch.setattr(db, "_managed_write", writes)
        ts.notify_turn_queue_changed()
        await _until(lambda: passes.await_count >= 2)
        await asyncio.sleep(0.1)
        assert remote.call_count == 1
        assert not writes.called


def test_idle_discovery_uses_the_partial_index_on_a_long_history(tmp_path, monkeypatch) -> None:
    """10k delivered jobs: discovery stays an index-ordered probe, not a table scan."""
    db, _ = _env(tmp_path, monkeypatch)
    with db._write() as conn:
        conn.executemany(
            "INSERT INTO jobs (id,session_id,node_id,label,status,started_at,created_at,updated_at,tail)"
            " VALUES (?,'sess-1','worker-a','x','done','t','t','t',?)",
            [(f"job_{i:06d}", "y" * 1500) for i in range(10_000)],
        )
        conn.execute(
            "INSERT INTO job_completion_effects "
            "(job_id,source,payload,notification_state,action_state,updated_at) "
            "SELECT id,'local','{}','done','done','t' FROM jobs"
        )
    samples: list[float] = []
    for _ in range(5):
        started = time.perf_counter()
        assert db.stage_local_job_completions() == 0
        assert db.pending_job_completions(unattempted_only=True) == []
        samples.append(time.perf_counter() - started)
    print(f"idle pass over 10k jobs: {sorted(samples)[2] * 1000:.1f} ms")
    assert sorted(samples)[2] < 0.25
