"""[A130 #325] Byte caps on the result, proactive-turn and approval routes."""

import json

import pytest
from fastapi.testclient import TestClient

from src.control import control_api, task_server
from src.control.db import MeshDB
from tests.test_control_api_write import TOKEN, _StubOrchestrator

_AUTH = {"Authorization": f"Bearer {TOKEN}"}
_JSON = {"Content-Type": "application/json"}
_WORKER_CHARS = 500_000  # WORKER_MAX_OUTPUT_CHARS, per text field
_ASTRAL = "\U0001f600"  # 12 bytes once json.dumps escapes it


@pytest.fixture
def db(tmp_path, monkeypatch):
    store = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr(task_server, "get_db", lambda: store)
    monkeypatch.setattr("src.control.db.get_db", lambda: store)
    return store


@pytest.fixture
def carrier(db, monkeypatch):
    monkeypatch.setitem(
        task_server.app.dependency_overrides, task_server._require_auth, lambda: None
    )
    return TestClient(task_server.app)


@pytest.fixture
def api(db, monkeypatch):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    return TestClient(control_api.build_control_api(_StubOrchestrator()))


def _padded(body: dict, field: str, size: int) -> bytes:
    """``body`` as JSON of exactly ``size`` bytes, the difference made up in ``field``."""
    base = len(json.dumps({**body, field: ""}).encode())
    return json.dumps({**body, field: "x" * (size - base)}).encode()


def _worst_case_fields() -> dict[str, str]:
    text = _ASTRAL * _WORKER_CHARS
    return {"output": text, "raw_stdout": text, "raw_stderr": text}


def _claimed_control_task(db, task_id: str) -> None:
    db.enqueue_task(task_id, None, "node-a", "claude", "inspect", {})
    assert db.claim_task(task_id, "node-a")


def test_worst_case_worker_result_is_accepted(db, carrier):
    _claimed_control_task(db, "big")
    body = json.dumps({"node_id": "node-a", "success": True, **_worst_case_fields()}).encode()
    assert len(body) > 18_000_000

    response = carrier.post("/tasks/big/result", content=body, headers=_JSON)

    assert response.status_code == 200, response.text
    assert db.get_task("big")["status"] == "completed"


@pytest.mark.parametrize(
    "path", ["/tasks/t1/result", "/sessions/s1/proactive-turn"], ids=["result", "proactive"]
)
def test_carrier_body_cap(db, carrier, path):
    cap = task_server._WORKER_RESULT_BODY_CAP
    body = {"node_id": "node-a", "session_id": "s1", "success": True}

    under = carrier.post(path, content=_padded(body, "output", cap), headers=_JSON)
    over = carrier.post(path, content=_padded(body, "output", cap + 1), headers=_JSON)

    assert under.status_code == 404, under.text[:200]  # read, parsed, no such row
    assert over.status_code == 413


def test_worker_bounds_proactive_output(monkeypatch):
    from src.worker.agent import WorkerAgent

    sent: list[dict] = []

    class Http:
        def post(self, _path, body, **_kwargs):
            sent.append(body)

    class Outcome:
        output = "y" * (_WORKER_CHARS + 10_000)
        late_managed = False

    worker = WorkerAgent.__new__(WorkerAgent)
    worker._http = Http()
    worker.cfg = type("Cfg", (), {"node_id": "node-a"})()
    worker._deliver_proactive_turn("s1", Outcome())

    assert len(sent[0]["output"]) < _WORKER_CHARS + 200


def test_approval_request_cap(api):
    cap = control_api._APPROVAL_REQUEST_BODY_MAX_BYTES
    headers = {**_AUTH, **_JSON}

    under = api.post(
        "/api/approvals",
        content=_padded({"action": "deploy"}, "requested_by", cap),
        headers=headers,
    )
    over = api.post(
        "/api/approvals",
        content=_padded({"action": "deploy"}, "requested_by", cap + 1),
        headers=headers,
    )

    assert under.status_code == 200, under.text[:200]
    assert over.status_code == 413


def test_approval_resolve_cap(api):
    cap = control_api._APPROVAL_RESOLVE_BODY_MAX_BYTES
    headers = {**_AUTH, **_JSON}
    created = api.post("/api/approvals", json={"action": "deploy"}, headers=_AUTH).json()
    path = f"/api/approvals/{created['approval']['id']}/resolve"
    decision = {"decision": "approved"}

    over = api.post(path, content=_padded(decision, "resolved_by", cap + 1), headers=headers)
    under = api.post(path, content=_padded(decision, "resolved_by", cap), headers=headers)

    assert over.status_code == 413
    assert under.status_code == 200, under.text[:200]
