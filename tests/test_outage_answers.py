"""#452 B7: what an outage leaves behind, and the answers that used to hide it."""

import asyncio
import socket
import sqlite3
from contextlib import contextmanager

from src.control.db import (
    CONTINUATION_MACHINE_SENTINEL,
    QUOTA_RESUME_ACTION,
    quota_resume_task_id,
)
from src.control.turn_queue import BackingStoreError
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
