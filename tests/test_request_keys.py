"""#452 C2 — Idempotency-Key answers that survive a lost answer and a gateway restart.

A restart is simulated by dropping the process-wide MeshDB and building a new app over
the same database file.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.control import control_api
from src.control import db as db_module
from src.services.session_service import SessionService
from src.services.session_store import SessionStore

TOKEN = "test-dashboard-token"
WORKER = "test-worker-token"


class _Orchestrator:
    def __init__(self) -> None:
        self.session_service = SessionService(SessionStore(), repo_path_validator=lambda _p: None)


@pytest.fixture(autouse=True)
def _tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(control_api, "_worker_token", lambda: WORKER)


def _client(orch: Any = None) -> TestClient:
    return TestClient(
        control_api.build_control_api(orch or _Orchestrator()), raise_server_exceptions=False
    )


def _restart(orch: Any = None) -> TestClient:
    old = db_module._db_instance
    if old is not None:
        old.close()
    db_module._db_instance = None
    return _client(orch)


def _headers(key: str | None = None, token: str = TOKEN) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _rows(sql: str, *params: Any) -> list[Any]:
    return db_module.get_db()._conn().execute(sql, params).fetchall()


def _execute(sql: str, *params: Any) -> None:
    db_module.get_db()._conn().execute(sql, params)


# --- approvals ----------------------------------------------------------------

APPROVAL = {"action": "deploy", "session_id": "sess-1", "requested_by": "agent"}


@pytest.fixture
def requested(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every ``approval.requested`` emitted."""
    from src.services.workflow_service import WorkflowService

    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        WorkflowService, "approval_requested", lambda self, **kwargs: seen.append(kwargs)
    )
    return seen


def _ask(client: TestClient, key: str | None, body: dict[str, Any] | None = None, **kw: Any):
    return client.post("/api/approvals", headers=_headers(key, **kw), json=body or APPROVAL)


def _approval_count() -> int:
    return _rows("SELECT COUNT(*) FROM approvals")[0][0]


def test_approval_repeat_after_restart_returns_it_as_it_is_now(requested) -> None:
    client = _client()
    first = _ask(client, "k1").json()["approval"]
    client.post(
        f"/api/approvals/{first['id']}/resolve",
        headers=_headers(),
        json={"decision": "rejected", "resolved_by": "op"},
    )

    again = _ask(_restart(), "k1")

    assert again.status_code == 200
    assert again.json()["approval"]["id"] == first["id"]
    assert again.json()["approval"]["status"] == "rejected"
    assert _approval_count() == 1
    assert len(requested) == 1


def test_approval_concurrent_callers_of_two_apps_make_one(requested) -> None:
    # Two apps share no in-process lock: only the database can serialize them.
    clients = [_client(), _client()]
    db_module.get_db()
    barrier = threading.Barrier(8)

    def call(n: int) -> str:
        barrier.wait()
        return _ask(clients[n % 2], "race").json()["approval"]["id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = set(pool.map(call, range(8)))

    assert len(ids) == 1
    assert _approval_count() == 1
    assert len(requested) == 1


def test_approval_same_key_other_body_is_refused(requested) -> None:
    client = _client()
    assert _ask(client, "k1").status_code == 200

    other = _ask(_restart(), "k1", {**APPROVAL, "action": "delete"})

    assert other.status_code == 409
    assert other.json()["detail"]["reason"] == "request_key_reused"
    assert _approval_count() == 1


def test_approval_repeat_after_commit_of_unknown_outcome(
    requested, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client()
    db_module.get_db()
    real_commit = db_module._commit

    def commit_then_fail(conn: Any) -> None:
        monkeypatch.setattr(db_module, "_commit", real_commit)
        real_commit(conn)
        err = db_module.sqlite3.OperationalError("disk I/O error")
        err.add_note(db_module._COMMIT_OUTCOME_UNKNOWN)
        raise err

    monkeypatch.setattr(db_module, "_commit", commit_then_fail)
    lost = _ask(client, "k1")
    assert lost.json()["detail"]["reason"] == "outcome_unknown"

    again = _ask(_restart(), "k1")

    assert again.status_code == 200
    assert _approval_count() == 1


def test_approval_and_key_are_stored_together_or_not_at_all(
    requested, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client()
    db_module.get_db()
    real_commit = db_module._commit

    def crash(conn: Any) -> None:
        monkeypatch.setattr(db_module, "_commit", real_commit)
        raise db_module.sqlite3.OperationalError("killed before commit")

    monkeypatch.setattr(db_module, "_commit", crash)
    assert _ask(client, "k1").status_code == 503
    assert _approval_count() == 0
    assert _rows("SELECT COUNT(*) FROM request_keys")[0][0] == 0

    assert _ask(_restart(), "k1").status_code == 200
    assert _approval_count() == 1
    assert _rows("SELECT COUNT(*) FROM request_keys")[0][0] == 1


def test_approval_without_a_key_is_made_each_time(requested) -> None:
    client = _client()
    assert (
        _ask(client, None).json()["approval"]["id"] != _ask(client, None).json()["approval"]["id"]
    )
    assert _rows("SELECT COUNT(*) FROM request_keys")[0][0] == 0


def test_approval_key_of_another_credential_is_separate(requested) -> None:
    client = _client()
    mine = _ask(client, "k1").json()["approval"]

    theirs = _ask(client, "k1", {**APPROVAL, "action": "delete"}, token=WORKER)

    assert theirs.status_code == 200
    assert theirs.json()["approval"]["id"] != mine["id"]
    stored = " ".join(str(tuple(row)) for row in _rows("SELECT * FROM request_keys"))
    assert TOKEN not in stored and WORKER not in stored


def test_approval_overlong_key_is_refused(requested) -> None:
    assert _ask(_client(), "k" * 257).status_code == 422
    assert _approval_count() == 0


def test_completed_keys_are_kept_seven_days_and_reservations_for_ever(requested) -> None:
    client = _client()
    young = _ask(client, "young").json()["approval"]["id"]
    old = _ask(client, "old").json()["approval"]["id"]
    _ask(client, "stuck")
    now = datetime.now(tz=UTC)
    age = "UPDATE request_keys SET updated_at = ?, state = ? WHERE key = ?"
    _execute(age, (now - timedelta(days=6)).isoformat(), "completed", "young")
    _execute(age, (now - timedelta(days=8)).isoformat(), "completed", "old")
    _execute(age, (now - timedelta(days=400)).isoformat(), "reserved", "stuck")

    assert _ask(client, "young").json()["approval"]["id"] == young
    assert _ask(client, "old").json()["approval"]["id"] != old
    assert _rows("SELECT state FROM request_keys WHERE key = 'stuck'")[0][0] == "reserved"


def test_upgrade_from_version_60_keeps_the_approvals(historical_mesh_db, tmp_path) -> None:
    path = str(tmp_path / "v60.db")
    old = historical_mesh_db(path, 60)
    old.create_approval(approval_id="appr_old", action="deploy")
    old.close()

    upgraded = db_module.MeshDB(path)
    try:
        conn = upgraded._conn()
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 61
        assert upgraded.get_approval("appr_old")["status"] == "pending"
        assert conn.execute("SELECT COUNT(*) FROM request_keys").fetchone()[0] == 0
    finally:
        upgraded.close()
