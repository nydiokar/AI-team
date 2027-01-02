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
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 63
        assert upgraded.get_approval("appr_old")["status"] == "pending"
        assert conn.execute("SELECT COUNT(*) FROM request_keys").fetchone()[0] == 0
    finally:
        upgraded.close()


# --- sessions -----------------------------------------------------------------


def _create(client: TestClient, key: str | None, repo: Any, **extra: Any):
    body = {"backend": "claude", "repo_path": str(repo), **extra}
    return client.post("/api/sessions", headers=_headers(key), json=body)


def _session_count() -> int:
    return _rows("SELECT COUNT(*) FROM sessions")[0][0]


def _fail_create(orch: _Orchestrator, monkeypatch, after: bool) -> None:
    """The create dies once, before or after the session is stored."""
    real = orch.session_service.create_session

    def dies(**kwargs: Any) -> Any:
        monkeypatch.setattr(orch.session_service, "create_session", real)
        if after:
            real(**kwargs)
        raise RuntimeError("gateway died")

    monkeypatch.setattr(orch.session_service, "create_session", dies)


def test_session_repeat_after_restart_returns_the_stored_answer(tmp_path) -> None:
    first = _create(_client(), "s1", tmp_path)

    again = _create(_restart(), "s1", tmp_path)

    assert again.status_code == 200
    assert again.json() == first.json()
    assert _session_count() == 1


def test_session_concurrent_repeats_wait_for_the_first(tmp_path, monkeypatch) -> None:
    orch = _Orchestrator()
    client = _client(orch)
    db_module.get_db()
    real = orch.session_service.create_session
    entered, go = threading.Event(), threading.Event()

    def slow(**kwargs: Any) -> Any:
        entered.set()
        assert go.wait(10)
        return real(**kwargs)

    monkeypatch.setattr(orch.session_service, "create_session", slow)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_create, client, "s1", tmp_path)
        assert entered.wait(10)
        second = pool.submit(_create, client, "s1", tmp_path)
        assert not second.done()
        # The reservation is durable while the side effect is still running.
        assert _rows("SELECT state FROM request_keys")[0][0] == "reserved"
        go.set()
        assert first.result().json() == second.result().json()
    assert _session_count() == 1


def test_session_made_before_a_crash_is_found_by_the_repeat(tmp_path, monkeypatch) -> None:
    orch = _Orchestrator()
    client = _client(orch)
    _fail_create(orch, monkeypatch, after=True)
    assert _create(client, "s1", tmp_path).status_code == 500
    made = _rows("SELECT session_id FROM sessions")[0][0]

    again = _create(_restart(), "s1", tmp_path)

    assert again.status_code == 200
    assert again.json()["session"]["session_id"] == made
    assert _session_count() == 1
    assert _rows("SELECT state FROM request_keys")[0][0] == "completed"


def test_session_unfinished_and_not_found_is_not_run_again(tmp_path, monkeypatch) -> None:
    orch = _Orchestrator()
    client = _client(orch)
    _fail_create(orch, monkeypatch, after=False)
    assert _create(client, "s1", tmp_path).status_code == 500

    again = _create(_restart(), "s1", tmp_path)

    assert again.status_code == 409
    assert again.json()["detail"]["reason"] == "request_key_unfinished"
    assert "session_id" not in again.json()["detail"]
    assert _session_count() == 0


def test_session_refusal_that_changed_nothing_releases_the_key(tmp_path) -> None:
    client = _client()
    bad = _create(client, "s1", tmp_path, backend="nope")
    assert bad.json()["detail"]["reason"] == "unknown_backend"

    corrected = _create(client, "s1", tmp_path)

    assert corrected.status_code == 200
    assert _session_count() == 1
    assert _rows("SELECT state FROM request_keys")[0][0] == "completed"


def test_session_unknown_write_outcome_keeps_the_reservation(tmp_path, monkeypatch) -> None:
    from src.services.session_service import CommandResult

    orch = _Orchestrator()
    client = _client(orch)
    monkeypatch.setattr(
        orch.session_service,
        "create_session",
        lambda **_: CommandResult(False, reason="outcome_unknown"),
    )
    assert _create(client, "s1", tmp_path).status_code >= 400

    again = _create(_restart(), "s1", tmp_path)

    assert again.json()["detail"]["reason"] == "request_key_unfinished"
    assert _session_count() == 0


def test_session_same_key_other_body_is_refused(tmp_path) -> None:
    client = _client()
    assert _create(client, "s1", tmp_path).status_code == 200

    other = _create(_restart(), "s1", tmp_path, model="opus")

    assert other.json()["detail"]["reason"] == "request_key_reused"
    assert _session_count() == 1


def test_session_without_a_key_is_made_each_time(tmp_path) -> None:
    client = _client()
    _create(client, None, tmp_path)
    _create(client, None, tmp_path)
    assert _session_count() == 2
    assert _rows("SELECT COUNT(*) FROM request_keys")[0][0] == 0


def test_session_with_a_key_and_no_database_does_nothing(tmp_path, monkeypatch) -> None:
    orch = _Orchestrator()
    client = _client(orch)
    calls: list[Any] = []
    monkeypatch.setattr(orch.session_service, "create_session", lambda **kw: calls.append(kw))
    monkeypatch.setattr("src.control.routes._request_keys.get_db", lambda: None)

    refused = _create(client, "s1", tmp_path)

    assert refused.status_code == 503
    assert refused.json()["detail"]["reason"] == "request_key_store_unavailable"
    assert calls == []


# --- Manager invoke -----------------------------------------------------------


class _ManagerOrchestrator(_Orchestrator):
    """The real ``invoke_manager`` steps that matter here: session, Case, first turn."""

    def __init__(self) -> None:
        super().__init__()
        self.invoked: list[dict[str, Any]] = []
        self.refusal: str = ""
        self.dies_after_case: bool = False
        self.carrier_missing: bool = False
        self.undo_works: bool = True

    async def invoke_manager(self, **kwargs: Any) -> dict[str, Any]:
        self.invoked.append(kwargs)
        if self.refusal:
            return {"ok": False, "reason": self.refusal}
        session = self.session_service.create_session(
            backend="claude",
            repo_path=kwargs["repo_path"],
            session_id=kwargs.get("new_session_id"),
            bind_chat=False,
        ).session
        if self.carrier_missing:
            from src.control.turn_queue import BackingStoreError

            # Refused before the Case: the session is closed again.
            if self.undo_works:
                self.session_service.close_session(session.session_id)
            raise BackingStoreError("no carrier")
        db_module.get_db().set_session_case(session.session_id, "case-1", role="manager")
        if self.dies_after_case:
            raise RuntimeError("gateway died")
        return {"ok": True, "session_id": session.session_id, "case_id": "case-1", "task_id": "t1"}


def _invoke(client: TestClient, key: str | None, repo: Any, objective: str = "ship it"):
    body = {"objective": objective, "repo_path": str(repo)}
    return client.post("/api/manager", headers=_headers(key), json=body)


def test_manager_repeat_after_restart_returns_the_stored_answer(tmp_path) -> None:
    first = _invoke(_client(_ManagerOrchestrator()), "m1", tmp_path)
    orch = _ManagerOrchestrator()

    again = _invoke(_restart(orch), "m1", tmp_path)

    assert again.status_code == 200
    assert again.json() == first.json()
    assert orch.invoked == []
    assert _session_count() == 1


def test_manager_left_unfinished_is_not_invoked_again(tmp_path) -> None:
    orch = _ManagerOrchestrator()
    orch.dies_after_case = True
    assert _invoke(_client(orch), "m1", tmp_path).status_code == 500
    made = _rows("SELECT session_id FROM sessions")[0][0]
    after = _ManagerOrchestrator()

    again = _invoke(_restart(after), "m1", tmp_path)

    assert again.status_code == 409
    detail = again.json()["detail"]
    assert detail["reason"] == "request_key_unfinished"
    assert (detail["session_id"], detail["case_id"]) == (made, "case-1")
    assert after.invoked == []


def test_manager_refusal_before_anything_releases_the_key(tmp_path) -> None:
    orch = _ManagerOrchestrator()
    client = _client(orch)
    orch.refusal = "manager_backend_unsupported"
    assert _invoke(client, "m1", tmp_path).status_code == 422

    orch.refusal = ""
    assert _invoke(client, "m1", tmp_path).status_code == 200


def test_manager_refusal_after_side_effects_keeps_the_reservation(tmp_path) -> None:
    orch = _ManagerOrchestrator()
    client = _client(orch)
    orch.refusal = "open_case_failed"
    assert _invoke(client, "m1", tmp_path).status_code == 503

    orch.refusal = ""
    again = _invoke(client, "m1", tmp_path)

    assert again.json()["detail"]["reason"] == "request_key_unfinished"
    assert len(orch.invoked) == 1


@pytest.mark.parametrize("undo_works", [True, False])
def test_manager_typed_refusal_releases_the_key_only_when_undone(tmp_path, undo_works) -> None:
    orch = _ManagerOrchestrator()
    client = _client(orch)
    orch.carrier_missing, orch.undo_works = True, undo_works
    assert _invoke(client, "m1", tmp_path).status_code == 503

    orch.carrier_missing = False
    again = _invoke(client, "m1", tmp_path)

    assert again.status_code == (200 if undo_works else 409)
    assert len(orch.invoked) == (2 if undo_works else 1)


def test_manager_same_key_other_body_is_refused(tmp_path) -> None:
    orch = _ManagerOrchestrator()
    client = _client(orch)
    assert _invoke(client, "m1", tmp_path).status_code == 200

    other = _invoke(client, "m1", tmp_path, objective="something else")

    assert other.json()["detail"]["reason"] == "request_key_reused"
    assert len(orch.invoked) == 1


def test_manager_without_a_key_is_invoked_as_before(tmp_path) -> None:
    orch = _ManagerOrchestrator()
    assert _invoke(_client(orch), None, tmp_path).status_code == 200
    assert "new_session_id" not in orch.invoked[0]


def test_manager_with_a_key_and_no_database_does_nothing(tmp_path, monkeypatch) -> None:
    orch = _ManagerOrchestrator()
    client = _client(orch)
    monkeypatch.setattr("src.control.routes._request_keys.get_db", lambda: None)

    assert _invoke(client, "m1", tmp_path).status_code == 503
    assert orch.invoked == []


def test_invoke_manager_creates_the_session_it_was_told_to(tmp_path) -> None:
    import asyncio

    from src.orchestrator import TaskOrchestrator

    seen: dict[str, Any] = {}

    class _Sessions:
        def create_session(self, **kwargs: Any) -> Any:
            seen.update(kwargs)
            return type("R", (), {"ok": False, "reason": "unknown_backend", "session": None})()

    orch = TaskOrchestrator.__new__(TaskOrchestrator)
    orch.session_service = _Sessions()
    asyncio.run(
        orch.invoke_manager("obj", repo_path=str(tmp_path), node_id="n1", new_session_id="abc")
    )

    assert seen["session_id"] == "abc"


# --- unknown model (#475) -----------------------------------------------------


def test_refused_model_on_session_create_releases_the_key(tmp_path) -> None:
    client = _client()
    body = {"backend": "claude", "repo_path": str(tmp_path), "model": "claude-sonnet-5-6"}

    refused = client.post("/api/sessions", headers=_headers("s1"), json=body)

    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert detail["reason"] == "unknown_model"
    assert "sonnet, opus, haiku, fable" in detail["detail"]
    assert _session_count() == 0
    corrected = client.post("/api/sessions", headers=_headers("s1"), json={**body, "model": "opus"})
    assert corrected.status_code == 200
    assert corrected.json()["session"]["model"] == "opus"
    assert _session_count() == 1


def test_manager_unknown_model_stores_nothing_and_releases_the_key(tmp_path) -> None:
    from src.orchestrator import TaskOrchestrator

    orch = TaskOrchestrator.__new__(TaskOrchestrator)
    orch.session_service = SessionService(SessionStore(), repo_path_validator=lambda _p: None)
    body = {"objective": "ship it", "repo_path": str(tmp_path), "model": "claude-haiku-5-5"}

    refused = _client(orch).post("/api/manager", headers=_headers("m1"), json=body)

    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert detail["reason"] == "unknown_model"
    assert "sonnet, opus, haiku, fable" in detail["detail"]
    assert _session_count() == 0
    # The same key works once the model is corrected.
    again = _invoke(_client(_ManagerOrchestrator()), "m1", tmp_path)
    assert again.status_code == 200
