"""Tests for M1 — Enriched heartbeats (live_state).

Workers now send active_tasks, slots_used, and slots_total with every heartbeat.
The gateway stores this as live_state JSON on the nodes row and exposes it via
NodeInfo.to_dict() and GET /nodes.
"""

import json
import sqlite3
import uuid

import pytest

from src.control.db import MeshDB
from src.control.node_registry import NodeCapabilities, NodeInfo, NodeRegistry
from src.control.turn_queue import BackingStoreError


def _node_id() -> str:
    return f"node_{uuid.uuid4().hex[:8]}"


def _make_info(node_id: str) -> NodeInfo:
    return NodeInfo(
        node_id=node_id,
        tailscale_ip="127.0.0.1",
        api_port=9001,
        capabilities=NodeCapabilities(backends=["claude"], max_concurrent=2),
    )


# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------


def test_heartbeat_node_stores_live_state(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    db.upsert_node("node-a", "127.0.0.1", 9001, ["claude"], 2)

    live = json.dumps({"active_tasks": ["task_abc"], "slots_used": 1, "slots_total": 2})
    db.heartbeat_node("node-a", live_state=live)

    rows = db.list_nodes()
    node = next(r for r in rows if r["node_id"] == "node-a")
    stored = json.loads(node["live_state"])
    assert stored["slots_used"] == 1
    assert stored["slots_total"] == 2
    assert stored["active_tasks"] == ["task_abc"]


def test_heartbeat_node_without_live_state_preserves_existing(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    db.upsert_node("node-a", "127.0.0.1", 9001, ["claude"], 2)

    live = json.dumps({"active_tasks": ["task_abc"], "slots_used": 1, "slots_total": 2})
    db.heartbeat_node("node-a", live_state=live)
    # Second heartbeat with no live_state — should not wipe the existing value
    db.heartbeat_node("node-a", live_state=None)

    rows = db.list_nodes()
    node = next(r for r in rows if r["node_id"] == "node-a")
    assert node["live_state"] is not None
    stored = json.loads(node["live_state"])
    assert stored["slots_used"] == 1
    first_updated = node["live_state_updated_at"]
    assert first_updated

    db.heartbeat_node("node-a", live_state=None)
    node = next(r for r in db.list_nodes() if r["node_id"] == "node-a")
    assert node["live_state_updated_at"] == first_updated


# ---------------------------------------------------------------------------
# Registry layer
# ---------------------------------------------------------------------------


def test_registry_heartbeat_updates_live_state_in_memory():
    registry = NodeRegistry()
    nid = _node_id()
    registry.register(_make_info(nid))

    live = {"active_tasks": ["task_xyz"], "slots_used": 1, "slots_total": 2}
    registry.heartbeat(nid, live_state=live)

    node = registry.get(nid)
    assert node.live_state == live


def test_registry_heartbeat_without_live_state_does_not_wipe():
    registry = NodeRegistry()
    nid = _node_id()
    registry.register(_make_info(nid))

    live = {"active_tasks": ["task_xyz"], "slots_used": 1, "slots_total": 2}
    registry.heartbeat(nid, live_state=live)
    registry.heartbeat(nid, live_state=None)  # no state this time

    node = registry.get(nid)
    assert node.live_state == live  # still intact


def test_node_info_to_dict_includes_live_state():
    registry = NodeRegistry()
    nid = _node_id()
    registry.register(_make_info(nid))

    live = {"active_tasks": [], "slots_used": 0, "slots_total": 2}
    registry.heartbeat(nid, live_state=live)

    d = registry.get(nid).to_dict()
    assert d["live_state"] == live
    assert d["live_state_updated_at"] is not None


# ---------------------------------------------------------------------------
# FastAPI endpoint
# ---------------------------------------------------------------------------


def test_heartbeat_endpoint_accepts_live_state(tmp_path):
    from config import config as cfg

    cfg.mesh.db_path = str(tmp_path / "hb_live.db")
    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = None
    if old:
        old.close()

    try:
        import src.control.node_registry as reg_mod
        from src.control.task_server import (
            HeartbeatPayload,
            LiveStatePayload,
            NodeRegisterPayload,
            _Capabilities,
            node_heartbeat,
            register_node,
        )

        reg_mod._registry = None  # fresh registry for this test

        nid = _node_id()
        register_node(
            NodeRegisterPayload(
                node_id=nid,
                tailscale_ip="127.0.0.1",
                api_port=9001,
                capabilities=_Capabilities(backends=["claude"], max_concurrent=2),
            )
        )

        resp = node_heartbeat(
            HeartbeatPayload(
                node_id=nid,
                live_state=LiveStatePayload(
                    active_tasks=["task_abc"],
                    active_task_details={"task_abc": {"session_id": "session_abc"}},
                    slots_used=1,
                    slots_total=2,
                    canary=True,
                    queue_depth=3,
                ),
            )
        )
        assert resp["status"] == "ok"

        node = reg_mod.get_registry().get(nid)
        assert node.live_state["slots_used"] == 1
        assert node.live_state["active_tasks"] == ["task_abc"]
        assert node.live_state["active_task_details"] == {"task_abc": {"session_id": "session_abc"}}
        assert node.live_state["canary"] is True
        assert node.live_state["queue_depth"] == 3

    finally:
        db_mod._db_instance = None
        if old:
            old.close()
        db_mod._db_instance = old
        reg_mod._registry = None


def test_heartbeat_endpoint_backward_compatible(tmp_path):
    """Old workers sending only node_id still work — live_state defaults to None."""
    from config import config as cfg

    cfg.mesh.db_path = str(tmp_path / "hb_compat.db")
    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = None
    if old:
        old.close()

    try:
        import src.control.node_registry as reg_mod
        from src.control.task_server import (
            HeartbeatPayload,
            NodeRegisterPayload,
            _Capabilities,
            node_heartbeat,
            register_node,
        )

        reg_mod._registry = None

        nid = _node_id()
        register_node(
            NodeRegisterPayload(
                node_id=nid,
                tailscale_ip="127.0.0.1",
                api_port=9001,
                capabilities=_Capabilities(backends=["claude"], max_concurrent=2),
            )
        )

        # Old-style heartbeat with only node_id
        resp = node_heartbeat(HeartbeatPayload(node_id=nid))
        assert resp["status"] == "ok"

    finally:
        db_mod._db_instance = None
        if old:
            old.close()
        db_mod._db_instance = old
        reg_mod._registry = None


def test_heartbeat_does_not_run_mesh_health_aggregation(tmp_path, monkeypatch):
    """Liveness acknowledgement must not wait on aggregate telemetry work."""
    from config import config as cfg

    cfg.mesh.db_path = str(tmp_path / "hb_no_aggregation.db")
    import src.control.db as db_mod
    import src.control.node_registry as reg_mod
    from src.control.task_server import (
        HeartbeatPayload,
        NodeRegisterPayload,
        _Capabilities,
        node_heartbeat,
        register_node,
    )

    old = db_mod._db_instance
    db_mod._db_instance = None
    if old:
        old.close()
    reg_mod._registry = None
    try:
        node_id = _node_id()
        register_node(
            NodeRegisterPayload(
                node_id=node_id,
                tailscale_ip="127.0.0.1",
                api_port=9001,
                capabilities=_Capabilities(backends=["claude"], max_concurrent=2),
            )
        )
        db = db_mod.get_db()
        assert db is not None
        monkeypatch.setattr(
            db,
            "maybe_record_mesh_health_sample",
            lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must run off request path")),
        )

        assert node_heartbeat(HeartbeatPayload(node_id=node_id)) == {"status": "ok"}
    finally:
        db_mod._db_instance = None
        if old:
            old.close()
        db_mod._db_instance = old
        reg_mod._registry = None


def test_a_registration_that_was_not_saved_fails_and_is_repeated(tmp_path, monkeypatch):
    """With a full disk only the memory was updated. The saved row kept the old worker
    process, so every claim of the new one was refused until somebody restarted it."""
    db = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr("src.control.db.get_db", lambda: db)
    registry = NodeRegistry()
    before = _make_info("node-a")
    before.incarnation_id = "before"
    registry.register(before)

    def full(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    after = _make_info("node-a")
    after.incarnation_id = "after"
    with monkeypatch.context() as patch:
        patch.setattr(db, "_write", full)
        with pytest.raises(BackingStoreError):
            registry.register(after)
    # The heartbeat answers "unknown", which makes the worker register again.
    assert registry.heartbeat("node-a") is False
    registry.register(after)
    assert db.get_node("node-a")["incarnation_id"] == "after"
    assert registry.heartbeat("node-a") is True


def test_native_heartbeat_http_bounds_and_incarnation(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from src.control import task_server

    registry = NodeRegistry()
    db = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr("src.control.db.get_db", lambda: db)
    monkeypatch.setattr(task_server, "get_registry", lambda: registry)
    monkeypatch.setattr(task_server, "_worker_token", lambda: "test-worker-token")
    client = TestClient(task_server.app, headers={"Authorization": "Bearer test-worker-token"})

    assert (
        client.post(
            "/nodes/register", json={"node_id": "node-a", "incarnation_id": "new"}
        ).status_code
        == 200
    )
    assert client.post("/nodes/heartbeat", content=b" " * (256 * 1024 + 1)).status_code == 413
    assert client.post("/nodes/heartbeat", content=b"{").status_code == 422
    native_sessions = {"session-a": {"state": "working", "tool": "Bash"}}
    payload = {
        "node_id": "node-a",
        "live_state": {"incarnation_id": "old", "native_sessions": native_sessions},
    }
    assert client.post("/nodes/heartbeat", json=payload).status_code == 409
    assert db.get_node("node-a")["live_state"] is None
    payload["live_state"]["incarnation_id"] = "new"
    assert client.post("/nodes/heartbeat", json=payload).status_code == 200
    stored = json.loads(db.get_node("node-a")["live_state"])
    assert stored["native_sessions"]["session-a"]["state"] == "working"
