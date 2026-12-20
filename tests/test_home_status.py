"""Home projections use ledger truth."""

from src.control.db import MeshDB
from src.control.home_status import node_activity


def test_node_counts_include_old_sessions_and_use_managed_ledger(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    conn = db._conn()
    for i in range(230):
        conn.execute(
            "INSERT INTO sessions(session_id,backend,repo_path,status,created_at,updated_at,machine_id,turn_queue_enrolled) VALUES(?,?,?,?,?,?,?,?)",
            (f"s{i}", "codex", "/repo", "busy", "2020", "2020", "node", 1),
        )
    conn.execute("UPDATE sessions SET status='error' WHERE session_id='s0'")
    conn.execute("UPDATE sessions SET status='closed' WHERE session_id='s1'")
    conn.execute(
        "INSERT INTO mesh_tasks(id,session_id,backend,action,status,queue_protocol,created_at,updated_at,payload) VALUES('turn','s2','codex','resume_session','running',1,'2020','2020','{}')"
    )
    conn.commit()
    activity = node_activity(db, ["node"])["node"]
    assert activity.counts == {"running": 1, "queued": 0, "waiting": 0, "failed": 1, "idle": 227}
    assert len(activity.sessions) <= 15  # at most three previews per state
    assert any(s.session_id == "s2" and s.state == "running" for s in activity.sessions)
