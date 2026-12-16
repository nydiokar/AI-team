"""Opt-in native OpenCode V2 integration with a disposable worker and SQLite."""

import asyncio
import json
import os
import selectors
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.backends.opencode import OpenCodeServerBackend, _ManagedTurn, managed_message_id
from src.backends.opencode_v2 import OWNER_KEY
from src.control import task_server
from src.core.interfaces import Session, SessionStatus
from src.core.turn_liveness import TurnLimits, turn_control
from src.orchestrator import _session_dispatch_payload
from tests.test_turn_queue_carrier_integration import (
    NODE,
    NOW,
    _ClientHTTP,
    _row,
    _sess,
    _worker,
)
from tests.test_turn_queue_carrier_integration import db as carrier_db  # noqa: F401

pytestmark = pytest.mark.e2e
_FIXTURE_TEXT = "fixture content read by the tool"
_FIXTURE_SUMMARY = (
    "## Objective\n- Retain the fixture context.\n\n"
    "## Requirements\n- Continue the fixture.\n\n"
    "## Decisions\n- Use prior notes.\n\n"
    "## Work State\n### Completed\n- Earlier notes.\n"
    "### Active\n- Fixture turn.\n### Blocked\n- None.\n\n"
    "## Next Move\n- Reply to the current prompt.\n\n"
    "## Relevant Files\n- None.\n\n"
    "## Important Context\n- The marker is fixture result."
)


class FixtureProvider(BaseHTTPRequestHandler):
    """Return deterministic OpenAI-compatible stream frames or one real native read tool."""

    def log_message(self, *_args: object) -> None:
        pass

    def do_POST(self) -> None:
        size = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(size))
        self.server.calls.append(body)
        instructions = " ".join(
            str(m.get("content")) for m in body["messages"] if m.get("role") == "user"
        )
        if "fixture-trigger-overflow" in instructions and not self.server.overflow:
            self.server.overflow = True
            data = json.dumps(
                {
                    "error": {
                        "code": "context_length_exceeded",
                        "type": "invalid_request_error",
                        "message": "This model's maximum context length was exceeded.",
                    }
                }
            ).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)
            return
        if any(
            "fixture-hold-request" in str(m.get("content"))
            for m in body["messages"]
            if m.get("role") == "user"
        ):
            self.server.waiting.set()
            self.server.release.wait(timeout=10)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        found_result = any(
            e.get("role") == "tool" and _FIXTURE_TEXT in str(e.get("content"))
            for e in body["messages"]
        )
        functions = [e.get("function", {}) for e in body.get("tools", [])]
        read = next((fn for fn in functions if fn.get("name", "").casefold() == "read"), None)
        if "fixture-use-read" in instructions and read and not self.server.read_requested:
            self.server.read_requested = True
            properties = read.get("parameters", {}).get("properties", {})
            path_key = "path" if "path" in properties else "filePath"
            arguments = json.dumps({path_key: str(self.server.workspace / "fixture.txt")})
            begin = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_fixture_read",
                        "type": "function",
                        "function": {"name": read["name"], "arguments": ""},
                    }
                ]
            }
            args = {"tool_calls": [{"index": 0, "function": {"arguments": arguments}}]}
            chunks = [
                ({"role": "assistant"}, None),
                (begin, None),
                (args, None),
                ({}, "tool_calls"),
            ]
        else:
            answer = "fixture result with a tool" if found_result else "fixture result"
            if "You MUST summarize the conversation above" in instructions:
                answer = _FIXTURE_SUMMARY
            chunks = [({"role": "assistant"}, None), ({"content": answer}, None), ({}, "stop")]
        for delta, finish in chunks:
            frame = {
                "id": "chatcmpl-fixture",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": body.get("model"),
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture
def native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, list[dict], threading.Event, threading.Event]]:
    """Only the model transport is fake. OpenCode runs its real tools and store."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    (workspace / "fixture.txt").write_text(_FIXTURE_TEXT, encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "fixture.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(workspace),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    config_path = tmp_path / "config" / "opencode"
    config_path.mkdir(parents=True)
    store = tmp_path / "native-data"
    path = os.environ.get("AI_TEAM_OPENCODE_V2_E2E_PATH")
    if path:
        monkeypatch.setenv("PATH", path + os.pathsep + os.environ["PATH"])
    for env, directory in (
        ("XDG_CONFIG_HOME", config_path.parent),
        ("XDG_STATE_HOME", tmp_path / "state"),
        ("XDG_CACHE_HOME", tmp_path / "cache"),
        ("OPENCODE_V2_DATA_HOME", store),
        ("WORKER_STATE_DIR", tmp_path / "carrier_state"),
    ):
        monkeypatch.setenv(env, str(directory))
    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureProvider) as provider:
        provider.calls = []
        provider.read_requested = False
        provider.overflow = False
        provider.waiting = threading.Event()
        provider.release = threading.Event()
        provider.workspace = workspace
        model = {
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{provider.server_port}/v1"},
            "models": {
                "fixture": {"name": "Fixture", "limit": {"context": 128000, "output": 4096}}
            },
        }
        config = {
            "providers": {"fixture": model},
            "permissions": [{"action": "read", "resource": "*", "effect": "allow"}],
        }
        (config_path / "opencode.json").write_text(json.dumps(config), encoding="utf-8")
        monkeypatch.setattr(OpenCodeServerBackend, "_session_model", lambda *_: "fixture/fixture")
        monkeypatch.setattr(
            "src.core.turn_liveness.turn_limits",
            lambda *_: TurnLimits(stall_sec=15, hard_cap_sec=40),
        )
        thread = threading.Thread(target=provider.serve_forever)
        thread.start()
        try:
            yield workspace, provider.calls, provider.waiting, provider.release
        finally:
            provider.shutdown()
            thread.join(timeout=5)


def _session(workspace: Path) -> Session:
    return Session(
        session_id="opencode-fixture",
        backend="opencode-server",
        repo_path=str(workspace),
        status=SessionStatus.IDLE,
        created_at=NOW,
        updated_at=NOW,
        machine_id=NODE,
        last_user_message="fixture-use-read",
    )


def _native_history(backend: OpenCodeServerBackend, session: Session) -> list[dict]:
    data, err = backend._http(
        backend._server_key(session.repo_path),
        "GET",
        backend._session_route(session.backend_session_id) + "/message",
        timeout=5,
    )
    assert err is None
    return data if isinstance(data, list) else data["data"]


def test_real_worker_persists_tool_turn_and_recovers_after_native_restart(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    native: tuple[Path, list[dict], threading.Event, threading.Event],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, calls, _, _ = native
    db = request.getfixturevalue("carrier_db")
    session = _session(workspace)
    db.upsert_session(session)
    db.enroll_session(session.session_id)
    controller = _ClientHTTP(TestClient(task_server.app))
    worker = _worker(tmp_path, controller)
    worker.cfg.backends = ["opencode-server"]
    backend = OpenCodeServerBackend()
    worker._backends = {"opencode-server": backend}
    worker._register()

    def enqueue(task_id: str, prompt: str) -> None:
        db.enqueue_turn(
            task_id=task_id,
            session_id=session.session_id,
            backend=session.backend,
            action="resume_session",
            payload={
                "task_id": task_id,
                "prompt": prompt,
                "session": _session_dispatch_payload(session),
            },
            turn_source="human",
            turn_kind="instruction",
            machine_id=NODE,
        )
        db.activate_turn(task_id)

    async def handle(task_id: str) -> None:
        rows = await worker._fetch_pending()
        await worker._handle_task(next(row for row in rows if row["id"] == task_id))

    try:
        enqueue("oc-first", session.last_user_message)
        asyncio.run(handle("oc-first"))
        row = _row(db, "oc-first")
        assert row["status"] == "completed", row.get("result") or row.get("blocked_reason")
        value = json.loads(row["result"])
        assert "fixture result with a tool" in value["output"], [
            (
                [m.get("role") for m in c["messages"]],
                [t.get("function", {}).get("name") for t in c.get("tools", [])],
            )
            for c in calls
        ]
        session.backend_session_id = _sess(db, session.session_id)["backend_session_id"]
        assert session.backend_session_id
        history = _native_history(backend, session)
        assert any(
            part.get("type") == "tool"
            and part.get("state", {}).get("status") == "completed"
            and _FIXTURE_TEXT in str(part["state"].get("content"))
            for message in history
            for part in message.get("content", [])
        )
        prior_calls = len(calls)

        async def drop_result(*_args: object) -> None:
            raise ConnectionError("injected carrier loss before result spool")

        # Complete the native turn, then lose the first carrier before it spools the result.
        monkeypatch.setattr(worker, "_deliver_managed_result", drop_result)
        enqueue("oc-follow-up", "fixture follow-up")
        asyncio.run(handle("oc-follow-up"))
        assert _row(db, "oc-follow-up")["status"] == "running"
        assert len(calls) == prior_calls + 1
        assert (
            worker._claim_store.get("oc-follow-up")["native_recovery"]["backend_session_id"]
            == session.backend_session_id
        )
        backend.terminate_active_processes()

        # Reuse the same native store and canonical session ID after rollover.
        successor = OpenCodeServerBackend()
        worker = _worker(tmp_path, controller, incarnation="inc-2")
        worker.cfg.backends = ["opencode-server"]
        worker._backends = {"opencode-server": successor}
        worker._register()
        try:
            asyncio.run(worker._reconcile_managed_claims())
            row = _row(db, "oc-follow-up")
            assert row["status"] == "completed", row.get("result") or row.get("blocked_reason")
            assert _sess(db, session.session_id)["backend_session_id"] == session.backend_session_id
            assert len(calls) == prior_calls + 1
        finally:
            successor.terminate_active_processes()

        # A clean restart has no held claim to prime the native server.
        successor = OpenCodeServerBackend()
        worker = _worker(tmp_path, controller, incarnation="inc-3")
        worker.cfg.backends = ["opencode-server"]
        worker._backends = {"opencode-server": successor}
        worker._register()
        try:
            enqueue("oc-cold-resume", "fixture after a clean restart")
            asyncio.run(handle("oc-cold-resume"))
            row = _row(db, "oc-cold-resume")
            assert row["status"] == "completed", row.get("result") or row.get("blocked_reason")
            assert _sess(db, session.session_id)["backend_session_id"] == session.backend_session_id
            assert len(calls) == prior_calls + 2
        finally:
            successor.terminate_active_processes()
    finally:
        backend.terminate_active_processes()


def test_native_ack_disconnect_and_pending_resume(
    native: tuple[Path, list[dict], threading.Event, threading.Event],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, calls, _, _ = native
    session = _session(workspace)
    session.last_user_message = "fixture no tool"
    backend = OpenCodeServerBackend()
    key = backend._server_key(session.repo_path)
    send = backend._http
    submitted: list[str] = []

    def lost_ack(
        key: str, method: str, path: str, body: dict | None = None, timeout: int = 300
    ) -> tuple:
        data, err = send(key, method, path, body, timeout)
        if method == "POST" and path.endswith("/prompt"):
            assert not err
            submitted.append(body["id"])
            return {}, "injected lost acknowledgement"
        return data, err

    try:
        monkeypatch.setattr(backend, "_http", lost_ack)
        result = backend.create_session(session, turn=turn_control("lost-ack"))
        assert result.success
        assert submitted == [managed_message_id("lost-ack")]
        sid = session.backend_session_id
        mid = managed_message_id("pending")
        checkpoint_entry = _ManagedTurn(
            turn_uuid="pending", session_id=session.session_id, key=key, oc_session_id=sid
        )
        predecessor = backend._native_checkpoint(checkpoint_entry)
        pending, err = send(
            key,
            "POST",
            backend._session_route(sid) + "/prompt",
            {
                "id": mid,
                "text": "fixture pending",
                "metadata": {OWNER_KEY: "pending"},
                "resume": False,
            },
            5,
        )
        assert not err and pending["data"]["id"] == mid
        before = len(calls)
        backend.terminate_active_processes()
        successor = OpenCodeServerBackend()
        try:
            from src.control.turn_queue import RecoveryRequiredError

            until = time.monotonic() + 20
            result = None
            while time.monotonic() < until:
                try:
                    result = successor.recover_turn(
                        session,
                        turn_uuid="pending",
                        native_claim={
                            "action": "resume_session",
                            "scope": os.environ["OPENCODE_V2_DATA_HOME"],
                            "predecessor": predecessor,
                        },
                    )
                    break
                except RecoveryRequiredError:
                    time.sleep(0.2)
            assert result is not None and result.success, successor._native_inbox(key, sid)
            assert len(calls) == before + 1
            cancelling = managed_message_id("cancelled-pending")
            predecessor = successor._native_checkpoint(checkpoint_entry)
            _, error = successor._http(
                key,
                "POST",
                successor._session_route(sid) + "/prompt",
                {
                    "id": cancelling,
                    "text": "fixture cancellation",
                    "resume": False,
                    "metadata": {OWNER_KEY: "cancelled-pending"},
                },
                5,
            )
            assert error is None
            result = successor.recover_turn(
                session,
                turn_uuid="cancelled-pending",
                native_claim={
                    "action": "resume_session",
                    "scope": os.environ["OPENCODE_V2_DATA_HOME"],
                    "predecessor": predecessor,
                },
                cancel_requested=True,
            )
            assert result is not None and result.error_class == "cancelled"
            assert len(calls) == before + 1
        finally:
            successor.terminate_active_processes()
    finally:
        backend.terminate_active_processes()


def test_native_compaction_reports_the_result_for_its_owned_item(
    native: tuple[Path, list[dict], threading.Event, threading.Event],
) -> None:
    workspace, _, _, _ = native
    session = _session(workspace)
    session.last_user_message = "fixture compaction context"
    backend = OpenCodeServerBackend()
    try:
        assert backend.create_session(session, turn=turn_control("before-compact")).success
        result = backend.compact_session(session, turn=turn_control("compact-fixture"))
        history = _native_history(backend, session)
        item = next(
            message for message in history if message["id"] == managed_message_id("compact-fixture")
        )
        assert item["type"] == "compaction"
        assert item["reason"] == "manual"
        assert result.success == (item.get("status") == "completed")
        assert result.error_class != "recovery_required"
        if not result.success:
            assert result.errors and item.get("status") == "failed"
    finally:
        backend.terminate_active_processes()


def test_native_auto_compaction_keeps_the_owned_reply(native) -> None:
    workspace, _, _, _ = native
    config_path = Path(os.environ["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json"
    config = json.loads(config_path.read_text())
    config["compaction"] = {"keep": {"tokens": 256}}
    config_path.write_text(json.dumps(config))
    backend = OpenCodeServerBackend()
    session = _session(workspace)
    context = "Earlier notes: " + ("alpha bravo charlie delta echo foxtrot " * 220)
    session.last_user_message = context
    try:
        first = backend.create_session(session, turn=turn_control("overflow-first"))
        assert first.success, first.errors
        for index in range(3):
            previous = backend.resume_session(
                session, f"{index} " + context, turn=turn_control(f"older-{index}")
            )
            assert previous.success, previous.errors
        result = backend.resume_session(
            session, "fixture-trigger-overflow", turn=turn_control("overflow-retry")
        )
        assert result.success, result.errors
        assert result.output == "fixture result"
        assert result.backend_session_id == first.backend_session_id
        rows = _native_history(backend, session)
        assert [row["type"] for row in rows[:4]] == ["idle", "assistant", "compaction", "user"]
        assert rows[2]["reason"] == "auto" and rows[2]["status"] == "completed"
        assert rows[3]["id"] == managed_message_id("overflow-retry")
    finally:
        backend.terminate_active_processes()


def test_native_default_store_oneoff_and_nondestructive_close(native, monkeypatch) -> None:
    workspace, _, _, _ = native
    monkeypatch.delenv("OPENCODE_V2_DATA_HOME")
    backend = OpenCodeServerBackend()
    session = _session(workspace)
    try:
        first = backend.create_session(session, turn=turn_control("retained"))
        assert first.success, first.errors
        backend.close(session)
        assert _native_history(backend, session)
        oneoff = backend.run_oneoff(str(workspace), "fixture one-off", turn=turn_control("oneoff"))
        assert oneoff.success and oneoff.output == "fixture result"
        assert oneoff.backend_session_id == ""
        key = backend._server_key(str(workspace))
        sessions, err = backend._http(key, "GET", "/api/session")
        assert err is None
        assert [row["id"] for row in sessions["data"]] == [first.backend_session_id]
    finally:
        backend.terminate_active_processes()


def test_interrupt_requires_the_owned_running_input(
    native: tuple[Path, list[dict], threading.Event, threading.Event],
) -> None:
    workspace, _, waiting, release = native
    session = _session(workspace)
    session.last_user_message = "fixture-hold-request"
    backend = OpenCodeServerBackend()
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(
                backend.create_session, session, turn=turn_control("interrupt-owner")
            )
            try:
                assert waiting.wait(12)
                assert backend.cancel(session, "interrupt-owner")
            finally:
                release.set()
            result = first.result(timeout=30)
        assert not result.success and result.error_class == "cancelled"
        assert result.backend_session_id == session.backend_session_id
    finally:
        backend.terminate_active_processes()


def test_overlapping_submissions_and_private_store_fence(
    native: tuple[Path, list[dict], threading.Event, threading.Event],
) -> None:
    workspace, _, waiting, release = native
    session = _session(workspace)
    backend = OpenCodeServerBackend()
    contender = OpenCodeServerBackend()
    key = backend._server_key(session.repo_path)
    session.last_user_message = "fixture-hold-request"
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(
                backend.create_session, session, turn=turn_control("first-owner")
            )
            try:
                assert waiting.wait(12)
                assert contender._ensure_server(key, session.repo_path) is not None
                rejected = backend.resume_session(
                    session, "second gateway owner", turn=turn_control("second-owner")
                )
                assert rejected.error_class == "managed_conflict"
                route = backend._session_route(session.backend_session_id)
                data, err = backend._http(
                    key,
                    "POST",
                    route + "/prompt",
                    {
                        "id": "msg_foreign_fixture",
                        "text": "competing native input",
                        "delivery": "steer",
                    },
                    timeout=5,
                )
                assert err is None and data["data"]["id"] == "msg_foreign_fixture"
            finally:
                release.set()
            result = first.result(timeout=30)
        assert not result.success
        assert result.error_class == "recovery_required"
        assert result.output == ""
    finally:
        contender.terminate_active_processes()
        backend.terminate_active_processes()


def test_native_store_stays_fenced_after_carrier_process_death(
    native: tuple[Path, list[dict], threading.Event, threading.Event],
) -> None:
    from uuid import uuid4

    from src.core.process_utils import reap_stale_worker_children

    workspace, _, _, _ = native
    node = f"opencode-test-{uuid4().hex}"
    command = """
import os
import sys
import time
from config import config
from src.backends.opencode import OpenCodeServerBackend
os.environ["WORKER_NODE_ID"] = sys.argv[2]
os.environ["WORKER_INCARNATION_ID"] = "old"
os.environ["OPENCODE_V2_DATA_HOME"] = sys.argv[3]
backend = OpenCodeServerBackend()
assert backend._native_data is not None
key = backend._server_key(sys.argv[1])
error = backend._ensure_server(key, sys.argv[1])
assert error is None, error
print(backend._procs[key].pid, flush=True)
time.sleep(60)
"""
    contender = OpenCodeServerBackend()
    carrier = subprocess.Popen(
        [sys.executable, "-c", command, str(workspace), node, os.environ["OPENCODE_V2_DATA_HOME"]],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert carrier.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(carrier.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=25)
        native_pid = int(carrier.stdout.readline())
        carrier.kill()
        carrier.wait(timeout=5)
        key = contender._server_key(str(workspace))
        assert contender._ensure_server(key, str(workspace)) is not None
        assert native_pid in reap_stale_worker_children("successor", node, names=("opencode",))
        assert contender._ensure_server(key, str(workspace)) is None
        assert contender._procs[key].pid != native_pid
    finally:
        if carrier.poll() is None:
            carrier.kill()
            carrier.wait(timeout=5)
        reap_stale_worker_children("successor", node, names=("opencode",))
        contender.terminate_active_processes()
        if carrier.stdout is not None:
            carrier.stdout.close()


def test_migrate_populated_v1_snapshot_and_preserve_source(
    native: tuple[Path, list[dict], threading.Event, threading.Event],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.prepare_opencode_v2_store import prepare

    workspace, _, _, _ = native
    v1_path = os.environ.get("AI_TEAM_OPENCODE_V1_E2E_PATH")
    if not v1_path:
        pytest.skip("AI_TEAM_OPENCODE_V1_E2E_PATH locates the V1.18.32 binary")
    v2_path = os.environ["PATH"]
    v2_store = Path(os.environ["OPENCODE_V2_DATA_HOME"])
    v1_store = tmp_path / "v1-data"
    v1_config = tmp_path / "v1-config"
    v1_config.mkdir()
    sid, uid, aid = "ses_fixture_migration", "msg_fixture_user", "msg_fixture_assistant"
    old_ids = {uid, aid}
    session = _session(workspace)
    session.backend_session_id = sid
    meta = {"sessionID": sid, "agent": "build"}
    model = {"providerID": "fixture", "modelID": "fixture"}
    export = {
        "info": {
            "id": sid,
            "slug": "fixture",
            "projectID": "global",
            "directory": str(workspace),
            "title": "Migration fixture",
            "version": "1.18.32",
            "time": {"created": 1, "updated": 5},
        },
        "messages": [
            {
                "info": {**meta, "id": uid, "role": "user", "time": {"created": 1}, "model": model},
                "parts": [
                    {
                        "id": "prt_fixture_user",
                        "sessionID": sid,
                        "messageID": uid,
                        "type": "text",
                        "text": "Read a local fixture.",
                    }
                ],
            },
            {
                "info": {
                    **meta,
                    **model,
                    "id": aid,
                    "role": "assistant",
                    "time": {"created": 2, "completed": 5},
                    "parentID": uid,
                    "mode": "build",
                    "path": {"root": str(workspace), "cwd": str(workspace)},
                    "cost": 0,
                    "tokens": {
                        "input": 12,
                        "output": 4,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    },
                    "finish": "stop",
                },
                "parts": [
                    {
                        "id": "prt_fixture_tool",
                        "sessionID": sid,
                        "messageID": aid,
                        "type": "tool",
                        "callID": "call_legacy",
                        "tool": "read",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": str(workspace / "fixture.txt")},
                            "title": "Read fixture",
                            "output": _FIXTURE_TEXT,
                            "metadata": {},
                            "time": {"start": 3, "end": 4},
                        },
                    },
                    {
                        "id": "prt_fixture_text",
                        "sessionID": sid,
                        "messageID": aid,
                        "type": "text",
                        "text": "The fixture was read.",
                    },
                ],
            },
        ],
    }
    source = tmp_path / "legacy-export.json"
    source.write_text(json.dumps(export), encoding="utf-8")
    with monkeypatch.context() as legacy:
        legacy.setenv("PATH", v1_path + os.pathsep + v2_path)
        legacy.setenv("XDG_DATA_HOME", str(v1_store))
        legacy.setenv("XDG_CONFIG_HOME", str(v1_config))
        legacy.delenv("OPENCODE_V2_DATA_HOME")
        proc = subprocess.run(
            [str(Path(v1_path) / "opencode"), "import", str(source), "--pure"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        assert "imported" in proc.stdout.casefold(), proc.stdout

    prepare(v1_store, v2_store)
    successor = OpenCodeServerBackend()
    key = successor._server_key(session.repo_path)
    try:
        assert successor._ensure_server(key, session.repo_path) is None
        until = time.monotonic() + 20
        while time.monotonic() < until:
            status, err = successor._http(
                key, "GET", successor._session_route(session.backend_session_id), timeout=5
            )
            if not err and status["data"]["id"] == session.backend_session_id:
                break
            time.sleep(0.2)
        projected = _native_history(successor, session)
        assert old_ids <= {entry["id"] for entry in projected}
        assert any(
            part.get("type") == "tool"
            and part.get("state", {}).get("status") == "completed"
            and _FIXTURE_TEXT in str(part["state"].get("content"))
            for entry in projected
            for part in entry.get("content", [])
        )
        done = successor.resume_session(
            session, "fixture after migration", turn=turn_control("v2-migrated")
        )
        assert done.success, done.errors
        assert done.backend_session_id == session.backend_session_id
    finally:
        successor.terminate_active_processes()

    # Read the untouched legacy store with its original binary. The gateway
    # adapter now requires V2 and never opens this store through the V1 API.
    with monkeypatch.context() as legacy:
        legacy.setenv("PATH", v1_path + os.pathsep + v2_path)
        legacy.setenv("XDG_DATA_HOME", str(v1_store))
        legacy.setenv("XDG_CONFIG_HOME", str(v1_config))
        legacy.delenv("OPENCODE_V2_DATA_HOME")
        original = subprocess.run(
            [str(Path(v1_path) / "opencode"), "export", sid, "--pure"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        messages = json.loads(original.stdout)["messages"]
        assert {entry["info"]["id"] for entry in messages} == old_ids
        assert _FIXTURE_TEXT in json.dumps(messages)


def test_real_model_create_and_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicitly opt in to an actual hosted or loopback model on a disposable store."""
    from scripts.prepare_opencode_v2_store import prepare

    model = os.environ.get("AI_TEAM_OPENCODE_V2_HOSTED_MODEL")
    source = os.environ.get("AI_TEAM_OPENCODE_V2_HOSTED_SOURCE")
    local_url = os.environ.get("AI_TEAM_OPENCODE_V2_LOCAL_BASE_URL")
    if not local_url and (not model or not source):
        pytest.skip("real inference requires an explicit hosted model/store or loopback endpoint")
    if path := os.environ.get("AI_TEAM_OPENCODE_V2_E2E_PATH"):
        monkeypatch.setenv("PATH", path + os.pathsep + os.environ["PATH"])
    workspace = tmp_path / "hosted-workspace"
    workspace.mkdir()
    store = tmp_path / "hosted-store"
    if local_url:
        from scripts.opencode_v2_probe import _origin

        assert _origin(local_url.removesuffix("/v1")).hostname in ("127.0.0.1", "::1")
        config = tmp_path / "local-config" / "opencode"
        config.mkdir(parents=True)
        (config / "opencode.json").write_text(
            json.dumps(
                {
                    "agents": {
                        "native-canary": {
                            "system": "You are a text-only test agent. Answer the user directly without tools.",
                            "mode": "primary",
                            "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
                        }
                    },
                    "providers": {
                        "local-fixture": {
                            "package": "@opencode/ai/providers/openai-compatible",
                            "settings": {"baseURL": local_url},
                            "body": {"tools": []},
                            "models": {
                                "qwen": {
                                    "name": "Qwen",
                                    "capabilities": {"tools": False},
                                    "limit": {"context": 8192, "output": 128},
                                }
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config.parent))
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        model = "local-fixture/qwen"
    else:
        prepare(Path(source), store)
    monkeypatch.setenv("OPENCODE_V2_DATA_HOME", str(store))
    monkeypatch.setenv("WORKER_STATE_DIR", str(tmp_path / "carrier"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    limits = (
        TurnLimits(stall_sec=120, hard_cap_sec=240)
        if local_url
        else TurnLimits(stall_sec=60, hard_cap_sec=100)
    )
    monkeypatch.setattr("src.core.turn_liveness.turn_limits", lambda *_: limits)
    session = _session(workspace)
    if local_url:
        session.task_history = [{"opencode_agent": "native-canary"}]
    session.model = model
    session.last_user_message = (
        "Remember the literal token OC-V2-PINE-684. Reply with only that token."
    )
    backend = OpenCodeServerBackend()
    try:
        result = backend.create_session(session, turn=turn_control("hosted-first"))
        assert result.success, result.errors
        assert "OC-V2-PINE-684" in result.output
        sid = result.backend_session_id
        backend.terminate_active_processes()
        successor = OpenCodeServerBackend()
        try:
            result = successor.resume_session(
                session,
                "What literal token did I ask you to remember? Reply with only the token.",
                turn=turn_control("hosted-resume"),
            )
            assert result.success, result.errors
            assert result.backend_session_id == sid
            assert "OC-V2-PINE-684" in result.output
        finally:
            successor.terminate_active_processes()
    finally:
        backend.terminate_active_processes()
