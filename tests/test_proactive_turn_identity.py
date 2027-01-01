"""[#452] A proactive turn repeated after a lost answer is one turn, told once."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import urllib.error
from collections import OrderedDict
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import src.control.task_server as ts
from src.control.db import MeshDB
from src.core.interfaces import Session, SessionStatus
from src.worker.agent import WorkerAgent

_ID = "0" * 32
_PATH = "/sessions/s1/proactive-turn"


@pytest.fixture
def db(tmp_path, monkeypatch) -> MeshDB:
    store = MeshDB(str(tmp_path / "mesh.db"))
    now = datetime.now(tz=UTC).isoformat()
    for session_id in ("s1", "s2"):
        store.upsert_session(
            Session(
                session_id=session_id,
                backend="claude",
                repo_path="/tmp/repo",
                status=SessionStatus.AWAITING_INPUT,
                created_at=now,
                updated_at=now,
                machine_id="node-a",
            )
        )
    monkeypatch.setattr(ts, "get_db", lambda: store)
    # Each test is a fresh server process.
    if hasattr(ts, "_NOTIFIED_PROACTIVE"):
        monkeypatch.setattr(ts, "_NOTIFIED_PROACTIVE", OrderedDict())
    return store


@pytest.fixture
def told(monkeypatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(ts, "_PROACTIVE_HOOK", lambda _sid, task_id, *_a: calls.append(task_id))
    return calls


@pytest.fixture
def server(db, monkeypatch) -> TestClient:
    monkeypatch.setattr(ts, "_worker_token", lambda: "t")
    return TestClient(ts.app, headers={"Authorization": "Bearer t"})


def _body(**fields: Any) -> dict[str, Any]:
    return {"node_id": "node-a", "session_id": "s1", "output": "done", **fields}


def _rows(db: MeshDB, session_id: str = "s1") -> list[Any]:
    return db.get_session_turns(session_id)


@contextlib.contextmanager
def _unwritable(db: MeshDB) -> Iterator[None]:
    with db._write() as conn:
        conn.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON mesh_tasks "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    try:
        yield
    finally:
        with db._write() as conn:
            conn.execute("DROP TRIGGER refuse")


def test_repeat_is_one_row_and_one_notice(db, server, told):
    first = server.post(_PATH, json=_body(proactive_id=_ID))
    again = server.post(_PATH, json=_body(proactive_id=_ID))

    assert first.json() == again.json()
    assert len(_rows(db)) == 1 and told == [first.json()["task_id"]]


def test_concurrent_repeats_are_one_turn(db, server, told):
    start = threading.Barrier(6)
    codes: list[int] = []

    def send() -> None:
        start.wait()
        codes.append(server.post(_PATH, json=_body(proactive_id=_ID)).status_code)

    threads = [threading.Thread(target=send) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert codes == [200] * 6
    assert len(_rows(db)) == 1 and len(told) == 1


def test_two_turns_with_the_same_text_stay_two(db, server, told):
    server.post(_PATH, json=_body(proactive_id=_ID))
    server.post(_PATH, json=_body(proactive_id="1" * 32))
    # The identity is scoped to its session.
    server.post("/sessions/s2/proactive-turn", json=_body(session_id="s2", proactive_id=_ID))

    assert len(_rows(db)) == 2 and len(_rows(db, "s2")) == 1
    assert len(set(told)) == 3


def test_old_worker_without_identity_is_as_before(db, server, told):
    server.post(_PATH, json=_body())
    server.post(_PATH, json=_body())

    assert len(_rows(db)) == 2 and len(told) == 2


@pytest.mark.parametrize("identity", ["", "x" * 32, "a" * 33, "../" + "a" * 29, 7])
def test_malformed_identity_is_refused(db, server, told, identity):
    assert server.post(_PATH, json=_body(proactive_id=identity)).status_code == 422
    assert not _rows(db) and not told


def test_repeat_of_an_unwritten_turn_stores_it_and_tells_once(db, server, told):
    with _unwritable(db):
        assert server.post(_PATH, json=_body(proactive_id=_ID)).status_code == 503
        assert server.post(_PATH, json=_body(proactive_id=_ID)).status_code == 503
    assert len(told) == 1 and not _rows(db)

    assert server.post(_PATH, json=_body(proactive_id=_ID)).status_code == 200
    assert len(_rows(db)) == 1 and len(told) == 1


def test_repeat_after_a_restart_stores_and_tells(db, server, told):
    with _unwritable(db):
        server.post(_PATH, json=_body(proactive_id=_ID))
    ts._NOTIFIED_PROACTIVE.clear()  # the new process remembers nothing
    told.clear()

    server.post(_PATH, json=_body(proactive_id=_ID))

    assert len(_rows(db)) == 1 and len(told) == 1


# --------------------------------------------------------------------------- #
# The worker
# --------------------------------------------------------------------------- #
class _Http:
    """``post`` against the real route; ``faults`` are consumed per attempt:
    an int is answered without reaching the server, "lost" reaches it and drops
    the answer."""

    def __init__(self, server: TestClient, *faults: Any) -> None:
        self.server = server
        self.faults = list(faults)
        self.sent: list[dict[str, Any]] = []

    def post(self, path: str, body: Any = None, timeout: int = 10) -> Any:
        self.sent.append(body)
        fault = self.faults.pop(0) if self.faults else None
        if isinstance(fault, int):
            raise urllib.error.HTTPError(path, fault, "injected", None, None)  # type: ignore[arg-type]
        response = self.server.post(path, json=body)
        if fault == "lost":
            raise TimeoutError("answer lost")
        if response.status_code >= 400:
            raise urllib.error.HTTPError(path, response.status_code, "", None, None)  # type: ignore[arg-type]
        return response.json()


def _worker(http: Any, *, supported: bool = True) -> WorkerAgent:
    w = WorkerAgent.__new__(WorkerAgent)
    w._http = http
    w.cfg = SimpleNamespace(node_id="node-a")
    w._proactive_retry_delays = (0.0, 0.0, 0.0)
    _heartbeat_said(w, {"proactive_identity": "1"} if supported else {})
    return w


def _heartbeat_said(w: WorkerAgent, fields: dict[str, str]) -> None:
    # A worker from before identities has nothing to tell.
    getattr(w, "_note_heartbeat_reply", lambda _reply: None)({"status": "ok", **fields})


def _report(w: WorkerAgent, text: str = "done") -> None:
    w._deliver_proactive_turn("s1", SimpleNamespace(output=text))


def test_lost_answer_is_repeated_and_stored_once(db, server, told):
    http = _Http(server, "lost", 503)
    _report(_worker(http))

    assert len(http.sent) == 3
    assert len({body["proactive_id"] for body in http.sent}) == 1
    assert len(_rows(db)) == 1 and len(told) == 1


def test_old_server_is_never_sent_a_repeat(db, server, told):
    http = _Http(server, "lost")
    _report(_worker(http, supported=False))

    assert len(http.sent) == 1


def test_server_replaced_by_an_older_one_stops_the_repeats(db, server, told):
    http = _Http(server, "lost")
    w = _worker(http)

    class _RolledBack(_Http):
        def post(self, path: str, body: Any = None, timeout: int = 10) -> Any:
            _heartbeat_said(w, {})  # a heartbeat meanwhile
            return http.post(path, body, timeout)

    w._http = _RolledBack(server)
    _report(w)

    assert len(http.sent) == 1


@pytest.mark.parametrize("code", [400, 404, 413, 422])
def test_a_4xx_is_final(db, server, code):
    http = _Http(server, code)
    _report(_worker(http))

    assert len(http.sent) == 1


def test_attempts_are_bounded(db, server):
    http = _Http(server, *[500] * 10)
    _report(_worker(http))

    assert len(http.sent) == 4


def test_a_later_turn_waits_for_the_one_being_repeated(db, server, told):
    http = _Http(server, 503, 503)
    w = _worker(http)
    post = http.post

    def post_and_continue(path: str, body: Any = None, timeout: int = 10) -> Any:
        if not http.sent:
            # The session produces another turn while the first is still failing.
            other = threading.Thread(target=_report, args=(w, "second"))
            other.start()
            other.join(5)
            assert not other.is_alive(), "the later turn must not hold its thread"
        return post(path, body, timeout)

    http.post = post_and_continue
    _report(w, "first")

    assert [body["output"] for body in http.sent] == ["first", "first", "first", "second"]
    assert not w._proactive_queues


def test_an_unexpected_error_does_not_stop_the_turns_behind_it(db, server, told):
    http = _Http(server)
    w = _worker(http)
    post = http.post
    calls: list[str] = []

    def fail_first(path: str, body: Any = None, timeout: int = 10) -> Any:
        calls.append(body["output"])
        if len(calls) == 1:
            _report(w, "second")  # waits behind the first
            raise TypeError("not serialisable")
        return post(path, body, timeout)

    http.post = fail_first
    _report(w, "first")
    _report(w, "third")

    assert calls == ["first", "second", "third"]
    assert not w._proactive_queues


def test_heartbeat_reply_of_the_real_server_enables_repeats(db, server, monkeypatch):
    from src.control.node_registry import NodeRegistry

    monkeypatch.setattr("src.control.db.get_db", lambda: db)
    monkeypatch.setattr("src.control.node_registry._registry", NodeRegistry())
    server.post(
        "/nodes/register", json={"node_id": "node-a", "tailscale_ip": "127.0.0.1", "api_port": 0}
    )
    reply = server.post("/nodes/heartbeat", json={"node_id": "node-a"}).json()
    w = _worker(None, supported=False)

    async def beat() -> None:
        w._shutdown, w._heartbeat_now = asyncio.Event(), asyncio.Event()

        class _Beat:
            def post(self, *_a: Any, **_k: Any) -> Any:
                w._shutdown.set()
                return reply

        w._http = _Beat()
        w.cfg.backends, w._backends = [], {}
        w._model_capabilities, w._model_capabilities_at = {}, float("inf")
        w._live_state = lambda: {"slots_used": 0, "slots_total": 1, "active_tasks": []}
        w._native_session_reports = dict
        await asyncio.wait_for(w._heartbeat_loop(), 5)

    asyncio.run(beat())

    assert getattr(w, "_proactive_identity", False)
