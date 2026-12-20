"""U1 — embedded Control API tests (no network, no paid backend).

The Control API is built from a live orchestrator (build_control_api), so its
read handlers call orchestrator.session_service directly instead of side-reading
files. These tests use a minimal stand-in orchestrator wrapping the real
SessionService over an isolated store (conftest), plus the real DB for
tasks/nodes — mirroring test_dashboard.py's coverage on the new in-process surface.
"""

import httpx
import pytest
from fastapi.testclient import TestClient

from src.control import control_api
from src.services.session_service import CommandResult, SessionService
from src.services.session_store import SessionStore
from tests.stage8a_legacy import claim_pre_cutover, enqueue_pre_cutover

TOKEN = "test-control-token"


class _StubOrchestrator:
    """Minimal orchestrator: only what the read handlers touch (session_service)."""

    def __init__(self) -> None:
        self.session_service = SessionService(SessionStore(), repo_path_validator=lambda _p: None)
        self.quota_coordinator = None


@pytest.fixture
def orch():
    return _StubOrchestrator()


@pytest.fixture
def client(monkeypatch, orch):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    return TestClient(control_api.build_control_api(orch))


def _auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    "active,totals,state",
    [
        (True, {}, "pending"),
        (False, {}, "unavailable"),
        (True, {"input": 10, "output": 2}, "partial"),
        (False, {"input": 0, "output": 0}, "recorded"),
    ],
)
def test_session_usage_distinguishes_unknown_from_recorded_zero(
    client, monkeypatch, active, totals, state
):
    from contextlib import nullcontext
    from types import SimpleNamespace

    db = SimpleNamespace(
        read_snapshot=nullcontext,
        get_session_token_totals=lambda ids: {"usage-session": totals} if totals else {},
        live_task_sessions=lambda ids: {"usage-session"} if active else set(),
        session_usage_incomplete=lambda sid: False,
        session_provider_cost=lambda sid: {
            "usd": None,
            "priced_turns": 0,
            "turns": 0,
            "coverage": "partial",
        },
    )
    monkeypatch.setattr(control_api, "_db", lambda: db)
    response = client.get("/api/sessions/usage-session/usage", headers=_auth())
    assert response.status_code == 200
    assert response.json()["usage_state"] == state
    assert response.json()["tokens"]["total"] == sum(totals.values())
    if state in ("pending", "unavailable"):
        assert response.json()["cost"]["known"] is False


def test_messages_reports_unavailable_enrolled_recovery(client, monkeypatch):
    from src.control import transcript

    def unavailable(*args, **kwargs):
        raise transcript.TranscriptRecoveryUnavailable

    monkeypatch.setattr(transcript, "get_transcript", unavailable)
    response = client.get("/api/sessions/recovery/messages", headers=_auth())
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "transcript_recovery_unavailable"


def test_session_usage_db_failure_is_not_zero_spend(client, monkeypatch):
    monkeypatch.setattr(control_api, "_db", lambda: None)
    response = client.get("/api/sessions/usage-session/usage", headers=_auth())
    assert response.status_code == 503


def test_session_usage_bounds_path_identity(client):
    assert client.get(f"/api/sessions/{'x' * 129}/usage", headers=_auth()).status_code == 422


def test_session_usage_limits_concurrent_reads(client, monkeypatch):
    from src.control.routes.sessions import _USAGE_READ_SLOTS

    for _ in range(4):
        assert _USAGE_READ_SLOTS.acquire(blocking=False)
    try:
        assert client.get("/api/sessions/s/usage", headers=_auth()).status_code == 429
    finally:
        for _ in range(4):
            _USAGE_READ_SLOTS.release()


# --- auth -------------------------------------------------------------------


def test_health_is_open(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_api_requires_token(client):
    assert client.get("/api/sessions").status_code in (401, 403)


def test_api_rejects_bad_token(client):
    assert client.get("/api/sessions", headers=_auth("wrong")).status_code == 401


def test_missing_server_token_is_500(monkeypatch, orch):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "")
    c = TestClient(control_api.build_control_api(orch))
    assert c.get("/api/sessions", headers=_auth("anything")).status_code == 500


def test_mesh_worker_token_is_accepted_as_alternate(monkeypatch, orch):
    """A node-spawned Manager holds the shared mesh WORKER_TOKEN (not the
    gateway-local dashboard token). The control API must accept it so the Manager
    can reach the control API without the operator distributing the dashboard token
    to each node."""
    worker_token = "mesh-worker-secret"
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(control_api, "_worker_token", lambda: worker_token)
    c = TestClient(control_api.build_control_api(orch))
    # Both mesh-internal secrets authenticate.
    assert c.get("/api/sessions", headers=_auth(TOKEN)).status_code == 200
    assert c.get("/api/sessions", headers=_auth(worker_token)).status_code == 200
    # A non-matching token is still rejected.
    assert c.get("/api/sessions", headers=_auth("neither")).status_code == 401


def test_no_worker_token_only_dashboard_accepted(monkeypatch, orch):
    """When no mesh WORKER_TOKEN is configured, only the dashboard token is
    accepted — the fallback never opens access to an empty value."""
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(control_api, "_worker_token", lambda: "")
    c = TestClient(control_api.build_control_api(orch))
    assert c.get("/api/sessions", headers=_auth(TOKEN)).status_code == 200
    assert c.get("/api/sessions", headers=_auth("wrong")).status_code == 401


# --- runtime flags -----------------------------------------------------------


def test_flags_endpoint_lists_env_fallback(client, monkeypatch):
    monkeypatch.setenv("CACHE_HEARTBEAT_ACTIVE", "1")

    r = client.get("/api/flags", headers=_auth())

    assert r.status_code == 200
    flags = {f["flag_name"]: f for f in r.json()["flags"]}
    assert flags["CACHE_HEARTBEAT_ACTIVE"]["value"] is True
    assert flags["CACHE_HEARTBEAT_ACTIVE"]["source"] == "env"
    assert flags["CACHE_HEARTBEAT_ACTIVE"]["effect_scope"] == "live"
    assert flags["CACHE_HEARTBEAT_ACTIVE"]["registry_writable"] is True
    assert flags["QUOTA_COORDINATOR_ENABLED"]["effect_scope"] == "startup"
    assert flags["CONTROL_API_ENABLED"]["value"] is True
    assert flags["CONTROL_API_ENABLED"]["registry_writable"] is False
    assert flags["MESH_ENABLED"]["registry_writable"] is False
    assert flags["TELEMETRY_ENABLED"]["value"] is True
    assert flags["WORKER_REAP_STALE_SESSIONS"]["value"] is True


def test_flags_put_overrides_env_and_delete_restores_fallback(client, monkeypatch):
    monkeypatch.setenv("CACHE_HEARTBEAT_ACTIVE", "1")

    put = client.put(
        "/api/flags/CACHE_HEARTBEAT_ACTIVE",
        headers=_auth(),
        json={"value": False, "set_by": "test"},
    )
    assert put.status_code == 200
    assert put.json()["flag"]["value"] is False
    assert put.json()["flag"]["source"] == "registry"
    assert put.json()["flag"]["registry"]["set_by"] == "test"

    listed = client.get("/api/flags", headers=_auth()).json()["flags"]
    case_flag = next(f for f in listed if f["flag_name"] == "CACHE_HEARTBEAT_ACTIVE")
    assert case_flag["value"] is False
    assert case_flag["source"] == "registry"

    delete = client.delete("/api/flags/CACHE_HEARTBEAT_ACTIVE", headers=_auth())
    assert delete.status_code == 200
    assert delete.json()["deleted"] is True
    assert delete.json()["flag"]["value"] is True
    assert delete.json()["flag"]["source"] == "env"


def test_flags_reject_unknown_flag(client):
    r = client.put(
        "/api/flags/NOT_A_FLAG",
        headers=_auth(),
        json={"value": True},
    )
    assert r.status_code == 404
    assert r.json()["detail"]["reason"] == "unknown_flag"


def test_flags_reject_env_only_write(client):
    r = client.put(
        "/api/flags/CONTROL_API_ENABLED",
        headers=_auth(),
        json={"value": False},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "flag_not_registry_writable"


def test_registry_inventory_covers_known_boolean_flags():
    from src.control.db import RUNTIME_FLAG_DEFINITIONS

    expected = {
        "CACHE_HEARTBEAT_ACTIVE",
        "CONTROL_API_DOCS",
        "CONTROL_API_ENABLED",
        "MESH_ENABLED",
        "MESH_EMBEDDED_SERVER",
        "MESH_SHADOW_WRITE",
        "QUOTA_COORDINATOR_ENABLED",
        "TELEMETRY_DETAILED_EVENTS",
        "TELEMETRY_ENABLED",
        "WORKER_ACCEPT_UNPINNED",
        "WORKER_CANARY",
        "WORKER_REAP_STALE_SESSIONS",
    }

    assert expected <= set(RUNTIME_FLAG_DEFINITIONS)


# --- read-model endpoints (fed by the live SessionService) ------------------


def test_sessions_endpoint_reflects_service(client, orch, tmp_path):
    from src.core.interfaces import SessionOrigin

    res = orch.session_service.create_session(
        backend="claude",
        repo_path=str(tmp_path),
        chat_id=1,
        origin=SessionOrigin("web", "user"),
    )
    assert res.ok

    r = client.get("/api/sessions", headers=_auth())
    assert r.status_code == 200
    sessions = r.json()["sessions"]
    mine = next(s for s in sessions if s["session_id"] == res.session.session_id)
    assert mine["backend"] == "claude"
    assert mine["is_active"] is True
    assert mine["origin_channel"] == "web"


def test_create_session_autopins_unpinned_remote_repo(monkeypatch):
    from fastapi.testclient import TestClient

    from config import config
    from src.control.node_registry import NodeCapabilities, NodeInfo, get_registry

    monkeypatch.setattr(config.mesh, "enabled", True)
    registry = get_registry()
    monkeypatch.setattr(registry, "_nodes", {})
    registry._nodes["Horse"] = NodeInfo(
        node_id="Horse",
        tailscale_ip="100.64.0.9",
        api_port=9001,
        capabilities=NodeCapabilities(
            backends=["claude"],
            max_concurrent=2,
            repos=[{"name": "AI-team", "path": "/home/cifran/dev/AI-team"}],
        ),
        status="online",
    )

    def reject_local(_path):
        return CommandResult(False, reason="invalid_repo_path", detail="gateway cannot stat it")

    orch = _StubOrchestrator()
    orch.session_service = SessionService(SessionStore(), repo_path_validator=reject_local)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    local_client = TestClient(control_api.build_control_api(orch))

    response = local_client.post(
        "/api/sessions",
        headers=_auth(),
        json={"backend": "claude", "repo_path": "/home/cifran/dev/AI-team", "model": "sonnet"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["session"]["machine_id"] == "Horse"


def test_create_session_without_matching_remote_repo_keeps_local_validation(monkeypatch):
    from fastapi.testclient import TestClient

    from config import config
    from src.control.node_registry import get_registry

    monkeypatch.setattr(config.mesh, "enabled", True)
    monkeypatch.setattr(get_registry(), "_nodes", {})

    def reject_local(_path):
        return CommandResult(False, reason="invalid_repo_path", detail="gateway cannot stat it")

    orch = _StubOrchestrator()
    orch.session_service = SessionService(SessionStore(), repo_path_validator=reject_local)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    local_client = TestClient(control_api.build_control_api(orch))

    response = local_client.post(
        "/api/sessions",
        headers=_auth(),
        json={"backend": "claude", "repo_path": "/home/cifran/dev/AI-team", "model": "sonnet"},
    )

    assert response.status_code == 400
    assert response.json()["detail"]["reason"] == "invalid_repo_path"


def test_sessions_limit_validation_and_bound(client, orch, tmp_path):
    for _ in range(5):
        orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    assert client.get("/api/sessions?limit=0", headers=_auth()).status_code == 422
    assert client.get("/api/sessions?limit=99999", headers=_auth()).status_code == 422
    r = client.get("/api/sessions?limit=2", headers=_auth())
    assert r.status_code == 200 and len(r.json()["sessions"]) == 2


def test_tasks_and_nodes_endpoints_return_lists(client):
    rt = client.get("/api/tasks", headers=_auth())
    rn = client.get("/api/nodes", headers=_auth())
    assert rt.status_code == 200 and isinstance(rt.json()["tasks"], list)
    assert rn.status_code == 200 and isinstance(rn.json()["nodes"], list)


@pytest.mark.asyncio
async def test_quota_windows_endpoint_returns_disabled_shape_when_coordinator_not_constructed(
    monkeypatch, orch
):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    transport = httpx.ASGITransport(app=control_api.build_control_api(orch))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/api/quota-windows", headers=_auth())

    assert r.status_code == 200
    assert r.json() == {
        "codex_windows": [],
        "enabled": False,
        "mode": "observe_only",
        "adapters": [],
        "buckets": [],
        "latest_snapshots": [],
        "window_states": [],
    }


@pytest.mark.asyncio
async def test_quota_windows_endpoint_reads_live_coordinator(monkeypatch, orch):
    class FakeCoordinator:
        def read_status(self):
            return {
                "enabled": True,
                "mode": "observe_only",
                "adapters": [{"provider": "claude"}],
                "buckets": [],
                "latest_snapshots": [{"provider": "claude", "used_percent": 12.0}],
            }

    orch.quota_coordinator = FakeCoordinator()
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    transport = httpx.ASGITransport(app=control_api.build_control_api(orch))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/api/quota-windows", headers=_auth())

    assert r.status_code == 200
    assert r.json()["enabled"] is True
    assert r.json()["latest_snapshots"][0]["used_percent"] == 12.0


def test_tasks_limit_validation(client):
    assert client.get("/api/tasks?limit=0", headers=_auth()).status_code == 422
    assert client.get("/api/tasks?limit=99999", headers=_auth()).status_code == 422


def test_mesh_health_endpoint_exposes_history_and_reconcile(client, monkeypatch, tmp_path):
    from src.control.db import MeshDB

    db = MeshDB(str(tmp_path / "mesh.db"))
    db.record_mesh_health_sample(source="test")
    monkeypatch.setattr(control_api, "_db", lambda: db)

    r = client.get("/api/mesh/health", headers=_auth())

    assert r.status_code == 200
    body = r.json()
    assert body["history"]["recent"][0]["source"] == "test"
    assert body["current"]["schema_version"] >= 19
    assert body["reconcile"]["pending"] == 0


def test_turn_graph_diagnostics_and_timeline_endpoints(client):
    from datetime import timedelta

    from src.control.db import get_db
    from src.control.telemetry_store import TelemetryStore
    from src.core.telemetry import build_event, utc_now

    db = get_db()
    assert db is not None
    store = TelemetryStore(db)
    start = utc_now()
    common = {
        "turn_id": "turn_control_api",
        "node_id": "gateway",
        "emitter_process_instance_id": "gateway_proc",
        "source": "gateway",
        "backend": "codex",
    }
    store.insert_events(
        [
            build_event("turn.started", event_time=start, observed_time=start, **common),
            build_event(
                "invocation.created",
                event_time=start,
                observed_time=start,
                invocation_id="inv_control_api",
                attributes={
                    "attempt": 1,
                    "spawn_reason": "initial",
                    "action": "run_oneoff",
                },
                **common,
            ),
            build_event(
                "turn.completed",
                event_time=start + timedelta(seconds=1),
                observed_time=start + timedelta(seconds=1),
                invocation_id="inv_control_api",
                attributes={
                    "status": "success",
                    "timeout_status": "none",
                    "exit_code": 0,
                },
                **common,
            ),
            build_event(
                "telemetry.coverage",
                event_time=start + timedelta(seconds=1),
                observed_time=start + timedelta(seconds=1),
                attributes={
                    "area": "usage",
                    "coverage": "aggregate_only",
                    "reason_code": "codex_turn_total_only",
                },
                **common,
            ),
        ]
    )

    turns = client.get("/api/turns", headers=_auth())
    detail = client.get("/api/turns/turn_control_api", headers=_auth())
    diagnostics = client.get("/api/turns/turn_control_api/diagnostics", headers=_auth())
    graph = client.get("/api/turns/turn_control_api/graph", headers=_auth())
    timeline = client.get("/api/turns/turn_control_api/events", headers=_auth())

    assert turns.status_code == 200
    assert any(turn["turn_id"] == "turn_control_api" for turn in turns.json()["turns"])
    assert detail.json()["final_status"] == "success"
    assert detail.json()["coverage"]["usage"]["coverage"] == "aggregate_only"
    assert len(diagnostics.json()["invocations"]) == 1
    assert diagnostics.json()["turn"]["metrics"]["model_request_count"] is None
    assert graph.json()["nodes"][0]["kind"] == "turn"
    assert len(timeline.json()["events"]) == 4


def test_session_timeline_returns_durable_mixed_items(client, orch, tmp_path):
    from datetime import timedelta

    from src.control.db import get_db
    from src.control.telemetry_store import TelemetryStore
    from src.core.interfaces import SessionStatus
    from src.core.telemetry import build_event, utc_now

    res = orch.session_service.create_session(
        backend="codex",
        repo_path=str(tmp_path),
        chat_id=42,
    )
    assert res.ok
    sid = res.session.session_id
    sess = orch.session_service.store.get(sid)
    sess.status = SessionStatus.BUSY
    orch.session_service.store.save(sess)

    db = get_db()
    db.upsert_node(
        node_id="worker-a",
        tailscale_ip="100.64.0.10",
        api_port=9001,
        backends=["codex"],
        max_concurrent=2,
        incarnation_id="inc-a",
    )
    enqueue_pre_cutover(
        db,
        "task_timeline",
        sid,
        "worker-a",
        "codex",
        "resume_session",
        {"prompt": "build timeline"},
    )
    assert claim_pre_cutover(db, "task_timeline", "worker-a")
    db.heartbeat_node(
        "worker-a",
        live_state='{"v":1,"active_tasks":["task_timeline"],"slots_used":1,"slots_total":2}',
    )
    db.enrich_task("task_timeline", files_modified=["src/app.py"])

    store = TelemetryStore(db)
    start = utc_now()
    common = {
        "turn_id": "task_timeline",
        "session_id": sid,
        "node_id": "worker-a",
        "emitter_process_instance_id": "worker_proc",
        "source": "worker",
        "backend": "codex",
    }
    store.insert_events(
        [
            build_event("turn.started", event_time=start, observed_time=start, **common),
            build_event(
                "telemetry.coverage",
                event_time=start + timedelta(seconds=1),
                observed_time=start + timedelta(seconds=1),
                attributes={"area": "tools", "coverage": "partial", "reason_code": "fixture"},
                **common,
            ),
        ]
    )

    db.register_job(
        job_id="job_timeline",
        node_id="worker-a",
        label="npm test",
        session_id=sid,
    )
    db.create_approval(
        approval_id="appr_timeline",
        action="deploy",
        session_id=sid,
        task_id=None,
    )

    r = client.get(f"/api/sessions/{sid}/timeline?limit=20", headers=_auth())

    assert r.status_code == 200
    body = r.json()
    assert body["next_cursor"] is None
    assert body["coverage"]["tasks"] == "complete"
    assert body["coverage"]["telemetry"] == "partial"
    kinds = {(item["kind"], item.get("task_id"), item.get("job_id")) for item in body["items"]}
    assert ("task_state", "task_timeline", None) in kinds
    assert ("turn_event", "task_timeline", None) in kinds
    assert ("artifact", "task_timeline", None) in kinds
    assert ("job_state", None, "job_timeline") in kinds
    assert any(item["kind"] == "approval" and item["status"] == "pending" for item in body["items"])

    task_item = next(item for item in body["items"] if item["kind"] == "task_state")
    assert task_item["status"] == "worker_running"
    assert task_item["confidence"] == "high"
    assert task_item["durability"] == "durable"


def test_session_timeline_is_bounded_stably_ordered_and_missing_telemetry_ok(
    client, orch, tmp_path
):
    from src.control.db import get_db

    res = orch.session_service.create_session(
        backend="codex",
        repo_path=str(tmp_path),
        chat_id=43,
    )
    assert res.ok
    sid = res.session.session_id
    db = get_db()
    for i in range(3):
        task_id = f"task_order_{i}"
        enqueue_pre_cutover(
            db,
            task_id,
            sid,
            None,
            "codex",
            "resume_session",
            {"prompt": f"step {i}"},
        )

    r1 = client.get(f"/api/sessions/{sid}/timeline?limit=2", headers=_auth())
    r2 = client.get(
        f"/api/sessions/{sid}/timeline?limit=2&cursor={r1.json()['next_cursor']}", headers=_auth()
    )

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert len(r1.json()["items"]) == 2
    assert r1.json()["next_cursor"] == "2"
    assert r2.json()["items"]
    assert r1.json()["coverage"]["telemetry"] == "empty"
    assert all(item["source"] != "sse" for item in r1.json()["items"])


# --- session timeline honesty ------------------------------------------------


def test_session_timeline_surfaces_restart_stale_detached_recovered_and_lost(
    client, orch, tmp_path
):
    import json
    from datetime import timedelta

    from src.control.db import get_db
    from src.control.telemetry_store import TelemetryStore
    from src.core.telemetry import build_event, utc_now

    res = orch.session_service.create_session(
        backend="codex",
        repo_path=str(tmp_path),
        chat_id=44,
    )
    assert res.ok
    sid = res.session.session_id
    db = get_db()
    now = utc_now()
    old = (now - timedelta(hours=2)).isoformat()

    for node_id, incarnation in [
        ("worker-stale", "inc-a"),
        ("worker-restarted", "inc-a"),
        ("worker-detached", "inc-a"),
    ]:
        db.upsert_node(
            node_id=node_id,
            tailscale_ip="100.64.0.10",
            api_port=9001,
            backends=["codex"],
            max_concurrent=2,
            incarnation_id=incarnation,
        )

    enqueue_pre_cutover(
        db, "task_worker_unknown", sid, "worker-stale", "codex", "resume_session", {}
    )
    assert claim_pre_cutover(db, "task_worker_unknown", "worker-stale")
    db.heartbeat_node(
        "worker-stale",
        live_state=json.dumps({"v": 1, "active_tasks": ["task_worker_unknown"]}),
    )
    with db._write() as conn:
        conn.execute(
            """
            UPDATE nodes
            SET last_heartbeat = ?, live_state_updated_at = ?, updated_at = ?
            WHERE node_id = ?
            """,
            (old, old, old, "worker-stale"),
        )

    enqueue_pre_cutover(
        db, "task_stale_claim", sid, "worker-restarted", "codex", "resume_session", {}
    )
    assert claim_pre_cutover(db, "task_stale_claim", "worker-restarted")
    db.upsert_node(
        node_id="worker-restarted",
        tailscale_ip="100.64.0.10",
        api_port=9001,
        backends=["codex"],
        max_concurrent=2,
        incarnation_id="inc-b",
    )

    enqueue_pre_cutover(db, "task_detached", sid, "worker-detached", "codex", "resume_session", {})
    assert claim_pre_cutover(db, "task_detached", "worker-detached")
    db.heartbeat_node(
        "worker-detached",
        live_state=json.dumps({"v": 1, "active_tasks": ["some_other_task"]}),
    )

    enqueue_pre_cutover(db, "task_recovered", sid, None, "codex", "resume_session", {})
    db.complete_task("task_recovered", {"success": True, "output": "recovered"})
    start = now - timedelta(minutes=1)
    common = {
        "turn_id": "task_recovered",
        "session_id": sid,
        "node_id": "worker-stale",
        "emitter_process_instance_id": "worker_proc",
        "source": "worker",
        "backend": "codex",
    }
    TelemetryStore(db).insert_events(
        [
            build_event("turn.started", event_time=start, observed_time=start, **common),
            build_event(
                "turn.completed",
                event_time=now,
                observed_time=now,
                attributes={"status": "success", "timeout_status": "none", "exit_code": 0},
                **common,
            ),
        ]
    )
    with db._write() as conn:
        conn.execute(
            """
            UPDATE llm_turns
            SET data_quality_json = ?
            WHERE turn_id = ?
            """,
            (json.dumps([{"reason_code": "reconciled_after_restart"}]), "task_recovered"),
        )

    db.register_job(
        job_id="job_lost_session",
        node_id="worker-stale",
        label="background test",
        session_id=sid,
    )
    db.fail_job("job_lost_session", "pid identity changed", status="lost")

    r = client.get(f"/api/sessions/{sid}/timeline?limit=50", headers=_auth())

    assert r.status_code == 200
    items = r.json()["items"]
    task_states = {item["task_id"]: item for item in items if item["kind"] == "task_state"}
    assert task_states["task_worker_unknown"]["status"] == "worker_unknown"
    assert task_states["task_worker_unknown"]["staleness"] == "unknown"
    assert task_states["task_stale_claim"]["status"] == "stale_claim"
    assert task_states["task_stale_claim"]["staleness"] == "stale"
    assert task_states["task_detached"]["status"] == "detached"
    assert task_states["task_detached"]["staleness"] == "stale"
    assert task_states["task_recovered"]["status"] == "recovered"
    assert task_states["task_recovered"]["staleness"] == "fresh"
    assert any(
        item["kind"] == "job_state"
        and item["job_id"] == "job_lost_session"
        and item["status"] == "lost"
        for item in items
    )
    assert all(item["status"] != "running" for item in task_states.values())


# --- Move G′: sectioned /api/tasks + session-status overlay ------------------


def test_tasks_sectioned_returns_five_buckets(client):
    r = client.get("/api/tasks?sectioned=true", headers=_auth())
    assert r.status_code == 200
    sections = r.json()["sections"]
    assert set(sections) == {"attention", "running", "queued", "failed", "recent"}
    assert all(isinstance(v, list) for v in sections.values())


def test_tasks_flat_shape_unchanged_by_default(client):
    # Backward-compat: no ?sectioned → the UI-2 flat shape, byte-for-byte.
    body = client.get("/api/tasks", headers=_auth()).json()
    assert "tasks" in body and "sections" not in body


def test_tasks_sectioned_overlays_session_status(client, orch, tmp_path):
    """An in-flight task whose session AWAITING_INPUT lands in `attention` as
    waiting_for_input — the bucket the flat mesh status alone can't reach."""
    from src.control.db import get_db
    from src.core.interfaces import SessionStatus

    res = orch.session_service.create_session(
        backend="claude",
        repo_path=str(tmp_path),
        chat_id=7,
    )
    assert res.ok
    sid = res.session.session_id
    # Drive the session to AWAITING_INPUT via the store (the overlay source).
    sess = orch.session_service.store.get(sid)
    sess.status = SessionStatus.AWAITING_INPUT
    orch.session_service.store.save(sess)
    # An active (pending) task pointing at that session.
    get_db().enqueue_task(
        task_id="task_overlay",
        session_id=sid,
        machine_id=None,
        backend="claude",
        action="run_oneoff",
        payload={"prompt": "x"},
    )

    sections = client.get("/api/tasks?sectioned=true", headers=_auth()).json()["sections"]
    found = next((t for t in sections["attention"] if t["id"] == "task_overlay"), None)
    assert found is not None, "overlaid task should be in attention"
    assert found["ui_state"] == "waiting_for_input"
    assert found["section"] == "attention"


# --- Move H: approvals (durable gate) ---------------------------------------


def test_approvals_list_empty_by_default(client):
    r = client.get("/api/approvals", headers=_auth())
    assert r.status_code == 200 and r.json()["approvals"] == []


def test_approval_request_then_pending_then_resolve(client):
    # request → pending shows it
    rq = client.post(
        "/api/approvals",
        headers=_auth(),
        json={"action": "deploy to prod", "session_id": "s1", "risk": "high"},
    )
    assert rq.status_code == 200
    appr = rq.json()["approval"]
    assert appr["status"] == "pending" and appr["action"] == "deploy to prod"
    appr_id = appr["id"]

    pend = client.get("/api/approvals?status=pending", headers=_auth()).json()["approvals"]
    assert any(a["id"] == appr_id for a in pend)

    # resolve approved → leaves the queue
    rr = client.post(
        f"/api/approvals/{appr_id}/resolve",
        headers=_auth(),
        json={"decision": "approved", "resolved_by": "me"},
    )
    assert rr.status_code == 200 and rr.json()["approval"]["status"] == "approved"
    pend2 = client.get("/api/approvals?status=pending", headers=_auth()).json()["approvals"]
    assert not any(a["id"] == appr_id for a in pend2)


def test_resolve_twice_is_409(client):
    appr_id = client.post(
        "/api/approvals", headers=_auth(), json={"action": "x", "session_id": "s1"}
    ).json()["approval"]["id"]
    assert (
        client.post(
            f"/api/approvals/{appr_id}/resolve", headers=_auth(), json={"decision": "approved"}
        ).status_code
        == 200
    )
    again = client.post(
        f"/api/approvals/{appr_id}/resolve", headers=_auth(), json={"decision": "rejected"}
    )
    assert again.status_code == 409
    assert again.json()["detail"]["reason"] == "already_resolved"


def test_resolve_missing_is_404(client):
    r = client.post("/api/approvals/nope/resolve", headers=_auth(), json={"decision": "approved"})
    assert r.status_code == 404 and r.json()["detail"]["reason"] == "not_found"


def test_request_missing_action_is_400(client):
    r = client.post("/api/approvals", headers=_auth(), json={"action": "", "session_id": "s1"})
    assert r.status_code == 400 and r.json()["detail"]["reason"] == "missing_action"


# --- UI-4: artifacts / files ------------------------------------------------


def _seed_artifact(tmp_path, task_id, **fields):
    import json

    body = {"task_id": task_id, "success": True, "timestamp": "2026-06-24T00:00:00"}
    body.update(fields)
    (tmp_path / f"{task_id}.json").write_text(json.dumps(body), encoding="utf-8")


def test_artifacts_list_and_detail(client, monkeypatch, tmp_path):
    """Canonical source is the DB (mesh_tasks). The endpoint reads enriched task
    rows, not the files."""
    from src.control.db import get_db

    db = get_db()
    db.enqueue_task("task_a4", None, None, "claude", "run_oneoff", {})
    db.enrich_task("task_a4", files_modified=["x.py", "y.py"])

    r = client.get("/api/artifacts", headers=_auth())
    assert r.status_code == 200
    rows = r.json()["artifacts"]
    assert any(a["task_id"] == "task_a4" and a["file_count"] == 2 for a in rows)

    rd = client.get("/api/artifacts/task_a4", headers=_auth())
    assert rd.status_code == 200
    body = rd.json()
    assert body["artifact"]["task_id"] == "task_a4"
    assert [f["path"] for f in body["files"]] == ["x.py", "y.py"]
    assert all(f["change"] == "modified" for f in body["files"])


def test_artifacts_file_fallback_when_not_in_db(client, monkeypatch, tmp_path):
    """When the DB has no such task, the endpoint falls back to results/*.json so
    legacy artifacts still resolve during the migration window."""
    monkeypatch.setattr(control_api, "_results_dir", lambda: tmp_path)
    _seed_artifact(tmp_path, "task_legacy", files_modified=["z.py"])

    rd = client.get("/api/artifacts/task_legacy", headers=_auth())
    assert rd.status_code == 200
    body = rd.json()
    assert body["artifact"]["task_id"] == "task_legacy"
    assert [f["path"] for f in body["files"]] == ["z.py"]


def test_artifact_missing_is_404(client, monkeypatch, tmp_path):
    monkeypatch.setattr(control_api, "_results_dir", lambda: tmp_path)
    assert client.get("/api/artifacts/task_nope", headers=_auth()).status_code == 404
    # Handler-level path confinement (a ``..`` task_id resolves to None rather than
    # escaping results_dir) is covered directly by
    # test_artifacts::test_get_rejects_traversal — the HTTP router normalizes a
    # cross-segment ``..`` before it ever reaches this handler, so it can't be
    # exercised through TestClient here.


def test_artifacts_requires_auth(client):
    assert client.get("/api/artifacts").status_code in (401, 403)


def test_jobs_endpoint_filters_by_session_id(client):
    from src.control.db import get_db

    db = get_db()
    db.register_job(
        job_id="job_owned",
        node_id="worker-a",
        label="owned",
        session_id="sess_jobs_filter",
    )
    db.register_job(
        job_id="job_unowned",
        node_id="worker-a",
        label="unowned",
        session_id=None,
    )

    filtered = client.get(
        "/api/jobs?session_id=sess_jobs_filter",
        headers=_auth(),
    ).json()
    unfiltered = client.get("/api/jobs", headers=_auth()).json()

    filtered_ids = {job["id"] for job in filtered["running"] + filtered["recent"]}
    unfiltered_ids = {job["id"] for job in unfiltered["running"] + unfiltered["recent"]}
    assert "job_owned" in filtered_ids
    assert "job_unowned" not in filtered_ids
    assert {"job_owned", "job_unowned"}.issubset(unfiltered_ids)


# --- nodes: DB fallback annotates liveness when the registry is empty -------


def test_nodes_fallback_annotates_live_when_registry_empty(client):
    from src.control.db import get_db

    d = get_db()
    d.upsert_node(
        node_id="N1", tailscale_ip="127.0.0.1", api_port=9001, backends=["claude"], max_concurrent=1
    )  # last_heartbeat=now
    r = client.get("/api/nodes", headers=_auth())
    assert r.status_code == 200
    n1 = next(n for n in r.json()["nodes"] if n["node_id"] == "N1")
    assert n1["live"] is True
    assert "heartbeat_age_sec" in n1


# --- events poll (same reader as the dashboard) -----------------------------


def test_events_endpoint(client, monkeypatch, tmp_path):
    from src.core import observability

    monkeypatch.setattr(observability, "_LOGS_DIR", tmp_path)
    observability.emit_event("dispatch", task_id="tX")
    r = client.get("/api/events", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert any(e["event"] == "dispatch" for e in body["events"])
    r2 = client.get(f"/api/events?since={body['offset']}", headers=_auth())
    assert r2.json()["events"] == []


# --- [quota-resume] Case resume endpoints ------------------------------------


class _ResumeOrchestrator(_StubOrchestrator):
    """Records what the API layer asked the orchestrator to do. The resume logic
    itself is covered in test_case_quota_resume.py; what matters HERE is the
    seam: the operator's request reaches ``resume_case`` with the right mode, and
    a refusal maps to a status code the UI can act on (not a blanket 500)."""

    def __init__(self, resume_result=None, state=None) -> None:
        super().__init__()
        self.calls: list = []
        self._resume_result = resume_result or {
            "ok": True,
            "reason": "",
            "case_id": "c1",
            "mode": "in_place",
            "session_id": "mgr-1",
        }
        self._state = state or {"case_id": "c1", "paused": False}

    def case_resume_state(self, case_id):
        return {**self._state, "case_id": case_id}

    async def resume_case(self, case_id, *, mode=None, actor="operator", paused_task_id=None):
        self.calls.append({"case_id": case_id, "mode": mode, "actor": actor})
        return self._resume_result


def _resume_client(monkeypatch, orch):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    return TestClient(control_api.build_control_api(orch))


def test_case_resume_state_is_served(monkeypatch):
    orch = _ResumeOrchestrator(
        state={
            "paused": True,
            "quota": {"exhausted": True, "evidence": "limit_reached"},
        }
    )
    c = _resume_client(monkeypatch, orch)

    r = c.get("/api/cases/case-42/resume-state", headers=_auth())

    assert r.status_code == 200
    body = r.json()
    assert body["case_id"] == "case-42" and body["paused"] is True
    assert body["quota"]["evidence"] == "limit_reached"


def test_case_resume_passes_the_operator_mode_through(monkeypatch):
    orch = _ResumeOrchestrator()
    c = _resume_client(monkeypatch, orch)

    r = c.post("/api/cases/c1/resume", headers=_auth(), json={"mode": "fresh_manager"})

    assert r.status_code == 200 and r.json()["ok"] is True
    assert orch.calls == [{"case_id": "c1", "mode": "fresh_manager", "actor": "operator"}]


def test_case_resume_without_a_mode_lets_the_harness_choose(monkeypatch):
    orch = _ResumeOrchestrator()
    c = _resume_client(monkeypatch, orch)

    assert c.post("/api/cases/c1/resume", headers=_auth(), json={}).status_code == 200
    assert orch.calls[0]["mode"] is None


def test_case_resume_conflict_is_409_not_500(monkeypatch):
    """A lost single-flight race is a normal outcome the UI explains ('already
    running'), not a server error."""
    orch = _ResumeOrchestrator(
        resume_result={
            "ok": False,
            "reason": "resume_in_flight",
            "case_id": "c1",
            "mode": "in_place",
            "session_id": None,
        }
    )
    c = _resume_client(monkeypatch, orch)

    r = c.post("/api/cases/c1/resume", headers=_auth(), json={})

    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "resume_in_flight"


def test_case_resume_unknown_case_is_404(monkeypatch):
    orch = _ResumeOrchestrator(
        resume_result={
            "ok": False,
            "reason": "case_not_found",
            "case_id": "nope",
            "mode": "",
            "session_id": None,
        }
    )
    c = _resume_client(monkeypatch, orch)

    assert c.post("/api/cases/nope/resume", headers=_auth(), json={}).status_code == 404


def test_case_resume_requires_auth(monkeypatch):
    c = _resume_client(monkeypatch, _ResumeOrchestrator())
    assert c.post("/api/cases/c1/resume", json={}).status_code in (401, 403)
    assert c.get("/api/cases/c1/resume-state").status_code in (401, 403)


def test_home_node_summary_and_busy_guard(client, monkeypatch, tmp_path):
    from src.control.db import MeshDB
    from src.control.routes import monitoring

    db = MeshDB(str(tmp_path / "home.db"))
    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(control_api, "_live_nodes", lambda: [{"node_id": "node", "live": True}])
    response = client.get("/api/nodes?activity=true", headers=_auth())
    assert response.status_code == 200
    assert response.json()["nodes"][0]["activity"]["counts"]["running"] == 0
    for _ in range(4):
        monitoring._HOME_READ_SLOTS.acquire()
    try:
        assert client.get("/api/nodes?activity=true", headers=_auth()).status_code == 429
    finally:
        for _ in range(4):
            monitoring._HOME_READ_SLOTS.release()


def test_quota_read_rejects_excess_concurrency(client):
    from src.control.routes.cost import _QUOTA_READ_SLOTS

    for _ in range(4):
        _QUOTA_READ_SLOTS.acquire()
    try:
        assert client.get("/api/quota-windows", headers=_auth()).status_code == 429
    finally:
        for _ in range(4):
            _QUOTA_READ_SLOTS.release()


def test_home_reads_report_database_failure_per_request(client, orch, monkeypatch, tmp_path):
    import sqlite3

    from src.control import home_status
    from src.control.db import MeshDB

    monkeypatch.setattr(control_api, "_db", lambda: MeshDB(str(tmp_path / "failure.db")))
    monkeypatch.setattr(control_api, "_live_nodes", lambda: [{"node_id": "node"}])

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(home_status, "node_activity", unavailable)

    class UnavailableCoordinator:
        read_status = unavailable

    monkeypatch.setattr(orch, "quota_coordinator", UnavailableCoordinator(), raising=False)
    assert client.get("/api/nodes?activity=true", headers=_auth()).status_code == 503
    assert client.get("/api/quota-windows", headers=_auth()).status_code == 503


def test_timeline_rejects_excess_reads_and_oversized_identity(client):
    from src.control.routes.sessions import _USAGE_READ_SLOTS

    assert client.get(f"/api/sessions/{'x' * 129}/timeline", headers=_auth()).status_code == 422
    for _ in range(4):
        assert _USAGE_READ_SLOTS.acquire(blocking=False)
    try:
        assert client.get("/api/sessions/s/timeline", headers=_auth()).status_code == 429
    finally:
        for _ in range(4):
            _USAGE_READ_SLOTS.release()


def test_timeline_snapshot_failure_returns_structured_unavailable(client, monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    from types import SimpleNamespace

    @contextmanager
    def unavailable():
        raise sqlite3.OperationalError("disk unavailable")
        yield

    monkeypatch.setattr(control_api, "_db", lambda: SimpleNamespace(read_snapshot=unavailable))
    response = client.get("/api/sessions/s/timeline", headers=_auth())
    assert response.status_code == 503
    assert response.json()["detail"] == "session_timeline_unavailable"


def test_timeline_retains_read_slot_through_serialization_failure(client, monkeypatch) -> None:
    from src.control.routes import sessions

    def fail_serialization(*args, **kwargs):
        # Three other slots are free; this request must still own the fourth.
        for _ in range(3):
            assert sessions._USAGE_READ_SLOTS.acquire(blocking=False)
        try:
            assert not sessions._USAGE_READ_SLOTS.acquire(blocking=False)
        finally:
            for _ in range(3):
                sessions._USAGE_READ_SLOTS.release()
        raise ValueError("serialization failed")

    monkeypatch.setattr(sessions, "JSONResponse", fail_serialization)
    with pytest.raises(ValueError, match="serialization failed"):
        client.get("/api/sessions/s/timeline", headers=_auth())
    for _ in range(4):
        assert sessions._USAGE_READ_SLOTS.acquire(blocking=False)
    for _ in range(4):
        sessions._USAGE_READ_SLOTS.release()


def test_context_and_provider_cost_reconcile_from_native_stream_to_api(
    client, monkeypatch, tmp_path
) -> None:
    import json

    from src.control.db import MeshDB
    from src.control.telemetry_store import TelemetryStore
    from src.core.telemetry import TelemetryContext
    from src.core.telemetry_adapters.claude_stream_json import ClaudeStreamJsonAdapter

    db = MeshDB(str(tmp_path / "native-api.db"))
    store = TelemetryStore(db)
    adapter = ClaudeStreamJsonAdapter(
        TelemetryContext(
            turn_id="native-turn",
            invocation_id="inv",
            node_id="node",
            session_id="native-session",
            backend="claude",
            model="opus",
        ),
        emitter_process_instance_id="proc",
    )
    lines = [
        {
            "type": "assistant",
            "message": {
                "id": "a",
                "model": "opus",
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 150000,
                    "cache_creation_input_tokens": 10000,
                },
            },
        },
        {
            "type": "assistant",
            "message": {
                "id": "b",
                "model": "opus",
                "usage": {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 160000,
                    "cache_creation_input_tokens": 5000,
                },
            },
        },
        {
            "type": "result",
            "turn_cost_usd": 0.47,
            "modelUsage": {"opus": {"contextWindow": 200000}},
            "usage": {
                "input_tokens": 300,
                "output_tokens": 30,
                "cache_read_input_tokens": 310000,
                "cache_creation_input_tokens": 15000,
            },
        },
    ]
    events = [event for line in lines for event in adapter.consume_line(json.dumps(line))]
    store.insert_events(events)
    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(control_api, "_telemetry_store", lambda: store)
    response = client.get("/api/sessions/native-session/timeline", headers=_auth())
    assert response.status_code == 200
    assert response.json()["context_fill"]["context_used_ratio"] == 0.826
    assert response.json()["context_economics"]["context_tokens"] == 165200
    assert response.json()["context_economics"]["recommendation"] == "compact"
    usage = client.get("/api/sessions/native-session/usage", headers=_auth()).json()
    assert usage["tokens"]["total"] == 325330
    assert usage["provider_cost"] == {
        "usd": 0.47,
        "priced_turns": 1,
        "turns": 1,
        "coverage": "complete",
    }


def test_navigation_metadata_uses_dashboard_auth_and_preserves_session_activity(
    client, monkeypatch
):
    from src.control.db import get_db
    from src.core.interfaces import Session, SessionStatus
    from src.services.session_metadata import display_metadata

    db = get_db()
    assert db is not None
    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(control_api, "_worker_token", lambda: "fixture-worker-token")
    monkeypatch.setenv("SESSION_METADATA_ENABLED", "1")
    stamp = "2026-12-01T10:00:00+00:00"
    db.upsert_session(
        Session(
            "navigation-test",
            "codex",
            "/repo",
            SessionStatus.IDLE,
            created_at=stamp,
            updated_at=stamp,
        )
    )
    path = "/api/sessions/navigation-test/navigation-metadata"
    command = {"action": "rename", "title": "Owner's session"}
    assert client.post(path, headers=_auth("fixture-worker-token"), json=command).status_code == 403
    assert client.post(path, headers=_auth(), content="x" * 1025).status_code == 413
    assert (
        client.post(
            path, headers=_auth(), json={"action": "rename", "title": "<script>bad</script>"}
        ).status_code
        == 422
    )
    assert client.post(path, headers=_auth(), json=command).status_code == 200
    assert display_metadata(db, ["navigation-test"])["navigation-test"]["title"] == command["title"]
    assert db.get_session("navigation-test")["updated_at"] == stamp
    owner = client.get("/api/sessions", headers=_auth()).json()["sessions"]
    worker = client.get("/api/sessions", headers=_auth("fixture-worker-token")).json()["sessions"]
    assert (
        next(row for row in owner if row["session_id"] == "navigation-test")["navigation_metadata"][
            "title"
        ]
        == command["title"]
    )
    assert "navigation_metadata" not in next(
        row for row in worker if row["session_id"] == "navigation-test"
    )
