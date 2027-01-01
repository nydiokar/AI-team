"""#452 B7: what an outage leaves behind, and the answers that used to hide it."""

import asyncio
import socket
import sqlite3
import urllib.error
from contextlib import contextmanager
from email.message import Message
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.control import control_api, task_server
from src.control.db import (
    CONTINUATION_MACHINE_SENTINEL,
    QUOTA_RESUME_ACTION,
    quota_resume_task_id,
)
from src.control.turn_queue import BackingStoreError
from src.worker import agent
from tests.test_agent_inbox_delivery import (  # noqa: F401
    _env,
    _fresh_allowance,
    _no_cli_spawn,
)
from tests.test_loop_responsiveness import _dead_manager


def _lease(db, case_id: str):
    return db.get_task(quota_resume_task_id(case_id, "manual:0"))


def _sessions(db) -> int:
    return db._conn().execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


def test_resume_succeeds_after_its_release_failed_in_an_outage(tmp_path, monkeypatch):
    db, o, cid = _dead_manager(tmp_path, monkeypatch)
    down = False
    real_write = db._write

    @contextmanager
    def write():
        if down:
            raise sqlite3.OperationalError("disk I/O error")
        with real_write() as conn:
            yield conn

    async def outage(*_args):
        nonlocal down
        down = True
        raise BackingStoreError("store down")

    real_respawn = o._do_respawn_manager_for_case
    monkeypatch.setattr(db, "_write", write)
    monkeypatch.setattr(o, "_do_respawn_manager_for_case", outage)

    assert asyncio.run(o.resume_case(cid))["reason"] == "db_unavailable"
    assert _lease(db, cid)["status"] == "claimed"  # the release could not be stored

    down = False
    monkeypatch.setattr(o, "_do_respawn_manager_for_case", real_respawn)
    assert asyncio.run(o.resume_case(cid))["ok"]


def test_two_concurrent_resumes_start_one_manager(tmp_path, monkeypatch):
    db, o, cid = _dead_manager(tmp_path, monkeypatch)
    before = _sessions(db)

    async def twice():
        return await asyncio.gather(o.resume_case(cid), o.resume_case(cid))

    outcomes = asyncio.run(twice())

    assert sorted(out["ok"] for out in outcomes) == [False, True], outcomes
    assert [out["reason"] for out in outcomes if not out["ok"]] == ["resume_in_flight"]
    assert _sessions(db) == before + 1


def test_enrolled_in_place_resume_takes_back_an_abandoned_lease(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    cid = db.open_case("A", "sess-1", role="manager")
    lease_id = quota_resume_task_id(cid, "manual:0")
    db.enqueue_task(
        lease_id,
        session_id=None,
        machine_id=CONTINUATION_MACHINE_SENTINEL,
        backend="claude",
        action=QUOTA_RESUME_ACTION,
        payload={},
    )
    assert db.claim_task(lease_id, socket.gethostname())

    assert asyncio.run(o.resume_case(cid, mode="in_place"))["ok"]

    # Now the token is linked to the queued turn: not a lease, so it is left alone.
    linked = _lease(db, cid)
    assert linked["producer_turn_id"] and linked["status"] == "claimed"
    assert asyncio.run(o.resume_case(cid, mode="in_place"))["reason"] == "resume_in_flight"
    assert _lease(db, cid)["status"] == "claimed"


# ---------------------------------------------------------------------------
# Quiet answers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/tasks/pending", "/tasks/pending-managed"])
def test_pending_poll_says_when_there_is_no_database(tmp_path, monkeypatch, path):
    db, _o = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(task_server, "_registered_managed_backends", lambda _n: ["claude"])
    current = db
    monkeypatch.setattr(task_server, "get_db", lambda: current)
    task_server.app.dependency_overrides[task_server._require_auth] = lambda: None
    try:
        client = TestClient(task_server.app)
        assert client.get(path, params={"node_id": "n1"}).status_code == 200
        current = None
        assert client.get(path, params={"node_id": "n1"}).status_code == 503
    finally:
        task_server.app.dependency_overrides.clear()


def test_deployed_worker_treats_a_refused_poll_as_empty_and_polls_again(monkeypatch):
    calls: list[str] = []

    def get(path, _params):
        calls.append(path)
        raise urllib.error.HTTPError(path, 503, "Database unavailable", Message(), None)

    worker = SimpleNamespace(
        cfg=SimpleNamespace(
            node_id="n1", backends=["claude"], max_concurrent=1, accept_unpinned=True
        ),
        _http=SimpleNamespace(get=get),
        _controller_state_ready=_true,
        _fetch_pending_managed=_none_pending,
    )
    monkeypatch.setattr(agent.asyncio, "sleep", _no_wait)

    assert asyncio.run(agent.WorkerAgent._fetch_pending(worker)) == []
    assert calls == ["/tasks/pending", "/tasks/pending"]


async def _true():
    return True


async def _none_pending(_params):
    return []


async def _no_wait(_seconds):
    return None


def _invoke(o):
    return asyncio.run(o.invoke_manager("ship it", repo_path="/tmp/repo", node_id="worker-a"))


def test_manager_invoke_closes_its_session_when_the_case_is_not_stored(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)
    before = _sessions(db)

    def refused(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "open_case", refused)

    out = _invoke(o)

    assert out == {"ok": False, "reason": "open_case_failed"}
    assert control_api._REASON_STATUS[out["reason"]] == 503
    assert _sessions(db) == before + 1
    row = db._conn().execute("SELECT status FROM sessions WHERE session_id != 'sess-1'").fetchone()
    assert row["status"] == "closed"


def test_manager_invoke_keeps_its_session_when_the_case_is_stored(tmp_path, monkeypatch):
    db, o = _env(tmp_path, monkeypatch)

    out = _invoke(o)

    assert out["ok"], out
    assert db.get_session(out["session_id"])["status"] != "closed"


# ---------------------------------------------------------------------------
# Claims of a restarted worker: the sweep's [] is backed by the stale-claim reaper
# ---------------------------------------------------------------------------


def test_claim_left_by_a_failed_sweep_is_freed_by_the_reaper(tmp_path, monkeypatch):
    db, _o = _env(tmp_path, monkeypatch)
    db.upsert_node("n1", "", 9001, ["claude"], 2, incarnation_id="old")
    db.enqueue_task(
        "t1", session_id=None, machine_id="n1", backend="claude", action="noop", payload={}
    )
    assert db.claim_task("t1", "n1")
    db.upsert_node("n1", "", 9001, ["claude"], 2, incarnation_id="new")
    real_write = db._write

    def refused():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "_write", refused)
    assert db.release_node_claims("n1") == []
    monkeypatch.setattr(db, "_write", real_write)
    with db._write() as conn:
        conn.execute("UPDATE mesh_tasks SET claimed_at = '2020-01-01T00:00:00' WHERE id = 't1'")
    monkeypatch.setattr(task_server, "get_db", lambda: db)

    task_server._reap_stale_claims_once()

    assert db.get_task("t1")["status"] == "pending"
