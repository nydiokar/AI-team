"""#452 B4 — the Case operations keep the event loop running while another connection
holds the SQLite write lock, and the steps that now have an await between them still
refuse a Case that changed meanwhile.

Real orchestrator, real file-backed ``MeshDB``, no backend/CLI.
"""

import asyncio
import threading
import types

import pytest

from src.control import turn_admission as ta
from src.control import turn_queue as tq
from src.core.interfaces import SessionStatus as SS
from tests.test_agent_inbox_delivery import _add_session, _env, _rows
from tests.test_turn_queue_precutover_rework import _cases, _manager_orch, _open_sessions
from tests.test_turn_queue_producer1 import _managed_rows, _no_cli_spawn  # noqa: F401
from tests.test_wake_dispatcher_offloop import MAX_GAP_SEC, _run_under_write_lock


@pytest.fixture(autouse=True)
def _fresh_allowance(monkeypatch):
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())


class _Notifier:
    def __init__(self) -> None:
        self.errors: list[str] = []

    async def notify_error(self, message, **_kw):
        self.errors.append(message)


def _setup_case(tmp_path, monkeypatch, *, manager_status=SS.AWAITING_INPUT):
    db, o = _env(tmp_path, monkeypatch)
    o.notifier = _Notifier()
    _add_session(db, "mgr", status=manager_status)
    case_id = db.open_case("obj", "mgr", role="manager")
    db.create_flow_link(case_id, "task", "w1", "task", created_by="manager")
    return db, o, case_id


def _status(db, case_id):
    return db.get_flow_run(case_id)["status"]


def _events(db, case_id, event_type):
    return _rows(
        db,
        "SELECT * FROM flow_events WHERE flow_run_id = ? AND event_type = ?",
        case_id,
        event_type,
    )


def _block(db, case_id):
    db.block_interrupted_case(case_id, actor="operator", reason="earlier", cancelled_tasks=[])


def _before(monkeypatch, target, name, change):
    """Run ``change`` once, just before ``target.name`` is entered."""
    real = getattr(target, name)
    done: list[bool] = []

    def hooked(*args, **kwargs):
        if not done:
            done.append(True)
            change()
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, hooked)


# --- the loop keeps running --------------------------------------------------


def test_interrupt_keeps_the_loop_running(tmp_path, monkeypatch):
    db, o, case_id = _setup_case(tmp_path, monkeypatch)
    gap = _run_under_write_lock(db, lambda: o.interrupt_case(case_id))
    assert gap < MAX_GAP_SEC
    assert _status(db, case_id) == "blocked"


def test_set_case_state_keeps_the_loop_running(tmp_path, monkeypatch):
    db, o, case_id = _setup_case(tmp_path, monkeypatch)
    _block(db, case_id)
    gap = _run_under_write_lock(db, lambda: o.set_case_state(case_id, state="open"))
    assert gap < MAX_GAP_SEC
    assert _status(db, case_id) is None
    assert len(_events(db, case_id, "flow.unblocked")) == 1


def test_sweep_force_close_keeps_the_loop_running(tmp_path, monkeypatch):
    db, o, case_id = _setup_case(tmp_path, monkeypatch, manager_status=SS.CANCELLED)
    gap = _run_under_write_lock(db, o.sweep_orphaned_cases)
    assert gap < MAX_GAP_SEC
    assert _status(db, case_id) == "cancelled"


def test_invoke_keeps_the_loop_running(tmp_path, monkeypatch):
    db, o = _manager_orch(tmp_path, monkeypatch, machine="worker-a")
    results: list[dict] = []

    async def invoke():
        results.append(await o.invoke_manager("ship X", repo_path="/tmp/repo", node_id="worker-a"))

    gap = _run_under_write_lock(db, invoke)
    assert gap < MAX_GAP_SEC
    assert results[0]["ok"] is True
    assert len(_managed_rows(db)) == 1


# --- a Case that changed between two steps -----------------------------------


def test_close_during_set_case_state_stays_closed(tmp_path, monkeypatch):
    db, o, case_id = _setup_case(tmp_path, monkeypatch)
    _block(db, case_id)
    _before(monkeypatch, db, "_write", lambda: db.close_case(case_id))
    result = asyncio.run(o.set_case_state(case_id, state="open"))
    assert result == {"ok": False, "reason": "case_terminal", "status": "closed"}
    assert _status(db, case_id) == "closed"
    assert _events(db, case_id, "flow.unblocked") == []


def test_set_case_state_answers(tmp_path, monkeypatch):
    db, o, case_id = _setup_case(tmp_path, monkeypatch)

    def state(target, cid=case_id):
        return asyncio.run(o.set_case_state(cid, state=target))

    assert state("open") == {"ok": True, "changed": False, "status": "open"}
    assert state("open", "nope") == {"ok": False, "reason": "case_not_found"}
    assert state("paused")["reason"] == "invalid_state"
    db.close_case(case_id)
    assert state("open")["reason"] == "case_terminal"
    assert state("paused")["reason"] == "case_terminal"


def test_concurrent_interrupts_escalate_once(tmp_path, monkeypatch):
    db, o, case_id = _setup_case(tmp_path, monkeypatch)
    cancelled: list[str] = []

    async def cancel(task_id):
        await asyncio.sleep(0)
        first = task_id not in cancelled
        cancelled.append(task_id)
        return first

    monkeypatch.setattr(o, "_cancel_task_off_loop", cancel)

    async def both():
        return await asyncio.gather(o.interrupt_case(case_id), o.interrupt_case(case_id))

    first, second = asyncio.run(both())
    assert [first["already"], second["already"]] == [False, True]
    assert len(o.notifier.errors) == 1
    (event,) = _events(db, case_id, "flow.interrupted")
    assert '"cancelled_tasks": ["w1"]' in event["payload_json"]


def test_worker_dispatched_during_an_interrupt_is_cancelled(tmp_path, monkeypatch):
    db, o, case_id = _setup_case(tmp_path, monkeypatch)

    async def cancel(_task_id):
        return True

    monkeypatch.setattr(o, "_cancel_task_off_loop", cancel)
    _before(
        monkeypatch,
        db,
        "block_interrupted_case",
        lambda: db.create_flow_link(case_id, "task", "w2", "task", created_by="manager"),
    )
    result = asyncio.run(o.interrupt_case(case_id))
    assert result["cancelled_tasks"] == ["w1", "w2"]


def test_cancelled_interrupt_still_blocks_and_escalates(tmp_path, monkeypatch):
    db, o, case_id = _setup_case(tmp_path, monkeypatch)
    entered, release = threading.Event(), threading.Event()

    def hold():
        entered.set()
        release.wait(5)

    _before(monkeypatch, db, "block_interrupted_case", hold)

    async def run():
        task = asyncio.create_task(o.interrupt_case(case_id))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert _status(db, case_id) == "blocked"
    assert len(o.notifier.errors) == 1


@pytest.mark.parametrize("recovery", ["session_live_again", "respawned"])
def test_manager_that_recovers_during_the_sweep_keeps_its_case(tmp_path, monkeypatch, recovery):
    db, o, case_id = _setup_case(tmp_path, monkeypatch, manager_status=SS.CANCELLED)

    def recover():
        if recovery == "respawned":
            _add_session(db, "mgr-new")
            db.create_flow_link(case_id, "session", "mgr-new", "manager")
        else:
            with db._write() as conn:
                conn.execute("UPDATE sessions SET status='idle' WHERE session_id='mgr'")

    async def cancel(_task_id):
        return True

    monkeypatch.setattr(o, "_cancel_task_off_loop", cancel)
    _before(monkeypatch, db, "list_flow_links", recover)
    result = asyncio.run(o.sweep_orphaned_cases())
    assert result["cleaned"] == []
    assert [r["result"]["reason"] for r in result["refused"]] == ["manager_session_recovered"]
    assert result["refused"][0]["result"]["cancelled_tasks"] == ["w1"]
    assert _status(db, case_id) is None


# --- invoke: nothing half-made ------------------------------------------------


def _cancel_during_create(o):
    """Cancel the invoke while its session is being created."""
    entered, release = threading.Event(), threading.Event()
    real = o.session_service.create_session

    def create(**kw):
        entered.set()
        release.wait(5)
        return real(**kw)

    o.session_service.create_session = create

    async def run():
        task = asyncio.create_task(
            o.invoke_manager("ship X", repo_path="/tmp/repo", node_id="worker-a")
        )
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_cancelled_invoke_leaves_a_whole_manager(tmp_path, monkeypatch):
    db, o = _manager_orch(tmp_path, monkeypatch, machine="worker-a")
    _cancel_during_create(o)
    assert len(_cases(db)) == 1
    assert _open_sessions(db) == ["mgr-1"]
    assert [r["session_id"] for r in _managed_rows(db)] == ["mgr-1"]


def test_cancelled_invoke_still_cleans_up_a_refused_first_turn(tmp_path, monkeypatch):
    db, o = _manager_orch(tmp_path, monkeypatch, machine="worker-a")

    async def refused(**_kw):
        raise tq.CapacityError("fleet waiting cap reached", retry_after=5)

    o.submit_instruction = refused
    _cancel_during_create(o)
    assert [c["status"] for c in _cases(db)] == ["cancelled"]
    assert _open_sessions(db) == []


def test_protected_case_open_failure_closes_the_session(tmp_path, monkeypatch):
    db, o = _manager_orch(tmp_path, monkeypatch, machine="worker-a")

    def failed(*_a, **_kw):
        raise tq.OwnershipConflictError("no")

    monkeypatch.setattr(db, "open_protected_case", failed)
    result = asyncio.run(
        o.invoke_manager(
            "ship X",
            repo_path="/tmp/repo",
            node_id="worker-a",
            protected_owner={
                "actor_identity": "operator:web:1",
                "source_kind": "web",
                "source_ref": "k1",
                "invocation_id": "k1",
            },
        )
    )
    assert result == {"ok": False, "reason": "protected_case_open_failed"}
    assert _open_sessions(db) == []


# --- the two halves of cancel_task --------------------------------------------


def test_off_loop_cancel_sets_the_local_event_on_the_loop_thread(tmp_path, monkeypatch):
    _db, o = _env(tmp_path, monkeypatch)
    seen: list[threading.Thread] = []

    class _Event(asyncio.Event):
        def set(self):
            seen.append(threading.current_thread())
            super().set()

    async def run():
        event = _Event()
        o._task_cancel_events = {"t-local": event}
        o.active_tasks = {}
        monkeypatch.setattr(o, "_codex_queue_key", lambda _t: None)
        assert await o._cancel_task_off_loop("t-local") is True
        assert await o._cancel_task_off_loop("unknown") is False
        return event.is_set(), threading.current_thread()

    is_set, loop_thread = asyncio.run(run())
    assert is_set and seen == [loop_thread]


# --- no database work left on the loop ----------------------------------------


def _loop_calls(db, monkeypatch, coroutine_factory) -> list[str]:
    """Where a thread with a running loop opened the database."""
    import traceback

    real = db._conn
    seen: set[str] = set()

    def conn():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            frames = [f for f in traceback.extract_stack()[:-1] if "/src/" in f.filename]
            seen.add(" > ".join(f"{f.name}:{f.lineno}" for f in frames[-4:]))
        return real()

    with monkeypatch.context() as patched:
        patched.setattr(db, "_conn", conn)
        asyncio.run(coroutine_factory())
    return sorted(seen)


@pytest.mark.parametrize("operation", ["interrupt", "open", "block", "sweep_close", "sweep_block"])
def test_case_operation_leaves_no_database_work_on_the_loop(tmp_path, monkeypatch, operation):
    status = {"sweep_close": SS.CANCELLED, "sweep_block": SS.PINNED_NODE_OFFLINE}
    db, o, case_id = _setup_case(
        tmp_path, monkeypatch, manager_status=status.get(operation, SS.AWAITING_INPUT)
    )
    if operation == "open":
        _block(db, case_id)
    calls = {
        "interrupt": lambda: o.interrupt_case(case_id),
        "open": lambda: o.set_case_state(case_id, state="open"),
        "block": lambda: o.set_case_state(case_id, state="blocked"),
        "sweep_close": o.sweep_orphaned_cases,
        "sweep_block": o.sweep_orphaned_cases,
    }
    assert _loop_calls(db, monkeypatch, calls[operation]) == []


@pytest.mark.parametrize("protected", [False, True])
def test_invoke_leaves_only_the_turn_submit_on_the_loop(tmp_path, monkeypatch, protected):
    db, o = _manager_orch(tmp_path, monkeypatch, machine="worker-a")

    async def submitted(**_kw):
        return "task-1"

    o.submit_instruction = submitted
    o.session_service = types.SimpleNamespace(**vars(o.session_service))
    owner = {
        "actor_identity": "operator:web:1",
        "source_kind": "web",
        "source_ref": "k1",
        "invocation_id": "k1",
    }
    results: list[dict] = []

    async def invoke():
        results.append(
            await o.invoke_manager(
                "ship X",
                repo_path="/tmp/repo",
                node_id="worker-a",
                protected_owner=owner if protected else None,
            )
        )

    assert _loop_calls(db, monkeypatch, invoke) == []
    assert results[0]["ok"] is True
