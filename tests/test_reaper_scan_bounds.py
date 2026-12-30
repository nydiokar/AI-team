"""#435 — both reaper reads: canonical connection, honest failure, bounded and
starvation-free selection.

Each test drives a real file-backed database. ``_passes_until`` is the unit the
bound is stated in: one call of the read = one pass.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from src.control import task_server
from src.control.db import MeshDB
from src.control.turn_queue import BackingStoreError
from src.orchestrator import TaskOrchestrator

BATCH = 25  # the default page size of both reads
Scan = Callable[[MeshDB], list[dict[str, Any]]]


def _claims(db: MeshDB) -> list[dict[str, Any]]:
    return db.list_stale_claims()


def _children(db: MeshDB) -> list[dict[str, Any]]:
    return db.list_stale_managed_children()


SCANS = pytest.mark.parametrize(("scan", "protocol"), [(_claims, 0), (_children, 1)])


@pytest.fixture
def db(tmp_path: Path) -> MeshDB:
    db = MeshDB(str(tmp_path / "mesh.db"))
    # Online, matching incarnation, no live_state: the predicate calls it live.
    db.upsert_node("healthy", "", 9001, ["claude"], 2, incarnation_id="inc-1")
    return db


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def _seed(
    db: MeshDB,
    task_id: str,
    protocol: int,
    *,
    node: str = "healthy",
    age: float = 1000,
    claimed_at: str | None = None,
) -> None:
    case_id = _case(db) if protocol else None
    with db._write() as conn:
        conn.execute(
            "INSERT INTO mesh_tasks (id, backend, action, payload, status, queue_protocol, claimed_by, "
            "claimed_at, claimer_incarnation, flow_run_id, sender_session_id, created_at, updated_at) "
            "VALUES (?, 'claude', 'run_oneoff', '{}', 'claimed', ?, ?, ?, 'inc-1', ?, 'mgr', ?, ?)",
            (task_id, protocol, node, claimed_at or _ago(age), case_id, _ago(age), _ago(age)),
        )


def _case(db: MeshDB) -> str:
    rows = db.list_flow_runs(limit=1)
    return rows[0]["flow_run_id"] if rows else db.open_case("obj", "mgr", role="manager")


def _ids(rows: list[dict[str, Any]]) -> set[str]:
    return {str(r["id"]) for r in rows}


def _passes_until(
    db: MeshDB, scan: Scan, task_id: str, *, max_passes: int, between: Callable[[int], None]
) -> int:
    for n in range(1, max_passes + 1):
        if task_id in _ids(scan(db)):
            return n
        between(n)
    raise AssertionError(f"{task_id} not selected within {max_passes} passes")


def _idle(_n: int) -> None:
    return None


# --------------------------------------------------------------------------- #
# Starvation                                                                   #
# --------------------------------------------------------------------------- #
@SCANS
def test_healthy_prefix_of_one_batch_does_not_hide_a_lost_row(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    for i in range(BATCH):
        _seed(db, f"live-{i:03}", protocol, age=5000 - i)
    _seed(db, "lost", protocol, node="ghost", age=1000)
    assert _passes_until(db, scan, "lost", max_passes=2, between=_idle) <= 2


@SCANS
def test_every_row_of_a_fixed_set_is_examined_within_the_stated_bound(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    """From a fresh process: ceil(N/B) passes, and no pass exceeds B rows."""
    total = 3 * BATCH + 7
    for i in range(total):
        _seed(db, f"lost-{i:03}", protocol, node="ghost", age=5000 - i)
    seen: set[str] = set()
    for _ in range(math.ceil(total / BATCH)):
        page = _ids(scan(db))
        assert len(page) <= BATCH
        seen |= page
    assert len(seen) == total


@SCANS
def test_continuing_arrivals_cannot_postpone_a_waiting_row(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    """A full batch of new healthy claims lands between every two passes. The row was
    examined while healthy, so it waits for the next lap: 2 * ceil(N/B) passes."""
    n = 2 * BATCH + 1
    for i in range(n - 1):
        _seed(db, f"live-{i:03}", protocol, age=5000 - i)
    db.upsert_node("dies", "", 9001, ["claude"], 2, incarnation_id="inc-1")
    _seed(db, "victim", protocol, node="dies", age=9000)  # the oldest claim of all
    for _ in range(math.ceil(n / BATCH)):
        assert "victim" not in _ids(scan(db))
    scan(db)  # now part-way through a lap that may already have passed it
    db.mark_node_offline("dies")

    def arrivals(k: int) -> None:
        for i in range(BATCH):
            _seed(db, f"new-{k:02}-{i:02}", protocol, age=0)

    arrivals(0)
    _passes_until(db, scan, "victim", max_passes=2 * math.ceil(n / BATCH), between=arrivals)


@SCANS
def test_eligibility_change_between_passes_is_seen_and_reversible(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    db.upsert_node("flaky", "", 9001, ["claude"], 2, incarnation_id="inc-1")
    for i in range(BATCH):
        _seed(db, f"live-{i:03}", protocol, age=5000 - i)
    _seed(db, "t", protocol, node="flaky")
    n = math.ceil((BATCH + 1) / BATCH)
    assert all("t" not in _ids(scan(db)) for _ in range(2 * n))
    db.mark_node_offline("flaky")
    _passes_until(db, scan, "t", max_passes=2 * n, between=_idle)
    db.upsert_node("flaky", "", 9001, ["claude"], 2, incarnation_id="inc-1")
    # Back online with the same incarnation: live again, so never returned.
    assert all("t" not in _ids(scan(db)) for _ in range(2 * n))


@SCANS
def test_restart_mid_lap_recovers_within_one_lap(db: MeshDB, scan: Scan, protocol: int) -> None:
    n = 2 * BATCH + 1
    for i in range(n - 1):
        _seed(db, f"live-{i:03}", protocol, age=5000 - i)
    _seed(db, "lost", protocol, node="ghost", age=1000)
    scan(db)
    restarted = MeshDB(str(db._path))
    _passes_until(restarted, scan, "lost", max_passes=math.ceil(n / BATCH), between=_idle)


@SCANS
def test_restarting_before_every_pass_does_not_replay_one_prefix(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    """A process that never survives one lap still reaches the tail: each start picks
    a new place in the ring. P(miss) here is below (26/51)**60, about 1e-17."""
    for i in range(2 * BATCH):
        _seed(db, f"live-{i:03}", protocol, age=5000 - i)
    _seed(db, "lost", protocol, node="ghost", age=1000)
    for _ in range(60):
        if "lost" in _ids(scan(MeshDB(str(db._path)))):
            return
    raise AssertionError("every restart replayed the same prefix")


@SCANS
def test_non_canonical_legacy_timestamp_is_not_starved(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    """The predicate accepts the old non-padded format, whose text sorts after every
    current timestamp."""
    _seed(db, "old", protocol, node="ghost", claimed_at="2026-6-5 1:2:3.4")
    for i in range(BATCH):
        _seed(db, f"live-{i:03}", protocol, age=5000 - i)
    _passes_until(db, scan, "old", max_passes=2, between=_idle)


@pytest.mark.parametrize("prefix", [0, BATCH + 5], ids=["short_laps", "laps_over_a_page"])
@SCANS
def test_claims_made_after_the_process_started_are_examined(
    db: MeshDB, scan: Scan, protocol: int, prefix: int
) -> None:
    """Each new lap must look at claims up to its own start, not the first one's."""
    for i in range(prefix):
        _seed(db, f"live-{i:03}", protocol, age=5000 - i)
    for _ in range(3):
        scan(db)
    _seed(db, "later", protocol, node="ghost", claimed_at=_ago(0))
    read = db.list_stale_managed_children if protocol else db.list_stale_claims
    passes = 2 * math.ceil((prefix + 1) / BATCH)
    assert any("later" in _ids(read(lease_sec=-1)) for _ in range(passes))


@SCANS
def test_page_that_wraps_stays_within_the_limit_and_repeats_nothing(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    for i in range(10):
        _seed(db, f"lost-{i:03}", protocol, node="ghost", age=5000 - i)
    for _ in range(40):  # every random start of a set smaller than one page
        db._reaper_laps.clear()
        page = [r["id"] for r in scan(db)]
        assert len(page) == len(set(page)) == 10
    for i in range(10, BATCH + 10):
        _seed(db, f"lost-{i:03}", protocol, node="ghost", age=5000 - i)
    db._reaper_laps.clear()
    for _ in range(8):  # several laps, so several pages span the end of one
        assert len(scan(db)) == BATCH


# --------------------------------------------------------------------------- #
# Work the predicate calls live                                                #
# --------------------------------------------------------------------------- #
@SCANS
def test_live_and_leased_work_is_never_returned(db: MeshDB, scan: Scan, protocol: int) -> None:
    _seed(db, "fresh", protocol, node="ghost", age=1)
    _seed(db, "active", protocol, node="busy", age=1000)
    db.upsert_node("busy", "", 9001, ["claude"], 2, incarnation_id="inc-1")
    live = {"active_tasks": ["active"], "active_task_details": {"active": {"started_at": _ago(10)}}}
    db.heartbeat_node("busy", live_state=json.dumps(live))
    assert scan(db) == [] and scan(db) == []


@SCANS
def test_oversized_live_state_is_unknown_not_stale(
    db: MeshDB, scan: Scan, protocol: int, caplog: pytest.LogCaptureFixture
) -> None:
    """A node report above the byte cap is not loaded. Its claims stay live."""
    db.upsert_node("huge", "", 9001, ["claude"], 2, incarnation_id="inc-1")
    _seed(db, "t", protocol, node="huge")
    db.heartbeat_node("huge", live_state=json.dumps({"active_tasks": [], "pad": "x" * 300_000}))
    with caplog.at_level(logging.WARNING):
        assert scan(db) == []
    assert "event=reaper_live_state_oversized" in caplog.text
    db.mark_node_offline("huge")
    assert _ids(scan(db)) == {"t"}


@SCANS
def test_one_unreadable_row_does_not_block_the_others(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    db.upsert_node("garbled", "", 9001, ["claude"], 2, incarnation_id="inc-1")
    db.heartbeat_node("garbled", live_state=json.dumps({"active_tasks": 5}))
    _seed(db, "bad", protocol, node="garbled", age=2000)
    _seed(db, "lost", protocol, node="ghost")
    assert _ids(scan(db)) == {"lost"}


# --------------------------------------------------------------------------- #
# Connection policy, bounds, freshness, cleanup                                #
# --------------------------------------------------------------------------- #
@SCANS
def test_scan_uses_the_canonical_connection_and_bounded_queries(
    db: MeshDB, scan: Scan, protocol: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(3 * BATCH):
        _seed(db, f"lost-{i:03}", protocol, node=f"ghost-{i}", age=5000 - i)
    db._conn()
    opened: list[Any] = []
    real_connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **k: opened.append(a) or real_connect(*a, **k)
    )
    per_pass: list[int] = []
    for _ in range(4):
        statements: list[str] = []
        db._conn().set_trace_callback(statements.append)
        assert len(scan(db)) <= BATCH
        db._conn().set_trace_callback(None)
        selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        assert not any("payload" in s or "t.*" in s for s in selects)
        per_pass.append(len(selects))
    assert opened == []
    assert max(per_pass) <= 4


@SCANS
def test_scan_sees_commits_from_other_connections_and_no_uncommitted_rows(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    """The reason given for the old private connection was stale reads."""
    _seed(db, "t", protocol, node="ghost")
    assert _ids(scan(db)) == {"t"}
    other = sqlite3.connect(str(db._path), isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("UPDATE mesh_tasks SET status='completed' WHERE id='t'")
        assert _ids(scan(db)) == {"t"}  # isolation: not committed yet
        other.execute("COMMIT")
        assert scan(db) == []  # freshness: the reused connection sees the commit
    finally:
        other.close()
    from_thread: list[set[str]] = []
    _seed(db, "u", protocol, node="ghost")
    worker = threading.Thread(target=lambda: from_thread.append(_ids(scan(db))))
    worker.start()
    worker.join(10)
    assert from_thread == [{"u"}]


@SCANS
def test_claims_and_node_reports_come_from_one_snapshot(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    """A worker restarts and re-claims its task between the two reads. Its old claim
    next to its new incarnation would look orphaned, and live work would be reaped."""
    _seed(db, "t", protocol)
    other = sqlite3.connect(str(db._path), isolation_level=None)
    moved: list[str] = []

    def restart_worker(statement: str) -> None:
        if "FROM nodes" in statement and not moved:
            moved.append(statement)
            other.execute("BEGIN IMMEDIATE")
            other.execute("UPDATE nodes SET incarnation_id='inc-2' WHERE node_id='healthy'")
            other.execute("UPDATE mesh_tasks SET claimer_incarnation='inc-2' WHERE id='t'")
            other.execute("COMMIT")

    try:
        db._conn().set_trace_callback(restart_worker)
        assert scan(db) == []
        db._conn().set_trace_callback(None)
        assert moved
        assert scan(db) == []
    finally:
        db._conn().set_trace_callback(None)
        other.close()


@SCANS
def test_failed_scan_raises_cleans_up_and_keeps_its_place(
    db: MeshDB, scan: Scan, protocol: int
) -> None:
    total = 2 * BATCH
    for i in range(total):
        _seed(db, f"lost-{i:03}", protocol, node="ghost", age=5000 - i)
    first = _ids(scan(db))
    other = sqlite3.connect(str(db._path), isolation_level=None)
    try:
        other.execute("ALTER TABLE nodes RENAME TO nodes_unavailable")
        with pytest.raises(BackingStoreError):
            scan(db)
        assert db._conn().in_transaction is False
        other.execute("BEGIN IMMEDIATE")  # no lock or snapshot was left behind
        other.execute("ROLLBACK")
        other.execute("ALTER TABLE nodes_unavailable RENAME TO nodes")
    finally:
        other.close()
    second = _ids(scan(db))
    assert len(first | second) == total  # the failed pass did not skip its page


# --------------------------------------------------------------------------- #
# Consumers                                                                    #
# --------------------------------------------------------------------------- #
def _break(db: MeshDB) -> None:
    other = sqlite3.connect(str(db._path), isolation_level=None)
    other.execute("ALTER TABLE nodes RENAME TO nodes_unavailable")
    other.close()


def test_lost_carrier_consumer_separates_failure_from_nothing_stale(db: MeshDB) -> None:
    orch = object.__new__(TaskOrchestrator)
    assert asyncio.run(orch._reap_lost_carriers(db)) == 0
    _seed(db, "t", 1, node="ghost")
    _break(db)
    with pytest.raises(BackingStoreError):
        asyncio.run(orch._reap_lost_carriers(db))


def test_stale_claim_loop_reports_a_failed_scan_and_still_sweeps_pending(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(task_server, "get_db", lambda: db)
    swept: list[bool] = []
    monkeypatch.setattr(task_server, "_reap_stale_pending_once", lambda: swept.append(True))

    async def one_tick() -> None:
        async def stop(_interval: float) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(task_server.asyncio, "sleep", stop)
        await task_server._stale_claim_reaper_loop(interval_sec=1)

    with caplog.at_level(logging.WARNING):
        asyncio.run(one_tick())
        assert "stale_claim_scan_unavailable" not in caplog.text
        _seed(db, "t", 0, node="ghost")
        _break(db)
        asyncio.run(one_tick())
    assert "event=stale_claim_scan_unavailable" in caplog.text
    assert swept == [True, True]
