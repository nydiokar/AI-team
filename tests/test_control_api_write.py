"""U3 — Control API write surface tests (no network, no paid backend).

The write endpoints are thin adapters over the same services Telegram calls. We
use a stub orchestrator carrying the REAL SessionService (over an isolated store
via conftest) plus async spies for submit_instruction / compact_session and a sync
spy for cancel_task — so we assert the adapter wiring without invoking any backend.
"""

from contextlib import nullcontext
from io import BytesIO

import pytest
from fastapi.testclient import TestClient

from src.control import control_api
from src.control.db import get_db
from src.services.session_service import SessionService
from src.services.session_store import SessionStore
from tests.stage8a_legacy import unenrolled

TOKEN = "test-write-token"


class _FakeExecResult:
    def __init__(self, success=True, output="compacted", errors=None):
        self.success = success
        self.output = output
        self.errors = errors or []


class _FakeBackend:
    def __init__(self):
        self.closed = []

    def close(self, session):
        self.closed.append(session.session_id)


class _StubOrchestrator:
    def __init__(self):
        self.session_service = SessionService(SessionStore(), repo_path_validator=lambda _p: None)
        self.submitted = []  # (description, session_id, cwd, source)
        self.submit_kwargs = []
        self.parent_flow_run_ids = []  # [A32] loose lineage id per submit
        self.cancelled = []  # task_ids
        self.compacted = []  # session_ids
        self._backends = {"claude": _FakeBackend()}
        self._next_task_id = "task_web_1"
        # When set, submit_instruction raises the harness admission block instead of
        # accepting the task — mirrors orchestrator._enqueue_task with the Level-3
        # guard armed. None ⇒ normal accept.
        self.block_task_id = None

    async def submit_instruction(
        self,
        description,
        session_id=None,
        cwd=None,
        target_files=None,
        source="runtime",
        parent_flow_run_id=None,
        **_,
    ):
        if self.block_task_id is not None:
            from src.orchestrator import HarnessAdmissionBlocked

            raise HarnessAdmissionBlocked(self.block_task_id, "local_execution_disabled")
        self.submitted.append((description, session_id, cwd, source))
        self.submit_kwargs.append(
            {
                "target_files": target_files,
                "parent_flow_run_id": parent_flow_run_id,
                **_,
            }
        )
        # [A32] Record the loose lineage id separately so tests can assert it is
        # threaded from InstructionBody without disturbing the legacy tuple shape.
        self.parent_flow_run_ids.append(parent_flow_run_id)
        return self._next_task_id

    def cancel_task(self, task_id):
        self.cancelled.append(task_id)
        return True

    async def _cancel_task_off_loop(self, task_id):
        return self.cancel_task(task_id)

    async def compact_session(self, session_id):
        self.compacted.append(session_id)
        return _FakeExecResult()


@pytest.fixture
def orch():
    return _StubOrchestrator()


@pytest.fixture
def client(monkeypatch, orch):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    return TestClient(control_api.build_control_api(orch))


def _auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


# --- auth on every write ----------------------------------------------------


def test_writes_require_auth(client):
    assert client.post("/api/instructions", json={"description": "hi"}).status_code in (401, 403)
    assert client.post(
        "/api/sessions", json={"backend": "claude", "repo_path": "/x"}
    ).status_code in (401, 403)


# --- create session ---------------------------------------------------------


def test_create_session_tags_web_origin(client, orch, tmp_path):
    r = client.post(
        "/api/sessions", headers=_auth(), json={"backend": "claude", "repo_path": str(tmp_path)}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["session"]["origin_channel"] == "web"
    assert body["session"]["origin_kind"] == "user"
    # And it is visible through the read endpoint.
    sid = body["session"]["session_id"]
    sessions = client.get("/api/sessions", headers=_auth()).json()["sessions"]
    assert any(s["session_id"] == sid for s in sessions)


def test_create_session_unknown_backend_is_400(client, tmp_path):
    r = client.post(
        "/api/sessions", headers=_auth(), json={"backend": "nope", "repo_path": str(tmp_path)}
    )
    assert r.status_code == 400
    assert r.json()["detail"]["reason"] == "unknown_backend"


def test_create_session_invalid_repo_path_is_400_with_detail(monkeypatch):
    """Feature #38: a bad LOCAL repo_path is rejected at create time with a 400,
    the stable reason, and the human detail surfaced through the envelope — so the
    web client can show *why* instead of opening a doomed session."""
    from src.services.session_service import CommandResult

    def reject(_p):
        return CommandResult(False, reason="invalid_repo_path", detail="Path does not exist.")

    orch = _StubOrchestrator()
    orch.session_service = SessionService(SessionStore(), repo_path_validator=reject)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    client = TestClient(control_api.build_control_api(orch))

    r = client.post(
        "/api/sessions", headers=_auth(), json={"backend": "claude", "repo_path": "/no/such/dir"}
    )
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert detail["reason"] == "invalid_repo_path"
    assert detail["detail"] == "Path does not exist."
    # Nothing was created.
    assert client.get("/api/sessions", headers=_auth()).json()["sessions"] == []


# --- instructions -----------------------------------------------------------


def test_instruction_one_off(client, orch):
    r = client.post("/api/instructions", headers=_auth(), json={"description": "do a thing"})
    assert r.status_code == 200
    assert r.json()["task_id"] == "task_web_1"
    assert orch.submitted[-1] == ("do a thing", None, None, "web_oneoff")
    # [A32] No lineage supplied ⇒ None threaded (byte-identical to pre-A32).
    assert orch.parent_flow_run_ids[-1] is None


def test_instruction_oversized_description_rejected(client, orch):
    """[A72/P2-3] Generous server-side cap on the write surface: an oversized
    description must be rejected by pydantic (422) without reaching the service."""
    from src.control.control_api import _MAX_INSTRUCTION_CHARS

    big = "x" * (_MAX_INSTRUCTION_CHARS + 1)
    r = client.post("/api/instructions", headers=_auth(), json={"description": big})
    assert r.status_code == 422
    assert orch.submitted == []
    # A description just under the cap still passes through.
    ok = "x" * (_MAX_INSTRUCTION_CHARS - 1)
    r2 = client.post("/api/instructions", headers=_auth(), json={"description": ok})
    assert r2.status_code == 200
    assert orch.submitted[-1][0] == ok


def test_manager_objective_oversized_rejected(client, orch):
    """[A72/P2-3] Manager boot objective shares the cap."""
    from src.control.control_api import _MAX_INSTRUCTION_CHARS

    big = "y" * (_MAX_INSTRUCTION_CHARS + 1)
    r = client.post("/api/manager", headers=_auth(), json={"objective": big, "repo_path": "/tmp"})
    assert r.status_code == 422


def test_case_open_objective_oversized_rejected(client, orch):
    """[A72/P2-3] M3.3 open-case objective shares the cap."""
    from src.control.control_api import _MAX_INSTRUCTION_CHARS

    big = "z" * (_MAX_INSTRUCTION_CHARS + 1)
    r = client.post("/api/cases", headers=_auth(), json={"objective": big, "session_id": "s1"})
    assert r.status_code == 422


def test_instruction_threads_parent_flow_run_id(client, orch):
    """[A32] A Manager→worker dispatch passes parent_flow_run_id; it must reach
    submit_instruction (which stamps it onto the child flow_runs row). Endpoint
    just threads it — no gating here."""
    r = client.post(
        "/api/instructions",
        headers=_auth(),
        json={"description": "child work", "parent_flow_run_id": "flow_parent_1"},
    )
    assert r.status_code == 200
    assert orch.parent_flow_run_ids[-1] == "flow_parent_1"


# test_instruction_to_session_flips_busy RETIRED at the A82 Stage-8b convergence
# cutoff: it asserted the legacy optimistic-BUSY write for an UNENROLLED session
# turn via /api/instructions — the branch deleted with the legacy execution path
# (a managed/enrolled turn never flips BUSY: queued is not busy). The managed
# enrolled envelope is covered by
# tests/test_turn_queue_producer1.py::test_P1_08_web_enrolled_envelope_and_no_busy.
def test_instruction_unknown_session_404(client):
    r = client.post(
        "/api/instructions", headers=_auth(), json={"description": "x", "session_id": "nope"}
    )
    assert r.status_code == 404


# --- admission block (HarnessAdmissionBlocked) ------------------------------


def test_blocked_oneoff_instruction_is_409_with_reason(client, orch):
    """A one-off submit refused at admission returns a clean 409
    with the stable machine reason + human detail — not an opaque 500."""
    orch.block_task_id = "task_blocked_1"
    r = client.post(
        "/api/instructions", headers=_auth(), json={"description": "migrate the auth schema"}
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["reason"] == "local_execution_disabled"
    assert detail["task_id"] == "task_blocked_1"
    assert detail["detail"]  # non-empty human copy
    # Nothing was accepted.
    assert orch.submitted == []


def test_blocked_session_instruction_reverts_busy_to_idle(client, orch, tmp_path):
    """When a session submit is blocked AFTER the optimistic mark_busy, the session
    must be returned to IDLE — never stranded BUSY with no in-flight task."""
    from src.core.interfaces import SessionStatus

    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    sid = res.session.session_id
    orch.block_task_id = "task_blocked_2"

    r = client.post(
        "/api/instructions",
        headers=_auth(),
        json={"description": "rewrite the mesh router", "session_id": sid},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "local_execution_disabled"
    # The session is usable again, not stuck BUSY.
    s = orch.session_service.store.get(sid)
    assert s.status == SessionStatus.IDLE


# --- idempotency ------------------------------------------------------------


def test_idempotency_key_dedupes_instruction(client, orch):
    h = {**_auth(), "Idempotency-Key": "k1"}
    r1 = client.post("/api/instructions", headers=h, json={"description": "once"})
    r2 = client.post("/api/instructions", headers=h, json={"description": "once"})
    assert r1.json() == r2.json()
    assert len(orch.submitted) == 1  # second call did not re-act


def test_idempotency_key_is_concurrency_safe(monkeypatch, orch):
    """CONC-1: two genuinely concurrent requests sharing an Idempotency-Key must
    collapse to a single side effect. We drive the ASGI app directly with
    asyncio.gather so both requests are in-flight on one event loop at once (the
    TestClient serializes requests through a single portal and cannot reproduce
    this). Without the per-key guard the second request misses the cache mid-flight
    and submits a duplicate; with it, the second blocks on the asyncio.Lock and then
    serves the first's cached response.

    Regression guard: an event-loop deadlock would also surface here (the test
    would time out) if the async path ever held a blocking threading.Lock across
    its ``await``."""
    import asyncio

    import httpx

    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    app = control_api.build_control_api(orch)

    # Force interleave: the first submit yields control mid-flight so the second
    # request runs before the first stores its idempotent response.
    orig = orch.submit_instruction
    first = {"seen": False}

    async def slow_submit(*a, **k):
        if not first["seen"]:
            first["seen"] = True
            # Let the gather's second coroutine reach the guard before we finish.
            await asyncio.sleep(0.05)
        return await orig(*a, **k)

    orch.submit_instruction = slow_submit

    async def _run():
        h = {**_auth(), "Idempotency-Key": "race"}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as ac:
            r1, r2 = await asyncio.gather(
                ac.post("/api/instructions", headers=h, json={"description": "once"}),
                ac.post("/api/instructions", headers=h, json={"description": "once"}),
            )
            return r1.json(), r2.json()

    j1, j2 = asyncio.run(asyncio.wait_for(_run(), timeout=5))

    # Exactly one real submission despite two concurrent identical requests.
    assert len(orch.submitted) == 1
    assert j1 == j2


# --- file upload ------------------------------------------------------------


def test_upload_local_session_writes_uploads_dir(orch, tmp_path):
    import asyncio

    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    assert res.ok
    unenrolled(
        get_db(), res.session.session_id
    )  # [A82 Stage 8a] legacy branch: an unenrolled session

    body = asyncio.run(
        control_api._store_session_upload(orch, res.session, "note.txt", BytesIO(b"hello"))
    )

    assert body["ok"] is True
    assert body["path"] == "uploads/note.txt"
    assert body["delivery"] == "local"
    assert (tmp_path / "uploads" / "note.txt").read_bytes() == b"hello"
    assert orch.submitted == []


def test_upload_local_session_with_instruction_references_deduped_name(orch, tmp_path):
    import asyncio

    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    assert res.ok
    unenrolled(
        get_db(), res.session.session_id
    )  # [A82 Stage 8a] legacy branch: an unenrolled session
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    (upload_dir / "note.txt").write_text("old", encoding="utf-8")

    body = asyncio.run(
        control_api._store_session_upload(
            orch,
            res.session,
            "note.txt",
            BytesIO(b"new"),
            instruction="read this",
        )
    )

    assert body["delivery"] == "attached"
    assert body["path"] == "uploads/note_1.txt"
    assert body["instruction"] == "read this\n\n📎 File: `uploads/note_1.txt`"
    assert (upload_dir / "note_1.txt").read_bytes() == b"new"
    assert orch.submitted[-1][0] == "read this\n\n📎 File: `uploads/note_1.txt`"


def test_upload_remote_session_stages_without_separate_delivery_task(
    orch,
    monkeypatch,
    tmp_path,
):
    import asyncio

    res = orch.session_service.create_session(
        backend="claude",
        repo_path=r"C:\Users\Cicada38\Projects\tokens_ingest",
    )
    assert res.ok
    res.session.machine_id = "Horse"
    orch.session_service.store.save(res.session)
    monkeypatch.setattr("src.control.node_inspector.session_node", lambda _session: "Horse")
    monkeypatch.setattr(control_api, "_upload_staging_root", lambda: tmp_path / "state" / "uploads")

    body = asyncio.run(
        control_api._store_session_upload(orch, res.session, "spec.md", BytesIO(b"# spec"))
    )

    assert body["ok"] is True
    assert body["path"] == "uploads/spec.md"
    assert body["delivery"] == "pending_instruction"
    assert body["staged_file"]["filename"] == "spec.md"
    assert orch.submitted == []
    staged_files = list((tmp_path / "state" / "uploads").glob("*/spec.md"))
    assert len(staged_files) == 1
    assert staged_files[0].read_bytes() == b"# spec"
    wrong_gateway_path = (
        tmp_path / r"C:\Users\Cicada38\Projects\tokens_ingest" / "uploads" / "spec.md"
    )
    assert not wrong_gateway_path.exists()


def test_upload_remote_session_with_instruction_attaches_file_to_single_turn(
    orch,
    monkeypatch,
    tmp_path,
):
    import asyncio

    from src.core.interfaces import SessionStatus

    res = orch.session_service.create_session(
        backend="claude",
        repo_path=r"C:\Users\Cicada38\Projects\tokens_ingest",
    )
    assert res.ok
    unenrolled(
        get_db(), res.session.session_id
    )  # [A82 Stage 8a] legacy branch: an unenrolled session
    res.session.machine_id = "Horse"
    orch.session_service.store.save(res.session)
    monkeypatch.setattr("src.control.node_inspector.session_node", lambda _session: "Horse")
    monkeypatch.setattr(control_api, "_upload_staging_root", lambda: tmp_path / "state" / "uploads")

    body = asyncio.run(
        control_api._store_session_upload(
            orch,
            res.session,
            "spec.md",
            BytesIO(b"# spec"),
            instruction="summarize this",
        )
    )

    assert body["ok"] is True
    assert body["delivery"] == "attached"
    assert body["instruction"] == "summarize this\n\n📎 File: `uploads/spec.md`"
    assert orch.submitted == [
        (
            "summarize this\n\n📎 File: `uploads/spec.md`",
            res.session.session_id,
            res.session.repo_path,
            "web_session",
        )
    ]
    meta = orch.submit_kwargs[0]["extra_metadata"]
    assert meta["staged_file"]["filename"] == "spec.md"
    assert "task_type" not in meta
    stored = orch.session_service.store.get(res.session.session_id)
    assert stored.status == SessionStatus.BUSY
    assert stored.last_task_id == orch._next_task_id
    staged_files = list((tmp_path / "state" / "uploads").glob("*/spec.md"))
    assert len(staged_files) == 1
    assert staged_files[0].read_bytes() == b"# spec"


def test_instruction_metadata_includes_pending_uploaded_file():
    body = control_api.InstructionBody(
        description="summarize this\n\n📎 File: `uploads/spec.md`",
        session_id="session-1",
        upload_attachment=control_api.UploadedFileAttachment(
            path="uploads/spec.md",
            staged_file={"file_id": "stage-1", "filename": "spec.md"},
        ),
    )

    meta = control_api._instruction_extra_metadata(body)

    assert meta["staged_file"] == {"file_id": "stage-1", "filename": "spec.md"}


# --- stop / compact ---------------------------------------------------------


def test_stop_cancels_last_task(client, orch, tmp_path):
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    s = res.session
    s.last_task_id = "task_running"
    orch.session_service.store.save(s)

    r = client.post(f"/api/sessions/{s.session_id}/stop", headers=_auth())
    assert r.status_code == 200 and r.json()["cancelled"] is True
    assert orch.cancelled == ["task_running"]
    # Stop records the run outcome, but CANCELLED is not a closed lifecycle.
    from src.core.interfaces import SessionStatus

    stopped = orch.session_service.store.get(s.session_id)
    assert stopped.status == SessionStatus.CANCELLED
    assert stopped.status != SessionStatus.CLOSED


def test_compact_returns_result_shape(client, orch, tmp_path):
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    sid = res.session.session_id
    r = client.post(f"/api/sessions/{sid}/compact", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["output"] == "compacted"
    assert orch.compacted == [sid]


def test_stop_unknown_session_404(client):
    assert client.post("/api/sessions/nope/stop", headers=_auth()).status_code == 404


# --- parity: close / restore / model (U3.5/P5) ------------------------------


def test_close_then_restore(client, orch, tmp_path):
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    sid = res.session.session_id

    rc = client.post(f"/api/sessions/{sid}/close", headers=_auth())
    assert rc.status_code == 200 and rc.json()["session"]["status"] == "closed"

    rr = client.post(f"/api/sessions/{sid}/restore", headers=_auth())
    assert rr.status_code == 200 and rr.json()["session"]["status"] == "idle"


def test_keep_session_persists_note_through_close(client, orch, tmp_path):
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    sid = res.session.session_id
    before_updated_at = res.session.updated_at

    rk = client.post(
        f"/api/sessions/{sid}/keep",
        headers=_auth(),
        json={"keep_pinned": True, "keep_note": "follow up on flaky deploy"},
    )
    assert rk.status_code == 200
    assert rk.json()["session"]["keep_pinned"] is True
    assert rk.json()["session"]["keep_note"] == "follow up on flaky deploy"
    assert rk.json()["session"]["updated_at"] == before_updated_at

    rc = client.post(f"/api/sessions/{sid}/close", headers=_auth())
    assert rc.status_code == 200
    assert rc.json()["session"]["status"] == "closed"
    assert rc.json()["session"]["keep_pinned"] is True
    assert rc.json()["session"]["keep_note"] == "follow up on flaky deploy"

    sessions = client.get("/api/sessions", headers=_auth()).json()["sessions"]
    kept = next(s for s in sessions if s["session_id"] == sid)
    assert kept["keep_pinned"] is True
    assert kept["keep_note"] == "follow up on flaky deploy"

    kept_only = client.get("/api/sessions?keep_pinned=true", headers=_auth()).json()["sessions"]
    assert [s["session_id"] for s in kept_only] == [sid]


def test_stored_unknown_model_still_opens_lists_and_runs(client, orch, tmp_path):
    """#475: sessions written before the refusal keep working, with a notice."""
    from src.orchestrator import _session_dispatch_payload

    stored = orch.session_service.store.create(
        backend="claude", repo_path=str(tmp_path), model="claude-sonnet-5-6"
    )

    detail = client.get(f"/api/sessions/{stored.session_id}", headers=_auth())
    listed = client.get("/api/sessions", headers=_auth()).json()["sessions"]

    assert detail.status_code == 200
    session = detail.json()["session"]
    assert session["model"] == "claude-sonnet-5-6"
    assert session["model_replacement"] == session["default_model"]
    assert [s["model_replacement"] for s in listed if s["session_id"] == stored.session_id] == [
        session["model_replacement"]
    ]
    assert _session_dispatch_payload(stored)["model"] == session["model_replacement"]


def test_keep_session_rejects_oversized_body(client, orch, tmp_path):
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    sid = res.session.session_id

    r = client.post(
        f"/api/sessions/{sid}/keep",
        headers=_auth(),
        json={"keep_pinned": True, "keep_note": "x" * 5000},
    )
    assert r.status_code == 413
    assert r.json()["detail"]["reason"] == "payload_too_large"


def test_restore_non_closed_is_409(client, orch, tmp_path):
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    r = client.post(f"/api/sessions/{res.session.session_id}/restore", headers=_auth())
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "not_closed"


def test_set_model_valid_and_unknown(client, orch, tmp_path):
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    sid = res.session.session_id

    ok = client.post(f"/api/sessions/{sid}/model", headers=_auth(), json={"model": "opus"})
    assert ok.status_code == 200 and ok.json()["session"]["model"] == "opus"

    bad = client.post(f"/api/sessions/{sid}/model", headers=_auth(), json={"model": "nope-9000"})
    assert bad.status_code == 400 and bad.json()["detail"]["reason"] == "unknown_model"


def test_close_unknown_session_404(client):
    assert client.post("/api/sessions/nope/close", headers=_auth()).status_code == 404


# --- parity tier 2: inspect / jobs (U3.5/P6,P7) -----------------------------


def test_inspect_routes_through_inspector(client, orch, monkeypatch, tmp_path):
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    sid = res.session.session_id

    class _FakeInspector:
        async def run(self, session, op, params):
            assert op == "list_dirs"
            return {"path": session.repo_path, "dirs": ["a", "b"]}

    import src.control.node_inspector as ni

    monkeypatch.setattr(ni, "get_inspector", lambda: _FakeInspector())

    r = client.post(
        f"/api/sessions/{sid}/inspect", headers=_auth(), json={"op": "list_dirs", "limit": 12}
    )
    assert r.status_code == 200 and r.json()["dirs"] == ["a", "b"]


def test_inspect_unknown_session_404(client):
    assert (
        client.post(
            "/api/sessions/nope/inspect", headers=_auth(), json={"op": "list_dirs"}
        ).status_code
        == 404
    )


def test_jobs_returns_running_and_recent(client, monkeypatch):
    import src.control.control_api as capi

    class _FakeDB:
        def read_snapshot(self):
            return nullcontext()

        def list_jobs(self, status=None, session_id=None, ownership=None, limit=20):
            return [{"id": "j1", "status": status or "done"}]

    monkeypatch.setattr(capi, "_db", lambda: _FakeDB())
    r = client.get("/api/jobs", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert "running" in body and "recent" in body


def test_jobs_prefers_orchestrator_merged_view(monkeypatch, orch):
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)

    def _list_watched_jobs(limit=20, session_id=None, ownership=None):
        return {
            "running": [{"id": "remote-running", "status": "running"}],
            "recent": [{"id": "remote-done", "status": "done"}],
        }

    orch.list_watched_jobs = _list_watched_jobs
    client = TestClient(control_api.build_control_api(orch))

    r = client.get("/api/jobs", headers=_auth())
    assert r.status_code == 200
    assert r.json() == {
        "running": [{"id": "remote-running", "status": "running"}],
        "recent": [{"id": "remote-done", "status": "done"}],
    }


def test_jobs_supports_unowned_filter(client, monkeypatch):
    import src.control.control_api as capi

    calls = []

    class _FakeDB:
        def read_snapshot(self):
            return nullcontext()

        def list_jobs(self, status=None, session_id=None, ownership=None, limit=20):
            calls.append((status, session_id, ownership, limit))
            if ownership == "unowned":
                return [{"id": "unowned", "status": status or "done", "session_id": None}]
            return [{"id": "owned", "status": status or "done", "session_id": "sess_1"}]

    monkeypatch.setattr(capi, "_db", lambda: _FakeDB())
    r = client.get("/api/jobs?ownership=unowned", headers=_auth())

    assert r.status_code == 200
    assert r.json()["running"][0]["id"] == "unowned"
    assert calls[0][2] == "unowned"


def test_jobs_rejects_conflicting_session_and_unowned(client):
    r = client.get("/api/jobs?session_id=sess_1&ownership=unowned", headers=_auth())
    assert r.status_code == 400


def test_jobs_requires_auth(client):
    assert client.get("/api/jobs").status_code in (401, 403)


# --- [M3.3] POST /api/cases — open a new Case on an existing Manager session ---


def _wire_open_case(orch, *, returns="case-new"):
    """Give the stub orchestrator the two hooks the /api/cases route calls."""
    orch.open_case_calls = []

    def _open_case(objective, session_id, role="manager", completion_criteria=None, round_cap=None):
        orch.open_case_calls.append((objective, session_id, role, completion_criteria, round_cap))
        return returns

    orch.open_case = _open_case


def test_open_case_opens_on_existing_session(client, orch):
    _wire_open_case(orch, returns="case-new")
    sess = orch.session_service.store.create(backend="claude", repo_path="/tmp/repo")
    r = client.post(
        "/api/cases",
        json={
            "objective": "next objective",
            "session_id": sess.session_id,
            "completion_criteria": "tests green",
        },
        headers=_auth(),
    )
    assert r.status_code == 200
    assert r.json() == {"ok": True, "case_id": "case-new"}
    assert orch.open_case_calls == [
        ("next objective", sess.session_id, "manager", "tests green", None)
    ]


def test_open_case_threads_round_cap_through_route(client, orch):
    """[A52] round_cap on the body reaches orchestrator.open_case."""
    _wire_open_case(orch, returns="case-rc")
    sess = orch.session_service.store.create(backend="claude", repo_path="/tmp/repo")
    r = client.post(
        "/api/cases",
        json={"objective": "obj", "session_id": sess.session_id, "round_cap": 6},
        headers=_auth(),
    )
    assert r.status_code == 200
    assert orch.open_case_calls[0][4] == 6


def test_open_case_rejects_non_positive_round_cap_422(client, orch):
    """[A52] a non-positive round_cap is rejected at the boundary (422), never
    silently widened to the engine default."""
    _wire_open_case(orch)
    sess = orch.session_service.store.create(backend="claude", repo_path="/tmp/repo")
    r = client.post(
        "/api/cases",
        json={"objective": "obj", "session_id": sess.session_id, "round_cap": 0},
        headers=_auth(),
    )
    assert r.status_code == 422
    assert orch.open_case_calls == []  # never reached the seam


def test_open_case_unknown_session_returns_404(client, orch):
    _wire_open_case(orch)
    r = client.post("/api/cases", json={"objective": "x", "session_id": "ghost"}, headers=_auth())
    assert r.status_code == 404


def test_open_case_requires_auth(client):
    assert client.post("/api/cases", json={"objective": "x", "session_id": "s"}).status_code in (
        401,
        403,
    )


# --- upload: canonical node resolution + structured errors ------------------


def _pin_session(orch, machine_id, repo_path):
    res = orch.session_service.create_session(backend="claude", repo_path=repo_path)
    assert res.ok
    res.session.machine_id = machine_id
    orch.session_service.store.save(res.session)
    return res.session


def test_upload_endpoint_remote_session_resolves_via_db_when_registry_empty(
    client, orch, monkeypatch, tmp_path
):
    """Regression (Docker split, MESH_EMBEDDED_SERVER=false): the gateway's in-memory
    registry is empty and the worker node exists only in the shared mesh DB.
    session_node is deliberately NOT mocked — the old tests mocked it, which is
    exactly how this regressed unnoticed. Was: 500 (mkdir of the worker's
    Windows repo path on the gateway's read-only FS)."""
    from unittest.mock import patch

    from config import config
    from src.control.db import MeshDB
    from src.control.node_registry import NodeRegistry

    monkeypatch.setattr(config.mesh, "enabled", True)
    monkeypatch.setattr(control_api, "_upload_staging_root", lambda: tmp_path / "state" / "uploads")
    db = MeshDB(str(tmp_path / "mesh.db"))
    db.upsert_node("Horse", "100.0.0.2", 9001, ["claude"], 2)
    repo = r"C:\Users\Cicada38\Projects\tokens_ingest"
    session = _pin_session(orch, "Horse", repo)

    with (
        patch("src.control.node_registry.get_registry", return_value=NodeRegistry()),
        patch("src.control.db.get_db", return_value=db),
    ):
        resp = client.post(
            f"/api/sessions/{session.session_id}/upload",
            headers=_auth(),
            files={"file": ("spec.md", b"# spec")},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["delivery"] == "pending_instruction"
    assert body["staged_file"]["filename"] == "spec.md"
    assert len(list((tmp_path / "state" / "uploads").glob("*/spec.md"))) == 1


def test_upload_pinned_session_unknown_node_is_structured_409_not_500(
    client, orch, monkeypatch, tmp_path
):
    from unittest.mock import patch

    from config import config
    from src.control.node_registry import NodeRegistry

    monkeypatch.setattr(config.mesh, "enabled", True)
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    session = _pin_session(orch, "ghost", str(tmp_path))
    session.repo_path = str(blocker)  # uploads/ can't be created beneath a file
    orch.session_service.store.save(session)

    with (
        patch("src.control.node_registry.get_registry", return_value=NodeRegistry()),
        patch("src.control.db.get_db", return_value=None),
    ):
        resp = client.post(
            f"/api/sessions/{session.session_id}/upload",
            headers=_auth(),
            files={"file": ("a.txt", b"x")},
        )

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["ok"] is False
    assert detail["reason"] == "session_repo_unreachable"
    assert "not registered" in detail["detail"]


def test_upload_unpinned_unwritable_repo_is_structured_500(client, orch, tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    session = _pin_session(orch, "", str(tmp_path))
    unenrolled(get_db(), session.session_id)  # [A82 Stage 8a] legacy branch: an unenrolled session
    session.repo_path = str(blocker)
    orch.session_service.store.save(session)

    resp = client.post(
        f"/api/sessions/{session.session_id}/upload",
        headers=_auth(),
        files={"file": ("a.txt", b"x")},
    )

    assert resp.status_code == 500
    assert resp.json()["detail"]["reason"] == "upload_write_failed"


def test_upload_remote_staging_failure_is_structured_503(orch, monkeypatch, tmp_path):
    import asyncio

    from fastapi import HTTPException

    blocker = tmp_path / "ro"
    blocker.write_text("x", encoding="utf-8")
    res = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    monkeypatch.setattr("src.control.node_inspector.session_node", lambda _s: "Horse")
    monkeypatch.setattr(control_api, "_upload_staging_root", lambda: blocker)  # mkdir under a file

    with pytest.raises(HTTPException) as exc:
        asyncio.run(control_api._store_session_upload(orch, res.session, "a.txt", BytesIO(b"x")))
    assert exc.value.status_code == 503
    assert exc.value.detail["reason"] == "upload_staging_unavailable"
