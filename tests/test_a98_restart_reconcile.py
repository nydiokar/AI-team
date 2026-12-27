"""A98 O2/O5/O7 — graceful worker-restart reconcile beyond the O1 fresh-fork.

O2: a Manager left ERROR+driver_lost by a restart is crash-respawn-eligible.
O5: the orchestrator notifies the operator once per detected node incarnation flip.
O7: the worker memory watchdog samples RSS and flags pressure past a threshold.
"""

import types

import pytest

from src.core import SessionStatus
from src.orchestrator import TaskOrchestrator


# ----------------------------- O2 --------------------------------------------
def _sess(status, driver_status="lost"):
    return types.SimpleNamespace(status=status, driver_status=driver_status)


def test_o2_error_plus_lost_is_restart_dead():
    assert TaskOrchestrator._is_restart_dead_session(_sess(SessionStatus.ERROR)) is True


def test_o2_error_without_lost_is_not_dead():
    # A genuine non-restart ERROR must NOT be auto-respawned.
    assert TaskOrchestrator._is_restart_dead_session(_sess(SessionStatus.ERROR, "")) is False


def test_o2_live_session_not_dead():
    assert TaskOrchestrator._is_restart_dead_session(_sess(SessionStatus.AWAITING_INPUT)) is False


def test_o2_none_session_not_dead():
    assert TaskOrchestrator._is_restart_dead_session(None) is False


# ----------------------------- O5 --------------------------------------------
class _Notifier:
    def __init__(self):
        self.calls = []

    async def notify_restart(self, **kw):
        self.calls.append(kw)


def _orch(notifier):
    o = TaskOrchestrator.__new__(TaskOrchestrator)
    o.notifier = notifier
    return o


def _patch_nodes(monkeypatch, nodes, lost=2):
    db = types.SimpleNamespace(
        list_nodes=lambda status=None: nodes,
        count_sessions_lost_since=lambda nid, since: lost,
    )
    monkeypatch.setattr("src.control.db.get_db", lambda: db)


@pytest.mark.asyncio
async def test_o5_first_sight_does_not_notify(monkeypatch):
    n = _Notifier()
    o = _orch(n)
    _patch_nodes(monkeypatch, [{"node_id": "Horse", "incarnation_id": "inc1"}])
    await o._detect_node_restarts_once()
    assert n.calls == []  # baseline only


@pytest.mark.asyncio
async def test_o5_incarnation_flip_notifies_once(monkeypatch):
    n = _Notifier()
    o = _orch(n)
    _patch_nodes(monkeypatch, [{"node_id": "Horse", "incarnation_id": "inc1"}])
    await o._detect_node_restarts_once()  # baseline
    _patch_nodes(monkeypatch, [{"node_id": "Horse", "incarnation_id": "inc2"}])
    await o._detect_node_restarts_once()  # flip -> notify
    await o._detect_node_restarts_once()  # unchanged -> no 2nd notify
    assert len(n.calls) == 1
    assert n.calls[0]["node_id"] == "Horse"
    assert n.calls[0]["lost_sessions"] == 2
    assert n.calls[0]["old_incarnation"] == "inc1"
    assert n.calls[0]["new_incarnation"] == "inc2"


@pytest.mark.asyncio
async def test_o5_counts_only_sessions_lost_by_this_restart(monkeypatch, tmp_path):
    """The page reports this restart, not every row still flagged from older ones:
    `lost` clears only on a session's next turn, and closing leaves it in place."""
    from src.control.db import MeshDB
    from src.core.interfaces import Session

    db = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr("src.control.db.get_db", lambda: db)

    def add(session_id, status, driver_status):
        db.upsert_session(
            Session(
                session_id=session_id,
                backend="claude",
                repo_path="/tmp/repo",
                status=status,
                created_at="2026-12-01T00:00:00+00:00",
                updated_at="2026-12-01T00:00:00+00:00",
                machine_id="Horse",
                driver_type="sdk",
                driver_status=driver_status,
            )
        )

    def register(incarnation):
        db.upsert_node("Horse", "127.0.0.1", 9001, ["claude"], 2, incarnation_id=incarnation)

    add("old-closed", SessionStatus.CLOSED, "lost")
    add("old-dormant", SessionStatus.AWAITING_INPUT, "lost")
    add("open-live", SessionStatus.AWAITING_INPUT, "live")
    register("inc1")
    n = _Notifier()
    o = _orch(n)
    await o._detect_node_restarts_once()  # baseline

    register("inc2")
    assert db.mark_driver_sessions_lost_for_node("Horse") == 1
    await o._detect_node_restarts_once()
    register("inc3")  # a second restart with nothing live left to lose
    assert db.mark_driver_sessions_lost_for_node("Horse") == 0
    await o._detect_node_restarts_once()

    assert [c["lost_sessions"] for c in n.calls] == [1, 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [0, 3])
async def test_o5_notice_does_not_claim_a_mass_respawn(monkeypatch, lost):
    from src.services.notification_service import NotificationService

    sent = []

    class _Telegram:
        async def notify_completion(self, task_id, text, **kw):
            sent.append(text)

    svc = NotificationService(types.SimpleNamespace(telegram_interface=_Telegram()))
    pushed = []
    monkeypatch.setattr(svc, "_maybe_push_restart", lambda **kw: pushed.append(kw["body"]))
    await svc.notify_restart(node_id="Horse", lost_sessions=lost, chat_id=1)

    for text in (sent[0], pushed[0]):
        assert "re-establish" not in text
        assert ("No idle Claude session lost" in text) is (lost == 0)
        assert ("3 idle Claude session(s)" in text) is (lost == 3)


# ----------------------------- O7 --------------------------------------------
def _worker_stub():
    from src.worker.agent import WorkerAgent  # noqa: F401 — ensure import path valid

    w = object.__new__(WorkerAgent)
    w.cfg = types.SimpleNamespace(node_id="drill", max_concurrent=2)
    w._backends = {}
    return w


def test_o7_watchdog_flags_pressure(monkeypatch):
    w = _worker_stub()
    monkeypatch.setenv("WORKER_MEMORY_WATCHDOG_MB", "1")  # 1 MB ceiling => always over
    monkeypatch.setenv("WORKER_MEMORY_WATCHDOG_PCT", "100")
    sample = w._memory_watchdog_sample()
    assert sample is not None
    assert sample["over_threshold"] is True
    assert sample["rss_mb"] >= 1
