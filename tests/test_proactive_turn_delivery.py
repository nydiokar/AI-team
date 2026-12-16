"""Proactive turn delivery: worker report -> DB turn -> gateway notify hook.

Covers the persistence + endpoint layer added so an autonomous (background-job
continuation) turn becomes a first-class conversation turn and reaches the user.
The driver-side detection is covered by test_sdk_driver_proactive.py.
"""

from datetime import UTC, datetime

import pytest

from src.control import transcript as transcript_mod
from src.control.db import MeshDB
from src.core.interfaces import Session, SessionStatus
from tests.stage8a_legacy import enqueue_pre_cutover


def _session(session_id: str = "sess_pro") -> Session:
    now = datetime.now(tz=UTC).isoformat()
    return Session(
        session_id=session_id,
        backend="claude",
        repo_path="/tmp/repo",
        status=SessionStatus.AWAITING_INPUT,
        created_at=now,
        updated_at=now,
        machine_id="Horse",
    )


def test_record_proactive_turn_persists_a_completed_assistant_turn(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    db.upsert_session(_session())

    db.record_proactive_turn(
        task_id="proactive_abc123",
        session_id="sess_pro",
        backend="claude",
        machine_id="Horse",
        reply_text="The background job finished — all green.",
        usage={"input_tokens": 10, "output_tokens": 5},
    )

    rows = db.get_session_turns("sess_pro")
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "proactive_turn"
    assert row["status"] == "completed"
    assert (row["prompt"] or "") == ""
    assert row["reply_text"] == "The background job finished — all green."


def test_transcript_orders_by_send_time_not_completion(tmp_path):
    """A turn sent FIRST but completing LATE must still render first.

    The dearrangement bug sorted turns completion-preferred, so a slow first turn
    dropped below a fast later one (and visibly reshuffled under the 3s poll)."""
    db = MeshDB(str(tmp_path / "mesh.db"))
    db.upsert_session(_session("sess_order"))
    enqueue_pre_cutover(
        db,
        task_id="task_A",
        session_id="sess_order",
        machine_id="Horse",
        backend="claude",
        action="resume_session",
        payload={"prompt": "first message"},
    )
    enqueue_pre_cutover(
        db,
        task_id="task_B",
        session_id="sess_order",
        machine_id="Horse",
        backend="claude",
        action="resume_session",
        payload={"prompt": "second message"},
    )
    # A sent first (10:00) finishes LATE (10:05); B sent second (10:01) finishes EARLY (10:02).
    with db._write() as conn:
        conn.execute(
            "UPDATE mesh_tasks SET created_at=?, completed_at=?, status='completed', reply_text=? WHERE id=?",
            ("2026-01-01T10:00:00+00:00", "2026-01-01T10:05:00+00:00", "reply A", "task_A"),
        )
        conn.execute(
            "UPDATE mesh_tasks SET created_at=?, completed_at=?, status='completed', reply_text=? WHERE id=?",
            ("2026-01-01T10:01:00+00:00", "2026-01-01T10:02:00+00:00", "reply B", "task_B"),
        )

    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = db
    try:
        turns = transcript_mod.get_transcript(tmp_path, tmp_path, "sess_order", limit=50)
    finally:
        db_mod._db_instance = old

    assert turns is not None and len(turns) == 2
    assert [t["task_id"] for t in turns] == ["task_A", "task_B"]


def test_transcript_flags_proactive_turn_with_no_user_message(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    db.upsert_session(_session())
    db.record_proactive_turn(
        task_id="proactive_xyz",
        session_id="sess_pro",
        backend="claude",
        machine_id="Horse",
        reply_text="Autonomous update text.",
    )

    # Point the DB singleton the transcript reader uses at our temp DB.
    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = db
    try:
        turns = transcript_mod.get_transcript(tmp_path, tmp_path, "sess_pro", limit=50)
    finally:
        db_mod._db_instance = old

    assert turns is not None and len(turns) == 1
    turn = turns[0]
    assert turn["proactive"] is True
    assert turn["instruction"] == ""  # no fake user message
    assert turn["result"] == "Autonomous update text."


def test_transcript_keeps_dispatched_prompt_visible_before_result(tmp_path):
    """Opening a running session must retain the user's durable prompt."""
    db = MeshDB(str(tmp_path / "mesh.db"))
    session = _session("sess_pending")
    session.last_task_id = "task_pending"
    session.last_user_message = "Repair the session transcript view."
    db.upsert_session(session)
    enqueue_pre_cutover(
        db,
        task_id="task_pending",
        session_id=session.session_id,
        machine_id="Horse",
        backend="claude",
        action="resume_session",
        payload={"prompt": session.last_user_message},
    )

    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = db
    try:
        turns = transcript_mod.get_transcript(tmp_path, tmp_path, session.session_id, limit=50)
    finally:
        db_mod._db_instance = old

    assert turns is not None and len(turns) == 1
    assert turns[0]["instruction"] == session.last_user_message
    assert turns[0]["result"] == ""


def test_transcript_recovers_current_legacy_pending_prompt_from_session(tmp_path):
    """Pre-fix in-flight rows still render the prompt persisted on the session."""
    db = MeshDB(str(tmp_path / "mesh.db"))
    session = _session("sess_legacy_pending")
    session.last_task_id = "task_legacy_pending"
    session.last_user_message = "Keep this prompt visible after opening the session."
    db.upsert_session(session)
    # Before prompt-at-enqueue, this column was NULL until task completion.
    enqueue_pre_cutover(
        db,
        task_id=session.last_task_id,
        session_id=session.session_id,
        machine_id="Horse",
        backend="claude",
        action="resume_session",
        payload={},
    )

    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = db
    try:
        turns = transcript_mod.get_transcript(tmp_path, tmp_path, session.session_id, limit=50)
    finally:
        db_mod._db_instance = old

    assert turns is not None and len(turns) == 1
    assert turns[0]["instruction"] == session.last_user_message
    assert turns[0]["result"] == ""


def test_proactive_endpoint_persists_and_invokes_hook(tmp_path):
    from config import config as cfg

    cfg.mesh.db_path = str(tmp_path / "mesh_ep.db")
    cfg.mesh.worker_token = "tok"
    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = None
    if old is not None:
        old.close()

    try:
        db = db_mod.get_db()
        db.upsert_session(_session("sess_ep"))

        import src.control.task_server as ts

        called = {}
        ts.bind_proactive_hook(
            lambda sid, tid, text, bsid: called.update(
                session_id=sid, task_id=tid, text=text, backend_session_id=bsid
            )
        )

        try:
            resp = ts.report_proactive_turn(
                "sess_ep",
                ts.ProactiveTurnPayload(
                    node_id="Horse",
                    session_id="sess_ep",
                    output="Reaching back: the job is done.",
                    backend_session_id="bk-999",
                ),
            )
            assert resp["status"] == "accepted"
            task_id = resp["task_id"]

            # Persisted as a turn
            rows = db.get_session_turns("sess_ep")
            assert any(r["task_id"] == task_id and r["action"] == "proactive_turn" for r in rows)

            # Hook fired with the right payload (the "reach back")
            assert called["session_id"] == "sess_ep"
            assert called["text"] == "Reaching back: the job is done."
            assert called["backend_session_id"] == "bk-999"

            # Empty output is acknowledged without creating a turn
            resp2 = ts.report_proactive_turn(
                "sess_ep",
                ts.ProactiveTurnPayload(node_id="Horse", session_id="sess_ep", output="   "),
            )
            assert resp2["status"] == "empty"
        finally:
            ts.bind_proactive_hook(None)
    finally:
        db_mod._db_instance = None
        if db_mod._db_instance is None and old is not None:
            old.close()
        db_mod._db_instance = old


def test_proactive_endpoint_404_for_unknown_session(tmp_path):
    from config import config as cfg

    cfg.mesh.db_path = str(tmp_path / "mesh_404.db")
    cfg.mesh.worker_token = "tok"
    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = None
    if old is not None:
        old.close()
    try:
        db_mod.get_db()  # ensure schema exists
        from fastapi import HTTPException

        import src.control.task_server as ts

        with pytest.raises(HTTPException) as exc:
            ts.report_proactive_turn(
                "nope", ts.ProactiveTurnPayload(node_id="Horse", session_id="nope", output="hi")
            )
        assert exc.value.status_code == 404
    finally:
        db_mod._db_instance = None
        db_mod._db_instance = old


def test_proactive_turn_rejected_for_pinned_session_wrong_node(tmp_path):
    """[A74/P2-6] A session pinned to a node may not accept a proactive turn from a
    different node — closes the forged-turn vector under the shared token."""
    from config import config as cfg

    cfg.mesh.db_path = str(tmp_path / "mesh_own.db")
    cfg.mesh.worker_token = "tok"
    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = None
    if old is not None:
        old.close()
    try:
        db = db_mod.get_db()
        db.upsert_session(_session("sess_pinned"))  # pinned to "Horse"
        from fastapi import HTTPException

        import src.control.task_server as ts

        with pytest.raises(HTTPException) as exc:
            ts.report_proactive_turn(
                "sess_pinned",
                ts.ProactiveTurnPayload(
                    node_id="OtherNode", session_id="sess_pinned", output="spoofed"
                ),
            )
        assert exc.value.status_code == 403
        assert db.get_session_turns("sess_pinned") == []
    finally:
        db_mod._db_instance = None
        db_mod._db_instance = old


def test_proactive_turn_accepted_for_pinned_session_owning_node(tmp_path):
    """[A74/P2-6] The owning node's proactive turn still lands."""
    from config import config as cfg

    cfg.mesh.db_path = str(tmp_path / "mesh_own_ok.db")
    cfg.mesh.worker_token = "tok"
    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = None
    if old is not None:
        old.close()
    try:
        db = db_mod.get_db()
        db.upsert_session(_session("sess_ok"))
        import src.control.task_server as ts

        ts.bind_proactive_hook(lambda sid, tid, text, bsid: None)
        try:
            resp = ts.report_proactive_turn(
                "sess_ok",
                ts.ProactiveTurnPayload(node_id="Horse", session_id="sess_ok", output="legit turn"),
            )
            assert resp["status"] == "accepted"
            assert len(db.get_session_turns("sess_ok")) == 1
        finally:
            ts.bind_proactive_hook(None)
    finally:
        db_mod._db_instance = None
        db_mod._db_instance = old


def test_proactive_turn_accepted_for_unpinned_session_any_node(tmp_path):
    """[A74/P2-6] Unpinned sessions stay open to any worker (normal flow)."""
    from config import config as cfg

    cfg.mesh.db_path = str(tmp_path / "mesh_free.db")
    cfg.mesh.worker_token = "tok"
    import src.control.db as db_mod

    old = db_mod._db_instance
    db_mod._db_instance = None
    if old is not None:
        old.close()
    try:
        db = db_mod.get_db()
        free = _session("sess_free")
        free.machine_id = ""
        db.upsert_session(free)
        import src.control.task_server as ts

        ts.bind_proactive_hook(lambda sid, tid, text, bsid: None)
        try:
            resp = ts.report_proactive_turn(
                "sess_free",
                ts.ProactiveTurnPayload(
                    node_id="AnyNode", session_id="sess_free", output="unpinned ok"
                ),
            )
            assert resp["status"] == "accepted"
        finally:
            ts.bind_proactive_hook(None)
    finally:
        db_mod._db_instance = None
        db_mod._db_instance = old
