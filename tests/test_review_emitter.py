"""M3.2 slice 1 — review.* verdict emitter tests (no network, no paid CLI).

HERMETIC: the MCP tool surface is imported directly (like test_mcp_manager); the
Control API route runs over a real temp MeshDB + a real ``record_review`` seam via
the FastAPI TestClient (like test_control_api_flows); the close-gate is exercised at
the db level on a real temp MeshDB (like test_case_closure).

Proves:
  (a) 'record_review' is a registered Manager tool;
  (b) POST /api/cases/{id}/review appends the correct review.* event per verdict;
  (c) db.close_case refuses on an unresolved rework, closes after a later accept OR waive.

Run: `pytest tests/test_review_emitter.py -q`
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from starlette.requests import Request

import src.control.db as db_mod
from src.control import control_api
from src.control.db import CaseCloseBlocked, MeshDB
from src.orchestrator import TaskOrchestrator
from src.services.session_service import SessionService
from src.services.session_store import SessionStore

# Import the MCP tool surface the same hermetic way test_mcp_manager does.
os.environ["AI_TEAM_ENV_FILE"] = "/nonexistent/mcp_manager_test.env"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
mcp_manager = importlib.import_module("mcp_manager")


TOKEN = "test-control-token"


# ---------------------------------------------------------------------------
# (a) record_review is a registered Manager tool
# ---------------------------------------------------------------------------


def test_record_review_registered_in_tools():
    names = {t["name"] for t in mcp_manager._TOOLS}
    assert "record_review" in names
    assert "record_review" in mcp_manager._TOOL_IMPLS
    tool = next(t for t in mcp_manager._TOOLS if t["name"] == "record_review")
    assert set(tool["inputSchema"]["required"]) == {"case_id", "verdict"}


def test_record_review_rejects_bad_verdict():
    with pytest.raises(ValueError):
        mcp_manager._record_review({"case_id": "c-1", "verdict": "nope"})


# ---------------------------------------------------------------------------
# Control API fixtures (real seam over a real temp db)
# ---------------------------------------------------------------------------


class _StubOrchestrator:
    def __init__(self) -> None:
        self.session_service = SessionService(SessionStore(), repo_path_validator=lambda _p: None)

    # Bind the real orchestrator seam (uses get_db(), patched below).
    record_review = TaskOrchestrator.record_review


@pytest.fixture
def db(tmp_path):
    return MeshDB(str(tmp_path / "mesh.db"))


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    return TestClient(control_api.build_control_api(_StubOrchestrator()))


def _auth():
    return {"Authorization": f"Bearer {TOKEN}"}


# ---------------------------------------------------------------------------
# (b) route appends the correct review.* event per verdict
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "verdict,event_type",
    [
        ("accepted", "review.accepted"),
        ("rework_requested", "review.rework_requested"),
        ("waived", "review.waived"),
    ],
)
def test_review_route_appends_event(monkeypatch, client, db, verdict, event_type):
    fid = db.open_case("obj", f"sess-{verdict}")

    r = client.post(
        f"/api/cases/{fid}/review",
        json={"verdict": verdict, "reason": "why"},
        headers=_auth(),
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert r.json()["event_type"] == event_type

    events = [e for e in db.list_flow_events(fid) if e["event_type"] == event_type]
    assert len(events) == 1
    import json as _json

    payload = _json.loads(events[0]["payload_json"])
    assert payload == {"verdict": verdict, "reason": "why"}
    assert events[0]["actor"] == "manager"


def test_review_route_tags_task_id(monkeypatch, client, db):
    # A verdict carrying task_id is TAGGED to that worker task (entity_type='task',
    # entity_id=task_id) — the consumption signal the Wake-Dispatcher reads — while
    # the payload stays the same compact {verdict, reason}.
    fid = db.open_case("obj", "sess-tag")
    r = client.post(
        f"/api/cases/{fid}/review",
        json={"verdict": "accepted", "reason": "ok", "task_id": "task_abc123"},
        headers=_auth(),
    )
    assert r.status_code == 200, r.text
    ev = [e for e in db.list_flow_events(fid) if e["event_type"] == "review.accepted"]
    assert len(ev) == 1
    assert ev[0]["entity_type"] == "task"
    assert ev[0]["entity_id"] == "task_abc123"
    import json as _json

    assert _json.loads(ev[0]["payload_json"]) == {"verdict": "accepted", "reason": "ok"}


def test_review_route_untagged_is_case_level(monkeypatch, client, db):
    # Omitting task_id records a Case-level review exactly as before — no entity tag,
    # so pre-tagging behaviour is byte-identical and the wake optimisation is inert.
    fid = db.open_case("obj", "sess-notag")
    r = client.post(
        f"/api/cases/{fid}/review",
        json={"verdict": "accepted", "reason": "ok"},
        headers=_auth(),
    )
    assert r.status_code == 200, r.text
    ev = [e for e in db.list_flow_events(fid) if e["event_type"] == "review.accepted"]
    assert len(ev) == 1
    assert ev[0]["entity_id"] is None


def test_review_route_idempotency_key_dedupes_retry(monkeypatch, client, db):
    fid = db.open_case("obj", "sess-idem")
    endpoint = next(
        r.endpoint
        for r in iter_route_contexts(client.app.routes)
        if getattr(r, "path", "") == "/api/cases/{case_id}/review"
    )
    body = control_api.CaseReviewBody(
        verdict="accepted",
        reason="ok",
        task_id="task_abc123",
    )

    first = endpoint(
        fid, body, request=Request({"type": "http"}), idempotency_key="review-case-task-verdict"
    )
    second = endpoint(
        fid, body, request=Request({"type": "http"}), idempotency_key="review-case-task-verdict"
    )

    assert first.status_code == 200, first.body
    assert second.status_code == 200, second.body
    assert first.body == second.body
    events = [e for e in db.list_flow_events(fid) if e["event_type"] == "review.accepted"]
    assert len(events) == 1


def test_review_route_db_failure_is_structured_retryable(monkeypatch, db):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(control_api, "_db", lambda: db)

    class _FailingOrchestrator(_StubOrchestrator):
        def record_review(self, *args, **kwargs):
            raise RuntimeError("database is locked")

    client = TestClient(control_api.build_control_api(_FailingOrchestrator()))
    fid = db.open_case("obj", "sess-fail")

    endpoint = next(
        r.endpoint
        for r in iter_route_contexts(client.app.routes)
        if getattr(r, "path", "") == "/api/cases/{case_id}/review"
    )
    r = endpoint(
        fid,
        control_api.CaseReviewBody(verdict="accepted", reason="ok"),
        request=Request({"type": "http"}),
        idempotency_key=None,
    )

    assert r.status_code == 503
    import json as _json

    assert _json.loads(r.body) == {
        "ok": False,
        "reason": "review_write_failed",
        "retryable": True,
        "error": "database is locked",
    }
    assert [e for e in db.list_flow_events(fid) if e["event_type"].startswith("review.")] == []


def test_review_route_surrogate_reason_does_not_500(monkeypatch, client, db):
    # A reason carrying a lone UTF-16 surrogate (mojibake in a Manager verdict) must
    # NOT crash the response renderer into a 500. pydantic rejects the un-encodable
    # string, but the custom RequestValidationError handler renders a clean 422 with
    # the surrogate scrubbed — never a panic (§7 malformed-input service boundary).
    fid = db.open_case("obj", "sess-surrogate")
    # Faithful wire shape: the MCP client json.dumps() with ensure_ascii=True, so the
    # surrogate travels as a \\udc81 escape and the server's json.loads reconstructs
    # the lone surrogate — exactly the path that crashed the default 422 renderer.
    import json as _json

    raw = _json.dumps({"verdict": "accepted", "reason": "flow-sizing \udc81 verdict"})
    r = client.post(
        f"/api/cases/{fid}/review",
        content=raw.encode("ascii"),
        headers={**_auth(), "Content-Type": "application/json"},
    )
    assert r.status_code == 422, r.status_code
    # The response body is itself encodable (the crash was in encoding the echo).
    assert r.content.decode("utf-8")


def test_review_route_invalid_verdict_422(monkeypatch, client, db):
    fid = db.open_case("obj", "sess-x")
    r = client.post(f"/api/cases/{fid}/review", json={"verdict": "bogus"}, headers=_auth())
    assert r.status_code == 422


def test_review_route_requires_token(monkeypatch, client, db):
    fid = db.open_case("obj", "sess-x")
    assert client.post(f"/api/cases/{fid}/review", json={"verdict": "accepted"}).status_code in (
        401,
        403,
    )


# ---------------------------------------------------------------------------
# (c) close-gate: refuse on unresolved rework; close after later accept OR waive
# ---------------------------------------------------------------------------


def test_close_blocked_by_unresolved_rework(monkeypatch, tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    fid = db.open_case("obj", "sess-1")
    db.append_flow_event(
        fid,
        "review.rework_requested",
        "manager",
        payload={"verdict": "rework_requested", "reason": "fix it"},
    )
    with pytest.raises(CaseCloseBlocked):
        db.close_case(fid)


def test_close_allowed_after_later_accept(monkeypatch, tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    fid = db.open_case("obj", "sess-1")
    db.append_flow_event(
        fid, "review.rework_requested", "manager", payload={"verdict": "rework_requested"}
    )
    db.append_flow_event(fid, "review.accepted", "manager", payload={"verdict": "accepted"})
    assert db.close_case(fid) is True


def test_close_remains_blocked_after_unrelated_task_accept(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    fid = db.open_case("obj", "sess-1")
    db.append_flow_event(
        fid,
        "review.rework_requested",
        "manager",
        payload={"verdict": "rework_requested", "reason": "repair obligation A"},
    )
    # `record_review` currently permits an unassigned task id. This reproduces the
    # cross-scope case explicitly; P2 must bind every accepted review to a current
    # Case obligation and submission before allowing it to supersede anything.
    assert db.assignment_for_turn("unrelated-task") is None
    db.append_flow_event(
        fid,
        "review.accepted",
        "manager",
        entity_type="task",
        entity_id="unrelated-task",
        payload={"verdict": "accepted", "reason": "task B is acceptable"},
    )

    brief = db.get_case_brief(fid)
    assert brief["latest_review"]["verdict"] == "rework_requested"
    with pytest.raises(CaseCloseBlocked, match="unresolved rework"):
        db.close_case(fid)


def test_close_allowed_after_later_waive(monkeypatch, tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    fid = db.open_case("obj", "sess-1")
    db.append_flow_event(
        fid, "review.rework_requested", "manager", payload={"verdict": "rework_requested"}
    )
    db.append_flow_event(
        fid, "review.waived", "manager", payload={"verdict": "waived", "reason": "ok"}
    )
    assert db.close_case(fid) is True
