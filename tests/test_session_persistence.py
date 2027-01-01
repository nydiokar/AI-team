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
from src.services import capacity_allocation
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


def _pending_turns(db: MeshDB, store: SessionStore, service: SessionService, n: int) -> list[str]:
    """Sessions with a finished turn that the database refused, in reconcile order."""
    sids = sorted(_create(service).session_id for _ in range(n))
    with _refused_writes(db):
        for sid in sids:
            _finish_turn(store, sid)
    return sids


def test_reconcile_stops_at_an_outage(
    db: MeshDB,
    files: Path,
    store: SessionStore,
    service: SessionService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pending_turns(db, store, service, 3)
    attempts: list[str] = []

    def outage(session_id: str, _change: Any) -> bool:
        attempts.append(session_id)
        raise BackingStoreError("database is locked") from sqlite3.OperationalError("locked")

    commit = db.write_session
    monkeypatch.setattr(db, "write_session", outage)
    assert store.reconcile_pending() == 0
    assert len(attempts) == 1
    assert len(_pending(files)) == 3
    monkeypatch.setattr(db, "write_session", commit)
    assert store.reconcile_pending(limit=2) == 2
    assert store.reconcile_pending() == 1


# What the row went through while a change waited: back to the value the change was based
# on, by the writers that own these columns.
REWRITES: dict[str, tuple[str, str, Callable[[MeshDB, str], Any]]] = {
    "driver": (
        "driver_status",
        "lost",
        lambda db, sid: db.update_session_fields(sid, last_task_id="t2"),
    ),
    "status": (
        "status",
        "awaiting_input",
        lambda db, sid: db.project_turn_session(
            sid,
            "t1",
            entry={"task_id": "t1"},
            summary="",
            files_modified=[],
            session_status="error",
        ),
    ),
    "files": (
        "last_files_modified",
        '["old.py"]',
        lambda db, sid: db.project_turn_session(
            sid, "t1", entry={"task_id": "t1"}, summary="", files_modified=[]
        ),
    ),
}


@pytest.mark.parametrize("shown_by", ["reconcile", "command", "save"])
@pytest.mark.parametrize("name", REWRITES)
def test_pending_state_does_not_replace_a_newer_one(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService, name: str, shown_by: str
) -> None:
    column, old, rewrite = REWRITES[name]
    sid = _create(service).session_id
    _external(
        db,
        "UPDATE sessions SET status='error', driver_status='live', driver_type='sdk', "
        "last_task_id='t1'",
    )
    before = _row(db, sid)[column]
    turn = store.get(sid)
    turn.status = SessionStatus.AWAITING_INPUT
    turn.driver_status = "lost"
    turn.last_files_modified = ["old.py"]
    turn.last_user_message = "hello"
    with _refused_writes(db):
        assert store.save(turn, touch=False).state == "pending"
    assert store.get(sid).last_files_modified == ["old.py"]

    rewrite(db, sid)

    assert _row(db, sid)[column] == before != old
    seen = store_mod.session_columns(store.get(sid))
    assert seen[column] == before
    if shown_by == "reconcile":
        assert store.reconcile_pending() == 1
    elif shown_by == "command":
        assert service.set_keep(sid, keep_pinned=True).ok
    else:
        assert store.save(store.get(sid)).state == "saved"
    row = _row(db, sid)
    assert row[column] == before
    assert row["last_user_message"] == "hello"  # nobody else writes it: not lost
    assert _pending(files) == []


def test_pending_state_based_on_a_newer_row_replaces_the_old_one(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    """The first change lost to a newer row. A second one, made by a writer that saw that
    row, is the newest state and must not be tied to the first one's base."""
    sid = _create(service).session_id
    first = store.get(sid)
    first.status = SessionStatus.BUSY
    with _refused_writes(db):
        store.save(first)
    db.update_session_fields(sid, last_task_id="t1")
    db.project_turn_session(
        sid, "t1", entry={"task_id": "t1"}, summary="", files_modified=[], session_status="error"
    )
    second = store.get(sid)
    assert second.status == SessionStatus.ERROR
    second.status = SessionStatus.AWAITING_INPUT
    with _refused_writes(db):
        store.save(second)
        assert store.get(sid).status == SessionStatus.AWAITING_INPUT
    assert store.reconcile_pending() == 1
    assert _row(db, sid)["status"] == "awaiting_input"


@pytest.mark.parametrize("last", [SessionStatus.AWAITING_INPUT, SessionStatus.BUSY])
def test_pending_state_counts_from_its_last_change(
    db: MeshDB, store: SessionStore, service: SessionService, last: SessionStatus
) -> None:
    """The row is written between two refused saves, but not its status. The second save
    is the newest word on it, whether it changes the pending value or repeats it."""
    sid = _create(service).session_id
    first, second = store.get(sid), store.get(sid)
    first.status = SessionStatus.BUSY
    with _refused_writes(db):
        store.save(first)
    db.update_session_fields(sid, last_task_id="t1")
    second.status = last
    if last != SessionStatus.BUSY:
        second = first  # the same turn goes on
        second.status = last
    with _refused_writes(db):
        store.save(second)
    store.reconcile_pending()
    assert _row(db, sid)["status"] == last.value


def test_command_that_waited_for_the_database_includes_a_save_refused_meanwhile(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    write = db.write_session

    def refuse_a_save_first(session_id: str, change: Any) -> bool:
        db.write_session = write
        with _refused_writes(db):
            _finish_turn(store, sid)
        return write(session_id, change)

    db.write_session = refuse_a_save_first
    assert service.set_keep(sid, keep_pinned=True).ok
    row = _row(db, sid)
    assert (row["status"], row["keep_pinned"]) == ("awaiting_input", 1)
    assert _pending(files) == []


def test_save_stores_and_settles_the_pending_change(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    stale = store.get(sid)
    with _refused_writes(db):
        _finish_turn(store, sid)

    stale.last_user_message = "next"
    outcome = store.save(stale)

    row = _row(db, sid)
    assert (outcome.state, outcome.kept) == ("saved", [])
    assert (row["status"], row["last_result_summary"]) == ("awaiting_input", "done")
    assert row["last_user_message"] == "next"
    assert _pending(files) == []


CORRUPT = {
    "empty": "",
    "cut_off": '{"status": {"value": "bu',
    "list": "[]",
    "null": "null",
    "empty_record": "{}",
    "not_a_change": '{"status": 1}',
    "unknown_status": '{"status": {"value": "weird", "at": "2026"}}',
    "unknown_column": '{"nope": {"value": "x", "at": "2026"}}',
    "fixed_column": '{"created_at": {"value": "x", "at": "2026"}}',
    "missing_value": '{"last_summary": {"value": null, "at": "2026"}}',
    "bad_history": '{"task_history": {"value": "not json", "base": "[]", "at": "2026"}}',
    "bad_history_base": '{"task_history": {"value": "[1]", "base": "not json", "at": "2026"}}',
}


@pytest.mark.parametrize("body", CORRUPT.values(), ids=CORRUPT)
def test_corrupt_pending_record_is_set_aside_once(
    db: MeshDB,
    files: Path,
    store: SessionStore,
    service: SessionService,
    caplog: pytest.LogCaptureFixture,
    body: str,
) -> None:
    good = _pending_turns(db, store, service, 1)[0]
    sid = _create(service).session_id
    (files / "pending" / f"{sid}.json").write_text(body, encoding="utf-8")

    assert store.get(sid, strict=True).status == SessionStatus.IDLE
    assert len(store.list_all()) == 2
    assert service.set_keep(sid, keep_pinned=True).ok
    assert store.reconcile_pending() == 1
    assert store.reconcile_pending() == 0

    assert _row(db, good)["status"] == "awaiting_input"
    assert _pending(files) == []
    (aside,) = (files / "pending" / "unreadable").iterdir()
    assert aside.name.startswith(sid) and aside.read_text(encoding="utf-8") == body
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and str(aside) in errors[0]


def test_second_corrupt_record_does_not_replace_the_first(
    files: Path, store: SessionStore, service: SessionService, db: MeshDB
) -> None:
    sid = _create(service).session_id
    (files / "pending").mkdir()
    for body in ("one", "two"):
        (files / "pending" / f"{sid}.json").write_text(body, encoding="utf-8")
        store.reconcile_pending()
    kept = {p.read_text(encoding="utf-8") for p in (files / "pending" / "unreadable").iterdir()}
    assert kept == {"one", "two"}


def test_record_repaired_while_it_was_judged_is_not_set_aside(
    db: MeshDB,
    files: Path,
    store: SessionStore,
    service: SessionService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _pending_turns(db, store, service, 1)[0]
    path = files / "pending" / f"{sid}.json"
    good = path.read_bytes()
    path.write_text("{", encoding="utf-8")
    parse = store_mod._parse_pending

    def replaced_meanwhile(body: bytes) -> Any:
        path.write_bytes(good)
        return parse(body)

    monkeypatch.setattr(store_mod, "_parse_pending", replaced_meanwhile)
    assert store.get(sid).status == SessionStatus.AWAITING_INPUT
    assert path.read_bytes() == good and not (files / "pending" / "unreadable").exists()


def _spoil(db: MeshDB, files: Path, sid: str, how: str) -> None:
    """Make the pending change of ``sid`` impossible to store."""
    if how == "corrupt":
        (files / "pending" / f"{sid}.json").write_text("{", encoding="utf-8")
    elif how == "unreadable_file":
        (files / "pending" / f"{sid}.json").unlink()
        (files / "pending" / f"{sid}.json").mkdir()
    elif how == "bad_json_copy":
        _external(db, f"DELETE FROM sessions WHERE session_id='{sid}'")
        copied = _json(files, sid) | {"status": "from_the_future"}
        (files / f"{sid}.json").write_text(json.dumps(copied), encoding="utf-8")
    elif how == "bad_row":
        _external(
            db, f"UPDATE sessions SET status='weird', task_history='{{' WHERE session_id='{sid}'"
        )
    else:
        _external(
            db,
            f"CREATE TRIGGER refuse_{sid} BEFORE UPDATE ON sessions WHEN NEW.session_id='{sid}' "
            "BEGIN SELECT RAISE(ABORT, 'this row only'); END",
        )


@pytest.mark.parametrize(
    "how", ["corrupt", "unreadable_file", "bad_json_copy", "bad_row", "refused_row"]
)
def test_bad_records_do_not_hold_back_the_others(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService, how: str
) -> None:
    *bad, good = _pending_turns(db, store, service, 4)
    for sid in bad:
        _spoil(db, files, sid, how)
    # More bad ones than one pass may store.
    assert store.reconcile_pending(limit=2) == 1
    assert _row(db, good)["status"] == "awaiting_input"
    if how != "corrupt":
        assert sorted(_pending(files)) == sorted(f"{sid}.json" for sid in bad)


def test_unreadable_pending_file_is_neither_overwritten_nor_trusted(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _pending_turns(db, store, service, 1)[0]
    turn = store.get(sid)
    _spoil(db, files, sid, "unreadable_file")
    assert store.get(sid).status == SessionStatus.IDLE
    with pytest.raises(BackingStoreError):
        store.get(sid, strict=True)
    turn.last_summary = "x"
    with _refused_writes(db):
        assert store.save(turn).state == "failed"
    assert (files / "pending" / f"{sid}.json").is_dir()


def test_change_to_an_unreadable_row_is_kept(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    turn.task_history.append({"task_id": "t1"})
    _external(db, "UPDATE sessions SET status='weird', task_history='{'")
    assert store.save(turn).state == "pending"
    _external(db, "UPDATE sessions SET status='idle', task_history='[]'")
    assert store.reconcile_pending() == 1
    assert json.loads(_row(db, sid)["task_history"]) == [{"task_id": "t1"}]


def test_deleted_session_leaves_no_pending_change(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _pending_turns(db, store, service, 1)[0]
    store.delete(sid)
    assert _pending(files) == []


def test_pending_change_shows_when_only_the_json_copy_can_be_read(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _pending_turns(db, store, service, 1)[0]
    _external(db, "ALTER TABLE sessions RENAME TO sessions_away")
    assert store.get(sid).status == SessionStatus.AWAITING_INPUT


# --------------------------------------------------------------------------- #
# Merging
# --------------------------------------------------------------------------- #


def test_history_merge_adds_only_what_the_writer_appended(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    turn.task_history = [{"task_id": f"old-{i}"} for i in range(20)]
    store.save(turn)
    turn = store.get(sid)
    turn.task_history.append({"task_id": "mine"})
    turn.task_history.append({"task_id": "both"})
    # Meanwhile: the oldest entry aged out, and one of the two was recorded already.
    others = [{"task_id": f"old-{i}"} for i in range(1, 20)] + [{"task_id": "both"}]
    _external(db, f"UPDATE sessions SET task_history='{json.dumps(others)}'")
    store.save(turn)

    ids = [entry["task_id"] for entry in json.loads(_row(db, sid)["task_history"])]
    assert ids == [f"old-{i}" for i in range(2, 20)] + ["both", "mine"]


def test_activity_time_never_goes_back(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    _external(db, "UPDATE sessions SET updated_at='2099-01-01T00:00:00+00:00'")
    turn.last_summary = "x"
    store.save(turn)
    row = _row(db, sid)
    assert (row["last_summary"], row["updated_at"]) == ("x", "2099-01-01T00:00:00+00:00")


def test_second_save_of_one_object_starts_from_the_first(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    turn.last_summary = "one"
    store.save(turn)
    service.mark_busy(sid)
    turn.last_summary = "two"
    assert store.save(turn).kept == []
    row = _row(db, sid)
    assert (row["last_summary"], row["status"]) == ("two", "busy")


def test_object_that_was_not_loaded_overwrites(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    created = _create(service)
    made = Session(
        session_id=created.session_id,
        backend="claude",
        repo_path="/repo",
        status=SessionStatus.BUSY,
        created_at="other",
        updated_at=created.updated_at,
        case_role="manager",
    )
    assert store.save(made).kept == []
    row = _row(db, created.session_id)
    assert (row["status"], row["created_at"]) == ("busy", created.created_at)
    # The database applies the same rule to any caller, not only to this store.
    db.write_session(created.session_id, lambda _row: {"created_at": "x", "case_role": "manager"})
    row = _row(db, created.session_id)
    assert (row["created_at"], row["case_role"]) == (created.created_at, None)


def test_status_kept_from_another_writer_is_not_announced(
    db: MeshDB, store: SessionStore, service: SessionService, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _create(service).session_id
    turn = store.get(sid)
    _external(db, "UPDATE sessions SET status='closed'")
    announced: list[Any] = []
    monkeypatch.setattr(store, "_emit_status_change", announced.append)
    turn.status = SessionStatus.BUSY
    assert "status" in store.save(turn).kept
    assert announced == []


def test_pin_does_not_count_as_activity_and_restore_needs_a_closed_session(
    db: MeshDB, service: SessionService
) -> None:
    sid = _create(service).session_id
    before = _row(db, sid)["updated_at"]
    assert service.set_keep(sid, keep_pinned=True).ok
    assert _row(db, sid)["updated_at"] == before
    service.mark_busy(sid)
    assert service.restore_session(sid).reason == "not_closed"
    assert _row(db, sid)["status"] == "busy"


@pytest.mark.parametrize("command", ["close", "cancelled"])
def test_ended_session_loses_its_sender_capability(
    db: MeshDB, service: SessionService, command: str
) -> None:
    sid, other = _create(service).session_id, _create(service).session_id
    for owner in (sid, other):
        _external(
            db,
            "INSERT INTO mesh_sender_capabilities (token_hash, sender_session_id, case_id, role, node_id, "
            f"incarnation_id, created_at, generation, issued_task_id, scope) VALUES ('{owner}', "
            f"'{owner}', 'c', 'worker', 'n', 'i', '2026', 1, 't', 'mesh')",
        )
    assert service.set_keep(sid, keep_pinned=True).ok
    assert STATUS_COMMANDS[command](service, sid).ok
    live = db._conn().execute(
        "SELECT sender_session_id FROM mesh_sender_capabilities WHERE revoked_at IS NULL"
    )
    assert [row[0] for row in live] == [other]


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
    orch._resumes_running = set()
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


def test_strict_read_refuses_an_unreadable_row(
    db: MeshDB, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    _external(db, "UPDATE sessions SET status='weird'")
    assert store.get(sid).status == SessionStatus.IDLE  # the JSON copy
    with pytest.raises(BackingStoreError):
        store.get(sid, strict=True)


def test_strict_read_refuses_an_unreadable_file(
    file_only: Path, store: SessionStore, service: SessionService
) -> None:
    sid = _create(service).session_id
    (file_only / f"{sid}.json").write_text("{", encoding="utf-8")
    assert store.get(sid) is None
    with pytest.raises(BackingStoreError):
        store.get(sid, strict=True)


def test_close_and_bind_do_not_take_an_unreadable_session_for_missing(
    db: MeshDB, files: Path, service: SessionService, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid, _case_id = _unreadable_manager(db, files, service, monkeypatch)
    assert service.close_session(sid).reason == "session_store_unavailable"
    assert service.bind_active(7, sid).reason == "session_store_unavailable"
    assert service.store.get_active(7) is None


def test_transient_pause_is_not_closed_over_an_unreadable_session(
    db: MeshDB,
    files: Path,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, case_id = _unreadable_manager(db, files, service, monkeypatch)
    db.append_flow_event(
        case_id,
        "flow.transient_paused",
        "system",
        payload={"paused_task_id": "t1", "session_id": sid, "attempt": 1},
    )
    with pytest.raises(BackingStoreError):
        asyncio.run(orch._handle_transient_paused_case(db, case_id))
    assert db.transient_pause(case_id) is not None


@pytest.mark.parametrize("site", ["enroll", "file_delivery", "producer_turn", "capacity"])
def test_admission_answers_unavailable_for_an_unreadable_session(
    db: MeshDB,
    files: Path,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
    site: str,
) -> None:
    """Not "no such session" and not "no carrier": both make the caller give up."""
    sid, _case_id = _unreadable_manager(db, files, service, monkeypatch)
    task = types.SimpleNamespace(id="t", prompt="", metadata={"session_id": sid})
    ledger = types.SimpleNamespace(
        capacity_requester=lambda _raw: sid, find_capacity=lambda *_: None
    )
    monkeypatch.setattr(orch, "_resolve_task_backend", lambda _task: "claude")
    calls: dict[str, Callable[[], Any]] = {
        "enroll": lambda: asyncio.run(orch.enroll_session_turn_queue(sid)),
        "file_delivery": lambda: asyncio.run(
            orch._deliver_staged_file_control(task, sid, types.SimpleNamespace(file_id="f"))
        ),
        "producer_turn": lambda: asyncio.run(
            orch._admit_managed_producer_turn(task, sid, {"turn_id": "wake"})
        ),
        "capacity": lambda: capacity_allocation.request(orch, ledger, "token", None),
    }
    with pytest.raises(BackingStoreError):
        calls[site]()


def test_repeated_protected_invocation_does_not_lose_an_unreadable_manager(
    db: MeshDB,
    files: Path,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, case_id = _unreadable_manager(db, files, service, monkeypatch)
    monkeypatch.setattr(
        db,
        "get_protected_case_invocation",
        lambda *_a, **_k: {"case_id": case_id, "manager_session_id": sid},
    )
    owner = dict.fromkeys(("actor_identity", "source_kind", "source_ref", "invocation_id"), "x")
    with pytest.raises(BackingStoreError):
        asyncio.run(orch.invoke_manager(objective="obj", repo_path="/repo", protected_owner=owner))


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


def test_startup_leaves_busy_sessions_alone_when_the_database_cannot_be_opened(
    file_only: Path,
    store: SessionStore,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = _create(service).session_id
    service.mark_busy(sid)
    monkeypatch.setattr(db_mod, "db_open_failed", lambda: True)
    asyncio.run(orch._recover_stale_busy_sessions())
    # A change made now would be refused and wait in ``pending``, so look there too.
    assert store.get(sid).status == SessionStatus.BUSY
    assert _pending(file_only) == []


@pytest.mark.parametrize("failure", ["bad_record", "reconcile"])
def test_startup_and_repair_survive_a_failed_reconcile(
    db: MeshDB,
    files: Path,
    store: SessionStore,
    service: SessionService,
    orch: Any,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    sid = _pending_turns(db, store, service, 1)[0]
    if failure == "bad_record":
        # Valid JSON, but the value is not one the store can merge.
        _external(db, "UPDATE sessions SET task_history='[1]'")
        body = {"task_history": {"value": "not json", "base": "[]", "at": "2026"}}
        (files / "pending" / f"{sid}.json").write_text(json.dumps(body), encoding="utf-8")
    else:

        def fail(_limit: int = 0) -> int:
            raise RuntimeError("reconcile failed")

        monkeypatch.setattr(store, "reconcile_pending", fail)
    judged: list[str] = []
    monkeypatch.setattr(
        orch, "_mark_local_claude_driver_sessions_lost_after_restart", judged.append
    )
    asyncio.run(orch._recover_stale_busy_sessions())
    assert len(judged) == 1

    async def repair() -> int:
        judged.append("repair")
        orch.running = False
        return 0

    async def nothing() -> int:
        return 0

    orch.running = True
    monkeypatch.setattr(orch, "_reconcile_stale_busy_sessions_once", repair)
    monkeypatch.setattr(orch, "_reap_idle_warm_workers_once", nothing)
    monkeypatch.setattr(orch, "_detect_node_restarts_once", nothing)
    asyncio.run(asyncio.wait_for(orch._stale_busy_reconciliation_loop(0), 10))
    assert judged[1:] == ["repair"]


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


# Values SQLite cannot hold ------------------------------------------------- #
@pytest.mark.parametrize(
    ("text", "stored"),
    [
        ("cut \ud83d", "cut \ufffd"),
        ("\ude00 tail", "\ufffd tail"),
        ("split \ud83d\ude00", "split \U0001f600"),
        ("whole \U0001f600 ä", "whole \U0001f600 ä"),
    ],
)
def test_text_with_half_an_emoji_is_stored(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService, text: str, stored: str
) -> None:
    """SQLite refused the row, the change stayed pending and every command after it failed."""
    sid = _create(service).session_id
    session = store.get(sid)
    session.last_result_summary = text
    assert store.save(session)
    assert _pending(files) == []
    assert _row(db, sid)["last_result_summary"] == stored
    assert service.set_keep(sid, keep_pinned=True).ok


@pytest.mark.parametrize("value", ["cut \ud83d", 2**63])
def test_pending_value_that_cannot_be_stored_does_not_block_commands(
    db: MeshDB, files: Path, store: SessionStore, service: SessionService, value: object
) -> None:
    """A record written before the text was cleaned, or damaged since."""
    sid = _create(service).session_id
    session = store.get(sid)
    session.last_result_summary = "text"
    session.cache_unhealthy_count = 3
    with _refused_writes(db):
        store.save(session)
    (name,) = _pending(files)
    path = files / "pending" / name
    record = json.loads(path.read_text(encoding="utf-8"))
    field = "last_result_summary" if isinstance(value, str) else "cache_unhealthy_count"
    record[field]["value"] = value
    path.write_text(json.dumps(record), encoding="utf-8")

    assert service.set_effort(sid, "high").ok
    store.reconcile_pending()
    assert _pending(files) == []
    assert _row(db, sid)["effort"] == "high"
    if isinstance(value, str):
        assert _row(db, sid)["last_result_summary"] == "cut \ufffd"
