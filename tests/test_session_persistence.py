"""#435 W3 — session saves: each writer changes only its own fields, and no caller is
told that a save or a read worked when the database failed.

Real service, store and file-backed database. A race is made by holding the write lock
from a second connection, so the writer under test has already read when the other
change lands. A trigger stands in for an outage of writes, a renamed table for reads.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.control.db as db_mod
from src.control import control_api
from src.control.db import MeshDB
from src.control.turn_queue import BackingStoreError
from src.core.interfaces import Session, SessionStatus
from src.orchestrator import TaskOrchestrator
from src.services import session_store as store_mod
from src.services.session_service import CommandResult, SessionService
from src.services.session_store import SessionStore

AUTH = {"Authorization": "Bearer test-control-token"}

COMMANDS: dict[str, Callable[[SessionService, str], CommandResult]] = {
    "keep": lambda s, sid: s.set_keep(sid, keep_pinned=True, keep_note="why"),
    "model": lambda s, sid: s.set_model(sid, "opus"),
    "effort": lambda s, sid: s.set_effort(sid, "high"),
}
STATUS_COMMANDS: dict[str, Callable[[SessionService, str], CommandResult]] = {
    "busy": lambda s, sid: s.mark_busy(sid, last_user_message="new"),
    "idle": lambda s, sid: s.mark_idle(sid),
    "cancelled": lambda s, sid: s.mark_cancelled(sid),
    "close": lambda s, sid: s.close_session(sid),
}
OWNED = {"keep": ("keep_pinned", 1), "model": ("model", "opus"), "effort": ("effort", "high")}


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(store_mod, "_SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(store_mod, "_BINDINGS_FILE", tmp_path / "telegram" / "bindings.json")
    return tmp_path / "sessions"


@pytest.fixture
def db(tmp_path: Path, files: Path, monkeypatch: pytest.MonkeyPatch) -> MeshDB:
    db = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    return db


@pytest.fixture
def file_only(files: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(db_mod, "get_db", lambda: None)
    return files


@pytest.fixture
def store(files: Path) -> SessionStore:
    return SessionStore()


@pytest.fixture
def service(store: SessionStore) -> SessionService:
    return SessionService(store, repo_path_validator=lambda _path: None)


def _create(service: SessionService, **fields: Any) -> Session:
    result = service.create_session(backend="claude", repo_path="/repo", bind_chat=False, **fields)
    assert result.ok
    return result.session


def _external(db: MeshDB, sql: str) -> None:
    conn = sqlite3.connect(str(db._path), isolation_level=None)
    try:
        conn.execute(sql)
    finally:
        conn.close()


def _row(db: MeshDB, session_id: str) -> dict[str, Any]:
    conn = sqlite3.connect(str(db._path))
    conn.row_factory = sqlite3.Row
    try:
        return dict(
            conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
        )
    finally:
        conn.close()


def _json(files: Path, session_id: str) -> dict[str, Any]:
    return json.loads((files / f"{session_id}.json").read_text(encoding="utf-8"))


def _pending(files: Path) -> list[str]:
    return [path.name for path in (files / "pending").glob("*.json")]


@contextmanager
def _refused_writes(db: MeshDB) -> Iterator[None]:
    for event in ("INSERT", "UPDATE"):
        _external(
            db,
            f"CREATE TRIGGER outage_{event} BEFORE {event} ON sessions "
            "BEGIN SELECT RAISE(ABORT, 'injected outage'); END",
        )
    try:
        yield
    finally:
        for event in ("INSERT", "UPDATE"):
            _external(db, f"DROP TRIGGER outage_{event}")


def _race(db: MeshDB, command: Callable[[], Any], other_change: str) -> Any:
    """Run ``command`` so that it waits for the write lock while ``other_change`` commits."""
    other = sqlite3.connect(str(db._path), isolation_level=None)
    results: list[Any] = []
    try:
        other.execute("BEGIN IMMEDIATE")
        thread = threading.Thread(target=lambda: results.append(command()))
        thread.start()
        deadline = time.monotonic() + 5
        while not db._write_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.002)
        assert db._write_lock.locked()
        other.execute(other_change)
        other.execute("COMMIT")
        thread.join(10)
    finally:
        other.close()
    assert len(results) == 1
    return results[0]


# --------------------------------------------------------------------------- #
# Field ownership
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", COMMANDS)
def test_metadata_command_does_not_undo_a_concurrent_change(
    db: MeshDB, files: Path, service: SessionService, name: str
) -> None:
    sid = _create(service).session_id

    result = _race(
        db,
        lambda: COMMANDS[name](service, sid),
        "UPDATE sessions SET status='closed', last_task_id='t-new', driver_status='lost', "
        "backend_session_id='native-new', last_result_summary='newer'",
    )

    assert result.ok
    column, value = OWNED[name]
    for stored in (_row(db, sid), _json(files, sid)):
        assert stored[column] == value
        assert stored["status"] == "closed"
        assert stored["last_task_id"] == "t-new"
        assert stored["driver_status"] == "lost"
        assert stored["backend_session_id"] == "native-new"
        assert stored["last_result_summary"] == "newer"


def test_metadata_commands_do_not_undo_each_other(db: MeshDB, service: SessionService) -> None:
    sid = _create(service).session_id
    _race(
        db,
        lambda: service.set_keep(sid, keep_pinned=True, keep_note="why"),
        "UPDATE sessions SET model='opus', effort='high'",
    )
    row = _row(db, sid)
    assert (row["model"], row["effort"], row["keep_note"]) == ("opus", "high", "why")


def test_stale_turn_save_keeps_newer_metadata(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    for command in COMMANDS.values():
        assert command(service, sid).ok

    turn.status = SessionStatus.AWAITING_INPUT
    turn.last_result_summary = "done"
    turn.task_history.append({"task_id": "t1"})
    store.save(turn)

    for stored in (_row(db, sid), _json(files, sid)):
        assert (stored["model"], stored["effort"]) == ("opus", "high")
        assert (bool(stored["keep_pinned"]), stored["keep_note"]) == (True, "why")
        assert (stored["status"], stored["last_result_summary"]) == ("awaiting_input", "done")
    assert store.get(sid).task_history == [{"task_id": "t1"}]


def test_stale_turn_save_does_not_reopen_a_closed_session(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    assert service.close_session(sid).ok

    turn.status = SessionStatus.AWAITING_INPUT
    turn.last_result_summary = "late"
    store.save(turn)
    store.save(turn)  # a second save of the same object must not succeed either

    row = _row(db, sid)
    assert (row["status"], row["last_result_summary"]) == ("closed", "late")


def test_turn_save_racing_a_close_does_not_reopen_the_session(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    turn.status = SessionStatus.AWAITING_INPUT
    _race(db, lambda: store.save(turn), "UPDATE sessions SET status='closed'")
    assert _row(db, sid)["status"] == "closed"


def test_turns_recorded_by_two_writers_both_stay(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    first, second = store.get(sid), store.get(sid)
    first.task_history.append({"task_id": "t1"})
    second.task_history.append({"task_id": "t2"})
    store.save(first)
    store.save(second)
    assert [t["task_id"] for t in store.get(sid).task_history] == ["t1", "t2"]


@pytest.mark.parametrize("name", ["busy", "idle", "cancelled"])
def test_status_command_does_not_undo_a_concurrent_close(
    db: MeshDB, service: SessionService, name: str
) -> None:
    sid = _create(service).session_id
    result = _race(
        db,
        lambda: STATUS_COMMANDS[name](service, sid),
        "UPDATE sessions SET status='closed'",
    )
    assert not result.ok
    assert _row(db, sid)["status"] == "closed"


def test_close_keeps_a_native_id_that_arrived_meanwhile(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    result = _race(
        db,
        lambda: service.close_session(sid),
        "UPDATE sessions SET backend_session_id='native-new'",
    )
    assert result.ok
    stored = store.get(sid)
    assert stored.status == SessionStatus.CLOSED
    assert stored.backend_session_id == ""
    assert stored.previous_backend_session_ids == ["native-new"]


def test_create_stores_every_field_fixed_at_creation(db: MeshDB, service: SessionService) -> None:
    sid = _create(service, role_boot="worker", continued_from="old", model="opus").session_id
    row = _row(db, sid)
    assert (row["role_boot"], row["continued_from"], row["model"]) == ("worker", "old", "opus")


def test_save_leaves_case_affiliation_alone(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    turn.current_case_id, turn.case_role = "stale", "manager"
    assert store.save(turn).kept == []
    row = _row(db, sid)
    assert (row["current_case_id"], row["case_role"]) == (None, None)


# --------------------------------------------------------------------------- #
# Failed writes
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", [*COMMANDS, *STATUS_COMMANDS])
def test_command_that_did_not_reach_the_database_is_refused(
    db: MeshDB, files: Path, service: SessionService, name: str
) -> None:
    sid = _create(service).session_id
    row, copy = _row(db, sid), _json(files, sid)

    with _refused_writes(db):
        result = {**COMMANDS, **STATUS_COMMANDS}[name](service, sid)

    assert (result.ok, result.reason) == (False, "session_store_unavailable")
    assert (_row(db, sid), _json(files, sid)) == (row, copy)
    assert _pending(files) == []  # a refused command must not take effect later
    assert {**COMMANDS, **STATUS_COMMANDS}[name](service, sid).ok


def test_refused_restore_leaves_the_session_closed(db: MeshDB, service: SessionService) -> None:
    sid = _create(service).session_id
    assert service.close_session(sid).ok
    with _refused_writes(db):
        assert service.restore_session(sid).reason == "session_store_unavailable"
    assert _row(db, sid)["status"] == "closed"
    assert service.restore_session(sid).ok


def test_failed_create_leaves_no_session(db: MeshDB, files: Path, service: SessionService) -> None:
    with _refused_writes(db):
        result = service.create_session(backend="claude", repo_path="/repo", bind_chat=False)
    assert (result.ok, result.reason) == (False, "session_store_unavailable")
    assert list(files.glob("*.json")) == []


def test_command_gives_up_after_the_write_deadline(db: MeshDB, service: SessionService) -> None:
    sid = _create(service).session_id
    other = sqlite3.connect(str(db._path), isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        result = service.set_keep(sid, keep_pinned=True)
        elapsed = time.monotonic() - started
    finally:
        other.close()
    assert result.reason == "session_store_unavailable"
    assert elapsed < 10


def _finish_turn(store: SessionStore, session_id: str) -> Any:
    turn = store.get(session_id)
    turn.status = SessionStatus.AWAITING_INPUT
    turn.last_result_summary = "done"
    turn.task_history.append({"task_id": "t1"})
    return store.save(turn)


def test_turn_save_during_an_outage_stays_visible_and_survives_a_restart(
    db: MeshDB,
    files: Path,
    store: SessionStore,
    service: SessionService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _create(service).session_id
    service.mark_busy(sid)

    with _refused_writes(db):
        outcome = _finish_turn(store, sid)
        assert outcome.state == "pending"
        assert _row(db, sid)["status"] == "busy"
        for seen in (
            store.get(sid),
            SessionStore().get(sid),
            store.list_all()[0],
            store.list_summaries()[0],
        ):
            assert (seen.status, seen.last_result_summary) == (
                SessionStatus.AWAITING_INPUT,
                "done",
            )

    # A new process: nothing in memory, only the files and the database.
    db.close()
    reopened = MeshDB(str(db._path))
    monkeypatch.setattr(db_mod, "get_db", lambda: reopened)
    restarted = SessionStore()
    assert restarted.get(sid).status == SessionStatus.AWAITING_INPUT
    assert restarted.reconcile_pending() == 1

    row = _row(reopened, sid)
    assert (row["status"], row["last_result_summary"]) == ("awaiting_input", "done")
    assert json.loads(row["task_history"]) == [{"task_id": "t1"}]
    assert _json(files, sid)["status"] == "awaiting_input"
    assert _pending(files) == [] and restarted.reconcile_pending() == 0


def test_reconciling_keeps_what_changed_after_the_outage(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    with _refused_writes(db):
        _finish_turn(store, sid)
    _external(db, "UPDATE sessions SET status='closed', model='opus'")

    assert store.reconcile_pending() == 1

    row = _row(db, sid)
    assert (row["status"], row["model"]) == ("closed", "opus")
    assert row["last_result_summary"] == "done"


def test_next_write_stores_the_pending_change(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    with _refused_writes(db):
        _finish_turn(store, sid)
        turn = store.get(sid)
        turn.task_history.append({"task_id": "t2"})
        assert store.save(turn).state == "pending"

    assert service.set_keep(sid, keep_pinned=True).ok

    row = _row(db, sid)
    assert (row["status"], row["keep_pinned"]) == ("awaiting_input", 1)
    assert [t["task_id"] for t in json.loads(row["task_history"])] == ["t1", "t2"]
    assert _pending(files) == []


def test_change_added_while_reconciling_is_not_dropped(
    db: MeshDB, store: SessionStore, service: SessionService, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _create(service).session_id
    with _refused_writes(db):
        _finish_turn(store, sid)
    commit = db.write_session

    def commit_then_change(session_id: str, change: Any) -> bool:
        written = commit(session_id, change)
        monkeypatch.setattr(db, "write_session", commit)
        with _refused_writes(db):
            turn = store.get(sid)
            turn.last_result_summary = "later"
            assert store.save(turn).state == "pending"
        return written

    monkeypatch.setattr(db, "write_session", commit_then_change)
    store.reconcile_pending()
    assert _row(db, sid)["last_result_summary"] == "done"
    store.reconcile_pending()
    assert _row(db, sid)["last_result_summary"] == "later"


def test_reconcile_stops_at_the_first_failure(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sids = [_create(service).session_id for _ in range(3)]
    with _refused_writes(db):
        for sid in sids:
            _finish_turn(store, sid)
        attempts: list[str] = []
        commit = db.write_session
        db.write_session = lambda sid, change: (attempts.append(sid), commit(sid, change))[1]
        assert store.reconcile_pending() == 0
        assert len(attempts) == 1
        assert len(_pending(files)) == 3
        db.write_session = commit
    assert store.reconcile_pending() == 3


def test_turn_save_that_cannot_be_kept_anywhere_says_so(
    db: MeshDB, store: SessionStore, service: SessionService, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _create(service).session_id
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "src.core.observability.emit_event", lambda name, **f: events.append((name, f))
    )

    def disk_full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no space left on device")

    turn = store.get(sid)
    turn.last_result_summary = "done"
    with _refused_writes(db):
        monkeypatch.setattr(store_mod, "_write_file", disk_full)
        assert store.save(turn).state == "failed"
        monkeypatch.undo()
    assert events[-1][0] == "session_save_degraded"
    assert events[-1][1]["state"] == "failed"


def test_failed_json_copy_does_not_fail_a_stored_command(
    db: MeshDB, store: SessionStore, service: SessionService, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _create(service).session_id

    def disk_full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(store_mod, "_write_file", disk_full)
    assert service.set_keep(sid, keep_pinned=True).ok
    assert _row(db, sid)["keep_pinned"] == 1


def test_database_that_cannot_be_opened_is_not_file_only_mode(
    files: Path,
    store: SessionStore,
    service: SessionService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config import config

    sid = _create(service).session_id
    working = config.mesh.db_path
    db_mod._db_instance.close()
    db_mod._db_instance = None
    (tmp_path / "not-a-directory").write_text("")
    config.mesh.db_path = str(tmp_path / "not-a-directory" / "mesh.db")

    assert service.set_keep(sid, keep_pinned=True).reason == "session_store_unavailable"
    with pytest.raises(BackingStoreError):
        store.get(sid, strict=True)
    assert _finish_turn(store, sid).state == "pending"

    config.mesh.db_path = working
    assert store.reconcile_pending() == 1
    assert _row(db_mod.get_db(), sid)["status"] == "awaiting_input"


def test_keep_route_answers_503_when_the_save_failed(
    db: MeshDB, store: SessionStore, service: SessionService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "test-control-token")
    monkeypatch.setattr(control_api, "_db", lambda: db)
    orch = types.SimpleNamespace(session_service=service, session_store=store)
    client = TestClient(control_api.build_control_api(orch), raise_server_exceptions=False)
    sid = _create(service).session_id
    with _refused_writes(db):
        response = client.post(
            f"/api/sessions/{sid}/keep", headers=AUTH, json={"keep_pinned": True}
        )
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "session_store_unavailable"


# --------------------------------------------------------------------------- #
# File-only mode and JSON recovery
# --------------------------------------------------------------------------- #


def test_file_only_mode_follows_the_same_ownership(
    file_only: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service, model="opus").session_id
    turn = store.get(sid)
    assert service.set_keep(sid, keep_pinned=True, keep_note="why").ok
    assert service.close_session(sid).ok

    turn.status = SessionStatus.AWAITING_INPUT
    turn.task_history.append({"task_id": "t1"})
    outcome = store.save(turn)

    assert (outcome.state, outcome.kept) == ("saved", ["status"])
    stored = SessionStore().get(sid, strict=True)
    assert (stored.status, stored.keep_note, stored.model) == (SessionStatus.CLOSED, "why", "opus")
    assert stored.task_history == [{"task_id": "t1"}]
    stored.task_history.append({"task_id": "t2"})  # a list read from the file, not a new one
    store.save(stored)
    assert [t["task_id"] for t in store.get(sid).task_history] == ["t1", "t2"]
    assert _pending(file_only) == [] and store.reconcile_pending() == 0


def test_file_only_command_that_cannot_write_is_refused(
    file_only: Path, store: SessionStore, service: SessionService, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _create(service).session_id

    def disk_full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(store_mod, "_write_file", disk_full)
    assert service.set_keep(sid, keep_pinned=True).reason == "session_store_unavailable"
    assert store.get(sid).keep_pinned is False


def test_json_copy_answers_when_the_database_cannot_be_read(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    assert service.set_keep(sid, keep_pinned=True, keep_note="why").ok
    _external(db, "ALTER TABLE sessions RENAME TO sessions_away")
    assert store.get(sid).keep_note == "why"
    assert [s.session_id for s in store.list_all()] == [sid]
    assert store.read_summaries().source == "json"


def test_session_known_only_to_its_json_file_is_stored_again(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    _external(db, "DELETE FROM sessions")
    assert service.set_keep(sid, keep_pinned=True, keep_note="why").ok
    assert _row(db, sid)["keep_note"] == "why"
    assert _row(db, sid)["repo_path"] == "/repo"


# --------------------------------------------------------------------------- #
# Failed reads are not missing sessions
# --------------------------------------------------------------------------- #


@pytest.fixture
def orch(store: SessionStore, service: SessionService, monkeypatch: pytest.MonkeyPatch) -> Any:
    async def notify_error(*_args: Any, **_kwargs: Any) -> None:
        return None

    orch = object.__new__(TaskOrchestrator)
    orch.session_store = store
    orch.session_service = service
    orch.active_tasks = {}
    orch._backends = {}
    orch.notifier = types.SimpleNamespace(notify_error=notify_error)
    monkeypatch.setattr(orch, "_emit_event", lambda *a, **k: None)
    return orch


def _unreadable_manager(
    db: MeshDB, files: Path, service: SessionService, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    """A Case with a live Manager whose row cannot be read and has no JSON copy."""
    sid = _create(service).session_id
    case_id = db.open_case("obj", sid, role="manager")
    (files / f"{sid}.json").unlink()

    def unreadable(_session_id: str) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "get_session", unreadable)
    return sid, case_id


def test_strict_read_separates_a_failed_read_from_a_missing_session(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    assert store.get("nobody", strict=True) is None
    _external(db, "ALTER TABLE sessions RENAME TO sessions_away")
    assert store.get(sid).session_id == sid
    with pytest.raises(BackingStoreError):
        store.get(sid, strict=True)


def test_sweep_does_not_take_an_unreadable_manager_for_missing(
    db: MeshDB,
    files: Path,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sid, case_id = _unreadable_manager(db, files, service, monkeypatch)

    result = asyncio.run(orch.sweep_orphaned_cases())

    assert db.get_flow_run(case_id)["status"] is None
    assert (result["ok"], result["reason"]) == (False, "db_unavailable")
    assert result["stopped_at"] == case_id and result["candidates"] == []


def test_interrupt_as_unavailable_does_not_trust_a_failed_read(
    db: MeshDB,
    files: Path,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sid, case_id = _unreadable_manager(db, files, service, monkeypatch)
    result = asyncio.run(orch.interrupt_case(case_id, reason="manager_session_unavailable"))
    assert (result["ok"], result["reason"]) == (False, "db_unavailable")
    assert db.get_flow_run(case_id)["status"] is None


def test_resume_does_not_replace_an_unreadable_manager(
    db: MeshDB,
    files: Path,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, case_id = _unreadable_manager(db, files, service, monkeypatch)
    result = asyncio.run(orch.resume_case(case_id, actor="operator"))
    assert (result["ok"], result["reason"]) == (False, "db_unavailable")
    with pytest.raises(BackingStoreError):
        orch._recommended_resume_mode(sid)


def test_heartbeat_is_not_stopped_by_a_failed_read(
    db: MeshDB,
    files: Path,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, _case_id = _unreadable_manager(db, files, service, monkeypatch)
    ok, reason, _ = orch._cache_heartbeat_session_eligible(db, {"id": "hb", "session_id": sid})
    # "session_missing" stops the heartbeat for good.
    assert (ok, reason) == (False, "session_unreadable")


def test_startup_stores_pending_changes_before_it_judges_busy_sessions(
    db: MeshDB,
    store: SessionStore,
    service: SessionService,
    orch: Any,
) -> None:
    sid = _create(service).session_id
    service.mark_busy(sid)
    with _refused_writes(db):
        _finish_turn(store, sid)

    asyncio.run(orch._recover_stale_busy_sessions())

    row = _row(db, sid)
    assert (row["status"], row["last_result_summary"]) == ("awaiting_input", "done")


def _upload_route(orch: Any, session: Session, instruction: str) -> dict[str, Any]:
    return asyncio.run(
        control_api._store_session_upload(
            orch, session, "note.txt", BytesIO(b"hello"), instruction=instruction
        )
    )


@pytest.fixture
def upload(
    db: MeshDB, store: SessionStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> types.SimpleNamespace:
    """An unenrolled session, and an orchestrator that records what it was sent."""
    service = SessionService(store, repo_path_validator=lambda _path: None)
    session = service.create_session(
        backend="claude", repo_path=str(tmp_path / "repo"), bind_chat=False
    ).session
    (tmp_path / "repo").mkdir()
    submitted: list[str] = []

    async def submit_instruction(**kwargs: Any) -> str:
        submitted.append(kwargs["description"])
        if "refuse" in kwargs["description"]:
            raise RuntimeError("queue is full")
        return "task-1"

    async def unenrolled(_session_id: str) -> bool:
        return False

    monkeypatch.setattr(control_api, "_session_turn_queue_enrolled", unenrolled)
    monkeypatch.setattr(control_api, "_upload_staging_root", lambda: tmp_path / "staging")
    return types.SimpleNamespace(
        session=session,
        submitted=submitted,
        orch=types.SimpleNamespace(session_service=service, submit_instruction=submit_instruction),
        staging=tmp_path / "staging",
    )


@pytest.mark.parametrize("remote", [None, "worker-b"], ids=["local", "staged"])
@pytest.mark.parametrize("instruction", ["go", "refuse"])
def test_unenrolled_upload_saves_off_the_event_loop(
    db: MeshDB,
    upload: types.SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    remote: str | None,
    instruction: str,
) -> None:
    monkeypatch.setattr("src.control.node_inspector.session_node", lambda _session: remote)
    threads: list[threading.Thread] = []
    begin = db._conn

    def record() -> sqlite3.Connection:
        threads.append(threading.current_thread())
        return begin()

    monkeypatch.setattr(db, "_conn", record)
    if instruction == "refuse":
        with pytest.raises(HTTPException) as refused:
            _upload_route(upload.orch, upload.session, instruction)
        assert refused.value.status_code == 500
    else:
        assert _upload_route(upload.orch, upload.session, instruction)["task_id"] == "task-1"

    assert threads and threading.main_thread() not in threads
    row = _row(db, upload.session.session_id)
    expected = ("idle", "") if instruction == "refuse" else ("busy", "task-1")
    assert (row["status"], row["last_task_id"]) == expected


@pytest.mark.parametrize("remote", [None, "worker-b"], ids=["local", "staged"])
def test_upload_submits_nothing_when_the_session_cannot_be_marked_busy(
    db: MeshDB,
    upload: types.SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    remote: str | None,
) -> None:
    monkeypatch.setattr("src.control.node_inspector.session_node", lambda _session: remote)
    with _refused_writes(db), pytest.raises(HTTPException) as refused:
        _upload_route(upload.orch, upload.session, "go")
    assert refused.value.status_code == 503
    assert refused.value.detail["reason"] == "session_store_unavailable"
    assert upload.submitted == []
    assert not any(upload.staging.glob("*/*"))


def test_instruction_to_an_unreadable_session_is_503_not_404(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    orch = types.SimpleNamespace(session_service=service)
    assert control_api._session_for_turn(orch, "nobody") is None
    (files / f"{sid}.json").unlink()
    _external(db, "ALTER TABLE sessions RENAME TO sessions_away")
    with pytest.raises(HTTPException) as unreadable:
        control_api._session_for_turn(orch, sid)
    assert unreadable.value.status_code == 503


def test_periodic_reconciler_stores_pending_changes(
    db: MeshDB,
    store: SessionStore,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _create(service).session_id
    with _refused_writes(db):
        _finish_turn(store, sid)

    async def last_step() -> int:
        orch.running = False
        return 0

    orch.running = True
    monkeypatch.setattr(orch, "_reap_idle_warm_workers_once", last_step)
    asyncio.run(orch._stale_busy_reconciliation_loop(0))

    assert _row(db, sid)["status"] == "awaiting_input"
