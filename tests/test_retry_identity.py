"""The same operation repeated after a lost response, or by the next process after the
first one died, has one effect; and the caller can tell "nothing was written" from
"unknown whether it was written".

``commit_faults`` breaks one exact COMMIT. For process death a fresh interpreter does the
work and really ends right after that COMMIT; this process then opens the same files."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from src.control import db as db_mod
from src.control.db import MeshDB
from src.control.turn_queue import BackingStoreError, OutcomeUnknownError
from src.core.session_task_queue import SessionTaskQueue
from src.orchestrator import TaskOrchestrator
from src.services import session_store as store_mod
from src.services.approval_service import ApprovalService
from src.services.session_store import SessionStore
from tests.commit_faults import EXIT_CODE, CommitFault
from tests.inbox_seed import seed_finished_child
from tests.test_agent_inbox_delivery import (  # noqa: F401
    _drive_managers,
    _end,
    _env,
    _fresh_allowance,
    _msg_states,
    _no_cli_spawn,
    _pass,
    _rows,
    _run,
    _submit,
    _tick,
    _wire,
)

RESULT = {"success": True, "output": "the whole reply"}


def _dead_manager(db: MeshDB) -> str:
    case = db.open_case("A", "sess-1", role="manager")
    seed_finished_child(db, case, "task_a", requester="sess-1")
    _end(db, "sess-1", "closed")
    return case


def _lease_runs_out(db: MeshDB) -> None:
    """The dispatcher ticks every 30 s, which is the lease; the ticks here do not wait."""
    with db._write() as conn:
        conn.execute("UPDATE mesh_tasks SET lineage_lease_until = '1970-01-01T00:00:00+00:00'")


def _assert_one_replacement(db: MeshDB, case: str) -> None:
    seat = db.case_manager_session_id(case)
    assert _rows(db, "SELECT session_id FROM sessions WHERE continued_from = 'sess-1'") == [
        {"session_id": seat}
    ]
    # ``continued_from`` is written at the end: a session left behind half way has none.
    made = _rows(db, "SELECT session_id FROM sessions WHERE session_id != 'sess-1'")
    assert made == [{"session_id": seat}]
    assert len(_rows(db, "SELECT 1 FROM mesh_tasks WHERE turn_kind = 'respawn'")) == 1
    events = _rows(
        db, "SELECT entity_id FROM flow_events WHERE event_type = 'case.manager_respawned'"
    )
    assert events == [{"entity_id": seat}]
    assert _msg_states(db) == {"task_a": "acked"}


# The answer --------------------------------------------------------------- #
def test_nothing_written_and_unknown_are_different_answers(tmp_path, monkeypatch) -> None:
    db, _o = _env(tmp_path, monkeypatch)
    case = db.open_case("A", "sess-1", role="manager")
    with CommitFault(db, "refused"), pytest.raises(BackingStoreError) as refused:
        db.close_case(case)
    assert refused.value.code == "backing_store"
    assert not isinstance(refused.value, OutcomeUnknownError)
    assert db.get_flow_run(case)["status"] != "closed"
    with CommitFault(db, "lost"), pytest.raises(OutcomeUnknownError) as lost:
        db.close_case(case)
    assert (lost.value.code, lost.value.status_code) == ("outcome_unknown", 503)
    assert db.close_case(case) is False  # it was closed; repeating it changes nothing
    assert len(_rows(db, "SELECT 1 FROM flow_events WHERE event_type = 'flow.closed'")) == 1


def test_failure_before_the_commit_is_known_to_have_written_nothing(tmp_path, monkeypatch) -> None:
    db, _o = _env(tmp_path, monkeypatch)
    case = db.open_case("A", "sess-1", role="manager")
    with db._write() as conn:
        conn.execute(
            "CREATE TRIGGER outage BEFORE UPDATE ON flow_runs BEGIN SELECT RAISE(ABORT, 'x'); END"
        )
    with pytest.raises(BackingStoreError) as failed:
        db.close_case(case)
    assert failed.value.code == "backing_store"


def test_extended_constraint_at_commit_is_a_known_refusal(tmp_path, monkeypatch) -> None:
    db, _ = _env(tmp_path, monkeypatch)
    case = db.open_case("A", "sess-1", role="manager")
    with db._write() as conn:
        conn.execute("CREATE TABLE probe_parent (id INTEGER PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE probe_child (parent_id INTEGER REFERENCES probe_parent(id) "
            "DEFERRABLE INITIALLY DEFERRED)"
        )
        conn.execute(
            "CREATE TRIGGER probe_close AFTER UPDATE OF status ON flow_runs "
            "WHEN NEW.status = 'closed' BEGIN INSERT INTO probe_child VALUES (1); END"
        )
    with pytest.raises(BackingStoreError) as refused:
        db.close_case(case)
    assert refused.value.code == "backing_store"
    assert refused.value.__cause__.sqlite_errorname == "SQLITE_CONSTRAINT_FOREIGNKEY"
    assert db.get_flow_run(case)["status"] != "closed"


def test_legacy_claim_with_lost_commit_response_is_read_back(tmp_path, monkeypatch) -> None:
    db, _ = _env(tmp_path, monkeypatch)
    db.enqueue_task("inspect", None, "worker-a", "claude", "inspect", {})
    with CommitFault(db, "lost"):
        assert db.claim_task("inspect", "worker-a")
    assert db.get_task("inspect")["claimed_by"] == "worker-a"
    assert not db.claim_task("inspect", "worker-a")


@pytest.mark.parametrize(
    ("mode", "reason"), [("refused", "session_store_unavailable"), ("lost", "outcome_unknown")]
)
def test_session_command_says_which_of_the_two_it_is(tmp_path, monkeypatch, mode, reason) -> None:
    db, o = _env(tmp_path, monkeypatch)
    with CommitFault(db, mode):
        result = o.session_service.set_keep("sess-1", keep_pinned=True)
    assert (result.ok, result.reason) == (False, reason)
    assert bool(db.get_session("sess-1")["keep_pinned"]) is (mode == "lost")
    assert o.session_service.set_keep("sess-1", keep_pinned=True).ok


def test_unknown_session_creation_is_not_a_refusal(tmp_path, monkeypatch) -> None:
    """It read as "this Manager cannot be replaced", which alerts the operator at once."""
    db, o = _env(tmp_path, monkeypatch)
    case = _dead_manager(db)
    with CommitFault(db, "lost"):
        with pytest.raises(BackingStoreError):
            asyncio.run(o._respawn_manager_managed(db, case, 1, "sess-1", "A"))


# Lost response ------------------------------------------------------------- #
def test_repeated_decision_finds_its_own_answer(tmp_path, monkeypatch) -> None:
    db, _o = _env(tmp_path, monkeypatch)
    fired: list[str] = []
    service = ApprovalService(db, on_approve=lambda row: fired.append(row["id"]))
    approval = service.request(action="deploy").reason
    with CommitFault(db, "lost"):
        lost = asyncio.run(service.resolve(approval, "approved", "me"))
    assert (lost.ok, lost.reason) == (False, "outcome_unknown")
    again = asyncio.run(service.resolve(approval, "approved", "me"))
    assert (again.ok, again.reason, again.detail) == (False, "already_resolved", "approved")
    other = asyncio.run(service.resolve(approval, "rejected", "me"))
    assert other.detail == "approved"
    assert service.get(approval)["status"] == "approved"


def test_lost_answer_to_a_request_says_that_it_may_exist(tmp_path, monkeypatch) -> None:
    """A request has no operation id, so the caller must look before asking again."""
    db, _o = _env(tmp_path, monkeypatch)
    service = ApprovalService(db)
    with CommitFault(db, "lost"):
        assert service.request(action="deploy").reason == "outcome_unknown"
    assert [a["action"] for a in service.pending()] == ["deploy"]


def test_repeated_admission_and_completion_have_one_effect(tmp_path, monkeypatch) -> None:
    db, o = _env(tmp_path, monkeypatch)
    with CommitFault(db, "lost"), pytest.raises(OutcomeUnknownError):
        _submit(o, operation_id="op-1")
    _lease_runs_out(db)
    turn = _submit(o, operation_id="op-1")
    assert [r["id"] for r in _rows(db, "SELECT id FROM mesh_tasks")] == [turn]
    _pass(db, o)
    token = _run(db, turn)
    with CommitFault(db, "lost"), pytest.raises(OutcomeUnknownError):
        db.complete_turn(turn, token, RESULT, status="completed")
    before = _rows(db, "SELECT * FROM mesh_tasks")
    assert db.complete_turn(turn, token, RESULT, status="completed")
    assert _rows(db, "SELECT * FROM mesh_tasks") == before


@pytest.mark.parametrize("mode", ["lost", "refused"])
def test_respawn_with_any_one_broken_commit_makes_one_replacement(
    tmp_path, monkeypatch, mode
) -> None:
    at = 0
    while True:
        at += 1
        root = tmp_path / str(at)
        root.mkdir()
        with monkeypatch.context() as patch:
            db, o = _env(root, patch)
            case = _dead_manager(db)
            with CommitFault(db, mode, at) as fault:
                _tick(o)
            _lease_runs_out(db)
            _drive_managers(db, o)
            _assert_one_replacement(db, case)
            db.close()
        if fault.seen < at:
            break
    assert at > 5  # session, admission, lineage, link and more were each broken once


# Process death ------------------------------------------------------------- #
def _child(directory: str, scenario: str, at: int) -> None:
    root = Path(directory)
    with pytest.MonkeyPatch.context() as patch:
        _isolate(root, patch)
        db, o = _env(root, patch)
        ids: dict[str, str] = {}
        if scenario in ("respawn", "decision"):
            ids["case"] = _dead_manager(db)
        elif scenario == "closure":
            ids["case"] = db.open_case("A", "sess-1", role="manager")
        elif scenario == "completion":
            ids["turn"] = str(_submit(o, operation_id="op-1"))
            _pass(db, o)
            ids["token"] = str(_run(db, ids["turn"]))
        if scenario == "decision":
            patch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "1")
            o.approval_service = None
            _tick(o)
            ids["approval"] = db.list_approvals(status="pending")[0]["id"]
        (root / "ids.json").write_text(json.dumps(ids), encoding="utf-8")
        with CommitFault(db, "exit", at):
            if scenario == "respawn":
                _tick(o)
            elif scenario == "decision":
                asyncio.run(o.approval_service.resolve(ids["approval"], "approved", "me"))
            elif scenario == "closure":
                db.close_case(ids["case"])
            elif scenario == "completion":
                db.complete_turn(ids["turn"], ids["token"], RESULT, status="completed")
            elif scenario == "admission":
                _submit(o, operation_id="op-1")


def _isolate(root: Path, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(TaskOrchestrator, "_REFUSE_SESSION_TURNS_WITHOUT_MESH", False)
    patch.setattr(store_mod, "_SESSIONS_DIR", root / "sessions")
    patch.setattr(store_mod, "_BINDINGS_FILE", root / "bindings.json")
    _no_cli_spawn.__wrapped__(patch)


def _dies(root: Path, scenario: str, at: int) -> bool:
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            f"from tests.test_retry_identity import _child; _child({str(root)!r}, {scenario!r}, {at})",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode in (0, EXIT_CODE), done.stderr[-3000:]
    return done.returncode == EXIT_CODE


def _next_process(root: Path, patch: pytest.MonkeyPatch) -> tuple[MeshDB, TaskOrchestrator, dict]:
    _isolate(root, patch)
    patch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "0")
    db = MeshDB(str(root / "mesh.db"))
    patch.setattr(db_mod, "get_db", lambda: db)
    o = TaskOrchestrator.__new__(TaskOrchestrator)
    o.__dict__.update(
        session_store=SessionStore(),
        task_queue=SessionTaskQueue(50, lambda _t: ""),
        active_tasks={},
        events=[],
        notifier=None,
        approval_service=None,
        _compact_injected_ids=set(),
        _emit_event=lambda *_a, **_k: None,
        _emit_turn_telemetry=lambda *_a, **_k: None,
    )
    _wire(o)
    return db, o, json.loads((root / "ids.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("at", range(1, 7))
def test_respawn_cut_off_after_any_commit_is_finished_once(tmp_path, monkeypatch, at) -> None:
    died = _dies(tmp_path, "respawn", at)
    db, o, ids = _next_process(tmp_path, monkeypatch)
    assert died
    _lease_runs_out(db)
    _drive_managers(db, o)
    _assert_one_replacement(db, ids["case"])


def test_decision_cut_off_before_its_action_is_carried_out_once(tmp_path, monkeypatch) -> None:
    assert _dies(tmp_path, "decision", 1)
    db, o, ids = _next_process(tmp_path, monkeypatch)
    monkeypatch.setenv("CASE_RESPAWN_REQUIRES_APPROVAL", "1")
    assert db.get_approval(ids["approval"])["status"] == "approved"
    assert db.case_manager_session_id(ids["case"]) == "sess-1"
    _drive_managers(db, o)
    _assert_one_replacement(db, ids["case"])
    assert len(db.list_approvals()) == 1


def test_closure_cut_off_before_its_answer_is_whole(tmp_path, monkeypatch) -> None:
    assert _dies(tmp_path, "closure", 1)
    db, _o, ids = _next_process(tmp_path, monkeypatch)
    assert db.get_flow_run(ids["case"])["status"] == "closed"
    assert db.close_case(ids["case"]) is False
    assert len(_rows(db, "SELECT 1 FROM flow_events WHERE event_type = 'flow.closed'")) == 1


def test_completion_cut_off_before_its_answer_is_repeatable(tmp_path, monkeypatch) -> None:
    assert _dies(tmp_path, "completion", 1)
    db, _o, ids = _next_process(tmp_path, monkeypatch)
    before = _rows(db, "SELECT * FROM mesh_tasks")
    assert before[0]["status"] == "completed"
    assert db.complete_turn(ids["turn"], ids["token"], RESULT, status="completed")
    assert _rows(db, "SELECT * FROM mesh_tasks") == before


def test_admission_cut_off_before_its_answer_is_repeatable(tmp_path, monkeypatch) -> None:
    assert _dies(tmp_path, "admission", 1)
    db, o, _ids = _next_process(tmp_path, monkeypatch)
    _lease_runs_out(db)
    turn = _submit(o, operation_id="op-1")
    assert [r["id"] for r in _rows(db, "SELECT id FROM mesh_tasks")] == [turn]


@pytest.mark.parametrize("field", ["claimed_by", "claimed_at"])
def test_lost_claim_response_is_not_read_back_from_another_claim(
    tmp_path, monkeypatch, field
) -> None:
    """Only this attempt's own claim, same owner and same instant, counts as success."""
    db, _ = _env(tmp_path, monkeypatch)
    db.enqueue_task("inspect", None, "worker-a", "claude", "inspect", {})
    real = db.get_task
    monkeypatch.setattr(db, "get_task", lambda task_id: {**real(task_id), field: "another"})
    with CommitFault(db, "lost"), pytest.raises(OutcomeUnknownError):
        db.claim_task("inspect", "worker-a")
