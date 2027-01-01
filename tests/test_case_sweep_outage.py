"""#435 — what each caller of ``close_case`` does when the close did not happen.

Real route, orchestrator and file-backed database. A trigger on one Case stands in
for the outage, so the Cases before it can be shown to keep their result.
"""

from __future__ import annotations

import sqlite3
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import src.control.db as db_mod
from src.control import control_api
from src.control.db import MeshDB
from src.core import SessionStatus
from src.orchestrator import TaskOrchestrator
from tests.test_mcp_manager import mcp_manager

AUTH = {"Authorization": "Bearer test-control-token"}


class _Sessions:
    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}

    def get(self, session_id: str, *, strict: bool = False) -> Any:
        return self.rows.get(session_id)


class _Notifier:
    async def notify_error(self, _text: str) -> None:
        return None


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MeshDB:
    db = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    return db


@pytest.fixture
def orch(monkeypatch: pytest.MonkeyPatch) -> TaskOrchestrator:
    orch = object.__new__(TaskOrchestrator)
    orch.session_store = _Sessions()
    orch.notifier = _Notifier()
    monkeypatch.setattr(orch, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr(orch, "_clear_session_case_affiliation", lambda *a: None)
    return orch


@pytest.fixture
def client(db: MeshDB, orch: TaskOrchestrator, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "test-control-token")
    monkeypatch.setattr(control_api, "_db", lambda: db)
    return TestClient(control_api.build_control_api(orch), raise_server_exceptions=False)


def _orphans(
    db: MeshDB, orch: TaskOrchestrator, count: int, status: SessionStatus = SessionStatus.CLOSED
) -> list[str]:
    """Open Cases with a gone Manager, in the order the sweep visits them."""
    for i in range(count):
        db.open_case("obj", f"mgr-{i}", role="manager")
        orch.session_store.rows[f"mgr-{i}"] = types.SimpleNamespace(status=status)
    return [str(r["flow_run_id"]) for r in db.list_open_cases(limit=500)]


def _external(db: MeshDB, sql: str) -> None:
    conn = sqlite3.connect(str(db._path), isolation_level=None)
    try:
        conn.execute(sql)
    finally:
        conn.close()


def _fail_writes_to(db: MeshDB, case_id: str) -> None:
    _external(
        db,
        f"CREATE TRIGGER outage BEFORE UPDATE ON flow_runs WHEN NEW.flow_run_id='{case_id}' "
        "BEGIN SELECT RAISE(ABORT, 'injected outage'); END",
    )


def _status(db: MeshDB, case_id: str) -> str | None:
    return db.get_flow_run(case_id)["status"]


def _sweep(client: TestClient) -> Any:
    return client.post("/api/cases/orphans/sweep", headers=AUTH, json={})


@pytest.mark.parametrize(
    ("manager_status", "cleaned_status"),
    [(SessionStatus.CLOSED, "cancelled"), (SessionStatus.PINNED_NODE_OFFLINE, "blocked")],
    ids=["force_close", "interrupt"],
)
def test_outage_stops_the_sweep_and_keeps_what_was_done(
    db: MeshDB,
    orch: TaskOrchestrator,
    client: TestClient,
    manager_status: SessionStatus,
    cleaned_status: str,
) -> None:
    first, second, third = _orphans(db, orch, 3, manager_status)
    # An earlier interrupt means the event append cannot reveal the outage either.
    db.append_flow_event(second, "flow.interrupted", "operator", payload={"reason": "earlier"})
    _fail_writes_to(db, second)

    response = _sweep(client)

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["ok"] is False and detail["reason"] == "db_unavailable"
    assert [c["case_id"] for c in detail["cleaned"]] == [first]
    assert detail["stopped_at"] == second
    assert "1 Case was cleaned" in detail["message"]
    assert _status(db, first) == cleaned_status
    assert _status(db, second) is None and _status(db, third) is None
    assert third not in [c["case_id"] for c in detail["candidates"]]

    _external(db, "DROP TRIGGER outage")
    retry = _sweep(client)
    assert retry.status_code == 200
    assert {c["case_id"] for c in retry.json()["cleaned"]} == {second, third}


def test_outage_on_a_read_also_keeps_what_was_done(
    db: MeshDB, orch: TaskOrchestrator, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _orphans(db, orch, 2)
    real = db.case_manager_session_id

    def lookup(case_id: str) -> str | None:
        if case_id == second:
            raise sqlite3.OperationalError("disk I/O error")
        return real(case_id)

    monkeypatch.setattr(db, "case_manager_session_id", lookup)
    response = _sweep(client)
    assert response.status_code == 503
    assert [c["case_id"] for c in response.json()["detail"]["cleaned"]] == [first]


def test_refused_case_is_not_cleaned_and_does_not_stop_the_sweep(
    db: MeshDB, orch: TaskOrchestrator, client: TestClient
) -> None:
    first, second, third = _orphans(db, orch, 3)
    child = db.create_flow_run("t", "execution", parent_flow_run_id=second)

    body = _sweep(client).json()

    # The child has no Manager link, so the sweep also blocks it as an orphan.
    assert {c["case_id"] for c in body["cleaned"]} - {child} == {first, third}
    assert [c["case_id"] for c in body["refused"]] == [second]
    assert "open child" in body["refused"][0]["result"]["reason"]
    assert body["ok"] is True
    assert _status(db, second) is None


DISPOSITIONS = pytest.mark.parametrize(
    "manager_status",
    [SessionStatus.CLOSED, SessionStatus.PINNED_NODE_OFFLINE],
    ids=["force_close", "interrupt"],
)


def _interrupted(db: MeshDB, case_id: str) -> list[dict[str, Any]]:
    return db.list_flow_events_of_types(case_id, ["flow.interrupted"])


def test_blocked_status_and_its_event_are_written_together(
    db: MeshDB, orch: TaskOrchestrator, client: TestClient
) -> None:
    (case_id,) = _orphans(db, orch, 1, SessionStatus.PINNED_NODE_OFFLINE)
    _external(
        db,
        "CREATE TRIGGER outage BEFORE INSERT ON flow_events WHEN NEW.event_type='flow.interrupted' "
        "BEGIN SELECT RAISE(ABORT, 'injected outage'); END",
    )
    response = _sweep(client)
    assert response.status_code == 503
    assert response.json()["detail"]["cleaned"] == []
    assert _status(db, case_id) is None
    assert db._conn().in_transaction is False

    _external(db, "DROP TRIGGER outage")
    retry = _sweep(client).json()
    assert [c["case_id"] for c in retry["cleaned"]] == [case_id]
    assert _status(db, case_id) == "blocked"
    assert len(_interrupted(db, case_id)) == 1

    # Repeated on the blocked Case: reported, not written again.
    again = client.post(f"/api/cases/{case_id}/interrupt", headers=AUTH, json={}).json()
    assert again["ok"] is True and again["already"] is True
    assert _status(db, case_id) == "blocked"
    assert len(_interrupted(db, case_id)) == 1


def test_case_closed_during_an_interrupt_stays_closed(
    db: MeshDB, orch: TaskOrchestrator, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (case_id,) = _orphans(db, orch, 1, SessionStatus.PINNED_NODE_OFFLINE)
    db.create_flow_link(case_id, "task", "w1", "task", created_by="manager")

    async def close_meanwhile(_task_id: str) -> bool:
        return db.close_case(case_id)

    monkeypatch.setattr(orch, "_cancel_task_off_loop", close_meanwhile)
    response = client.post(f"/api/cases/{case_id}/interrupt", headers=AUTH, json={})
    assert response.status_code == 404
    assert response.json()["detail"]["reason"] == "case_closed"
    assert _status(db, case_id) == "closed"
    assert _interrupted(db, case_id) == []


@DISPOSITIONS
def test_stopped_sweep_names_the_workers_it_already_cancelled(
    db: MeshDB,
    orch: TaskOrchestrator,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    manager_status: SessionStatus,
) -> None:
    (case_id,) = _orphans(db, orch, 1, manager_status)
    for task_id in ("w1", "w2"):
        db.create_flow_link(case_id, "task", task_id, "task", created_by="manager")

    async def cancel_w1(task_id: str) -> bool:
        return task_id == "w1"

    monkeypatch.setattr(orch, "_cancel_task_off_loop", cancel_w1)
    _fail_writes_to(db, case_id)
    detail = _sweep(client).json()["detail"]
    assert detail["stopped_at"] == case_id
    assert detail["cancelled_tasks"] == ["w1"]
    assert "1 worker task of the next Case was already cancelled" in detail["message"]


@DISPOSITIONS
def test_case_closed_by_someone_else_is_skipped(
    db: MeshDB,
    orch: TaskOrchestrator,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    manager_status: SessionStatus,
) -> None:
    """It is neither cleaned by this sweep nor still open."""
    first, second = _orphans(db, orch, 2, manager_status)
    real = db.case_manager_session_id

    def lookup(case_id: str) -> str | None:
        if case_id == first and _status(db, first) != "closed":
            db.close_case(first)
        return real(case_id)

    monkeypatch.setattr(db, "case_manager_session_id", lookup)
    body = _sweep(client).json()
    assert [c["case_id"] for c in body["cleaned"]] == [second]
    assert body["refused"] == []
    assert body["skipped"] == 1
    assert _status(db, first) == "closed"


# --------------------------------------------------------------------------- #
# The other callers                                                            #
# --------------------------------------------------------------------------- #
def test_abandoned_manager_boot_logs_the_open_case_and_still_closes_the_session(
    db: MeshDB, orch: TaskOrchestrator, caplog: pytest.LogCaptureFixture
) -> None:
    case_id = db.open_case("obj", "mgr", role="manager")
    _fail_writes_to(db, case_id)
    closed: list[str] = []

    def close_session(session_id: str, backends: Any) -> Any:
        closed.append(session_id)
        return types.SimpleNamespace(ok=True)

    orch.session_service = types.SimpleNamespace(close_session=close_session)
    orch._abandon_manager_boot("mgr", case_id)
    assert "event=manager_boot_case_abandon_failed" in caplog.text
    assert closed == ["mgr"]
    assert _status(db, case_id) is None


def test_withdrawn_lineage_stays_void_until_its_case_is_really_closed(
    db: MeshDB, orch: TaskOrchestrator, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id = db.open_case("obj", "s")
    voided: list[str] = []
    row = {"id": "t1", "status": "withdrawn", "lineage_state": "void"}
    monkeypatch.setattr(db, "turn_lineage_state", lambda _t: "void")
    monkeypatch.setattr(db, "get_task", lambda _t: row)
    lineage = {"kind": "own_flow", "flow_run_id": case_id}
    monkeypatch.setattr(db, "existing_task_lineage", lambda _t: lineage)
    monkeypatch.setattr(db, "mark_lineage_voided", lambda t: voided.append(t) or True)
    _fail_writes_to(db, case_id)
    with pytest.raises(RuntimeError, match="not closed: db_unavailable"):
        orch._void_withdrawn_lineage("t1")
    assert voided == []


# --------------------------------------------------------------------------- #
# The close routes' own first read                                             #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("route", ["close", "operator-close"])
@pytest.mark.parametrize("failing_read", [1, 2], ids=["auth_read", "handler_read"])
def test_close_routes_report_an_unreadable_case_as_unavailable(
    db: MeshDB,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    failing_read: int,
) -> None:
    """Authentication reads the Case before the handler does; both must answer alike."""
    case_id = db.open_case("obj", "s")
    real, reads = db.get_flow_run, []

    def get_flow_run(flow_run_id: str) -> dict[str, Any] | None:
        reads.append(flow_run_id)
        if len(reads) == failing_read:
            raise sqlite3.OperationalError("disk I/O error")
        return real(flow_run_id)

    monkeypatch.setattr(db, "get_flow_run", get_flow_run)
    body = {"continuation_plan": "next"} if route == "close" else {}
    response = client.post(f"/api/cases/{case_id}/{route}", headers=AUTH, json=body)
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["ok"] is False and detail["reason"] == "db_unavailable"
    assert not detail.get("closed")
    assert len(reads) == failing_read
    assert _status(db, case_id) is None


def test_mcp_close_reports_the_routes_503_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def request(method: str, path: str, body: Any = None) -> Any:
        raise RuntimeError(
            f'HTTP 503 on {method} {path}: {{"detail":{{"ok":false,"reason":"db_unavailable"}}}}'
        )

    monkeypatch.setattr(mcp_manager, "_api_request", request)
    args = {"case_id": "c1", "continuation_plan": "next"}
    assert "Close UNAVAILABLE" in mcp_manager._close_case(args)

    def other(method: str, path: str, body: Any = None) -> Any:
        raise RuntimeError(f"HTTP 500 on {method} {path}: boom")

    monkeypatch.setattr(mcp_manager, "_api_request", other)
    with pytest.raises(RuntimeError, match="HTTP 500"):
        mcp_manager._close_case(args)
