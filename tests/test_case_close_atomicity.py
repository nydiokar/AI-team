"""#435 — ordinary Case closure is one transaction and fails closed.

File-backed databases, real second connections and threads. A competing writer is
ordered by SQLite's own write lock plus one Event, never by a sleep.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import src.control.db as db_mod
from src.control import control_api
from src.control.db import CONTINUATION_MACHINE_SENTINEL, CaseCloseBlocked, MeshDB
from src.control.turn_queue import BackingStoreError
from src.orchestrator import TaskOrchestrator
from tests.test_control_api_work import _auth, _StubOrchestrator
from tests.test_mcp_manager import mcp_manager

NOW = "2026-12-30T00:00:00+00:00"


@pytest.fixture
def db(tmp_path: Path) -> MeshDB:
    return MeshDB(str(tmp_path / "mesh.db"))


def _external(db: MeshDB) -> sqlite3.Connection:
    """A separate connection to the same file, as another process would hold."""
    return sqlite3.connect(str(db._path), isolation_level=None, timeout=5)


def _run_external(db: MeshDB, *statements: str) -> None:
    conn = _external(db)
    try:
        for statement in statements:
            conn.execute(statement)
    finally:
        conn.close()


def _link_approval(db: MeshDB, case_id: str, approval_id: str, **kwargs: Any) -> None:
    db.create_approval(approval_id, action=kwargs.pop("action", "case_manager_respawn"), **kwargs)
    db.create_flow_link(case_id, "approval", approval_id, "approval", created_by="system")


def _event_types(db: MeshDB, case_id: str) -> list[str]:
    return [e["event_type"] for e in db.list_flow_events(case_id)]


def _assert_open_and_usable(db: MeshDB, case_id: str) -> None:
    """The Case is still open, nothing terminal was recorded, and this thread's
    connection is outside a transaction and can write."""
    assert (db.get_flow_run(case_id)["status"] or "") not in MeshDB._CLOSED_STATUSES
    assert "flow.closed" not in _event_types(db, case_id)
    assert db._conn().in_transaction is False
    assert db.append_flow_event(case_id, "probe.write", "test")


# --------------------------------------------------------------------------- #
# Partial progress                                                             #
# --------------------------------------------------------------------------- #
def test_event_insert_failure_leaves_case_open_and_retry_converges(db: MeshDB) -> None:
    case_id = db.open_case("obj", "sess-1")
    _link_approval(db, case_id, "appr-1")
    _run_external(
        db,
        "CREATE TRIGGER fail_close BEFORE INSERT ON flow_events WHEN NEW.event_type='flow.closed' "
        "BEGIN SELECT RAISE(ABORT, 'injected event failure'); END",
    )

    with pytest.raises(BackingStoreError):
        db.close_case(case_id, resolve_pending_approvals=True)

    _assert_open_and_usable(db, case_id)
    assert db.get_approval("appr-1")["status"] == "pending"
    assert "approval.cancelled" not in _event_types(db, case_id)

    _run_external(db, "DROP TRIGGER fail_close")
    assert db.close_case(case_id, resolve_pending_approvals=True) is True
    assert db.close_case(case_id, resolve_pending_approvals=True) is False
    assert db.get_approval("appr-1")["status"] == "cancelled"
    events = _event_types(db, case_id)
    assert events.count("flow.closed") == 1
    assert events.count("approval.cancelled") == 1


def test_refused_close_leaves_approvals_untouched(db: MeshDB) -> None:
    case_id = db.open_case("obj", "sess-1", completion_criteria='["tests green"]')
    _link_approval(db, case_id, "appr-1")

    with pytest.raises(CaseCloseBlocked, match="completion_criteria"):
        db.close_case(case_id, resolve_pending_approvals=True)

    assert db.get_approval("appr-1")["status"] == "pending"
    assert "approval.cancelled" not in _event_types(db, case_id)
    _assert_open_and_usable(db, case_id)


def test_open_child_is_seen_behind_many_closed_children(db: MeshDB) -> None:
    """The gate counts open children; it does not sample the oldest 50."""
    case_id = db.open_case("obj", "sess-1")
    for i in range(50):
        child = db.create_flow_run(f"t-{i}", "execution", parent_flow_run_id=case_id)
        db.update_flow_run(child, status="closed")
    db.create_flow_run("t-open", "execution", parent_flow_run_id=case_id)

    with pytest.raises(CaseCloseBlocked, match="1 open child"):
        db.close_case(case_id)


# --------------------------------------------------------------------------- #
# Competing writers                                                            #
# --------------------------------------------------------------------------- #
def _insert_approval(conn: sqlite3.Connection, case_id: str) -> None:
    conn.execute(
        "INSERT INTO approvals (id, action, status, created_at) VALUES ('late', 'deploy', 'pending', ?)",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO flow_links (flow_run_id, entity_type, entity_id, role, created_at) "
        "VALUES (?, 'approval', 'late', 'approval', ?)",
        (case_id, NOW),
    )


def _insert_child(conn: sqlite3.Connection, case_id: str) -> None:
    conn.execute(
        "INSERT INTO flow_runs (flow_run_id, task_id, parent_flow_run_id, current_stage, created_at, "
        "updated_at) VALUES ('late-child', 'late-task', ?, 'execution', ?, ?)",
        (case_id, NOW, NOW),
    )


def _insert_rework(conn: sqlite3.Connection, case_id: str) -> None:
    conn.execute(
        "INSERT INTO flow_events (flow_run_id, event_type, actor, created_at) "
        "VALUES (?, 'review.rework_requested', 'reviewer', ?)",
        (case_id, NOW),
    )


def _insert_task_rework(conn: sqlite3.Connection, case_id: str) -> None:
    conn.execute(
        "INSERT INTO flow_events (flow_run_id, event_type, actor, entity_type, entity_id, created_at) "
        "VALUES (?, 'review.rework_requested', 'reviewer', 'task', 'w1', ?)",
        (case_id, NOW),
    )


def _add_criteria(conn: sqlite3.Connection, case_id: str) -> None:
    conn.execute(
        "UPDATE flow_runs SET completion_criteria='[\"late gate\"]' WHERE flow_run_id=?", (case_id,)
    )


@pytest.mark.parametrize(
    ("late_write", "reason"),
    [
        (_insert_approval, "unresolved required approval"),
        (_insert_child, "1 open child"),
        (_insert_rework, "unresolved rework request"),
        (_insert_task_rework, "task review rework"),
        (_add_criteria, "completion_criteria"),
    ],
)
def test_prerequisite_added_before_the_write_lock_blocks_the_close(
    db: MeshDB,
    monkeypatch: pytest.MonkeyPatch,
    late_write: Callable[[sqlite3.Connection, str], None],
    reason: str,
) -> None:
    """The competitor owns SQLite's write lock while the closer arrives at it. It
    commits only after the closer has asked for the lock, so any check made before
    that point saw a clean Case."""
    case_id = db.open_case("obj", "sess-1")
    closer_at_lock = threading.Event()
    real_managed_write = db._managed_write

    @contextmanager
    def announce(op: str, *args: Any, **kwargs: Any) -> Any:
        if op == "close_case":
            closer_at_lock.set()
        with real_managed_write(op, *args, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(db, "_managed_write", announce)
    outcome: list[Any] = []

    def close() -> None:
        try:
            outcome.append(db.close_case(case_id))
        except (CaseCloseBlocked, BackingStoreError) as e:
            outcome.append(e)

    competitor = _external(db)
    try:
        competitor.execute("BEGIN IMMEDIATE")
        late_write(competitor, case_id)
        closer = threading.Thread(target=close)
        closer.start()
        assert closer_at_lock.wait(10)
        competitor.execute("COMMIT")
        closer.join(20)
        assert not closer.is_alive()
    finally:
        competitor.close()

    assert isinstance(outcome[0], CaseCloseBlocked), outcome
    assert reason in outcome[0].reason
    monkeypatch.undo()
    _assert_open_and_usable(db, case_id)


def test_concurrent_double_close_has_one_winner_and_one_event(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both callers saw an open Case. The loser takes the lock only after the winner
    has committed, and brings no reconciliation: it must still read as "already
    closed", not as a refusal, and must not touch anything."""
    case_id = db.open_case("obj", "sess-1", completion_criteria='["tests green"]')
    loser_db = MeshDB(str(db._path))
    at_lock, winner_done = threading.Event(), threading.Event()
    real_managed_write = loser_db._managed_write

    @contextmanager
    def wait_for_winner(op: str, *args: Any, **kwargs: Any) -> Any:
        at_lock.set()
        assert winner_done.wait(10)
        with real_managed_write(op, *args, **kwargs) as conn:
            yield conn

    monkeypatch.setattr(loser_db, "_managed_write", wait_for_winner)
    outcome: list[Any] = []

    def close() -> None:
        try:
            outcome.append(loser_db.close_case(case_id, outcome="cancelled", actor="loser"))
        except (CaseCloseBlocked, BackingStoreError) as e:
            outcome.append(e)

    loser = threading.Thread(target=close)
    loser.start()
    assert at_lock.wait(10)
    met = [{"criterion": "tests green", "status": "met"}]
    assert db.close_case(case_id, actor="winner", criteria_reconciliation=met) is True
    winner_done.set()
    loser.join(20)

    assert outcome == [False]
    assert db.get_flow_run(case_id)["status"] == "closed"
    terminal = [
        (e["event_type"], e["actor"])
        for e in db.list_flow_events(case_id)
        if e["event_type"] in ("flow.closed", "flow.status_changed")
    ]
    assert terminal == [("flow.closed", "winner")]


# --------------------------------------------------------------------------- #
# Unavailable is not "clear"                                                   #
# --------------------------------------------------------------------------- #
_BREAK_APPROVALS = "ALTER TABLE approvals RENAME TO approvals_unavailable"
_REPAIR_APPROVALS = "ALTER TABLE approvals_unavailable RENAME TO approvals"


def test_approval_lookup_failure_refuses_the_close(db: MeshDB) -> None:
    case_id = db.open_case("obj", "sess-1")
    _link_approval(db, case_id, "appr-1")
    _run_external(db, _BREAK_APPROVALS)

    with pytest.raises(BackingStoreError) as raised:
        db.close_case(case_id)
    assert raised.value.code == "backing_store"
    with pytest.raises(sqlite3.Error):
        db._case_has_unresolved_approval(case_id)
    _assert_open_and_usable(db, case_id)

    _run_external(db, _REPAIR_APPROVALS)
    with pytest.raises(CaseCloseBlocked, match="approval"):
        db.close_case(case_id)


def test_write_lock_deadline_refuses_the_close(db: MeshDB, monkeypatch: pytest.MonkeyPatch) -> None:
    case_id = db.open_case("obj", "sess-1")
    real_managed_write = db._managed_write
    monkeypatch.setattr(db, "_managed_write", lambda op: real_managed_write(op, 0.05))
    holder = _external(db)
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(BackingStoreError):
            db.close_case(case_id)
    finally:
        holder.close()
    _assert_open_and_usable(db, case_id)


@pytest.fixture
def client(db: MeshDB, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The real route → real orchestrator seam → real database."""
    orch = _StubOrchestrator()
    orch._clear_session_case_affiliation = lambda _session_id, _case_id: None
    orch.close_case = TaskOrchestrator.close_case.__get__(orch, TaskOrchestrator)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "test-control-token")
    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    return TestClient(control_api.build_control_api(orch), raise_server_exceptions=False)


def test_unavailable_approvals_never_reported_closed_by_api_or_mcp(
    db: MeshDB, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = db.open_case("obj", "sess-1")
    _link_approval(db, case_id, "appr-1")
    _run_external(db, _BREAK_APPROVALS)
    unavailable = {"ok": False, "closed": False, "reason": "db_unavailable"}

    manager = client.post(
        f"/api/cases/{case_id}/close", headers=_auth(), json={"continuation_plan": "next"}
    )
    assert manager.status_code == 503
    assert manager.json()["detail"] == unavailable

    operator = client.post(f"/api/cases/{case_id}/operator-close", headers=_auth(), json={})
    assert operator.status_code == 503
    assert operator.json()["detail"] == unavailable

    def through_api(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = client.request(method, path, headers=_auth(), json=body)
        if response.status_code >= 400:
            # What the real _api_request raises for an HTTP error.
            raise RuntimeError(f"HTTP {response.status_code} on {method} {path}: {response.text}")
        return response.json()

    monkeypatch.setattr(mcp_manager, "_api_request", through_api)
    args = {"case_id": case_id, "continuation_plan": "next"}
    text = mcp_manager._close_case(args)
    assert "CLOSED" not in text and "already terminal" not in text
    assert "UNAVAILABLE" in text and "nothing was changed" in text
    _assert_open_and_usable(db, case_id)

    _run_external(db, _REPAIR_APPROVALS)
    assert "Close REFUSED" in mcp_manager._close_case(args)
    db.cancel_case_pending_approvals(case_id)
    assert "CLOSED" in mcp_manager._close_case(args)


# --------------------------------------------------------------------------- #
# Dispatch tokens are part of the close                                        #
# --------------------------------------------------------------------------- #
def test_dispatch_token_sweep_commits_or_rolls_back_with_the_close(db: MeshDB) -> None:
    case_id = db.open_case("obj", "sess-1")
    token = f"cont:{case_id}:1"
    db.enqueue_task(
        task_id=token,
        session_id=None,
        machine_id=CONTINUATION_MACHINE_SENTINEL,
        backend="claude",
        action="manager_continuation",
        payload={},
    )
    _run_external(
        db,
        "CREATE TRIGGER fail_sweep BEFORE UPDATE ON mesh_tasks WHEN NEW.error='case closed' "
        "BEGIN SELECT RAISE(ABORT, 'injected sweep failure'); END",
    )
    with pytest.raises(BackingStoreError):
        db.close_case(case_id)
    _assert_open_and_usable(db, case_id)
    assert db.get_task(token)["status"] == "pending"

    _run_external(db, "DROP TRIGGER fail_sweep")
    assert db.close_case(case_id) is True
    assert db.get_task(token)["status"] == "cancelled"
    assert _event_types(db, case_id).count("flow.closed") == 1


# --------------------------------------------------------------------------- #
# Preserved semantics                                                          #
# --------------------------------------------------------------------------- #
def test_resume_and_expired_approvals_do_not_block(db: MeshDB) -> None:
    case_id = db.open_case("obj", "sess-1")
    _link_approval(db, case_id, "resume", action="case_resume")
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    _link_approval(db, case_id, "expired", expires_at=past)
    assert db.close_case(case_id) is True


def test_force_waives_criteria_and_rework_and_cancels_approvals(db: MeshDB) -> None:
    case_id = db.open_case("obj", "sess-1", completion_criteria='["never met"]')
    db.append_flow_event(case_id, "review.rework_requested", "reviewer")
    _link_approval(db, case_id, "appr-1")
    assert db.close_case(case_id, outcome="cancelled", force=True) is True
    assert db.get_approval("appr-1")["status"] == "cancelled"
