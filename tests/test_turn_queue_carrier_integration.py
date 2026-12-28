"""A82 Stage 3 rework — fake-carrier END-TO-END integration (packet §7 gate).

Real pieces: a file-backed SQLite `MeshDB`, the REAL task-server FastAPI app
(in-process via TestClient), and the REAL `WorkerAgent` bookkeeping
(`_fetch_pending` → `_handle_task` → claim/reserve/start → result spool →
`/result-managed` → receipt-matched prune; drain; boot replay through `run()`).
Only the backend execution (`_execute_task`) is faked, so no paid CLI is ever
invoked. Also covers the m1/m2 route hardening and flag-OFF legacy isolation.
"""

import asyncio
import json
import urllib.error
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import src.control.task_server as ts
import src.worker.agent as agent_mod
from src.control.db import MeshDB
from src.core.interfaces import Session, SessionStatus
from src.worker.agent import WorkerAgent
from src.worker.managed_result_spool import (
    MAX_ENVELOPE_BYTES,
    ManagedClaimStore,
    ManagedResultSpool,
)

NODE = "Horse"
TOKEN = "tok"
NOW = datetime(2026, 9, 25, 12, 0, 0).isoformat()


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #
@pytest.fixture()
def db(tmp_path, monkeypatch) -> MeshDB:
    import src.control.db as db_mod
    import src.control.node_registry as nr_mod

    mdb = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr(ts, "get_db", lambda: mdb)
    # The node registry persists through src.control.db.get_db — point it at the
    # temp DB too, and use a fresh in-memory registry per test.
    monkeypatch.setattr(db_mod, "get_db", lambda: mdb)
    monkeypatch.setattr(nr_mod, "_registry", nr_mod.NodeRegistry())
    monkeypatch.setattr(ts, "_worker_token", lambda: TOKEN)
    return mdb


class _ManagedCapableBackend:
    """Placeholder backend instance that declares a managed execution path
    (execution itself is faked via `_execute_task` in most tests)."""

    def is_quiescent(self, session) -> bool:
        return True


def _register_node(
    client: TestClient,
    *,
    queue_protocols=(0, 1),
    managed_backends=("claude",),
    incarnation_id: str = "i",
) -> None:
    # [4e review F3] Managed claims are fenced to the REGISTERED incarnation:
    # register the one the test then presents.
    r = client.post(
        "/nodes/register",
        json={
            "node_id": NODE,
            "tailscale_ip": "127.0.0.1",
            "api_port": 0,
            "incarnation_id": incarnation_id,
            "capabilities": {
                "backends": ["claude", "codex"],
                "queue_protocols": list(queue_protocols),
                "managed_backends": list(managed_backends),
            },
        },
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r.status_code == 200, r.text


class _ClientHTTP:
    """The worker's `_HTTP` contract (post/get returning parsed JSON, raising
    `urllib.error.HTTPError` on >=400) backed by the in-process task server.
    `faults` maps a path substring to a list of injected failures consumed in
    order: an int status (HTTPError), "timeout" (TimeoutError), or a dict
    (returned as a 2xx body WITHOUT calling the server)."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.calls: list[tuple] = []
        self.faults: dict[str, list[Any]] = {}

    def _fault(self, path: str) -> Any:
        for frag, queue in self.faults.items():
            if frag in path and queue:
                return queue.pop(0)
        return None

    def _raise_or_return(self, path: str, resp) -> Any:
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(path, resp.status_code, resp.text, None, None)
        return resp.json()

    def post(self, path: str, body: Any = None, timeout: int = 10) -> Any:
        self.calls.append(("POST", path, body))
        fault = self._fault(path)
        if isinstance(fault, int):
            raise urllib.error.HTTPError(path, fault, "injected", None, None)
        if fault == "timeout":
            raise TimeoutError("injected timeout")
        if isinstance(fault, dict):
            return fault
        resp = self.client.post(path, json=body, headers={"Authorization": f"Bearer {TOKEN}"})
        return self._raise_or_return(path, resp)

    def get(self, path: str, params: dict[str, str] | None = None, timeout: int = 10) -> Any:
        self.calls.append(("GET", path, params))
        resp = self.client.get(
            path, params=params or {}, headers={"Authorization": f"Bearer {TOKEN}"}
        )
        return self._raise_or_return(path, resp)


def _worker(
    tmp_path,
    http,
    *,
    managed: bool = True,
    incarnation: str = "inc-1",
    max_retained: int | None = None,
) -> WorkerAgent:
    w = WorkerAgent.__new__(WorkerAgent)
    w.cfg = SimpleNamespace(
        node_id=NODE,
        backends=["claude"],
        max_concurrent=2,
        accept_unpinned=True,
        managed_turns=managed,
        tailscale_ip="127.0.0.1",
        api_port=0,
        projects_root="",
        controller_url="http://test",
        worker_token=TOKEN,
        list_repos=lambda: [],
    )
    w._http = http
    w._incarnation_id = incarnation
    w._active, w._active_meta = {}, {}
    w._slots_used = 0
    w._inflight_sessions = set()
    w._semaphore = asyncio.Semaphore(2)
    w._codex_control_semaphore = asyncio.Semaphore(1)
    w._heartbeat_now, w._poll_now, w._shutdown = asyncio.Event(), asyncio.Event(), asyncio.Event()
    w._jobs = agent_mod.JobSupervisor(http, NODE, tmp_path / "jobs")
    w._backends, w._telemetry_sink, w._canary = {"claude": _ManagedCapableBackend()}, None, True
    w._model_capabilities = {}
    kw = {} if max_retained is None else {"max_retained_bytes": max_retained}
    w._result_spool = ManagedResultSpool(str(tmp_path / "carrier_state"), **kw)
    w._pending_result_delivery = set()
    w._managed_claims = {}
    w._claim_store = ManagedClaimStore(str(tmp_path / "carrier_state"))
    w._start_retry_delays = (0.0, 0.0, 0.0)
    w._result_delivery_semaphore = asyncio.Semaphore(2)
    w._delivering = set()
    w._delivery_parked = set()
    w._held_probe_at = {}
    w._held_probe_interval_sec = 0.0
    w._managed_claims_blocked = None
    if managed and isinstance(http, _ClientHTTP):
        w._register()  # registers queue protocol 1 + managed backends via the real route
    return w


def _seed_turn(
    db: MeshDB,
    task_id: str = "t-1",
    session_id: str = "sess-1",
    prompt: str = "frozen prompt",
    backend: str = "claude",
) -> None:
    db.upsert_session(
        Session(
            session_id=session_id,
            backend=backend,
            repo_path="/tmp/repo",
            status=SessionStatus.IDLE,
            created_at=NOW,
            updated_at=NOW,
            machine_id=NODE,
        )
    )
    db.enroll_session(session_id)
    db.enqueue_turn(
        task_id=task_id,
        session_id=session_id,
        backend=backend,
        action="resume_session",
        payload={"task_id": task_id, "prompt": prompt},
        turn_source="human",
        turn_kind="instruction",
        machine_id=NODE,
    )
    db.activate_turn(task_id)


class _FakeBackend:
    """Stands in for `_execute_task`: records the row it was asked to run and
    returns a remote-carrier result carrying a NATIVE backend session id."""

    def __init__(self, native_id: str = "native-remote-abc") -> None:
        self.rows: list[dict[str, Any]] = []
        self.native_id = native_id

    async def __call__(
        self,
        task_row,
        backends,
        http=None,
        telemetry_sink=None,
        node_id="",
        ownership=None,
        on_process=None,
    ):
        self.rows.append({**task_row, "_ownership": ownership})
        if on_process is not None and getattr(self, "pid", None):
            on_process({"pid": self.pid, "create_time": 1000.0})
        return {
            "success": True,
            "output": f"answer to {task_row['payload']['prompt']}",
            "errors": [],
            "files_modified": [],
            "execution_time": 0.01,
            "timestamp": NOW,
            "return_code": 0,
            "backend_session_id": self.native_id,
        }


def _spooled(w: WorkerAgent) -> list[str]:
    return [tid for tid, _tok, _env in w._result_spool.list_spooled()]


def _row(db: MeshDB, task_id: str) -> dict[str, Any]:
    return dict(db._conn().execute("SELECT * FROM mesh_tasks WHERE id = ?", (task_id,)).fetchone())


def _sess(db: MeshDB, sid: str) -> dict[str, Any]:
    return dict(
        db._conn().execute("SELECT * FROM sessions WHERE session_id = ?", (sid,)).fetchone()
    )


# --------------------------------------------------------------------------- #
# INT01 — full managed path + remote native-id commit
# --------------------------------------------------------------------------- #
def test_INT01_managed_turn_end_to_end_remote_native_id(db, tmp_path, monkeypatch):
    backend = _FakeBackend("native-remote-abc")
    monkeypatch.setattr(agent_mod, "_execute_task", backend)
    http = _ClientHTTP(TestClient(ts.app))
    w = _worker(tmp_path, http)
    _seed_turn(db, "t-1", "sess-1", prompt="frozen prompt")

    async def scenario():
        rows = await w._fetch_pending()
        managed = [r for r in rows if r["id"] == "t-1"]
        assert managed and managed[0]["queue_protocol"] == 1
        assert "claim_token" not in managed[0], "poll view leaked the execution credential"
        # Poll snapshot is NOT authoritative: tamper it; the carrier must run the
        # frozen payload from the claim RESPONSE.
        managed[0]["payload"] = {"prompt": "POLL SNAPSHOT"}
        await w._handle_task(managed[0])

    asyncio.run(scenario())

    # Polled managed, claimed via the managed route with a token, started fenced.
    posted = [c[1] for c in http.calls if c[0] == "POST"]
    assert posted[0] == "/nodes/register"
    assert posted[1:4] == [
        "/tasks/t-1/claim-managed",
        "/tasks/t-1/start-managed",
        "/tasks/t-1/result-managed",
    ]
    assert "/tasks/t-1/claim" not in posted and "/tasks/t-1/result" not in posted
    assert any(c[1] == "/tasks/pending-managed" for c in http.calls)
    # Executed the claim response (frozen payload + token), not the poll snapshot.
    assert len(backend.rows) == 1
    ran = backend.rows[0]
    assert ran["payload"]["prompt"] == "frozen prompt"
    assert ran["queue_protocol"] == 1 and ran["claim_token"]
    own = ran["_ownership"]
    assert own is not None, "managed row not executed with typed ownership"
    assert (own.task_id, own.session_id, own.node_id, own.claim_token, own.incarnation_id) == (
        "t-1",
        "sess-1",
        NODE,
        ran["claim_token"],
        "inc-1",
    )
    assert ran["claim_token"] not in repr(own), "claim token leaked into repr"
    # Atomic complete_turn: terminal + result + native id + active identity.
    row = _row(db, "t-1")
    assert row["status"] == "completed"
    assert row["claim_token"] == ran["claim_token"]
    assert row["claim_carrier_kind"] == "worker_daemon" and row["claim_incarnation"] == "inc-1"
    assert row["started_at"]
    assert json.loads(row["result"])["output"] == "answer to frozen prompt"
    sess = _sess(db, "sess-1")
    assert sess["backend_session_id"] == "native-remote-abc"
    assert sess["last_task_id"] == "t-1"
    # Durable receipt matched → spool pruned → ownership released everywhere.
    assert _spooled(w) == []
    assert w._pending_result_delivery == set()
    assert w._managed_claims == {}
    assert w._result_spool.reserved_bytes() == 0
    assert db.get_active_turn("sess-1") is None
    # Token never published in the heartbeat-visible task details.
    assert "claim_token" not in json.dumps(w._active_meta)


# --------------------------------------------------------------------------- #
# INT02 — failed delivery keeps spool + ownership; boot replay re-delivers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "fault", [503, "timeout", {"status": "ok"}], ids=["5xx", "timeout", "2xx-unmatched"]
)
def test_INT02_failed_delivery_held_until_boot_replay_receipt(db, tmp_path, monkeypatch, fault):
    backend = _FakeBackend("native-remote-xyz")
    monkeypatch.setattr(agent_mod, "_execute_task", backend)
    client = TestClient(ts.app)
    http = _ClientHTTP(client)
    http.faults["/result-managed"] = [fault]
    w = _worker(tmp_path, http, incarnation="inc-old")
    _seed_turn(db, "t-2", "sess-2")

    async def first_life():
        rows = await w._fetch_pending()
        await w._handle_task([r for r in rows if r["id"] == "t-2"][0])

    asyncio.run(first_life())

    # Delivery failed: spool kept, ownership held (row still running = slot held).
    assert _spooled(w) == ["t-2"]
    assert "t-2" in w._pending_result_delivery
    assert _row(db, "t-2")["status"] == "running"
    assert db.get_active_turn("sess-2") is not None
    assert _sess(db, "sess-2")["backend_session_id"] in (None, "")

    # Carrier restart: NEW process incarnation, same carrier state dir. __init__
    # marks the spool (`_replay_result_spool`); `run()` re-delivers at boot.
    w2 = _worker(tmp_path, _ClientHTTP(client), incarnation="inc-new")
    assert w2._replay_result_spool() == 1
    posted_before = len(w2._http.calls)

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(w2, "_reap_stale_backend_children", lambda: None, raising=False)
    monkeypatch.setattr(w2, "_install_signal_handler", lambda: None, raising=False)
    monkeypatch.setattr(w2, "_register_until_success", _noop, raising=False)
    monkeypatch.setattr(w2, "_heartbeat_loop", _noop, raising=False)
    monkeypatch.setattr(w2, "_quota_observe_loop", _noop, raising=False)
    monkeypatch.setattr(w2, "_deregister", lambda: None, raising=False)
    monkeypatch.setattr(agent_mod, "_run_nudge_listener", _noop)

    async def second_life():
        asyncio.get_running_loop().call_later(0.2, w2._shutdown.set)
        await w2.run()

    asyncio.run(second_life())

    replay_posts = [c[1] for c in w2._http.calls[posted_before:] if c[0] == "POST"]
    assert "/tasks/t-2/result-managed" in replay_posts
    # The old token still owns the held task → accepted despite the new
    # incarnation (design §7: reject only if superseded).
    row = _row(db, "t-2")
    assert row["status"] == "completed"
    assert _sess(db, "sess-2")["backend_session_id"] == "native-remote-xyz"
    assert _spooled(w2) == []
    assert w2._pending_result_delivery == set()
    assert db.get_active_turn("sess-2") is None
    assert len(backend.rows) == 1, "replay must not re-execute the backend"


# --------------------------------------------------------------------------- #
# INT03 — per-carrier envelope budget reserved BEFORE start (M2)
# --------------------------------------------------------------------------- #
def test_INT03_no_envelope_allowance_leaves_turn_pending_not_run(db, tmp_path, monkeypatch):
    backend = _FakeBackend()
    monkeypatch.setattr(agent_mod, "_execute_task", backend)
    http = _ClientHTTP(TestClient(ts.app))
    w = _worker(tmp_path, http, max_retained=MAX_ENVELOPE_BYTES)
    # Another in-flight attempt already holds the whole per-carrier budget.
    assert w._result_spool.reserve("other", "tok0", MAX_ENVELOPE_BYTES) is not None
    _seed_turn(db, "t-3", "sess-3")

    async def scenario():
        rows = await w._fetch_pending()
        await w._handle_task([r for r in rows if r["id"] == "t-3"][0])

    asyncio.run(scenario())

    assert backend.rows == [], "turn ran without a result-envelope reservation"
    posted = [c[1] for c in http.calls if c[0] == "POST"]
    assert "/tasks/t-3/start-managed" not in posted
    assert "/tasks/t-3/release-managed" in posted
    row = _row(db, "t-3")
    assert row["status"] == "pending" and row["claim_token"] is None and row["started_at"] is None
    assert w._result_spool.reserved_bytes() == MAX_ENVELOPE_BYTES  # only the other one


# --------------------------------------------------------------------------- #
# INT04 — drain never releases a running managed backend (M1)
# --------------------------------------------------------------------------- #
class _RecordingHTTP:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def post(self, path, body=None, timeout=10):
        self.calls.append(("POST", path, body))
        return {"status": "ok"}

    def get(self, path, params=None, timeout=10):
        self.calls.append(("GET", path, params))
        return []


def test_INT04_drain_releases_only_unstarted_managed_and_legacy(tmp_path, monkeypatch):
    http = _RecordingHTTP()
    w = _worker(tmp_path, http)

    async def _noop(*a, **k):
        return None

    for name in ("_register_until_success", "_heartbeat_loop", "_quota_observe_loop"):
        monkeypatch.setattr(w, name, _noop, raising=False)
    monkeypatch.setattr(w, "_reap_stale_backend_children", lambda: None, raising=False)
    monkeypatch.setattr(w, "_install_signal_handler", lambda: None, raising=False)
    monkeypatch.setattr(w, "_deregister", lambda: None, raising=False)
    monkeypatch.setattr(agent_mod, "_run_nudge_listener", _noop)

    async def scenario():
        for tid in ("t-run", "t-claimed", "t-legacy"):
            w._active[tid] = asyncio.create_task(asyncio.sleep(0.05))
        w._managed_claims["t-run"] = {"claim_token": "tokrun", "status": "running"}
        w._managed_claims["t-claimed"] = {"claim_token": "tokclaimed", "status": "claimed"}
        asyncio.get_running_loop().call_later(0.05, w._shutdown.set)
        await w.run()

    asyncio.run(scenario())
    posted = [c[1] for c in http.calls if c[0] == "POST"]
    assert "/tasks/t-run/release" not in posted and "/tasks/t-run/release-managed" not in posted
    assert "/tasks/t-claimed/release-managed" in posted
    assert "/tasks/t-claimed/release" not in posted
    assert "/tasks/t-legacy/release" in posted
    assert "t-run" in w._managed_claims  # ownership retained


# --------------------------------------------------------------------------- #
# INT05 — flag OFF: legacy protocol-0 poll/claim only, byte-identical
# --------------------------------------------------------------------------- #
def test_INT05_flag_off_legacy_poll_and_claim_only(db, tmp_path, monkeypatch):
    backend = _FakeBackend()
    monkeypatch.setattr(agent_mod, "_execute_task", backend)
    http = _ClientHTTP(TestClient(ts.app))
    w = _worker(tmp_path, http, managed=False)
    _seed_turn(db, "t-m", "sess-m")  # a managed row exists but must stay invisible
    db.upsert_session(
        Session(  # un-enrolled legacy session
            session_id="sess-l",
            backend="claude",
            repo_path="/tmp/repo",
            status=SessionStatus.IDLE,
            created_at=NOW,
            updated_at=NOW,
            machine_id=NODE,
        )
    )
    db.enqueue_task("t-legacy", "sess-l", NODE, "claude", "run_oneoff", {"prompt": "legacy"})

    async def scenario():
        rows = await w._fetch_pending()
        assert [r["id"] for r in rows] == ["t-legacy"]
        await w._handle_task(rows[0])

    asyncio.run(scenario())
    paths = [c[1] for c in http.calls]
    assert paths == [
        "/tasks/pending",
        "/tasks/pending-managed",
        "/tasks/t-legacy/claim",
        "/tasks/t-legacy/result",
    ]
    assert http.calls[2][2] == {"node_id": NODE}
    assert backend.rows[0]["payload"]["prompt"] == "legacy"
    assert _row(db, "t-m")["status"] == "pending"

    # Registration advertises no managed protocol when OFF, protocol 1 when ON.
    reg = _RecordingHTTP()
    w._http = reg
    w._register()
    assert reg.calls[-1][2]["capabilities"]["queue_protocols"] == [0, 1]
    w.cfg.managed_turns = True
    w._register()
    assert reg.calls[-1][2]["capabilities"]["queue_protocols"] == [0, 1]
    assert reg.calls[-1][2]["capabilities"]["managed_backends"] == ["claude"]
    assert backend.rows[0]["_ownership"] is None


# --------------------------------------------------------------------------- #
# INT06 — m2 stale receipt never echoes an unverified token; m1 evidence
# --------------------------------------------------------------------------- #
def _claim_start(client: TestClient, task_id: str, node: str = NODE) -> str:
    h = {"Authorization": f"Bearer {TOKEN}"}
    _register_node(client)
    r = client.post(
        f"/tasks/{task_id}/claim-managed", json={"node_id": node, "incarnation_id": "i"}, headers=h
    )
    assert r.status_code == 200, r.text
    tok = r.json()["claim_token"]
    r = client.post(
        f"/tasks/{task_id}/start-managed",
        json={"node_id": node, "claim_token": tok, "incarnation_id": "i"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    return tok


def test_INT06_stale_receipt_requires_recorded_token(db):
    client = TestClient(ts.app)
    h = {"Authorization": f"Bearer {TOKEN}"}
    _seed_turn(db, "t-6", "sess-6")
    tok = _claim_start(client, "t-6")
    body = {"node_id": NODE, "claim_token": tok, "success": True, "output": "ok"}
    assert (
        client.post("/tasks/t-6/result-managed", json=body, headers=h).json()["status"]
        == "accepted"
    )
    # Genuine late replay for the SAME token → stale receipt (task+token).
    r = client.post("/tasks/t-6/result-managed", json=body, headers=h)
    assert r.status_code == 200 and r.json() == {
        "status": "accepted (stale)",
        "task_id": "t-6",
        "claim_token": tok,
    }
    # Forged/superseded token on a terminal row → refused, token NOT echoed.
    forged = {**body, "claim_token": "forged-token"}
    r = client.post("/tasks/t-6/result-managed", json=forged, headers=h)
    assert r.status_code == 409
    assert "forged-token" not in r.text


def test_INT07_quiescence_requires_real_bound_evidence(db):
    client = TestClient(ts.app)
    h = {"Authorization": f"Bearer {TOKEN}"}
    _seed_turn(db, "t-7", "sess-7")
    tok = _claim_start(client, "t-7")
    assert db.enter_recovery("t-7", tok, reason="carrier lost")
    url = "/tasks/t-7/quiescence"
    base = {"node_id": NODE, "claim_token": tok}
    # Any non-null result is NOT evidence (m1).
    assert client.post(url, json={**base, "result": {}}, headers=h).status_code == 422
    assert client.post(url, json={**base, "result": {"anything": 1}}, headers=h).status_code == 422
    # Bare boolean / missing native identity / success-without-result refused.
    assert client.post(url, json={**base, "quiescent": True}, headers=h).status_code == 409
    assert (
        client.post(
            url,
            json={**base, "quiescent": True, "terminal": True, "terminal_status": "cancelled"},
            headers=h,
        ).status_code
        == 409
    )
    assert (
        client.post(
            url,
            json={
                **base,
                "quiescent": True,
                "terminal": True,
                "native_session_id": "n",
                "terminal_status": "completed",
            },
            headers=h,
        ).status_code
        == 409
    )
    # Wrong carrier / wrong token refused.
    assert (
        client.post(
            url, json={**base, "node_id": "Other", "result": {"success": True}}, headers=h
        ).status_code
        == 409
    )
    assert (
        client.post(
            url, json={**base, "claim_token": "nope", "result": {"success": True}}, headers=h
        ).status_code
        == 409
    )
    assert _row(db, "t-7")["status"] == "recovery_required"
    # A real durable terminal result reconciles atomically (native id committed).
    r = client.post(
        url,
        json={
            **base,
            "result": {"success": True, "output": "spooled", "backend_session_id": "native-q"},
        },
        headers=h,
    )
    assert r.status_code == 200 and r.json()["resolved_status"] == "completed"
    assert _row(db, "t-7")["status"] == "completed"
    assert _sess(db, "sess-7")["backend_session_id"] == "native-q"


def test_INT08_quiescence_observation_without_result_resolves_failed_or_cancelled(db):
    client = TestClient(ts.app)
    h = {"Authorization": f"Bearer {TOKEN}"}
    _seed_turn(db, "t-8", "sess-8")
    tok = _claim_start(client, "t-8")
    assert db.enter_recovery("t-8", tok, reason="deadline")
    r = client.post(
        "/tasks/t-8/quiescence",
        json={
            "node_id": NODE,
            "claim_token": tok,
            "quiescent": True,
            "terminal": True,
            "terminal_status": "cancelled",
            "native_session_id": "native-8",
        },
        headers=h,
    )
    assert r.status_code == 200 and r.json()["resolved_status"] == "cancelled"
    assert db.get_active_turn("sess-8") is None


def test_INT09_restarted_incarnation_cannot_start_old_claim(db):
    client = TestClient(ts.app)
    h = {"Authorization": f"Bearer {TOKEN}"}
    _seed_turn(db, "t-9", "sess-9")
    _register_node(client, incarnation_id="old")
    r = client.post(
        "/tasks/t-9/claim-managed", json={"node_id": NODE, "incarnation_id": "old"}, headers=h
    )
    tok = r.json()["claim_token"]
    assert (
        r.json()["task"]["backend"] == "claude" and r.json()["task"]["action"] == "resume_session"
    )
    r = client.post(
        "/tasks/t-9/start-managed",
        json={"node_id": NODE, "claim_token": tok, "incarnation_id": "new"},
        headers=h,
    )
    assert r.status_code == 409
    ok = client.post(
        "/tasks/t-9/start-managed",
        json={"node_id": NODE, "claim_token": tok, "incarnation_id": "old"},
        headers=h,
    )
    again = client.post(
        "/tasks/t-9/start-managed",
        json={"node_id": NODE, "claim_token": tok, "incarnation_id": "old"},
        headers=h,
    )
    assert ok.status_code == again.status_code == 200 and ok.json() == again.json()
    # Release after start is forbidden.
    r = client.post(
        "/tasks/t-9/release-managed", json={"node_id": NODE, "claim_token": tok}, headers=h
    )
    assert r.status_code == 409
    assert _row(db, "t-9")["status"] == "running"


# --------------------------------------------------------------------------- #
# INT10 — /pending-managed + /claim-managed gate on REGISTERED capability
# --------------------------------------------------------------------------- #
def test_INT10_managed_rows_gated_on_registered_capability(db):
    client = TestClient(ts.app)
    h = {"Authorization": f"Bearer {TOKEN}"}
    _seed_turn(db, "t-10", "sess-10")
    q = {"node_id": NODE, "backends": "claude", "queue_protocols": "1"}
    # Unregistered node: the query param alone grants nothing.
    assert client.get("/tasks/pending-managed", params=q, headers=h).json() == []
    # Registered legacy-only (no protocol 1): still nothing, claim refused.
    _register_node(client, queue_protocols=(0,), managed_backends=())
    assert client.get("/tasks/pending-managed", params=q, headers=h).json() == []
    r = client.post(
        "/tasks/t-10/claim-managed", json={"node_id": NODE, "incarnation_id": "i"}, headers=h
    )
    assert r.status_code == 409
    # Protocol 1 but only codex registered as managed: a claude row is not offered.
    _register_node(client, managed_backends=("codex",))
    assert client.get("/tasks/pending-managed", params=q, headers=h).json() == []
    assert (
        client.post(
            "/tasks/t-10/claim-managed", json={"node_id": NODE, "incarnation_id": "i"}, headers=h
        ).status_code
        == 409
    )
    # Registered protocol 1 for claude: offered and claimable.
    _register_node(client)
    rows = client.get("/tasks/pending-managed", params={"node_id": NODE}, headers=h).json()
    assert [r["id"] for r in rows] == ["t-10"]
    assert (
        client.post(
            "/tasks/t-10/claim-managed", json={"node_id": NODE, "incarnation_id": "i"}, headers=h
        ).status_code
        == 200
    )
    assert _row(db, "t-10")["status"] == "claimed"


class _UnsupportedBackend:
    """Unregistered adapter is never advertised."""


def test_INT10b_worker_advertises_only_backends_with_a_managed_path(tmp_path):

    # [A82 step 4a] Codex (test_codex_managed_turns) and [step 4b]
    # OpenCodeServerBackend (test_opencode_managed_turns) implement the contract;
    # a backend that keeps the interface default is not advertised. (The CLI
    # OpenCode backend example was retired — A102 S1-OpenCode / R3.)
    reg = _RecordingHTTP()
    w = _worker(tmp_path, reg)
    w.cfg.backends = ["claude", "retired"]
    w._backends = {"claude": _ManagedCapableBackend(), "retired": _UnsupportedBackend()}
    assert w._managed_backends() == ["claude"]
    w._backends = {"retired": _UnsupportedBackend()}
    w._register()
    assert "queue_protocols" not in reg.calls[-1][2]["capabilities"]
    assert asyncio.run(w._fetch_pending_managed({"node_id": NODE})) == []
    assert all(c[1] != "/tasks/pending-managed" for c in reg.calls)
    # A managed row for an unsupported backend is never claimed by the carrier.
    asyncio.run(
        w._handle_task(
            {
                "id": "t-x",
                "backend": "codex",
                "queue_protocol": 1,
                "session_id": "s",
                "action": "resume_session",
            }
        )
    )
    assert not any("claim" in c[1] for c in reg.calls)


# --------------------------------------------------------------------------- #
# INT11-13 — the REAL Claude SDK driver managed path (fake SDK client, no CLI)
# --------------------------------------------------------------------------- #
@pytest.fixture()
def real_claude(monkeypatch):
    """A REAL ClaudeCodeBackend on the SDK driver whose pooled session is a
    real `_SDKSession` driven by a fake claude_agent_sdk client. The pool lookup
    is pinned to that session so no subprocess can ever be spawned."""
    pytest.importorskip("claude_agent_sdk")
    import src.core.test_guard as tg
    from src.backends.claude_code import ClaudeCodeBackend
    from src.backends.claude_driver import ClaudeSDKClientDriver
    from tests.test_turn_queue_sdk_ownership import _FakeClient, _start_fake_session

    fake = _FakeClient()
    sess = _start_fake_session(fake)
    proactive: list[Any] = []
    sess._on_proactive = lambda key, outcome: proactive.append(outcome)
    # [A102 S1] One send now: the managed and legacy paths collapsed into the
    # single echo-correlated _SDKSession.send. There is no distinct send_managed.
    calls = {"send": 0, "session_turn": 0}
    real_send = sess.send

    def _send(*a, **k):
        calls["send"] += 1
        return real_send(*a, **k)

    sess.send = _send
    monkeypatch.setattr(ClaudeSDKClientDriver, "_get_or_create", lambda self, *a, **k: sess)

    class _Pool(dict):
        """The driver pool: every session id maps to the fake live session."""

        def get(self, key, default=None):
            return sess

    monkeypatch.setattr(tg, "assert_live_calls_allowed", lambda name: None)
    backend = ClaudeCodeBackend("sdk")
    backend._driver._sessions = _Pool()
    real_rmt = backend.resume_session
    real_create = backend.create_session

    def _rmt(*a, **k):
        calls["session_turn"] += 1
        return real_rmt(*a, **k)

    def _create(*a, **k):
        calls["session_turn"] += 1
        return real_create(*a, **k)

    backend.resume_session = _rmt
    backend.create_session = _create
    yield SimpleNamespace(backend=backend, fake=fake, sess=sess, calls=calls, proactive=proactive)
    sess.close()


def _seed_session_turn(db: MeshDB, task_id: str, sid: str, prompt: str) -> None:
    db.upsert_session(
        Session(
            session_id=sid,
            backend="claude",
            repo_path="",
            status=SessionStatus.IDLE,
            created_at=NOW,
            updated_at=NOW,
            machine_id=NODE,
        )
    )
    db.enroll_session(sid)
    db.enqueue_turn(
        task_id=task_id,
        session_id=sid,
        backend="claude",
        action="resume_session",
        payload={
            "task_id": task_id,
            "prompt": prompt,
            "session": {
                "session_id": sid,
                "backend": "claude",
                "repo_path": "",
                "backend_session_id": "native-prev",
            },
        },
        turn_source="human",
        turn_kind="instruction",
        machine_id=NODE,
    )
    db.activate_turn(task_id)


def _run_one(w: WorkerAgent, task_id: str) -> None:
    async def scenario():
        rows = await w._fetch_pending()
        await w._handle_task([r for r in rows if r["id"] == task_id][0])

    asyncio.run(scenario())


def test_INT11_managed_row_reaches_send_managed_on_real_driver(db, tmp_path, real_claude):
    from tests.test_turn_queue_sdk_ownership import _assistant, _result

    real_claude.fake.replies["managed prompt"] = [
        _assistant("hi", sid="native-new"),
        _result("managed reply", sid="native-new"),
    ]
    w = _worker(tmp_path, _ClientHTTP(TestClient(ts.app)))
    w._backends = {"claude": real_claude.backend}
    _seed_session_turn(db, "t-11", "sess-11", "managed prompt")
    _run_one(w, "t-11")

    assert real_claude.calls == {"send": 1, "session_turn": 1}
    assert real_claude.fake.queries_sent == ["managed prompt"]
    row = _row(db, "t-11")
    assert row["status"] == "completed"
    assert json.loads(row["result"])["output"] == "managed reply"
    assert _sess(db, "sess-11")["backend_session_id"] == "native-new"
    assert real_claude.fake.interrupts == 0
    assert db.get_active_turn("sess-11") is None


def test_INT12_foreign_turn_result_not_served_managed_turn_gets_its_own(db, tmp_path, real_claude):
    """[Stage 3 rework 4] Echo correlation end to end on the REAL driver: a
    result from a turn that began before our prompt's echo (an autonomous
    continuation) goes to the proactive sink; the managed turn completes with
    the reply of the turn our echoed prompt began. Never interrupted, never
    reported as recovery."""
    import threading
    import time as _t

    from tests.test_turn_queue_sdk_ownership import _assistant, _emit_autonomous, _result

    real_claude.fake.defer_echo = True
    real_claude.fake.replies["my prompt"] = []
    http = _ClientHTTP(TestClient(ts.app))
    w = _worker(tmp_path, http)
    w._backends = {"claude": real_claude.backend}
    _seed_session_turn(db, "t-12", "sess-12", "my prompt")
    th = threading.Thread(target=_run_one, args=(w, "t-12"), daemon=True)
    th.start()
    for _ in range(50):
        if real_claude.fake.queries_sent:
            break
        _t.sleep(0.05)
    _emit_autonomous(
        real_claude.sess, real_claude.fake, _assistant("auto"), _result("AUTONOMOUS OUTPUT")
    )
    _t.sleep(0.2)
    assert _row(db, "t-12")["status"] == "running", "foreign result closed the managed turn"
    _emit_autonomous(
        real_claude.sess,
        real_claude.fake,
        real_claude.fake.echo_for(),
        _assistant("mine", sid="n-12"),
        _result("MY REPLY", sid="n-12"),
    )
    th.join(5)
    assert not th.is_alive()
    assert real_claude.calls == {"send": 1, "session_turn": 1}
    posted = [c[1] for c in http.calls if c[0] == "POST"]
    assert "/tasks/t-12/enter-recovery" not in posted
    row = _row(db, "t-12")
    assert row["status"] == "completed" and json.loads(row["result"])["output"] == "MY REPLY"
    assert [o.output for o in real_claude.proactive] == ["AUTONOMOUS OUTPUT"]
    assert real_claude.fake.interrupts == 0
    # The recovery route stays token-fenced: a foreign token moves nothing.
    r = TestClient(ts.app).post(
        "/tasks/t-12/enter-recovery",
        json={"node_id": NODE, "claim_token": "x"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r.status_code == 409


def test_INT13_pre_cutover_legacy_row_never_runs_on_a_managed_worker(db, tmp_path, real_claude):
    """[A82 Stage 8a] Converted from ``..._still_uses_legacy_send``: a protocol-0
    session EXECUTION row left pending from before the cutover is refused at
    the claim — failed, terminal, never re-offered — and NO send of any kind
    reaches the backend (no legacy send, no managed send)."""
    from tests.stage8a_legacy import enqueue_pre_cutover
    from tests.test_turn_queue_sdk_ownership import _result

    real_claude.fake.replies["legacy prompt"] = [_result("legacy bare reply")]
    http = _ClientHTTP(TestClient(ts.app))
    w = _worker(tmp_path, http)  # the common carrier contract is permanent
    w._backends = {"claude": real_claude.backend}
    db.upsert_session(
        Session(
            session_id="sess-13",
            backend="claude",
            repo_path="",
            status=SessionStatus.IDLE,
            created_at=NOW,
            updated_at=NOW,
            machine_id=NODE,
        )
    )
    enqueue_pre_cutover(
        db,
        "t-13",
        "sess-13",
        NODE,
        "claude",
        "resume_session",
        {
            "prompt": "legacy prompt",
            "session": {
                "session_id": "sess-13",
                "backend": "claude",
                "repo_path": "",
                "backend_session_id": "native-prev",
            },
        },
    )
    _run_one(w, "t-13")

    assert real_claude.calls == {"send": 0, "session_turn": 0}
    posted = [c[1] for c in http.calls if c[0] == "POST"]
    assert "/tasks/t-13/claim" in posted and "/tasks/t-13/result" not in posted
    row = _row(db, "t-13")
    assert row["status"] == "failed" and "legacy_execution_refused" in str(row["error"])
    assert asyncio.run(w._fetch_pending()) == []  # never re-offered


# --------------------------------------------------------------------------- #
# INT14 — backends without a managed path fail closed before anything runs
# --------------------------------------------------------------------------- #
def test_INT14_interface_default_is_fail_closed():
    from src.control.turn_queue import ManagedTurnOwnership, ManagedUnsupportedError
    from src.core.interfaces import CodingBackend, ExecutionResult

    ran: list[str] = []

    class _LegacyOnly(CodingBackend):
        def create_session(self, session, *, telemetry_context=None, telemetry_sink=None):
            ran.append("create")
            return ExecutionResult(success=True, output="x")

        def resume_session(self, session, message, *, telemetry_context=None, telemetry_sink=None):
            ran.append("resume")
            return ExecutionResult(success=True, output="x")

        def run_oneoff(self, cwd, message, *, telemetry_context=None, telemetry_sink=None):
            ran.append("oneoff")
            return ExecutionResult(success=True, output="x")

        def cancel(self, session):
            pass

        def close(self, session):
            pass

    b = _LegacyOnly()
    own = ManagedTurnOwnership(
        task_id="t", session_id="s", node_id=NODE, claim_token="secret-tok", turn_uuid="u"
    )
    assert b.is_quiescent(None) is False
    with pytest.raises(ManagedUnsupportedError):
        b.compact_session(
            None,
            turn=__import__("src.core.turn_liveness", fromlist=["turn_control"]).turn_control("u"),
        )
    assert "secret-tok" not in repr(own)
    # Carrier dispatch with ownership: typed refusal, NO legacy fallback ran.
    row = {
        "id": "t",
        "backend": "codex",
        "action": "resume_session",
        "payload": {
            "prompt": "p",
            "session": {"session_id": "s", "backend": "codex", "backend_session_id": "n"},
        },
    }
    out = asyncio.run(agent_mod._execute_task(row, {"codex": b}, ownership=own))
    assert ran == [] and out["success"] is False
    assert out["error_class"] == "TypeError"
    out = asyncio.run(
        agent_mod._execute_task({**row, "action": "run_oneoff"}, {"codex": b}, ownership=own)
    )
    assert ran == [] and out["error_class"] == "managed_unsupported"
    # Session execution without a claimed attempt fails before any invocation.
    out = asyncio.run(agent_mod._execute_task(row, {"codex": b}))
    assert ran == [] and out["success"] is False
    assert out["error_class"] == "managed_unsupported"


# --------------------------------------------------------------------------- #
# INT15 — oversize result: bounded diagnostic + recovery hold, claims stopped
# --------------------------------------------------------------------------- #
def test_INT15_oversize_result_is_recovery_hold_with_bounded_diagnostic(db, tmp_path, monkeypatch):
    class _Huge(_FakeBackend):
        async def __call__(self, *a, **k):
            out = await super().__call__(*a, **k)
            out["output"] = "x" * 4096
            return out

    monkeypatch.setattr(agent_mod, "_execute_task", _Huge())
    http = _ClientHTTP(TestClient(ts.app))
    w = _worker(tmp_path, http)
    w._result_spool.max_envelope_bytes = 1024  # small cap for the test
    _seed_turn(db, "t-15", "sess-15")
    _run_one(w, "t-15")

    posted = [c[1] for c in http.calls if c[0] == "POST"]
    assert "/tasks/t-15/result-managed" not in posted, "oversize result was reported"
    row = _row(db, "t-15")
    assert row["status"] == "recovery_required"
    assert (
        row["blocked_reason"].startswith("managed_result_oversize")
        and len(row["blocked_reason"]) <= 500
    )
    assert row["result"] in (None, ""), "no truncated result may be committed"
    assert db.get_active_turn("sess-15")["id"] == "t-15"
    assert w._managed_claims_blocked == "oversize_result:t-15"
    assert asyncio.run(w._fetch_pending_managed({"node_id": NODE})) == []


def test_native_recovery_requires_current_worker_incarnation(db):
    client = TestClient(ts.app)
    _seed_turn(db, "t-native-incarnation", "sess-native-incarnation")
    token = _claim_start(client, "t-native-incarnation")
    _register_node(client, incarnation_id="successor")
    route = "/tasks/t-native-incarnation/enter-recovery"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    body = {"node_id": NODE, "claim_token": token, "verify_incarnation": True}
    stale = client.post(route, json={**body, "incarnation_id": "i"}, headers=headers)
    assert stale.status_code == 403
    assert _row(db, "t-native-incarnation")["status"] == "running"
    current = client.post(route, json={**body, "incarnation_id": "successor"}, headers=headers)
    assert current.status_code == 200
    assert current.json()["verified_incarnation"] == "successor"
    assert _row(db, "t-native-incarnation")["status"] == "recovery_required"


def test_native_recovery_admission_bound_leaves_claim_held(db):
    client = TestClient(ts.app)
    _seed_turn(db, "t-recovery-bound", "sess-recovery-bound")
    token = _claim_start(client, "t-recovery-bound")
    slots = ts._MANAGED_RECOVERY_SLOTS
    held = [slots.acquire(blocking=False) for _ in range(4)]
    route = "/tasks/t-recovery-bound/enter-recovery"
    headers = {"Authorization": f"Bearer {TOKEN}"}
    body = {
        "node_id": NODE,
        "claim_token": token,
        "incarnation_id": "i",
        "verify_incarnation": True,
    }
    try:
        assert all(held)
        assert client.post(route, json=body, headers=headers).status_code == 503
        assert _row(db, "t-recovery-bound")["status"] == "running"
    finally:
        for acquired in held:
            if acquired:
                slots.release()
    assert client.post(route, json=body, headers=headers).status_code == 200


def test_opencode_attention_survives_restart_and_fences_operator_actions(db, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from src.backends.opencode_v2 import RecoveryObservationError
    from src.control import control_api

    task_id = "t-opencode-recovery"
    native_id = "ses_original"
    worker_api = TestClient(ts.app)
    http = _ClientHTTP(worker_api)
    worker = _worker(tmp_path, http, incarnation="i")
    _register_node(worker_api, managed_backends=("opencode-server",))
    _seed_turn(db, task_id, "sess-opencode", backend="opencode-server")
    token = db.claim_turn(task_id, NODE, "worker_daemon", "i")
    db.start_turn(task_id, token, incarnation_id="i")
    assert db.enter_recovery(task_id, token, "original acknowledgement lost")
    worker._claim_record(
        task_id,
        claim_token=token,
        session_id="sess-opencode",
        backend="opencode-server",
        invoked=True,
        recovery_acked=True,
        turn_uuid="turn-original",
        reason="acknowledgement lost",
        native_recovery={
            "backend_session_id": native_id,
            "repo_path": "/tmp/repo",
            "action": "resume_session",
            "scope": "/private",
            "predecessor": "",
        },
    )
    legacy = worker_api.post(
        f"/tasks/{task_id}/quiescence",
        json={
            "node_id": NODE,
            "claim_token": token,
            "observer_incarnation": "i",
            "quiescent": True,
            "terminal": True,
            "terminal_status": "failed",
            "stop_evidence": "backend_quiescent",
        },
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    observation_path = f"/tasks/{task_id}/native-recovery"
    carrier_headers = {"Authorization": f"Bearer {TOKEN}"}
    assert worker_api.post(observation_path, json={}).status_code == 401
    assert (
        worker_api.post(
            observation_path, headers=carrier_headers, json={"partial": "x" * (64 * 1024)}
        ).status_code
        == 413
    )
    assert (
        worker_api.post(
            observation_path,
            headers=carrier_headers,
            json={
                "node_id": NODE,
                "claim_token": token,
                "incarnation_id": "i",
                "native_id": native_id,
                "observation": "ambiguity",
                "revision": False,
            },
        ).status_code
        == 422
    )
    assert legacy.status_code == 428
    assert worker._claim_store.get(task_id)["native_recovery"]["backend_session_id"] == native_id
    assert db.get_task(task_id)["status"] == "recovery_required"
    now = [1000.0]
    monkeypatch.setattr("src.control.db.time.time", lambda: now[0])
    calls = []

    def recover(session, *, turn_uuid, native_claim, cancel_requested, observe_only):
        assert (session.backend_session_id, turn_uuid) == (native_id, "turn-original")
        calls.append(observe_only)
        if len(calls) == 1:
            raise RecoveryObservationError("native transport timeout")
        if len(calls) == 2:
            raise RecoveryObservationError(
                "native checkpoint mismatch",
                kind="ambiguity",
                native_state="active",
                partial="partial work",
            )
        if len(calls) == 5:
            raise RecoveryObservationError(
                "later native execution is active", native_state="active"
            )
        raise RecoveryObservationError(
            "settled without ownership", kind="ambiguity", native_state="quiescent"
        )

    worker._backends["opencode-server"] = SimpleNamespace(recover_turn=recover)
    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard")
    dashboard = TestClient(control_api.build_control_api(object()))
    auth = {"Authorization": "Bearer dashboard"}
    inbox = "/api/recovery-attention"
    resolve = f"/api/turn-requests/{task_id}/resolve-recovery"
    approve = f"/api/turn-requests/{task_id}/approve-recovery"
    body = {"decision": "failed", "acknowledge_uncertain": True}

    assert dashboard.get(inbox).status_code == 401
    assert dashboard.post(resolve, headers=auth, json=body).status_code == 409
    asyncio.run(worker._reconcile_managed_claims())
    assert calls == [False]

    # Reopen SQLite and the carrier spool, without consuming another attempt
    # before the persisted due time.
    successor = _worker(tmp_path, http, incarnation="successor")
    _register_node(worker_api, managed_backends=("opencode-server",), incarnation_id="successor")
    successor._backends["opencode-server"] = SimpleNamespace(
        recover_turn=recover, forget_turn=lambda *_: True
    )
    reopened = MeshDB(str(db._path))
    assert reopened.list_native_recoveries("", 25)[0]["reason"] == "native transport timeout"
    asyncio.run(successor._reconcile_managed_claims())
    assert calls == [False]

    now[0] += 6
    successor._held_probe_at.clear()
    asyncio.run(successor._reconcile_managed_claims())
    interim = dashboard.get(inbox, headers=auth).json()["items"][0]
    assert (interim["native_state"], interim["partial"]) == ("active", "partial work")
    assert (
        dashboard.post(
            resolve, headers=auth, json={**body, "native_revision": interim["revision"]}
        ).status_code
        == 409
    )
    assert db.synthesize_managed_terminal(task_id) == "skipped"
    assert db.get_task(task_id)["status"] == "recovery_required"

    now[0] += 11
    successor._held_probe_at.clear()
    asyncio.run(successor._reconcile_managed_claims())
    row = dashboard.get(inbox, headers=auth).json()["items"][0]
    assert (row["state"], row["native_state"], row["reason"]) == (
        "attention",
        "quiescent",
        "native checkpoint mismatch",
    )
    assert calls == [False, False, True]
    for _ in range(3):
        successor._held_probe_at.clear()
        asyncio.run(successor._reconcile_managed_claims())
    assert calls == [False, False, True]

    assert (
        dashboard.post(approve, headers=auth, json={"revision": row["revision"]}).status_code == 200
    )
    assert (
        dashboard.post(approve, headers=auth, json={"revision": row["revision"]}).status_code == 409
    )
    assert (
        dashboard.post(
            resolve, headers=auth, json={**body, "native_revision": row["revision"]}
        ).status_code
        == 409
    )
    successor._held_probe_at.clear()
    asyncio.run(successor._reconcile_managed_claims())
    row = dashboard.get(inbox, headers=auth).json()["items"][0]
    assert calls[-1] is False

    def resolve_once(_):
        return dashboard.post(
            resolve, headers=auth, json={**body, "native_revision": row["revision"]}
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(resolve_once, range(2))) == [200, 409]
    assert db.get_task(task_id)["status"] == "recovery_required"
    successor._held_probe_at.clear()
    asyncio.run(successor._reconcile_managed_claims())
    assert db.get_task(task_id)["status"] == "recovery_required"
    now[0] += 6
    successor._held_probe_at.clear()
    asyncio.run(successor._reconcile_managed_claims())
    outcome = dashboard.get(inbox, headers=auth).json()
    assert outcome["items"] == []
    assert outcome["recent"][0]["resolved_by"] == "dashboard_operator"
    assert outcome["recent"][0]["partial"] == "partial work"
    assert db.get_task(task_id)["error_class"] == "outcome_unattributed"

    # A genuine result racing the decision remains evidence without a second
    # canonical completion or overwriting the operator disposition.
    late = {
        "node_id": NODE,
        "claim_token": token,
        "success": True,
        "output": "late answer",
        "backend_session_id": native_id,
    }
    for _ in range(2):
        assert (
            worker_api.post(
                f"/tasks/{task_id}/result-managed",
                json=late,
                headers={"Authorization": f"Bearer {TOKEN}"},
            ).status_code
            == 200
        )
    assert dashboard.get(inbox, headers=auth).json()["recent"][0]["late_preview"] == "late answer"
    assert db.get_task(task_id)["status"] == "failed"


def test_native_recovery_backoff_exhaustion_and_stale_observation(db, monkeypatch):
    client = TestClient(ts.app)
    _register_node(client, managed_backends=("opencode-server",))
    task_id, native_id = "t-opencode-budget", "ses_original"
    _seed_turn(db, task_id, "sess-budget", backend="opencode-server")
    token = db.claim_turn(task_id, NODE, "worker_daemon", "i")
    db.start_turn(task_id, token, incarnation_id="i")
    assert db.enter_recovery(task_id, token, "original acknowledgement lost")
    now = [1000.0]
    monkeypatch.setattr("src.control.db.time.time", lambda: now[0])

    def reserve(instance):
        return instance.reserve_native_recovery(
            task_id,
            token,
            NODE,
            "i",
            native_id,
            reason="acknowledgement lost",
            observe_only=False,
            partial="",
        )

    def report(instance, revision, kind="transient", native_state="unknown"):
        return instance.record_native_recovery(
            task_id,
            token,
            NODE,
            "i",
            native_id,
            revision,
            kind=kind,
            native_state=native_state,
            reason="offline",
            partial="",
        )

    for attempt in range(4):
        db = MeshDB(str(db._path))
        observation = reserve(db)
        assert observation["run"]
        assert not reserve(db)["run"]
        assert report(db, observation["revision"]) == ("sess-budget", "recovery_required")
        assert not reserve(db)["run"]
        now[0] += 5 * 2**attempt
    assert not reserve(db)["run"]
    row = db.list_native_recoveries("", 25)[0]
    assert row["state"] == "attention"
    assert row["reason"].startswith("Native observation budget exhausted")
    db.approve_native_recovery(task_id, row["revision"])
    observation = reserve(db)
    now[0] += 121
    assert report(db, observation["revision"], "ambiguity", "quiescent") is None
    assert db.get_task(task_id)["status"] == "recovery_required"
    assert reserve(db)["run"]


def test_an_attempt_without_a_native_session_can_be_resolved(db, monkeypatch):
    """No carrier can ever verify it, so the decision must not wait for one."""
    from src.control import control_api

    client = TestClient(ts.app)
    task_id, session_id = "t-opencode-blank", "sess-blank"
    _register_node(client, managed_backends=("opencode-server",))
    _seed_turn(db, task_id, session_id, backend="opencode-server")
    token = db.claim_turn(task_id, NODE, "worker_daemon", "i")
    db.start_turn(task_id, token, incarnation_id="i")
    assert db.enter_recovery(task_id, token, "invoked attempt without a delivered result")

    def observe(incarnation: str) -> int:
        lease = db.reserve_native_recovery(
            task_id, token, NODE, incarnation, "", reason="lost", observe_only=False, partial=""
        )
        db.record_native_recovery(
            task_id,
            token,
            NODE,
            incarnation,
            "",
            lease["revision"],
            kind="ambiguity",
            native_state="unknown",
            reason="checkpoint unavailable",
            partial="",
        )
        (item,) = db.list_native_recoveries("", 25)
        assert item["state"] == "attention"
        return item["revision"]

    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard")
    dashboard = TestClient(control_api.build_control_api(object()))
    auth = {"Authorization": "Bearer dashboard"}

    def resolve(revision: int):
        return dashboard.post(
            f"/api/turn-requests/{task_id}/resolve-recovery",
            headers=auth,
            json={
                "decision": "failed",
                "acknowledge_uncertain": True,
                "native_revision": revision,
            },
        )

    # The process that ran the attempt may still be starting it.
    revision = observe("i")
    assert not db.list_native_recoveries("", 25)[0]["no_native_session"]
    assert resolve(revision).status_code == 409

    db.approve_native_recovery(task_id, revision)
    _register_node(client, managed_backends=("opencode-server",), incarnation_id="i2")
    revision = observe("i2")
    assert db.list_native_recoveries("", 25)[0]["no_native_session"]
    assert resolve(revision - 1).status_code == 409
    done = resolve(revision)
    assert done.status_code == 200 and done.json()["status"] == "failed"
    row = db.get_task(task_id)
    assert row["status"] == "failed" and row["error_class"] == "outcome_unattributed"
    assert dashboard.get("/api/recovery-attention", headers=auth).json()["items"] == []
    assert resolve(revision).status_code == 409


def test_v2_native_compaction_recovery_commits_original_result_once(db, tmp_path, monkeypatch):
    import base64

    from src.backends.opencode import OpenCodeServerBackend, managed_message_id
    from src.backends.opencode_v2 import OWNER_KEY
    from src.control import control_api

    turn_uuid, native_id = "original-managed-turn", "ses_owned"
    task_id, session_id = "t-opencode-compacted", "sess-compacted"
    worker_api = TestClient(ts.app)
    http = _ClientHTTP(worker_api)
    worker = _worker(tmp_path, http, incarnation="i")
    _register_node(worker_api, managed_backends=("opencode-server",))
    _seed_turn(db, task_id, session_id, backend="opencode-server")
    token = db.claim_turn(task_id, NODE, "worker_daemon", "i")
    db.start_turn(task_id, token, incarnation_id="i")
    assert db.enter_recovery(task_id, token, "original response not delivered")
    monkeypatch.setenv("OPENCODE_V2_DATA_HOME", str(tmp_path))
    backend = OpenCodeServerBackend()
    backend._authorization = "isolated test server"
    backend._base_urls["private"] = "mock://native"
    backend._procs["private"] = object()
    worker._backends["opencode-server"] = backend
    worker._claim_record(
        task_id,
        claim_token=token,
        session_id=session_id,
        backend="opencode-server",
        invoked=True,
        recovery_acked=True,
        turn_uuid=turn_uuid,
        native_recovery={
            "backend_session_id": native_id,
            "repo_path": str(tmp_path),
            "action": "resume_session",
            "scope": str(tmp_path),
            "predecessor": "msg_checkpoint",
        },
    )

    def bind(entry, session, _start):
        assert session.backend_session_id == native_id
        entry.key, entry.oc_session_id = "private", native_id
        return

    history = [
        {"id": "msg_idle", "type": "idle", "outcome": "succeeded"},
        {
            "id": "msg_answer",
            "type": "assistant",
            "finish": "stop",
            "content": [{"type": "text", "text": "owned answer"}],
        },
        {
            "id": "msg_compaction",
            "type": "compaction",
            "status": "completed",
            "reason": "auto",
            "summary": "[redacted]",
        },
        {
            "id": "msg_instruction",
            "type": "synthetic",
            "text": "[redacted]",
            "metadata": {"instruction": {"paths": ["[redacted]"]}},
        },
        {"id": managed_message_id(turn_uuid), "type": "user", "metadata": {OWNER_KEY: turn_uuid}},
        {"id": "msg_checkpoint", "type": "idle", "outcome": "succeeded"},
    ]

    def cursor(item, direction):
        value = {"id": item["id"], "order": "desc", "direction": direction}
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    def native_http(_key, method, route, **_kwargs):
        assert method == "GET"
        if route == "/api/session/active":
            return {"data": {}}, None
        if route.endswith("/inbox"):
            return {"data": []}, None
        assert "/message?order=desc" in route
        return {
            "data": history,
            "cursor": {
                "next": cursor(history[-1], "next"),
                "previous": cursor(history[0], "previous"),
            },
        }, None

    monkeypatch.setattr(backend, "_managed_native_session", bind)
    monkeypatch.setattr(backend, "_http", native_http)
    asyncio.run(worker._reconcile_managed_claims())
    asyncio.run(worker._reconcile_managed_claims())
    assert [path for _, path, _ in http.calls if path.endswith("/result-managed")] == [
        f"/tasks/{task_id}/result-managed",
    ]
    assert db.get_task(task_id)["status"] == "completed"
    assert db.get_task(task_id)["reply_text"] == "owned answer"
    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "dashboard")
    dashboard = TestClient(control_api.build_control_api(object()))
    page = dashboard.get(
        "/api/recovery-attention", headers={"Authorization": "Bearer dashboard"}
    ).json()
    assert page["items"] == []
    assert page["recent"][0]["result_preview"] == "owned answer"


def test_background_native_recovery_rotates_even_when_first_attention_is_due(tmp_path, monkeypatch):
    worker = _worker(tmp_path, None)
    for task_id in ("t-first", "t-next"):
        worker._claim_record(task_id, claim_token="token", backend="opencode-server", invoked=True)
    release = asyncio.Event()
    calls = []

    async def observe(task_id, *_):
        calls.append(task_id)
        if task_id == "t-first":
            await release.wait()

    monkeypatch.setattr(worker, "_reconcile_opencode_recovery", observe)

    async def scenario():
        await worker._reconcile_managed_claims(background_native=True)
        await asyncio.sleep(0)
        assert calls == ["t-first"]
        # The poll can continue while native I/O is outstanding, and does not
        # reset the cursor to the first record while that task is running.
        await worker._reconcile_managed_claims(background_native=True)
        assert calls == ["t-first"]
        release.set()
        await worker._opencode_recovery_task
        await worker._reconcile_managed_claims(background_native=True)
        await worker._opencode_recovery_task
        assert calls == ["t-first", "t-next"]

    asyncio.run(scenario())
