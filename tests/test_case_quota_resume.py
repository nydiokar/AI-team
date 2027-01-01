"""
Quota pause → restore → resume for Manager Cases.

The defect this covers: a Manager turn killed by the account's quota window used
to leave NO durable trace, and the harness had exactly ONE resume trigger — a
satisfied wait-group. So a quota-killed Case either stalled silently forever (no
workers in flight) or came back at an unrelated random moment (whenever some
worker happened to finish), and because there was no operator-triggered
continuation either, an operator who started their own session on the Case ended
up with TWO Managers once the engine got round to it.

What is asserted here:
  * a quota death is classified honestly (session stays reusable, turn stays
    failed — a quota pause is not a success and not salvage);
  * it PAUSES the Case durably on the ledger;
  * the pause is read back off telemetry, not a timer;
  * restore PROPOSES (approval + estimate) rather than silently spending;
  * every entry point funnels through ONE leased resume, so two of them cannot
    produce two Managers;
  * both resume modes stay on the SAME Case (never a fork).

Drives the GENUINE ``TaskOrchestrator`` methods against a real ``MeshDB`` with a
duck-typed ``self`` — no paid CLI, no live backend, no network.
"""

import asyncio
import json
import socket
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src.control import db as db_mod
from src.control.db import (
    CONTINUATION_MACHINE_SENTINEL,
    QUOTA_RESUME_ACTION,
    MeshDB,
    quota_resume_task_id,
)
from src.control.turn_queue import BackingStoreError
from src.core import SessionStatus
from src.core.interfaces import Session, TaskResult
from src.orchestrator import (
    CASE_RESUME_APPROVAL_ACTION,
    TaskOrchestrator,
    _parse_iso_utc,
    _reset_at_from_limit_text,
    _session_status_after_result,
    is_quota_pause_result,
)
from src.services.approval_service import ApprovalService
from tests.inbox_seed import seed_finished_child

# --------------------------------------------------------------------------- #
# Harness                                                                      #
# --------------------------------------------------------------------------- #


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _now() -> datetime:
    return datetime.now(UTC)


def _flags(monkeypatch, *, auto="0", ceiling=None) -> None:
    monkeypatch.setenv("CASE_QUOTA_RESUME_AUTO", auto)
    if ceiling is not None:
        monkeypatch.setenv("CASE_QUOTA_RESUME_AUTO_MAX_USD", str(ceiling))


class _FakeQuotaStore:
    """Stands in for QuotaWindowStore: only ``status()['latest_snapshots']`` is
    read by the harness, and only the fields the provider actually reports."""

    def __init__(self, snapshots):
        self._snapshots = snapshots

    def status(self, **_kw):
        return {"latest_snapshots": self._snapshots}


class _FakeCoordinator:
    def __init__(self, snapshots):
        self.store = _FakeQuotaStore(snapshots)


def _spent_snapshot(reset_in_minutes=60, provider="claude"):
    return [
        {
            "provider": provider,
            "bucket_id": "five_hour",
            "used_percent": 100.0,
            "limit_reached": 1,
            "observed_at": _iso(_now()),
            "reset_at": _iso(_now() + timedelta(minutes=reset_in_minutes)),
            "telemetry_quality": "authoritative",
        }
    ]


def _restored_snapshot(provider="claude"):
    """ "The observer has SINCE seen the window healthy." ``observed_at`` is stamped
    just ahead of now on purpose: these fixtures are built before the pause they
    are meant to release, and a reading older than the refusal proves nothing
    about it (that confusion is exactly what proposed a resume 66 minutes early
    on 2026-08-19)."""
    return [
        {
            "provider": provider,
            "bucket_id": "five_hour",
            "used_percent": 12.0,
            "limit_reached": 0,
            "observed_at": _iso(_now() + timedelta(seconds=5)),
            "reset_at": _iso(_now() + timedelta(hours=4)),
            "telemetry_quality": "authoritative",
        }
    ]


class _FakeSession:
    def __init__(
        self,
        sid,
        status=SessionStatus.AWAITING_INPUT,
        backend="claude",
        repo="/repo",
        machine_id="__local__",
        model="opus",
    ):
        self.session_id = sid
        self.status = status
        self.backend = backend
        self.repo_path = repo
        self.machine_id = machine_id
        self.model = model
        self.current_case_id = None
        self.case_role = None


class _FakeStore:
    def __init__(self, *sessions):
        self._s = {s.session_id: s for s in sessions}

    def get(self, sid, *, strict=False):
        return self._s.get(sid)

    def save(self, s):
        self._s[s.session_id] = s

    def add(self, s):
        self._s[s.session_id] = s


class _CreateResult:
    def __init__(self, session):
        self.ok = session is not None
        self.session = session
        self.reason = None if session is not None else "create_session_failed"


class _FakeSessionService:
    def __init__(self, store):
        self.store = store
        self.created = []

    def create_session(self, *, backend, repo_path, node_id, origin, bind_chat):
        sid = f"respawned-mgr-{len(self.created) + 1}"
        sess = _FakeSession(sid, backend=backend, repo=repo_path, machine_id=node_id)
        self.store.add(sess)
        self.created.append(sid)
        return _CreateResult(sess)


class _FakeNotifier:
    def __init__(self):
        self.errors = []
        self.resume_notices = []

    async def notify_error(self, message, **kw):
        self.errors.append(message)

    async def notify_case_resume_proposal(self, **kw):
        self.resume_notices.append(kw)


class _Orch:
    """Duck-typed ``self`` that delegates every method under test to the REAL
    ``TaskOrchestrator`` implementation."""

    _FLOW_RUN_META_KEY = TaskOrchestrator._FLOW_RUN_META_KEY
    _CASE_ID_META_KEY = TaskOrchestrator._CASE_ID_META_KEY
    _TURN_ENROLLED_META_KEY = TaskOrchestrator._TURN_ENROLLED_META_KEY
    _TURN_PRODUCER_META_KEY = TaskOrchestrator._TURN_PRODUCER_META_KEY

    def __init__(self, store, snapshots=None):
        self.session_store = store
        self.session_service = _FakeSessionService(store)
        self.notifier = _FakeNotifier()
        self.approval_service = None
        self.quota_coordinator = _FakeCoordinator(snapshots) if snapshots is not None else None
        self.deliveries = []
        self.emitted = []
        self.affiliations = []
        self.active_tasks = {}
        self.running = True
        self._resumes_running = set()
        self.managed_respawns = []

    # -- real implementations ------------------------------------------------
    def _emit_event(self, name, _t=None, payload=None):
        self.emitted.append((name, payload or {}))

    def _short_failure_reason(self, result):
        return TaskOrchestrator._short_failure_reason(result)

    def quota_window_state(self, provider="claude"):
        return TaskOrchestrator.quota_window_state(self, provider)

    def estimate_case_resume_cost(self, session_id):
        return TaskOrchestrator.estimate_case_resume_cost(self, session_id)

    def _recommended_resume_mode(self, session_id, *, paused_at=None, case_id=None):
        return TaskOrchestrator._recommended_resume_mode(
            self,
            session_id,
            paused_at=paused_at,
            case_id=case_id,
        )

    def _ensure_approval_service(self, db):
        return TaskOrchestrator._ensure_approval_service(self, db)

    async def _on_case_approval_resolved(self, row):
        return await TaskOrchestrator._on_case_approval_resolved(self, row)

    def _find_case_pause_approval(self, case_id, paused_task_id):
        return TaskOrchestrator._find_case_pause_approval(self, case_id, paused_task_id)

    def _extract_rate_limit_info(self, result):
        return TaskOrchestrator._extract_rate_limit_info(result)

    def _rate_limit_reset_iso(self, result):
        return TaskOrchestrator._rate_limit_reset_iso(self, result)

    def _record_quota_pause(self, task, result):
        return TaskOrchestrator._record_quota_pause(self, task, result)

    def _render_quota_resume_turn(self, case_id, row):
        return TaskOrchestrator._render_quota_resume_turn(self, case_id, row)

    def _render_respawn_turn(self, case_id, objective, dead_session_id=None):
        return TaskOrchestrator._render_respawn_turn(
            self,
            case_id,
            objective,
            dead_session_id,
        )

    def _render_wake_turn(self, case_id, presented):
        return TaskOrchestrator._render_wake_turn(self, case_id, presented)

    def _set_session_case_affiliation(self, sid, case_id, role=None):
        sess = self.session_store.get(sid)
        if sess is not None:
            sess.current_case_id = case_id
            sess.case_role = role
        self.affiliations.append((sid, case_id, role))

    async def submit_instruction(self, description, session_id=None, cwd=None, source=""):
        self.deliveries.append(
            {"description": description, "session_id": session_id, "source": source}
        )
        return f"turn-{len(self.deliveries)}"

    # [A104] The inbox wake path, REAL down to admission; ``_enqueue_task`` is
    # the recorded seam (managed admission itself is proven in
    # test_agent_inbox_delivery.py).
    async def _deliver_inbox(self, db, recipient, case_id, **kw):
        return await TaskOrchestrator._deliver_inbox(self, db, recipient, case_id, **kw)

    async def _admit_inbox_wake(self, *a):
        return await TaskOrchestrator._admit_inbox_wake(self, *a)

    async def _escalate_round_cap_once(self, db, case_id, cap, generation):
        return await TaskOrchestrator._escalate_round_cap_once(self, db, case_id, cap, generation)

    def _make_task(self, *a, **k):
        return TaskOrchestrator._make_task(self, *a, **k)

    def _parse_description_simple(self, description):
        return TaskOrchestrator._parse_description_simple(self, description)

    def _stash_task_meta(self, task, key, value):
        return TaskOrchestrator._stash_task_meta(self, task, key, value)

    async def _enqueue_task(self, task):
        self.deliveries.append(
            {
                "description": task.prompt,
                "session_id": task.metadata.get("session_id"),
                "source": task.metadata.get("source"),
                "producer": task.metadata.get(self._TURN_PRODUCER_META_KEY),
            }
        )
        return f"turn-{len(self.deliveries)}"

    async def _escalate_headless_case(self, db, case_id, session_id):
        return await TaskOrchestrator._escalate_headless_case(self, db, case_id, session_id)

    async def _escalate_case_continuation_cap(self, case_id, cap, generation):
        return await TaskOrchestrator._escalate_case_continuation_cap(
            self,
            case_id,
            cap,
            generation,
        )

    async def _do_respawn_manager_for_case(self, db, case_id, generation, dead_sid):
        return await TaskOrchestrator._do_respawn_manager_for_case(
            self,
            db,
            case_id,
            generation,
            dead_sid,
        )

    async def _respawn_manager_managed(self, db, case_id, generation, dead_sid, objective):
        # [A82 Stage 8a] Every dead Manager is replaced on the managed path;
        # its mechanics are proven on real pieces (test_turn_queue_stage8a.py
        # S8-10, the 4e suites). Here: resume_case's decision only.
        self.managed_respawns.append((case_id, dead_sid))
        db.create_flow_link(case_id, "session", f"{dead_sid}-replacement", "manager")
        return True

    async def _handle_dead_manager_session(self, db, case_id, generation, dead_sid):
        return await TaskOrchestrator._handle_dead_manager_session(
            self,
            db,
            case_id,
            generation,
            dead_sid,
        )

    def _restore_reading_is_usable(self, quota, pause):
        return TaskOrchestrator._restore_reading_is_usable(self, quota, pause)

    async def _handle_quota_paused_case(self, db, case_id):
        return await TaskOrchestrator._handle_quota_paused_case(self, db, case_id)

    async def _handle_transient_paused_case(self, db, case_id):
        # Inert here (no Case carries a `flow.transient_paused` event); covered on
        # its own in test_case_transient_resume.py. Delegated to the REAL method.
        return await TaskOrchestrator._handle_transient_paused_case(self, db, case_id)

    async def resume_case(self, case_id, *, mode=None, actor="operator", paused_task_id=None):
        return await TaskOrchestrator.resume_case(
            self,
            case_id,
            mode=mode,
            actor=actor,
            paused_task_id=paused_task_id,
        )

    async def _resume_case(self, case_id, **kw):
        return await TaskOrchestrator._resume_case(self, case_id, **kw)

    def _give_back_abandoned_lease(self, db, lease_id, host):
        TaskOrchestrator._give_back_abandoned_lease(self, db, lease_id, host)

    def case_resume_state(self, case_id):
        return TaskOrchestrator.case_resume_state(self, case_id)


class _Task:
    def __init__(self, task_id, case_id, session_id):
        self.id = task_id
        self.metadata = {
            TaskOrchestrator._CASE_ID_META_KEY: case_id,
            "session_id": session_id,
        }


def _quota_result(task_id="t1", error_class="usage_limit") -> TaskResult:
    return TaskResult(
        task_id=task_id,
        success=False,
        output="",
        errors=["You've hit your session limit · resets 4:30pm"],
        files_modified=[],
        execution_time=12.0,
        timestamp=_iso(_now()),
        raw_stdout='{"type":"result","is_error":true,"api_error_status":429}',
        raw_stderr="",
        return_code=1,
        error_class=error_class,
    )


def _mk_db(tmp_path, monkeypatch) -> MeshDB:
    db = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    db.upsert_node(socket.gethostname(), "", 9001, ["claude"], 2)
    return db


def _case(db: MeshDB, manager_sid: str, objective: str = "ship feature X") -> str:
    return db.open_case(
        objective, manager_sid, role="manager", completion_criteria='{"round_cap": 5}'
    )


def _pause(orch, db, case_id, sid, task_id="paused-turn"):
    orch._record_quota_pause(_Task(task_id, case_id, sid), _quota_result(task_id))


def _events(db, case_id, event_type):
    return [e for e in db.list_flow_events(case_id) if e["event_type"] == event_type]


# --------------------------------------------------------------------------- #
# 1. Classification honesty                                                    #
# --------------------------------------------------------------------------- #


def test_quota_pause_keeps_session_reusable_but_turn_still_failed():
    """The session must stay AWAITING_INPUT (nothing broke; the provider refused
    the turn) while the turn keeps reporting failed — no work was produced, so
    flipping success would lie to task status, telemetry and the operator."""
    result = _quota_result()
    assert is_quota_pause_result(result) is True
    assert _session_status_after_result(result) == SessionStatus.AWAITING_INPUT
    assert result.success is False
    assert result.error_class == "usage_limit"


def test_agent_text_about_rate_limits_is_not_a_quota_pause():
    """A genuine hard failure whose OUTPUT merely discusses rate limiting (the
    agent was writing rate-limit code) must not be laundered into a pause: the
    predicate keys on the structured error_class only."""
    result = TaskResult(
        task_id="t-text",
        success=False,
        output="I implemented the rate limit middleware, then the tool crashed.",
        errors=["boom"],
        files_modified=[],
        execution_time=1.0,
        timestamp=_iso(_now()),
        raw_stdout="",
        raw_stderr="",
        return_code=1,
        error_class="fatal",
    )
    assert is_quota_pause_result(result) is False
    assert _session_status_after_result(result) == SessionStatus.ERROR


def test_rate_limit_event_classifies_as_usage_limit_and_does_not_retry():
    """A rejected rate_limit_event IS the subscription window (it carries
    resetsAt), so it must land in the same class as a 429 — and a window that
    reopens in hours is not retry-eligible seconds later."""
    orch = TaskOrchestrator.__new__(TaskOrchestrator)
    result = TaskResult(
        task_id="t-rl",
        success=False,
        output="",
        errors=["limit"],
        files_modified=[],
        execution_time=1.0,
        timestamp=_iso(_now()),
        raw_stdout='{"type":"rate_limit_event","rate_limit_info":'
        '{"status":"rejected","rateLimitType":"five_hour","resetsAt":1755450000}}',
        raw_stderr="",
        return_code=1,
    )
    assert TaskOrchestrator._classify_error(orch, result) == "usage_limit"
    assert TaskOrchestrator._get_retry_strategy(orch, "usage_limit")["max_retries"] == 0


# --------------------------------------------------------------------------- #
# 2. The pause is durable, Manager-only, and single                            #
# --------------------------------------------------------------------------- #


def test_manager_quota_death_pauses_the_case(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    store = _FakeStore(_FakeSession("mgr-1"))
    orch = _Orch(store, snapshots=_spent_snapshot())
    case_id = _case(db, "mgr-1")

    _pause(orch, db, case_id, "mgr-1")

    pause = db.case_quota_pause(case_id)
    assert pause is not None
    assert pause["session_id"] == "mgr-1"
    assert pause["paused_task_id"] == "paused-turn"
    assert pause["reset_at"] is not None  # telemetry travels with the record
    assert len(_events(db, case_id, "flow.quota_paused")) == 1
    assert any(name == "case_quota_paused" for name, _ in orch.emitted)


def test_second_quota_death_does_not_open_a_second_pause(tmp_path, monkeypatch):
    """One open pause per Case: the resume lease is keyed on the FIRST paused
    task, so a second refused turn must not shift it."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_spent_snapshot())
    case_id = _case(db, "mgr-1")

    _pause(orch, db, case_id, "mgr-1", task_id="turn-a")
    _pause(orch, db, case_id, "mgr-1", task_id="turn-b")

    assert len(_events(db, case_id, "flow.quota_paused")) == 1
    assert db.case_quota_pause(case_id)["paused_task_id"] == "turn-a"


def test_worker_quota_death_does_not_pause_the_case(tmp_path, monkeypatch):
    """A worker hitting quota is the worker's retry problem — it must not
    propose bringing a Manager back."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_spent_snapshot())
    case_id = _case(db, "mgr-1")

    _pause(orch, db, case_id, "worker-9")

    assert db.case_quota_pause(case_id) is None


def test_resume_closes_the_pause(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")
    assert db.case_quota_pause(case_id) is not None

    assert asyncio.run(orch.resume_case(case_id, mode="in_place"))["ok"] is True
    assert db.case_quota_pause(case_id) is None


# --------------------------------------------------------------------------- #
# 3. Restore is a telemetry fact, not a timer                                  #
# --------------------------------------------------------------------------- #


def test_quota_window_state_reads_the_provider_limit_bit(tmp_path, monkeypatch):
    orch = _Orch(_FakeStore(), snapshots=_spent_snapshot())
    state = orch.quota_window_state("claude")
    assert state["exhausted"] is True
    assert state["evidence"] == "limit_reached"
    assert state["reset_at"] is not None


def test_quota_window_state_restored_when_under_limit():
    orch = _Orch(_FakeStore(), snapshots=_restored_snapshot())
    state = orch.quota_window_state("claude")
    assert state["exhausted"] is False
    assert state["evidence"] == "below_limit"


def test_spent_reading_past_its_own_reset_is_not_exhausted():
    """The observer polls on an interval; a spent reading whose reset time has
    already passed means the window rolled over — treating it as still spent
    would strand the Case until the next poll."""
    orch = _Orch(_FakeStore(), snapshots=_spent_snapshot(reset_in_minutes=-5))
    state = orch.quota_window_state("claude")
    assert state["exhausted"] is False
    assert state["evidence"] == "reset_elapsed"


def test_no_quota_instrument_is_not_exhausted():
    """Fail OPEN: waiting forever on an instrument that may never report is worse
    than proposing a resume the operator can decline."""
    orch = _Orch(_FakeStore(), snapshots=None)
    state = orch.quota_window_state("claude")
    assert state["exhausted"] is False
    assert state["evidence"] == "no_telemetry"


# --------------------------------------------------------------------------- #
# 4. Restore proposes; it does not silently spend                              #
# --------------------------------------------------------------------------- #


def test_still_exhausted_owns_the_tick_without_asking(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_spent_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    # Owns the tick (True ⇒ no wake attempt) but asks nothing yet.
    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert orch.approval_service is None or not orch.approval_service.list(limit=50)
    assert orch.deliveries == []


def test_restore_proposes_a_resume_with_an_estimate(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True

    pending = [
        a
        for a in orch.approval_service.list(status="pending", limit=50)
        if a["action"] == CASE_RESUME_APPROVAL_ACTION
    ]
    assert len(pending) == 1
    assert any(name == "case_resume_proposed" for name, _ in orch.emitted)
    # Proposing must not spend: no turn delivered, no session spawned.
    assert orch.deliveries == []
    assert orch.session_service.created == []


def test_proposal_is_not_repeated_every_tick(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    for _ in range(3):
        assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True

    assert (
        len(
            [
                a
                for a in orch.approval_service.list(limit=50)
                if a["action"] == CASE_RESUME_APPROVAL_ACTION
            ]
        )
        == 1
    )


def test_rejected_proposal_closes_the_pause_instead_of_stalling_forever(tmp_path, monkeypatch):
    """A declined resume must not leave the Case permanently unable to continue
    — it returns to ordinary behaviour, and is never re-proposed for this pause."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")
    asyncio.run(orch._handle_quota_paused_case(db, case_id))
    approval_id = orch.approval_service.list(status="pending", limit=50)[0]["id"]

    asyncio.run(orch.approval_service.resolve(approval_id, "rejected", resolved_by="operator"))

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is False
    assert db.case_quota_pause(case_id) is None
    assert len(_events(db, case_id, "flow.quota_pause_declined")) == 1
    assert orch.deliveries == []


def test_approving_the_proposal_runs_the_resume(tmp_path, monkeypatch):
    """The operator's decision is what RUNS the gated action — the whole point of
    the durable approval queue."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _record_cache_write(db, "mgr-1", 20000)
    _pause(orch, db, case_id, "mgr-1")
    asyncio.run(orch._handle_quota_paused_case(db, case_id))
    approval_id = orch.approval_service.list(status="pending", limit=50)[0]["id"]

    asyncio.run(orch.approval_service.resolve(approval_id, "approved", resolved_by="operator"))

    assert len(orch.deliveries) == 1
    assert orch.deliveries[0]["session_id"] == "mgr-1"
    assert orch.deliveries[0]["source"] == "manager_quota_resume"
    assert db.case_quota_pause(case_id) is None


def test_auto_resume_fires_without_asking_when_enabled(tmp_path, monkeypatch):
    _flags(monkeypatch, auto="1")
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _record_cache_write(db, "mgr-1", 20000)
    _pause(orch, db, case_id, "mgr-1")

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True

    assert len(orch.deliveries) == 1
    assert not [
        a
        for a in orch.approval_service.list(limit=50)
        if a["action"] == CASE_RESUME_APPROVAL_ACTION
    ]


def test_auto_resume_holds_back_above_the_usd_ceiling(tmp_path, monkeypatch):
    """AUTO is a convenience, not a blank cheque: an estimate above the ceiling
    still goes to the operator."""
    _flags(monkeypatch, auto="1", ceiling="0.01")
    db = _mk_db(tmp_path, monkeypatch)
    store = _FakeStore(_FakeSession("mgr-1"))
    orch = _Orch(store, snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")
    # A fat session: a 250k-token cache write costs far more than $0.01.
    _record_cache_write(db, "mgr-1", 250_000)

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True

    assert orch.deliveries == []
    assert (
        len(
            [
                a
                for a in orch.approval_service.list(limit=50)
                if a["action"] == CASE_RESUME_APPROVAL_ACTION
            ]
        )
        == 1
    )


@pytest.mark.parametrize(
    "tokens,measured,expected_deliveries",
    [
        (160000, True, 0),  # a cheap old-context alternative never prices a fresh boot
        (20000, False, 0),  # a legacy proxy cannot authorize a bounded automatic spend
        (20000, True, 1),
    ],
)
def test_positive_auto_ceiling_requires_measured_in_place_cost(
    tmp_path,
    monkeypatch,
    tokens: int,
    measured: bool,
    expected_deliveries: int,
) -> None:
    _flags(monkeypatch, auto="1", ceiling="2.0")
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _record_cache_write(db, "mgr-1", tokens)
    if measured:
        with db._write() as conn:
            conn.execute(
                "UPDATE llm_turns SET metrics_json=?,projection_version=4 WHERE session_id=?",
                (
                    json.dumps(
                        {"turn_exit_context_tokens": tokens, "context_window_tokens": 200000}
                    ),
                    "mgr-1",
                ),
            )
    _pause(orch, db, case_id, "mgr-1")
    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert len(orch.deliveries) == expected_deliveries
    approvals = [
        row
        for row in orch.approval_service.list(limit=50)
        if row["action"] == CASE_RESUME_APPROVAL_ACTION
    ]
    assert len(approvals) == 1 - expected_deliveries
    if approvals:
        assert json.loads(approvals[0]["payload"])["estimate"]["cache_creation_tokens"] == tokens


# --------------------------------------------------------------------------- #
# 5. One leased resume — two entry points cannot make two Managers             #
# --------------------------------------------------------------------------- #


def test_manual_resume_is_a_continuation_not_a_fork(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")
    open_before = {c["flow_run_id"] for c in db.list_open_cases()}

    out = asyncio.run(orch.resume_case(case_id, mode="in_place", actor="operator"))

    assert out["ok"] is True and out["mode"] == "in_place"
    assert out["session_id"] == "mgr-1"  # SAME session
    assert {c["flow_run_id"] for c in db.list_open_cases()} == open_before  # NO new Case
    assert orch.session_service.created == []  # nothing spawned
    assert len(_events(db, case_id, "flow.quota_resumed")) == 1


def test_resume_that_could_not_be_stored_says_so(tmp_path, monkeypatch):
    """ "In flight" would tell the operator that somebody else is already on it."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")
    with db._write() as conn:
        conn.execute(
            "CREATE TRIGGER outage BEFORE INSERT ON mesh_tasks BEGIN SELECT RAISE(ABORT, 'x'); END"
        )
    out = asyncio.run(orch.resume_case(case_id, mode="in_place", actor="operator"))
    assert (out["ok"], out["reason"]) == (False, "db_unavailable")
    with db._write() as conn:
        conn.execute("DROP TRIGGER outage")
    assert asyncio.run(orch.resume_case(case_id, mode="in_place", actor="operator"))["ok"]


def test_quota_pause_still_owns_case_when_approval_cannot_be_read(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case = _case(db, "mgr-1")
    _pause(orch, db, case, "mgr-1")
    with db._write() as conn:
        conn.execute("ALTER TABLE approvals RENAME TO unavailable_approvals")
    assert asyncio.run(orch._handle_quota_paused_case(db, case)) is True
    assert db.case_quota_pause(case) is not None
    assert orch.deliveries == [] and orch.managed_respawns == []


def test_resume_releases_claim_when_respawn_storage_fails(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(), snapshots=_restored_snapshot())
    case = _case(db, "mgr-1")
    _pause(orch, db, case, "mgr-1")

    async def unavailable(*_args):
        raise BackingStoreError("replacement storage failed")

    with monkeypatch.context() as patch:
        patch.setattr(orch, "_do_respawn_manager_for_case", unavailable)
        out = asyncio.run(orch.resume_case(case, mode="fresh_manager"))
    assert (out["ok"], out["reason"]) == (False, "db_unavailable")
    assert db.get_task(quota_resume_task_id(case, "paused-turn"))["status"] == "pending"
    assert asyncio.run(orch.resume_case(case, mode="fresh_manager"))["ok"]


def test_second_resume_of_the_same_pause_loses_the_lease(tmp_path, monkeypatch):
    """The operator pressing Resume and the engine auto-resuming are the SAME
    leased row — the observed 'two sessions on one Case' cannot happen."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    first = asyncio.run(orch.resume_case(case_id, mode="in_place"))
    second = asyncio.run(
        orch.resume_case(
            case_id,
            mode="in_place",
            paused_task_id="paused-turn",
        )
    )

    assert first["ok"] is True
    assert second["ok"] is False and second["reason"] == "resume_in_flight"
    assert len(orch.deliveries) == 1
    row = db.get_task(quota_resume_task_id(case_id, "paused-turn"))
    assert row is not None and row["action"] == QUOTA_RESUME_ACTION
    assert row["machine_id"] == CONTINUATION_MACHINE_SENTINEL


def test_concurrent_resumes_of_one_pause_deliver_exactly_one_turn(tmp_path, monkeypatch):
    """The scenario the operator actually hit: they trigger a resume while the
    engine is about to auto-resume the same pause. Both carry the pause id (the
    approval payload and the API path both do), so both compute the same lease."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    async def _race():
        return await asyncio.gather(
            orch.resume_case(case_id, mode="in_place", paused_task_id="paused-turn"),
            orch.resume_case(case_id, mode="in_place", paused_task_id="paused-turn"),
        )

    a, b = asyncio.run(_race())
    assert sorted([a["ok"], b["ok"]]) == [False, True]
    assert len(orch.deliveries) == 1


def test_manual_resume_without_a_pause_is_leased_per_poke(tmp_path, monkeypatch):
    """With no open pause the button is an ordinary operator poke: it must stay
    repeatable (a Case can need more than one nudge over its life) while two
    callers that observe the SAME state still collapse to one turn — the lease
    key is derived from the resumes already recorded, not from a constant."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")

    # Another gateway host owns the lease for this poke.
    lease_id = quota_resume_task_id(case_id, "manual:0")
    db.enqueue_task(
        lease_id,
        session_id=None,
        machine_id=CONTINUATION_MACHINE_SENTINEL,
        backend="claude",
        action=QUOTA_RESUME_ACTION,
        payload={},
    )
    assert db.claim_task(lease_id, "other-host") is True

    blocked = asyncio.run(orch.resume_case(case_id, mode="in_place"))
    assert blocked["ok"] is False and blocked["reason"] == "resume_in_flight"
    assert orch.deliveries == []

    # A later, deliberate poke (a different lease key) is allowed.
    db.complete_task(lease_id, result={})
    db.append_flow_event(case_id, "flow.quota_resumed", "operator", payload={"mode": "in_place"})
    assert asyncio.run(orch.resume_case(case_id, mode="in_place"))["ok"] is True
    assert len(orch.deliveries) == 1


def test_busy_manager_is_not_resumed(tmp_path, monkeypatch):
    """A Manager mid-turn is not stuck; resuming it would queue a redundant
    (expensive) turn."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(
        _FakeStore(_FakeSession("mgr-1", status=SessionStatus.BUSY)), snapshots=_restored_snapshot()
    )
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    out = asyncio.run(orch.resume_case(case_id, mode="in_place"))

    assert out["ok"] is False and out["reason"] == "manager_busy"
    assert out["session_id"] is None
    assert orch.deliveries == []


def test_dead_session_downgrades_in_place_to_a_fresh_manager(tmp_path, monkeypatch):
    """Asking to resume 'in place' a session that no longer exists must not
    silently do nothing — the whole defect being fixed. It reconstructs the Case
    from the ledger instead, on the SAME flow_run_id."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(), snapshots=_restored_snapshot())  # mgr-1 is gone
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")
    open_before = {c["flow_run_id"] for c in db.list_open_cases()}

    out = asyncio.run(orch.resume_case(case_id, mode="in_place"))

    assert out["ok"] is True and out["mode"] == "fresh_manager"
    # [A82 Stage 8a] the dead Manager is replaced (managed respawn) on the SAME
    # Case; no new Case is opened.
    assert orch.managed_respawns == [(case_id, "mgr-1")]
    assert {c["flow_run_id"] for c in db.list_open_cases()} == open_before


def test_resume_refuses_a_terminal_case(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    db.update_flow_run(case_id, status="closed")

    out = asyncio.run(orch.resume_case(case_id))

    assert out["ok"] is False and out["reason"] == "case_terminal"


def test_resume_refuses_an_unknown_case(tmp_path, monkeypatch):
    _flags(monkeypatch)
    _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(), snapshots=_restored_snapshot())

    out = asyncio.run(orch.resume_case("no-such-case"))

    assert out["ok"] is False and out["reason"] == "case_not_found"


# --------------------------------------------------------------------------- #
# 6. The paused Case does not take the ordinary wake path                      #
# --------------------------------------------------------------------------- #


def test_paused_case_is_not_woken_even_when_a_wait_group_satisfies(tmp_path, monkeypatch):
    """The old behaviour: the ONLY way back was a satisfied wait-group, which is
    why resumption looked random. While the window is spent, a wake is just
    another refused turn."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_spent_snapshot())
    case_id = _case(db, "mgr-1")
    db.arm_wait_group(case_id, "g1", "ALL", ["t1"])
    db.append_flow_event(
        case_id,
        "task.finished",
        "worker",
        entity_type="task",
        entity_id="t1",
        payload={"outcome": "success"},
    )
    _pause(orch, db, case_id, "mgr-1")

    delivered = asyncio.run(TaskOrchestrator._continue_case_once(orch, db, case_id))

    assert delivered == 0
    assert orch.deliveries == []


def test_unpaused_case_still_wakes_normally(tmp_path, monkeypatch):
    """Regression guard: with no pause on the ledger the quota branch is inert
    and the continuation behaviour is unchanged — (A104) the Manager's finished
    request in its agent inbox is delivered as ONE wake turn."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    db.upsert_session(
        Session(
            session_id="mgr-1",
            backend="claude",
            repo_path="/repo",
            status=SessionStatus.AWAITING_INPUT,
            created_at=_iso(_now()),
            updated_at=_iso(_now()),
            machine_id=socket.gethostname(),
        )
    )
    db.enroll_session("mgr-1")
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_spent_snapshot())
    case_id = _case(db, "mgr-1")
    db.arm_wait_group(case_id, "g1", "ALL", ["t1"])
    seed_finished_child(db, case_id, "t1", requester="mgr-1")

    delivered = asyncio.run(TaskOrchestrator._continue_case_once(orch, db, case_id))

    assert delivered == 1
    assert orch.deliveries[0]["source"] == "manager_continuation"
    assert orch.deliveries[0]["session_id"] == "mgr-1"
    assert orch.deliveries[0]["producer"]["turn_kind"] == "continuation"
    assert "t1" in orch.deliveries[0]["description"]


# --------------------------------------------------------------------------- #
# 7. The estimate is honest                                                    #
# --------------------------------------------------------------------------- #


def _record_cache_write(db: MeshDB, session_id: str, cache_creation: int) -> None:
    """Insert the minimal turn + request telemetry the estimate reads."""
    stamp = _iso(_now())
    with db._write() as conn:
        conn.execute(
            "INSERT INTO llm_turns (turn_id, session_id, task_id, observed_models, "
            "final_status, timeout_status, metrics_json, coverage_json, data_quality_json, "
            "projection_version, created_at, updated_at, ended_at) "
            "VALUES (?, ?, ?, '[\"opus\"]', 'completed', 'none', '{}', '{}', '[]', 1, ?, ?, ?)",
            (f"turn-{session_id}", session_id, f"task-{session_id}", stamp, stamp, stamp),
        )
        conn.execute(
            "INSERT INTO llm_invocations (invocation_id, turn_id, attempt, spawn_reason, "
            "action, node_id, backend, status, started_at, ended_at) "
            "VALUES (?, ?, 1, 'initial', 'session_turn', '__local__', 'claude', 'completed', ?, ?)",
            (f"inv-{session_id}", f"turn-{session_id}", stamp, stamp),
        )
        conn.execute(
            "INSERT INTO llm_model_requests (model_request_id, invocation_id, turn_id, sequence, "
            "model, work_category, input_token_semantics, usage_granularity, usage_coverage, "
            "data_quality_json, input_tokens, output_tokens, cache_read_tokens, "
            "cache_creation_tokens, is_duplicate) "
            "VALUES (?, ?, ?, 0, 'opus', 'primary', 'excludes_cache', 'invocation_total', "
            "'aggregate_only', '[]', 10, 10, 100, ?, 0)",
            (f"req-{session_id}", f"inv-{session_id}", f"turn-{session_id}", cache_creation),
        )


def test_estimate_uses_the_observed_cache_write(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    _record_cache_write(db, "mgr-1", 250_000)

    est = orch.estimate_case_resume_cost("mgr-1")

    assert est["known"] is True
    assert est["cache_creation_tokens"] == 250_000
    assert est["usd"] > 0
    assert est["basis"] == "max_session_turn_cache_creation"


def test_estimate_is_honest_when_unmeasurable(tmp_path, monkeypatch):
    """No fabricated number when there is no telemetry to base one on."""
    _flags(monkeypatch)
    _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())

    est = orch.estimate_case_resume_cost("mgr-1")

    assert est["known"] is False
    assert est["usd"] is None
    assert est["reason"] == "no_recorded_turn"


# --------------------------------------------------------------------------- #
# 8. The operator-facing state read                                            #
# --------------------------------------------------------------------------- #


def test_resume_state_reports_pause_quota_estimate_and_decision(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_spent_snapshot())
    case_id = _case(db, "mgr-1")
    _record_cache_write(db, "mgr-1", 120_000)
    _pause(orch, db, case_id, "mgr-1")

    state = orch.case_resume_state(case_id)

    assert state["paused"] is True
    assert state["manager_session_id"] == "mgr-1"
    assert state["manager_session_status"] == SessionStatus.AWAITING_INPUT.value
    assert state["recommended_mode"] == "fresh_manager"
    assert state["quota"]["exhausted"] is True
    assert state["estimate"]["known"] is True
    assert state["pending_approval"] is None


def test_resume_state_of_an_unpaused_case(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")

    state = orch.case_resume_state(case_id)

    assert state["paused"] is False and state["pause"] is None
    assert state["enabled"] is True and state["auto"] is False


# --------------------------------------------------------------------------- #
# 9. No quota observer — the refusal's own reset time governs the wait         #
# --------------------------------------------------------------------------- #


def _rate_limited_result(reset_epoch: int) -> TaskResult:
    """The live shape: the provider attaches its reset instant to the refusal."""
    return TaskResult(
        task_id="paused-turn",
        success=False,
        output="",
        errors=["limit"],
        files_modified=[],
        execution_time=5.0,
        timestamp=_iso(_now()),
        raw_stdout='{"type":"rate_limit_event","rate_limit_info":'
        f'{{"status":"rejected","rateLimitType":"five_hour","resetsAt":{reset_epoch}}}}}',
        raw_stderr="",
        return_code=1,
        error_class="usage_limit",
    )


def test_pause_records_the_providers_own_reset_when_telemetry_is_absent(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=None)  # no observer
    case_id = _case(db, "mgr-1")
    reset = int((_now() + timedelta(hours=2)).timestamp())

    orch._record_quota_pause(_Task("paused-turn", case_id, "mgr-1"), _rate_limited_result(reset))

    pause = db.case_quota_pause(case_id)
    assert pause is not None and pause["reset_at"] is not None
    assert _parse_iso_utc(pause["reset_at"]) > _now()


def test_codex_refusal_keeps_its_own_reset_and_does_not_write_account_quota(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot("codex"))
    case_id = _case(db, "mgr-1")
    reset = int((_now() + timedelta(hours=2)).timestamp())
    refusal = _rate_limited_result(reset)
    refusal.backend = "codex"

    def unexpected_write(**_):
        pytest.fail("A turn refusal cannot write every account's quota")

    orch.quota_coordinator.store.record_refusal_snapshot = unexpected_write
    assert TaskOrchestrator._usage_limit_class(orch, refusal) == "usage_limit"
    orch._record_quota_pause(_Task("paused-turn", case_id, "mgr-1"), refusal)

    pause = db.case_quota_pause(case_id)
    assert pause["provider"] == "codex"
    assert _parse_iso_utc(pause["reset_at"]).timestamp() == reset
    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert orch.approval_service is None or not orch.approval_service.list(limit=50)


def test_without_telemetry_the_recorded_reset_still_holds_the_resume_back(tmp_path, monkeypatch):
    """A missing quota observer must not mean 'propose immediately' — that would
    just buy another refused turn."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=None)
    case_id = _case(db, "mgr-1")
    orch._record_quota_pause(
        _Task("paused-turn", case_id, "mgr-1"),
        _rate_limited_result(int((_now() + timedelta(hours=2)).timestamp())),
    )

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert orch.approval_service is None or not orch.approval_service.list(limit=50)


def test_without_telemetry_an_elapsed_reset_proposes(tmp_path, monkeypatch):
    """...and once that instant passes, the Case is proposed — a dead instrument
    must never park a Case forever."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=None)
    case_id = _case(db, "mgr-1")
    orch._record_quota_pause(
        _Task("paused-turn", case_id, "mgr-1"),
        _rate_limited_result(int((_now() - timedelta(minutes=5)).timestamp())),
    )

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert (
        len(
            [
                a
                for a in orch.approval_service.list(limit=50)
                if a["action"] == CASE_RESUME_APPROVAL_ACTION
            ]
        )
        == 1
    )


# --------------------------------------------------------------------------- #
# 10. Burst rate-limit vs spent subscription window are NOT the same thing     #
# --------------------------------------------------------------------------- #


def _text_failure(text: str) -> TaskResult:
    return TaskResult(
        task_id="t-text-class",
        success=False,
        output="",
        errors=[text],
        files_modified=[],
        execution_time=1.0,
        timestamp=_iso(_now()),
        raw_stdout="",
        raw_stderr=text,
        return_code=1,
    )


def test_generic_burst_wording_stays_retry_eligible():
    """ "Rate limit exceeded. Please retry later." is the classic transient the
    retry policy exists for — it is NOT evidence that the account's five-hour
    window is spent, and collapsing the two would silently stop retrying real
    transients."""
    orch = TaskOrchestrator.__new__(TaskOrchestrator)
    ec = TaskOrchestrator._classify_error(
        orch, _text_failure("Rate limit exceeded. Please retry later.")
    )
    assert ec == "rate_limit"
    assert TaskOrchestrator._get_retry_strategy(orch, ec)["max_retries"] >= 1


def test_subscription_window_wording_is_a_quota_pause():
    orch = TaskOrchestrator.__new__(TaskOrchestrator)
    for text in (
        "You've hit your session limit · resets 4:30pm",
        "Claude usage limit reached",
        "You've hit your limit",
    ):
        ec = TaskOrchestrator._classify_error(orch, _text_failure(text))
        assert ec == "usage_limit", text
        assert TaskOrchestrator._get_retry_strategy(orch, ec)["max_retries"] == 0


def test_both_classes_pause_a_case():
    """Whichever class a terminal quota failure lands in, the Case must pause —
    a burst that never clears is still the Case sitting on a spent provider."""
    for ec in ("usage_limit", "rate_limit"):
        assert is_quota_pause_result(_quota_result(error_class=ec)) is True


# --------------------------------------------------------------------------- #
# 11. STALE telemetry must not fake a restore (the live defect)                #
# --------------------------------------------------------------------------- #


def _stale_healthy_snapshot(age_hours: float = 4.0):
    """The live shape on this host: the observer legitimately sleeps for hours
    (next_observe_delay_sec backs off to the next known reset), so its last
    reading can say "0% used" long after the window was actually spent."""
    return [
        {
            "provider": "claude",
            "bucket_id": "five_hour",
            "used_percent": 0.0,
            "limit_reached": 0,
            "observed_at": _iso(_now() - timedelta(hours=age_hours)),
            "reset_at": _iso(_now() - timedelta(hours=age_hours) + timedelta(hours=2)),
            "telemetry_quality": "authoritative",
        }
    ]


def test_stale_below_limit_telemetry_does_not_propose_before_the_real_reset(tmp_path, monkeypatch):
    """THE defect this fixes: a healthy-but-hours-old snapshot is neither
    `exhausted` nor `no_telemetry`, so the pause used to be proposed for resume
    on the very next 30s tick — hours before quota returned. The reset instant
    the provider attached to its own refusal governs instead."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_stale_healthy_snapshot())
    case_id = _case(db, "mgr-1")
    orch._record_quota_pause(
        _Task("paused-turn", case_id, "mgr-1"),
        _rate_limited_result(int((_now() + timedelta(hours=3)).timestamp())),
    )

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert orch.approval_service is None or not orch.approval_service.list(limit=50)


def test_a_reading_older_than_the_refusal_cannot_release_a_pause(tmp_path, monkeypatch):
    """EXACTLY the live shape at 16:14Z: no reset instant anywhere on the pause,
    and the observer's newest reading is 35 minutes old and says "68% used,
    below_limit". That is neither `exhausted` nor `no_telemetry`, so it used to
    fall straight through to a proposal. A reading taken BEFORE the provider
    refused the turn cannot know the window is spent."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(
        _FakeStore(_FakeSession("mgr-1")),
        snapshots=[
            {
                "provider": "claude",
                "bucket_id": "five_hour",
                "used_percent": 68.0,
                "limit_reached": 0,
                "observed_at": _iso(_now() - timedelta(minutes=35)),
                "reset_at": None,
                "telemetry_quality": "authoritative",
            }
        ],
    )
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    assert db.case_quota_pause(case_id)["reset_at"] is None  # nothing to wait on
    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert orch.approval_service is None or not orch.approval_service.list(limit=50)


def test_a_blind_pause_still_asks_once_the_longest_window_has_passed(tmp_path, monkeypatch):
    """...but a silent instrument must never park a Case forever: with no reset
    instant and no reading younger than the pause, the wait is bounded by the
    longest window this provider runs, then it asks anyway."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(
        _FakeStore(_FakeSession("mgr-1")),
        snapshots=[
            {
                "provider": "claude",
                "bucket_id": "five_hour",
                "used_percent": 68.0,
                "limit_reached": 0,
                "observed_at": _iso(_now() - timedelta(hours=12)),
                "reset_at": None,
                "telemetry_quality": "authoritative",
            }
        ],
    )
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")
    db._conn().execute(
        "UPDATE flow_events SET created_at = ? WHERE event_type = 'flow.quota_paused'",
        (_iso(_now() - timedelta(hours=6)),),
    )
    db._conn().commit()

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert (
        len(
            [
                a
                for a in orch.approval_service.list(limit=50)
                if a["action"] == CASE_RESUME_APPROVAL_ACTION
            ]
        )
        == 1
    )


def test_telemetry_observed_after_the_pause_can_release_it_early(tmp_path, monkeypatch):
    """Corrigible, not a blind clock: if the observer reads a HEALTHY window
    after the pause was recorded (Anthropic re-anchored or reset the limits),
    that overrules the recorded boundary and the resume is proposed."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=None)
    case_id = _case(db, "mgr-1")
    orch._record_quota_pause(
        _Task("paused-turn", case_id, "mgr-1"),
        _rate_limited_result(int((_now() + timedelta(hours=3)).timestamp())),
    )
    orch.quota_coordinator = _FakeCoordinator(
        [
            {
                "provider": "claude",
                "bucket_id": "five_hour",
                "used_percent": 4.0,
                "limit_reached": 0,
                "observed_at": _iso(_now() + timedelta(seconds=30)),
                "reset_at": _iso(_now() + timedelta(hours=5)),
                "telemetry_quality": "authoritative",
            }
        ]
    )

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert (
        len(
            [
                a
                for a in orch.approval_service.list(limit=50)
                if a["action"] == CASE_RESUME_APPROVAL_ACTION
            ]
        )
        == 1
    )


def test_pause_takes_the_current_windows_reset_from_the_last_reading(tmp_path, monkeypatch):
    """THE live defect (2026-08-19). Telemetry's reset_at used to be accepted only
    when that same reading was ITSELF at 100%, on the theory that a healthy
    window's boundary "never blocked anything". But an ANCHORED window's boundary
    does not move with utilisation: the 15:39 reading (68% used) and the 17:05 one
    (100%, spent) both named 17:20:00Z. Discarding the first left the pause with
    `reset_at: null` — and a null boundary is what proposed a resume an hour
    early. What makes a boundary blocking is the provider refusing THIS turn.

    Corrigible, not a blind clock: a reading taken after the pause that shows the
    window healthy still releases it early (see the `reopened_early` tests)."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")

    _pause(orch, db, case_id, "mgr-1")  # refusal carries no resetsAt

    recorded = _parse_iso_utc(db.case_quota_pause(case_id)["reset_at"])
    assert recorded is not None
    assert timedelta(hours=3, minutes=55) < recorded - _now() < timedelta(hours=4, minutes=5)


def test_pause_ignores_a_reset_that_has_already_passed(tmp_path, monkeypatch):
    """A boundary in the past belongs to a window that already rolled over — it
    cannot be what we are waiting for, and recording it would be a no-op wait."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(
        _FakeStore(_FakeSession("mgr-1")),
        snapshots=[
            {
                "provider": "claude",
                "bucket_id": "five_hour",
                "used_percent": 30.0,
                "limit_reached": 0,
                "observed_at": _iso(_now() - timedelta(hours=6)),
                "reset_at": _iso(_now() - timedelta(hours=1)),
                "telemetry_quality": "authoritative",
            }
        ],
    )
    case_id = _case(db, "mgr-1")

    _pause(orch, db, case_id, "mgr-1")

    assert db.case_quota_pause(case_id)["reset_at"] is None


# --------------------------------------------------------------------------- #
# 11b. The refusal states the reset IN WORDS — parse it, don't just print it    #
# --------------------------------------------------------------------------- #


def _worded_result(text: str) -> TaskResult:
    """A refusal with NO structured resetsAt — the live shape of a turn executed
    on a remote mesh node, where `rate_limit_event` never reaches the gateway."""
    return TaskResult(
        task_id="paused-turn",
        success=False,
        output="",
        errors=[text],
        files_modified=[],
        execution_time=5.0,
        timestamp=_iso(_now()),
        raw_stdout="",
        raw_stderr=text,
        return_code=1,
        error_class="usage_limit",
    )


def test_worded_reset_on_the_refusal_becomes_the_recorded_instant(tmp_path, monkeypatch):
    """LIVE 2026-08-19T16:14Z, verbatim: the harness held
    "resets 8:20pm (Europe/Kiev)" — 17:20:00Z, correct to the second, and the
    same instant telemetry reported — and used it ONLY to render a label. The
    Case recorded `reset_at: null` and was proposed for resume 66 minutes early."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=None)  # no observer
    case_id = _case(db, "mgr-1")
    target = (_now().astimezone(ZoneInfo("Europe/Kiev")) + timedelta(hours=2)).replace(
        minute=20,
        second=0,
        microsecond=0,
    )
    words = f"You've hit your session limit · resets {target.strftime('%-I:%M%p').lower()} (Europe/Kiev)"

    orch._record_quota_pause(_Task("paused-turn", case_id, "mgr-1"), _worded_result(words))

    recorded = _parse_iso_utc(db.case_quota_pause(case_id)["reset_at"])
    assert recorded == target.astimezone(UTC)


def test_unqualified_reset_wording_is_not_guessed(tmp_path, monkeypatch):
    """ "resets 4:30pm" with no zone is printed in the timezone of whatever
    machine ran the CLI — often a remote node, not this gateway. Inventing a
    boundary hours off is worse than having none, so it stays unparsed."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=None)
    case_id = _case(db, "mgr-1")

    orch._record_quota_pause(
        _Task("paused-turn", case_id, "mgr-1"),
        _worded_result("You've hit your session limit · resets 4:30pm"),
    )

    assert db.case_quota_pause(case_id)["reset_at"] is None


def test_worded_reset_parser_handles_the_clock_forms():
    kiev = ZoneInfo("Europe/Kiev")
    now = datetime(2026, 8, 19, 16, 14, tzinfo=UTC)  # 19:14 Kiev

    # The live string: later today.
    assert (
        _reset_at_from_limit_text(
            "· resets 8:20pm (Europe/Kiev)",
            now=now,
        )
        == datetime(2026, 8, 19, 17, 20, tzinfo=UTC).isoformat()
    )
    # A morning time already past today means TOMORROW morning.
    assert _parse_iso_utc(
        _reset_at_from_limit_text(
            "resets 5:20am (Europe/Kiev)",
            now=now,
        )
    ) == datetime(2026, 8, 20, 5, 20, tzinfo=kiev).astimezone(UTC)
    # Midnight/noon are the two the 12-hour clock gets wrong.
    assert _parse_iso_utc(
        _reset_at_from_limit_text(
            "resets 12:00am (Europe/Kiev)",
            now=now,
        )
    ) == datetime(2026, 8, 20, 0, 0, tzinfo=kiev).astimezone(UTC)
    # Not a reset instant at all.
    assert _reset_at_from_limit_text("resets in 4 hours", now=now) is None
    assert _reset_at_from_limit_text("resets 8:20pm (Middle/Earth)", now=now) is None
    assert _reset_at_from_limit_text("", now=now) is None


# --------------------------------------------------------------------------- #
# 12. Resume mode is decided by the prompt cache, not by taste                 #
# --------------------------------------------------------------------------- #


def test_recent_pause_does_not_prove_cache_warmth(tmp_path, monkeypatch):
    """A 20-minute pause can exceed a 5-minute cache TTL; no free-hit assumption."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")))
    _record_cache_write(db, "mgr-1", 250_000)

    assert (
        orch._recommended_resume_mode(
            "mgr-1",
            paused_at=_iso(_now() - timedelta(minutes=20)),
        )
        == "fresh_manager"
    )


def test_mode_is_fresh_manager_for_a_cold_fat_session(tmp_path, monkeypatch):
    """Past the TTL, a 250k-token conversation is exactly the 200-300k rewrite
    this seam exists to avoid."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")))
    _record_cache_write(db, "mgr-1", 250_000)

    assert (
        orch._recommended_resume_mode(
            "mgr-1",
            paused_at=_iso(_now() - timedelta(hours=4)),
        )
        == "fresh_manager"
    )


def test_mode_is_in_place_for_a_cold_but_small_session(tmp_path, monkeypatch):
    """A cold rewrite of a small conversation is cheap, and the transcript is
    worth more than the tokens."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")))
    _record_cache_write(db, "mgr-1", 20_000)

    assert (
        orch._recommended_resume_mode(
            "mgr-1",
            paused_at=_iso(_now() - timedelta(hours=4)),
        )
        == "in_place"
    )


def _record_cache_write_seq(
    db: MeshDB,
    session_id: str,
    writes: list[int],
) -> None:
    """Insert several turns (oldest→newest) each with its own cache write — the
    real shape of a Manager session: one fat context load then small deltas."""
    base = _now()
    with db._write() as conn:
        for i, cc in enumerate(writes):
            stamp = _iso(base + timedelta(minutes=i))
            tid = f"turn-{session_id}-{i}"
            iid = f"inv-{session_id}-{i}"
            conn.execute(
                "INSERT INTO llm_turns (turn_id, session_id, task_id, observed_models, "
                "final_status, timeout_status, metrics_json, coverage_json, data_quality_json, "
                "projection_version, created_at, updated_at, ended_at) "
                "VALUES (?, ?, ?, '[\"opus\"]', 'completed', 'none', '{}', '{}', '[]', 1, ?, ?, ?)",
                (tid, session_id, f"task-{session_id}-{i}", stamp, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO llm_invocations (invocation_id, turn_id, attempt, spawn_reason, "
                "action, node_id, backend, status, started_at, ended_at) "
                "VALUES (?, ?, 1, 'initial', 'session_turn', '__local__', 'claude', 'completed', ?, ?)",
                (iid, tid, stamp, stamp),
            )
            conn.execute(
                "INSERT INTO llm_model_requests (model_request_id, invocation_id, turn_id, sequence, "
                "model, work_category, input_token_semantics, usage_granularity, usage_coverage, "
                "data_quality_json, input_tokens, output_tokens, cache_read_tokens, "
                "cache_creation_tokens, is_duplicate) "
                "VALUES (?, ?, ?, 0, 'opus', 'primary', 'excludes_cache', 'invocation_total', "
                "'aggregate_only', '[]', 10, 10, 100, ?, 0)",
                (f"req-{session_id}-{i}", iid, tid, cc),
            )


def test_mode_sees_the_fat_early_write_not_just_recent_deltas(tmp_path, monkeypatch):
    """Live defect (session 7a88df677ed8): the bulk context load (220k) is on the
    FIRST turn, then every later turn writes a small delta. A recent-N window saw
    ~20k and wrongly recommended in_place, paying the 336k rewrite this seam
    exists to avoid. The whole-session MAX must win."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")))
    # Fat first turn, then many small deltas — the newest 5 are all small.
    _record_cache_write_seq(
        db,
        "mgr-1",
        [220_000, 26_000, 31_000, 11_000, 29_000, 17_000, 20_000],
    )

    est = orch.estimate_case_resume_cost("mgr-1")
    assert est["cache_creation_tokens"] == 220_000

    assert (
        orch._recommended_resume_mode(
            "mgr-1",
            paused_at=_iso(_now() - timedelta(hours=4)),
        )
        == "fresh_manager"
    )


def test_mode_is_fresh_manager_when_the_session_size_is_unknown(tmp_path, monkeypatch):
    """No recorded turn ⇒ no measurement. Assume the expensive case: fresh_manager
    loses transcript detail, never money."""
    _flags(monkeypatch)
    _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")))

    assert (
        orch._recommended_resume_mode(
            "mgr-1",
            paused_at=_iso(_now() - timedelta(hours=4)),
        )
        == "fresh_manager"
    )


def test_dead_session_is_always_fresh_manager(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1", status=SessionStatus.CLOSED)))
    _record_cache_write(db, "mgr-1", 1_000)

    assert (
        orch._recommended_resume_mode(
            "mgr-1",
            paused_at=_iso(_now()),
        )
        == "fresh_manager"
    )


# --------------------------------------------------------------------------- #
# 13. The decision must REACH the operator (push + Telegram)                    #
# --------------------------------------------------------------------------- #


def test_a_proposal_notifies_the_operator(tmp_path, monkeypatch):
    """Quota returns hours later, usually with nobody watching the dashboard. A
    proposal nobody sees is the same silence this whole seam removed."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    asyncio.run(orch._handle_quota_paused_case(db, case_id))

    assert len(orch.notifier.resume_notices) == 1
    notice = orch.notifier.resume_notices[0]
    assert notice["case_id"] == case_id
    assert notice["mode"] in ("in_place", "fresh_manager")
    assert notice.get("auto") in (False, None)


def test_auto_resume_also_notifies(tmp_path, monkeypatch):
    """AUTO spends without asking — the operator must learn of it as it happens,
    not from a bill."""
    _flags(monkeypatch, auto="1")
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    asyncio.run(orch._handle_quota_paused_case(db, case_id))

    assert len(orch.notifier.resume_notices) == 1
    assert orch.notifier.resume_notices[0]["auto"] is True


def test_a_notification_failure_never_undoes_the_proposal(tmp_path, monkeypatch):
    """The ledger fact outranks the delivery: a dead Telegram/push must not lose
    the approval that was already recorded."""
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")), snapshots=_restored_snapshot())
    case_id = _case(db, "mgr-1")
    _pause(orch, db, case_id, "mgr-1")

    async def _boom(**kw):
        raise RuntimeError("telegram down")

    orch.notifier.notify_case_resume_proposal = _boom

    assert asyncio.run(orch._handle_quota_paused_case(db, case_id)) is True
    assert (
        len(
            [
                a
                for a in orch.approval_service.list(limit=50)
                if a["action"] == CASE_RESUME_APPROVAL_ACTION
            ]
        )
        == 1
    )


def test_latest_context_replaces_historical_write_and_uses_its_model(tmp_path, monkeypatch):
    _flags(monkeypatch)
    db = _mk_db(tmp_path, monkeypatch)
    orch = _Orch(_FakeStore(_FakeSession("mgr-1")))
    _record_cache_write(db, "mgr-1", 250000)
    with db._write() as conn:
        conn.execute(
            "UPDATE llm_turns SET metrics_json=?, observed_models=?,projection_version=4 WHERE session_id=?",
            (
                json.dumps({"turn_exit_context_tokens": 40000, "context_window_tokens": 200000}),
                '["sonnet"]',
                "mgr-1",
            ),
        )
    estimate = orch.estimate_case_resume_cost("mgr-1")
    assert estimate["basis"] == "latest_request_context"
    assert estimate["model"] == "sonnet"
    assert estimate["usd"] == 0.15
    assert estimate["economics"]["context_used_ratio"] == 0.2
    assert orch._recommended_resume_mode("mgr-1") == "in_place"


@pytest.mark.parametrize("invalid", ["{", "null", "[]", "123", '"legacy"'])
def test_case_approval_lookup_skips_non_object_payloads(tmp_path, invalid: str) -> None:
    db = MeshDB(str(tmp_path / "mesh.db"))
    case = _case(db, "mgr-1")
    service = ApprovalService(db)
    orch = SimpleNamespace(approval_service=service)
    for action, payload, lookup, lookup_key in (
        (
            "recover_manager",
            {"case_id": case, "generation": 2},
            TaskOrchestrator._find_case_generation_approval,
            ("recover_manager", case, 2),
        ),
        (
            CASE_RESUME_APPROVAL_ACTION,
            {"case_id": case, "paused_task_id": "paused"},
            TaskOrchestrator._find_case_pause_approval,
            (case, "paused"),
        ),
    ):
        wanted = service.request(action=action, payload=payload, case_id=case).reason
        assert db.resolve_approval(wanted, "rejected", "operator")
        damaged = service.request(action=action, payload=payload, case_id=case).reason
        with db._write() as conn:
            conn.execute("UPDATE approvals SET payload = ? WHERE id = ?", (invalid, damaged))
        assert lookup(orch, *lookup_key)["id"] == wanted
