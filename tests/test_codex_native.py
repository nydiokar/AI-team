"""Contract/failure tests for the candidate adapter, with no provider access.

[A102] ``_run`` has ONE behaviour now: it always takes a ``_ManagedCall`` built
from a ``TurnControl``. These tests drive it with a throwaway ``turn_control``
(unique uuid per call) + a lightweight mock ``Runtime`` — complementing the
full-protocol fake app-server suite in ``test_codex_managed_turns``.
"""

import queue
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.backends.codex_app_server import (
    CodexAppServerClient,
    CodexProtocolError,
    CodexRPCError,
    CodexRPCTimeout,
)
from src.backends.codex_native import CodexBackend, _ManagedCall
from src.backends.codex_ownership import CodexOwnership
from src.core.interfaces import CodingBackend, Session, SessionStatus
from src.core.telemetry import TelemetryContext
from src.core.turn_liveness import turn_control


class Channel:
    def __init__(self, runtime):
        self.runtime = runtime
        self.policy_violation = ""
        self.turn_observed = False
        self.queue = queue.Queue()

    def get(self):
        self.runtime.check()
        return self.queue.get(timeout=0.01)


class Runtime(CodexAppServerClient):
    def __init__(self):
        self.calls = []
        self.channels = {}
        self.threads = {}
        self.active = {}
        self.hold = False
        self.dead = False
        self.reject = ""
        self.status = "completed"
        self.process = SimpleNamespace(pid=1, poll=lambda: None)  # a live app-server process
        self.started = threading.Event()

    @property
    def failure(self):
        # Transport-lost marker the unified ``_run`` consults on an ambiguous
        # mid-turn failure (a dead process makes the stop provable).
        return "codex_runtime_lost" if self.dead else ""

    def check(self):
        if self.dead:
            raise CodexProtocolError("codex_runtime_lost")

    def subscribe(self, thread_id, *, confined=False):
        assert thread_id not in self.channels
        channel = Channel(self)
        self.channels[thread_id] = channel
        return channel

    def unsubscribe(self, thread_id):
        self.channels.pop(thread_id, None)

    def close(self):
        self.dead = True

    def emit(self, thread_id, method, **params):
        channel = self.channels[thread_id]
        if method in ("turn/started", "turn/completed"):
            channel.turn_observed = True
        channel.queue.put({"method": method, "params": {"threadId": thread_id, **params}})

    def complete(self, thread_id, status=None):
        turn = self.active[thread_id]
        self.emit(
            thread_id,
            "turn/completed",
            turn={
                "id": turn,
                "items": [],
                "status": status or self.status,
                "error": {"message": "failed"} if self.status == "failed" else None,
            },
        )

    def request(self, method, params, timeout=30, on_late=None):
        self.check()
        self.calls.append((method, params))
        if method == self.reject:
            raise CodexRPCError(
                {"code": -32000, "message": "native rejected", "data": {"reason": "test"}}
            )
        if method == "mcpServerStatus/list":
            return {"data": [], "nextCursor": None}
        if method in ("thread/start", "thread/resume"):
            tid = params.get("threadId", "native-" + str(len(self.threads)))
            self.threads[tid] = params["cwd"]
            return {
                "thread": {
                    "id": tid,
                    "cwd": params["cwd"],
                    "status": {"type": "idle"},
                    "ephemeral": params.get("ephemeral"),
                    "environments": params.get("environments"),
                    "turns": [],
                },
                "model": params["model"],
                "serviceTier": params["config"].get("service_tier"),
                "isolatedDynamicTools": params.get("isolatedDynamicTools"),
                "modelProvider": params.get("modelProvider", "loopback"),
                "instructionSources": [],
                "runtimeWorkspaceRoots": [],
                "approvalPolicy": params["approvalPolicy"],
                "sandbox": {"type": "readOnly", "networkAccess": False},
                "cwd": params["cwd"],
            }
        tid = params["threadId"]
        if method == "thread/read":
            # [A102] A loaded thread's native status probe before a submit.
            return {"thread": {"id": tid, "status": {"type": "idle"}}}
        if method == "turn/start":
            turn_id = f"turn-{len(self.calls)}"
            self.active[tid] = turn_id
            self.emit(tid, "turn/started", turn={"id": turn_id, "status": "inProgress"})
            if "environments" not in params:
                self.emit(
                    tid,
                    "item/started",
                    turnId=turn_id,
                    item={"id": "tool-1", "type": "commandExecution", "command": "SECRET_COMMAND"},
                )
                self.emit(
                    tid,
                    "item/completed",
                    turnId=turn_id,
                    item={"id": "tool-1", "type": "commandExecution", "command": "SECRET_COMMAND"},
                )
            self.emit(
                tid,
                "item/completed",
                turnId=turn_id,
                item={"id": "message", "type": "agentMessage", "text": "native answer"},
            )
            self.started.set()
            if not self.hold:
                self.complete(tid)
            return {"turn": {"id": turn_id, "items": [], "status": "inProgress"}}
        if method == "turn/interrupt":
            assert params["turnId"] == self.active[tid]
            self.complete(tid, "interrupted")
            return {}
        if method == "thread/unsubscribe":
            return {"status": "unsubscribed"}
        if method == "thread/archive":
            # [#236] Native teardown: unloads the thread AND stops its per-thread
            # MCP children (unlike unsubscribe, which leaves both running).
            self.threads.pop(tid, None)
            return {"status": "archived"}
        raise AssertionError(method)


# How long a test waits for a turn to start or end: only a broken turn takes this long.
WAIT_SEC = 10


@contextmanager
def held_turns(runtime):
    """A thread pool for turns the fake holds open. A failed assertion inside it
    kills the fake runtime, which ends them; otherwise the pool would wait for ever."""
    runtime.hold = True
    with ThreadPoolExecutor() as pool:
        try:
            yield pool
        except BaseException:
            runtime.dead = True
            raise


@pytest.fixture
def native(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("src.core.test_guard.assert_live_calls_allowed", lambda _: None)
    runtime = Runtime()
    backend = CodexBackend()
    monkeypatch.setattr(backend, "_runtime", lambda: runtime)
    monkeypatch.setattr("src.backends.codex_native.runtime_available", lambda: True)
    return backend, runtime, str(tmp_path)


def _call(key):
    # [A102] One turn's call object, carrying a throwaway TurnControl whose uuid
    # is unique per invocation (so the write-ahead managed row never collides).
    return _ManagedCall(turn=turn_control(uuid.uuid4().hex), session_key=key)


def run(backend, cwd, key="gateway", native_id=None, task="task"):
    return backend._run(
        cwd,
        "hello",
        native_id,
        key,
        call=_call(key),
        telemetry_context=TelemetryContext(
            turn_id=task,
            invocation_id="inv-" + task,
            node_id="node",
            session_id=key,
            backend="codex",
        ),
    )


def test_quota_prewarm_pins_luna_low_at_standard_speed(native, monkeypatch) -> None:
    from config import config

    backend, runtime, _ = native
    monkeypatch.setattr(config.codex, "default_model", "gpt-6.2-sol")
    monkeypatch.setenv("CODEX_DEFAULT_EFFORT", "medium")

    result = backend.prewarm_quota(uuid.uuid4().hex, "Return only: 0.")

    assert result["ok"] is True
    thread_start = next(params for method, params in runtime.calls if method == "thread/start")
    assert thread_start["model"] == "gpt-6-luna"
    assert thread_start["config"]["service_tier"] == "default"
    turn_start = next(params for method, params in runtime.calls if method == "turn/start")
    assert turn_start["model"] == "gpt-6-luna"
    assert turn_start["effort"] == "low"


@pytest.mark.parametrize(
    ("field", "fallback"), [("model", "gpt-6.2-sol"), ("serviceTier", "priority")]
)
def test_quota_prewarm_refuses_native_fallback(native, monkeypatch, field, fallback) -> None:
    backend, runtime, _ = native
    request = runtime.request

    def request_with_fallback(method, params, timeout=30, on_late=None) -> dict:
        reply = request(method, params, timeout=timeout, on_late=on_late)
        if method == "thread/start":
            return {**reply, field: fallback}
        return reply

    monkeypatch.setattr(runtime, "request", request_with_fallback)
    result = backend.prewarm_quota(uuid.uuid4().hex, "Return only: 0.")

    assert result["ok"] is False
    assert all(method != "turn/start" for method, _ in runtime.calls)


def test_generic_contract_and_exact_continuation(native):
    backend, runtime, cwd = native
    assert isinstance(backend, CodingBackend)
    first = run(backend, cwd)
    second = run(backend, cwd, native_id=first.backend_session_id, task="second")
    assert first.success and second.success
    assert first.backend_session_id == second.backend_session_id == "native-0"
    assert second.output == "native answer"
    # [A102] The second (loaded-thread) turn probes native status before submit.
    assert [method for method, _ in runtime.calls] == [
        "thread/start",
        "turn/start",
        "thread/read",
        "turn/start",
    ]
    assert all(params["cwd"] == cwd for method, params in runtime.calls if method == "turn/start")


def test_codex_item_activity_and_durable_tool_telemetry_are_separate_and_once(native, monkeypatch):
    backend, _runtime, cwd = native
    activity = []
    monkeypatch.setattr(
        "src.core.observability.emit_event",
        lambda *args, **kwargs: activity.append((args, kwargs)),
    )

    class Sink:
        def __init__(self):
            self.events = []

        def emit(self, event):
            self.events.append(event)

        def emit_many(self, events):
            self.events.extend(events)

    sink = Sink()
    context = TelemetryContext(
        turn_id="task-codex",
        invocation_id="inv-codex",
        node_id="worker",
        session_id="session-codex",
        backend="codex",
    )
    result = backend._run(
        cwd,
        "hello",
        None,
        "session-codex",
        call=_call("session-codex"),
        telemetry_context=context,
        telemetry_sink=sink,
    )

    assert result.success
    assert [event[1]["label"] for event in activity] == ["Using Bash", "Finished Bash"]
    tool_events = [event for event in sink.events if event.event_name.startswith("tool.call.")]
    assert [event.event_name for event in tool_events] == [
        "tool.call.started",
        "tool.call.completed",
    ]
    assert all(
        event.turn_id == "task-codex" and event.session_id == "session-codex"
        for event in tool_events
    )
    assert "SECRET_COMMAND" not in str(activity)
    assert "SECRET_COMMAND" not in str([event.attributes for event in tool_events])


def test_restart_reattaches_only_exact_persisted_id(native, monkeypatch):
    backend, runtime, cwd = native
    first = run(backend, cwd)
    restarted = CodexBackend()
    replacement = Runtime()
    monkeypatch.setattr(restarted, "_runtime", lambda: replacement)
    result = run(restarted, cwd, native_id=first.backend_session_id)
    assert result.success
    assert replacement.calls[0][0] == "thread/resume"
    assert replacement.calls[0][1]["threadId"] == first.backend_session_id
    assert replacement.calls[0][1]["excludeTurns"] is True


def test_first_turn_id_survives_failure_before_result(native):
    backend, runtime, cwd = native
    runtime.reject = "turn/start"
    first = run(backend, cwd)
    assert not first.success and first.backend_session_id == "native-0"
    assert first.parsed_output["error"]["code"] == -32000


def test_resume_failure_never_creates_fresh_thread(native):
    backend, runtime, cwd = native
    runtime.reject = "thread/resume"
    result = run(backend, cwd, native_id="exact-old")
    assert not result.success and result.backend_session_id == "exact-old"
    assert [method for method, _ in runtime.calls] == ["thread/resume"]


def test_native_failure_is_not_process_exit_success(native):
    backend, runtime, cwd = native
    runtime.status = "failed"
    result = run(backend, cwd)
    assert not result.success and result.return_code == 1
    assert result.output == "native answer"
    assert result.parsed_output["error"] == {"message": "failed"}


def test_cancel_interrupts_exact_turn_and_does_not_poison_followup(native):
    backend, runtime, cwd = native
    with held_turns(runtime) as pool:
        future = pool.submit(run, backend, cwd)
        assert runtime.started.wait(WAIT_SEC)
        _cancel_task(backend, "task")
        result = future.result(timeout=WAIT_SEC)
    assert result.errors == ["cancelled"]
    assert (
        "turn/interrupt",
        {"threadId": "native-0", "turnId": runtime.active["native-0"]},
    ) in runtime.calls
    _cancel_task(backend, "task")
    runtime.hold = False
    assert run(backend, cwd, task="later").success


def test_completion_wins_late_interrupt(native):
    backend, runtime, cwd = native
    original = runtime.request

    def request(method, params, timeout=30, on_late=None):
        reply = original(method, params, timeout)
        if method == "turn/start":
            _cancel_task(backend, "task")
        return reply

    runtime.request = request
    assert run(backend, cwd).success


def test_same_session_rejected_without_disrupting_active_turn(native):
    backend, runtime, cwd = native
    with held_turns(runtime) as pool:
        first = pool.submit(run, backend, cwd)
        assert runtime.started.wait(WAIT_SEC)
        other = run(backend, cwd, task="other")
        assert not other.success and "thread_busy" in other.errors[0]
        assert not first.done()
        _cancel_task(backend, "task")
        assert first.result(timeout=WAIT_SEC).errors == ["cancelled"]


def test_distinct_sessions_run_concurrently(native):
    backend, runtime, cwd = native
    with held_turns(runtime) as pool:
        first = pool.submit(run, backend, cwd, "first", None, "first")
        assert runtime.started.wait(WAIT_SEC)
        runtime.started.clear()
        second = pool.submit(run, backend, cwd, "second", None, "second")
        assert runtime.started.wait(WAIT_SEC)
        assert not first.done() and not second.done()
        _cancel_task(backend, "first")
        _cancel_task(backend, "second")
        assert (
            first.result(timeout=WAIT_SEC).backend_session_id
            != second.result(timeout=WAIT_SEC).backend_session_id
        )


def test_death_during_turn_fails_without_replaying(native):
    backend, runtime, cwd = native
    with held_turns(runtime) as pool:
        future = pool.submit(run, backend, cwd)
        assert runtime.started.wait(WAIT_SEC)
        runtime.dead = True
        result = future.result(timeout=WAIT_SEC)
    assert not result.success
    assert result.backend_session_id == "native-0"
    assert len([method for method, _ in runtime.calls if method == "turn/start"]) == 1


def test_wrong_turn_event_fails_closed(native):
    backend, runtime, cwd = native

    def complete(thread_id, status=None):
        runtime.emit(
            thread_id, "turn/completed", turn={"id": "foreign", "status": "completed", "items": []}
        )

    runtime.complete = complete
    result = run(backend, cwd)
    assert not result.success and "identity_mismatch" in result.errors[0]
    # [A82 step 4 rework, M1] One thread's ambiguity never kills the SHARED
    # app-server (every other thread's turn with it): ownership is held instead.
    assert not runtime.dead
    assert "gateway" in backend._held


def test_workspace_change_rejected_before_turn(native):
    backend, runtime, cwd = native
    first = run(backend, cwd)
    result = run(backend, str(Path(cwd).parent), native_id=first.backend_session_id)
    assert not result.success and "workspace_mismatch" in result.errors[0]
    assert len([method for method, _ in runtime.calls if method == "turn/start"]) == 1


def test_thread_identity_in_tool_configuration_is_scoped(native):
    backend, runtime, cwd = native
    run(backend, cwd, key="first")
    run(backend, cwd, key="second")
    configs = [params["config"] for method, params in runtime.calls if method == "thread/start"]
    assert configs[0]["shell_environment_policy.set"]["SESSION_ID"] == "first"
    assert configs[1]["shell_environment_policy.set"]["SESSION_ID"] == "second"


# [#236] Codex per-thread MCP servers leaked because close() sent
# thread/unsubscribe (which only drops the subscription — the thread and its
# mcp_jobs/mcp_sender children stay alive). close() now archives the thread.


def test_close_archives_thread_instead_of_unsubscribing(native):
    backend, runtime, cwd = native
    result = run(backend, cwd)
    tid = result.backend_session_id
    assert tid in backend._loaded
    backend._client = runtime  # real _runtime() sets this; the fixture's stub does not
    session = SimpleNamespace(session_id="gateway", backend_session_id=tid)

    backend.close(session)

    methods = [method for method, _ in runtime.calls]
    assert ("thread/archive", {"threadId": tid}) in runtime.calls
    assert "thread/unsubscribe" not in methods  # the leaky teardown is gone
    assert tid not in backend._loaded
    assert tid not in backend._sender_attached


def test_close_defers_archive_while_a_turn_is_held(native):
    backend, runtime, cwd = native
    result = run(backend, cwd)
    tid = result.backend_session_id
    backend._client = runtime
    backend._held["gateway"] = object()  # a held turn must keep the thread loaded
    session = SimpleNamespace(session_id="gateway", backend_session_id=tid)

    backend.close(session)

    # Deferred: not archived yet (would release the ownership fence early), but
    # recorded so the archive is NOT lost — the old unsubscribe-or-nothing path
    # leaked the MCP children forever here.
    assert "thread/archive" not in [method for method, _ in runtime.calls]
    assert backend._pending_close["gateway"] == tid
    assert tid in backend._loaded


def test_pending_close_archives_once_completed(native):
    backend, runtime, cwd = native
    result = run(backend, cwd)
    tid = result.backend_session_id
    backend._client = runtime
    backend._pending_close["gateway"] = tid

    backend._complete_pending_close("gateway")

    assert ("thread/archive", {"threadId": tid}) in runtime.calls
    assert "gateway" not in backend._pending_close
    assert tid not in backend._loaded


def test_reactivated_session_cancels_a_deferred_close(native):
    backend, runtime, cwd = native
    first = run(backend, cwd)
    backend._pending_close["gateway"] = first.backend_session_id

    # A new turn reuses the thread: the deferred close must be cancelled so the
    # thread we are about to run on is not archived out from under it.
    run(backend, cwd, native_id=first.backend_session_id, task="second")

    assert "gateway" not in backend._pending_close
    assert first.backend_session_id in backend._loaded


def test_archive_is_a_known_rpc_method():
    from src.backends.codex_app_server import REQUEST_METHODS

    assert "thread/archive" in REQUEST_METHODS


def test_native_context_updates_forward_account_limits_to_durable_telemetry(native):
    backend, runtime, cwd = native
    runtime.rate_limits = {
        "plan_type": "plus",
        "primary": {"used_percent": 23, "window_minutes": 300, "resets_at": 2000000000},
    }
    original_complete = runtime.complete

    def complete(thread_id, status=None):
        counters = {
            "inputTokens": 200,
            "outputTokens": 10,
            "cachedInputTokens": 100,
            "reasoningOutputTokens": 0,
            "totalTokens": 210,
        }
        runtime.emit(
            thread_id,
            "thread/tokenUsage/updated",
            tokenUsage={"last": counters, "total": counters, "modelContextWindow": 100000},
        )
        original_complete(thread_id, status)

    runtime.complete = complete

    class Sink:
        def __init__(self):
            self.events = []

        def emit_many(self, events):
            self.events.extend(events)

        def emit(self, event):
            self.events.append(event)

    sink = Sink()
    context = TelemetryContext(
        turn_id="t-limits",
        invocation_id="i-limits",
        node_id="node",
        session_id="session",
        backend="codex",
    )
    result = backend._run(
        cwd,
        "hello",
        None,
        "session",
        call=_call("session"),
        telemetry_context=context,
        telemetry_sink=sink,
    )
    assert result.success
    event = next(e for e in sink.events if e.event_name == "model.session_usage")
    assert event.attributes["context_window_tokens"] == 100000
    assert event.attributes["rate_limit_primary_used_percent"] == 23
    assert event.attributes["rate_limit_primary_window_minutes"] == 300


def _cancel_task(backend, task_id):
    with backend._lock:
        active = next((turn for turn in backend._active.values() if turn.task_id == task_id), None)
    if active is not None:
        return backend.cancel(SimpleNamespace(session_id=active.session_id), active.turn_uuid)
    return False


def test_read_account_rate_limits_reuses_runtime_without_a_turn(monkeypatch):
    backend = CodexBackend()
    calls = []

    class Runtime:
        def read_rate_limits(self, timeout=5.0):
            calls.append(timeout)
            return {
                "plan_type": "plus",
                "primary": {
                    "used_percent": 31.0,
                    "window_minutes": 300,
                    "resets_at": 2000000000,
                },
            }

    monkeypatch.setattr(backend, "_runtime", lambda: Runtime())

    limits = backend.read_account_rate_limits(5.0)

    assert calls == [5.0]
    assert limits["primary"]["used_percent"] == 31.0


def _restricted(cwd, **fields):
    return Session(
        session_id="restricted",
        backend="codex",
        repo_path=cwd,
        status=SessionStatus.IDLE,
        created_at="",
        updated_at="",
        access="none",
        model="gpt-6.2-sol",
        effort="medium",
        last_user_message="Read @/local/file and answer.",
        **fields,
    )


def test_codex_confined_request_and_authority(native, monkeypatch):
    from src.backends.codex_app_server import ConfinedTurnOptions

    backend, runtime, cwd = native
    monkeypatch.setattr(backend, "_note_case_role", lambda _: pytest.fail("role attached"))
    backend.provision_case_capability("restricted", "case-secret", birth=True)
    backend.provision_sender_capability("restricted", "sender-secret")
    monkeypatch.setenv("AI_TEAM_AGENT_CREDENTIAL_DIR", "/secret/agent-creds")
    session = _restricted(cwd, case_role="manager", role_boot="worker", current_case_id="case")
    schema = {"type": "object", "additionalProperties": False}
    turn = turn_control("confined-turn")
    result = backend.create_session(
        session,
        turn=turn,
        confined=ConfinedTurnOptions(
            developer_instructions="Summarize.",
            inline_images=("data:image/png;base64,AA==",),
            output_schema=schema,
        ),
    )
    assert result.success, result.errors
    method, params = runtime.calls[0]
    workspace = params["cwd"]
    assert workspace != cwd and not Path(workspace).exists()
    assert (method, params) == (
        "thread/start",
        {
            "cwd": workspace,
            "model": "gpt-6.2-sol",
            "allowProviderModelFallback": False,
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "ephemeral": True,
            "environments": [],
            "runtimeWorkspaceRoots": [],
            "isolatedDynamicTools": True,
            "dynamicTools": [],
            "baseInstructions": "Answer using only the supplied input.",
            "developerInstructions": "Summarize.",
            "config": {
                "web_search": "disabled",
                "features.hooks": False,
                "thread_unload_delay_secs": 0,
            },
        },
    )
    assert runtime.calls[1:] == [
        (
            "mcpServerStatus/list",
            {
                "threadId": result.backend_session_id,
                "detail": "toolsAndAuthOnly",
            },
        ),
        (
            "turn/start",
            {
                "threadId": result.backend_session_id,
                "input": [
                    {"type": "text", "text": session.last_user_message, "text_elements": []},
                    {"type": "image", "url": "data:image/png;base64,AA=="},
                ],
                "environments": [],
                "effort": "medium",
                "outputSchema": schema,
                "clientUserMessageId": "confined-turn",
            },
        ),
        ("thread/unsubscribe", {"threadId": result.backend_session_id}),
    ]


def test_codex_ordinary_request_matches_main(native):
    backend, runtime, cwd = native
    first = backend._run(
        cwd,
        "hello",
        None,
        "gateway",
        call=_ManagedCall(
            turn=turn_control("normal-first"),
            session_key="gateway",
        ),
    )
    assert first.success
    start = {
        "cwd": cwd,
        "model": None,
        "approvalPolicy": "never",
        "sandbox": "danger-full-access",
        "config": {
            "shell_environment_policy.set": {
                "SESSION_ID": "gateway",
                "AI_TEAM_SESSION_ID": "gateway",
            }
        },
    }
    submit = {
        "threadId": first.backend_session_id,
        "input": [{"type": "text", "text": "hello"}],
        "cwd": cwd,
        "model": None,
        "effort": None,
        "clientUserMessageId": "normal-first",
    }
    assert runtime.calls == [("thread/start", start), ("turn/start", submit)]
    backend._loaded.clear()  # The same durable ID needs a cold attach after restart.
    again = backend._run(
        cwd,
        "again",
        first.backend_session_id,
        "gateway",
        call=_ManagedCall(
            turn=turn_control("normal-again"),
            session_key="gateway",
        ),
    )
    assert again.success and again.backend_session_id == first.backend_session_id
    assert runtime.calls[2:] == [
        ("thread/resume", {**start, "threadId": first.backend_session_id, "excludeTurns": True}),
        (
            "turn/start",
            {
                **submit,
                "input": [{"type": "text", "text": "again"}],
                "clientUserMessageId": "normal-again",
            },
        ),
    ]


@pytest.mark.parametrize(
    ("scope", "field", "value"),
    [
        ("start", "isolatedDynamicTools", None),
        ("start", "approvalPolicy", "on-request"),
        ("start", "instructionSources", ["ambient/AGENTS.md"]),
        ("start", "runtimeWorkspaceRoots", ["/elsewhere"]),
        ("start", "sandbox", {"type": "readOnly", "networkAccess": True}),
        ("start", "sandbox", {"type": "dangerFullAccess"}),
        ("start", "sandbox", {"type": "readOnly", "networkAccess": 0}),
        ("start", "model", "gpt-6-luna"),
        ("start", "modelProvider", None),
        ("start", "modelProvider", ""),
        ("start", "modelProvider", " "),
        ("start", "modelProvider", False),
        ("start", "cwd", "/elsewhere"),
        ("thread", "cwd", "/elsewhere"),
        ("thread", "ephemeral", False),
        ("thread", "environments", None),
        ("thread", "environments", [{"environmentId": "local"}]),
        ("thread", "turns", [{"id": "old"}]),
        ("thread", "status", {"type": "systemError"}),
        ("mcp", "data", [{"name": "hidden", "tools": {}}]),
        ("mcp", "data", None),
        ("mcp", "nextCursor", "next"),
        ("mcp", "nextCursor", None),
    ],
)
def test_codex_confined_requires_complete_startup_evidence(
    native, monkeypatch, scope, field, value
):
    backend, runtime, cwd = native
    request = runtime.request

    def unproven(method, params, timeout=30, on_late=None):
        reply = request(method, params, timeout, on_late)
        if method == "thread/start" and scope in ("start", "thread"):
            reply_part = reply if scope == "start" else reply["thread"]
        elif method == "mcpServerStatus/list" and scope == "mcp":
            reply_part = reply
        else:
            return reply
        if value is None:
            reply_part.pop(field)
        else:
            reply_part[field] = value
        return reply

    monkeypatch.setattr(runtime, "request", unproven)
    result = backend.create_session(_restricted(cwd), turn=turn_control("startup"))
    assert not result.success and result.error_class == "policy_not_enforced"
    assert not result.output and not result.raw_stdout
    assert all(method != "turn/start" for method, _ in runtime.calls)


@pytest.mark.parametrize(
    "event",
    [
        "item/started",
        "item/completed",
        "turn/completed",
        "model/rerouted",
        "hook/started",
        "hook/completed",
        "codex/serverRequest",
    ],
)
def test_codex_confined_discards_in_flight_output(native, monkeypatch, event):
    backend, runtime, cwd = native
    monkeypatch.setattr(
        "src.backends.codex_native._publish_codex_activity",
        lambda *_: pytest.fail("confined item published"),
    )
    emitted: list = []
    sink = SimpleNamespace(emit_many=emitted.extend, flush=lambda: None)
    context = TelemetryContext(
        turn_id="task",
        invocation_id="inv",
        node_id="node",
        session_id="restricted",
        backend="codex",
    )
    with held_turns(runtime) as pool:
        future = pool.submit(
            backend.create_session,
            _restricted(cwd),
            turn=turn_control("isolated-event"),
            telemetry_context=context,
            telemetry_sink=sink,
        )
        assert runtime.started.wait(WAIT_SEC)
        thread_id, turn_id = next(iter(runtime.active.items()))
        forbidden = {"type": "commandExecution", "command": "private-tool-payload"}
        if event == "turn/completed":
            runtime.emit(
                thread_id, event, turn={"id": turn_id, "status": "completed", "items": [forbidden]}
            )
        else:
            runtime.emit(thread_id, event, turnId=turn_id, item=forbidden)
            runtime.complete(thread_id)
        result = future.result(timeout=WAIT_SEC)
    assert not result.success and result.error_class == "policy_not_enforced"
    assert result.errors == (
        ["codex_model_rerouted"]
        if event == "model/rerouted"
        else [
            "codex_unexpected_confined_activity",
        ]
    )
    assert not result.output and not result.raw_stdout and not result.raw_stderr
    assert "native answer" not in repr(emitted)
    assert "private-tool-payload" not in repr(emitted)
    assert result.parsed_output is None and not result.files_modified and not result.file_changes
    assert ("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}) in runtime.calls


def test_codex_confined_never_continues_or_compacts(native, monkeypatch):
    backend, runtime, cwd = native
    session = _restricted(cwd)
    first = backend.create_session(session, turn=turn_control("first"))
    assert first.success, first.errors
    session.backend_session_id = first.backend_session_id
    session.model, session.effort = "gpt-6-luna", "low"
    after_first = list(runtime.calls)
    assert backend.resume_session(session, "again", turn=turn_control("resume")).error_class == (
        "policy_not_enforced"
    )
    assert backend.compact_session(session, turn=turn_control("compact")).error_class == (
        "access_unavailable"
    )
    # A new carrier has no memory or usable native ID. The ownership ledger still binds the key.
    replacement = CodexBackend()
    session.backend_session_id = ""
    monkeypatch.setattr(replacement, "_runtime", lambda: runtime)
    assert replacement.create_session(session, turn=turn_control("restart")).error_class == (
        "policy_not_enforced"
    )
    assert runtime.calls == after_first


def test_codex_previously_confined_key_refuses_dropped_level_after_restart(native, monkeypatch):
    backend, runtime, cwd = native
    session = _restricted(cwd)
    first = backend.create_session(session, turn=turn_control("first"))
    assert first.success
    calls = list(runtime.calls)
    session.access = None
    replacement = CodexBackend()
    monkeypatch.setattr(replacement, "_runtime", lambda: runtime)
    result = replacement.create_session(session, turn=turn_control("lost-access"))
    assert result.error_class == "policy_not_enforced"
    assert result.errors == ["codex_confined_access_changed"]
    assert runtime.calls == calls


@pytest.mark.parametrize("level", ["web", "read", "unknown"])
def test_codex_refuses_unsupported_access_at_driver(native, level):
    backend, runtime, cwd = native
    session = _restricted(cwd)
    session.access = level
    if level == "read":
        session.access_read_root = cwd
    assert backend.create_session(session, turn=turn_control("wrong-level")).error_class == (
        "policy_not_enforced" if level == "unknown" else "access_unavailable"
    )
    assert not runtime.calls


def test_codex_none_is_offered_by_default_only_on_linux(native, monkeypatch):
    from src.backends import codex_native

    backend, _, _ = native
    monkeypatch.setattr(codex_native.sys, "platform", "linux")
    assert backend.access_levels() == ("none",)
    monkeypatch.setattr(codex_native.sys, "platform", "darwin")
    assert backend.access_levels() == ()
    assert backend.access_levels(unproven=True) == ("none",)


@pytest.mark.parametrize(
    "reference",
    [
        "https://example.com/image.png",
        "/local/image.png",
        "file:///local/image.png",
        "file_123",
        "data:image/png;base64,%%%",
    ],
)
def test_codex_rejects_non_inline_image_before_rpc(native, reference):
    from src.backends.codex_app_server import ConfinedTurnOptions

    backend, runtime, cwd = native
    with pytest.raises(ValidationError, match="inline image"):
        backend.create_session(
            _restricted(cwd),
            turn=turn_control("image"),
            confined=ConfinedTurnOptions(inline_images=(reference,)),
        )
    assert not runtime.calls


@pytest.mark.parametrize("old_cli", ["reject", "ignore"])
def test_quota_on_older_codex_never_sends_prompt(native, monkeypatch, old_cli):
    backend, runtime, _ = native
    request = runtime.request

    def without_isolation(method, params, timeout=30, on_late=None):
        if method != "thread/start":
            return request(method, params, timeout, on_late)
        if old_cli == "reject" and params.get("isolatedDynamicTools"):
            raise CodexRPCError({"code": -32600, "message": "unknown isolatedDynamicTools"})
        response = request(method, params, timeout, on_late)
        response.pop("isolatedDynamicTools", None)
        return response

    monkeypatch.setattr(runtime, "request", without_isolation)
    result = backend.prewarm_quota("older-cli", "private prompt")
    assert result == {
        "ok": False,
        "uncertain": False,
        "quiet": True,
        "error": "policy_not_enforced",
    }
    assert all(method != "turn/start" for method, _ in runtime.calls)


def test_codex_worker_refuses_staged_reference_before_fetch(native):
    from src.worker.agent import _access_refusal

    backend, _, cwd = native
    payload = {
        "session": {
            "session_id": "restricted",
            "repo_path": cwd,
            "backend": "codex",
            "model": "gpt-6.2-sol",
            "access": "none",
        },
        "metadata": {"staged_files": [{"file_id": "file_ref", "filename": "private.png"}]},
    }
    assert (
        _access_refusal(
            {"backend": "codex"},
            payload,
            "create_session",
            {"codex": backend},
            object(),
            True,
        )
        == "access_unavailable: confined Codex accepts no file references"
    )


@pytest.mark.parametrize("rpc", ["thread/start", "mcpServerStatus/list"])
@pytest.mark.parametrize("busy", [False, True])
def test_confined_startup_transient_is_not_submitted(native, monkeypatch, rpc, busy):
    backend, runtime, cwd = native
    request = runtime.request
    reason = "codex_rpc_capacity_exceeded" if busy else f"codex_rpc_deadline_exceeded:{rpc}"

    def fail_startup(method, params, timeout=30, on_late=None):
        if method == rpc:
            if busy:
                raise CodexProtocolError(reason)
            raise CodexRPCTimeout(reason)
        return request(method, params, timeout, on_late)

    monkeypatch.setattr(runtime, "request", fail_startup)
    result = backend.create_session(_restricted(cwd), turn=turn_control("startup-transient"))
    assert not result.success and result.error_class == "managed_conflict"
    assert result.errors == [f"not_submitted: OwnershipConflictError: {reason}"]
    methods = [method for method, _ in runtime.calls]
    assert methods == (["thread/start", "thread/unsubscribe"] if rpc != "thread/start" else [])


@pytest.mark.parametrize("rpc", ["thread/start", "mcpServerStatus/list"])
def test_quota_startup_timeout_preserves_main_receipt(native, monkeypatch, rpc):
    backend, runtime, _ = native
    request = runtime.request

    def timeout_startup(method, params, timeout=30, on_late=None):
        if method == rpc:
            raise CodexRPCTimeout(f"codex_rpc_deadline_exceeded:{rpc}")
        return request(method, params, timeout, on_late)

    monkeypatch.setattr(runtime, "request", timeout_startup)
    assert backend.prewarm_quota("timeout", "private prompt") == {
        "ok": False,
        "uncertain": False,
        "quiet": True,
        "error": "managed_conflict",
    }


def test_confined_rejected_turn_retries_fresh_and_keeps_access_fence(native):
    backend, runtime, cwd = native
    session = _restricted(cwd)
    runtime.reject = "turn/start"
    failed = backend.create_session(session, turn=turn_control("attempt"))
    attempted = next(
        params["threadId"] for method, params in runtime.calls if method == "turn/start"
    )
    assert not failed.success and not failed.backend_session_id
    assert ("thread/unsubscribe", {"threadId": attempted}) in runtime.calls

    session.access = None
    ordinary = backend.create_session(session, turn=turn_control("lost-access"))
    assert ordinary.errors == ["codex_confined_access_changed"]
    session.access = "none"
    runtime.reject = ""
    retried = backend.create_session(session, turn=turn_control("attempt"))
    assert retried.success and retried.backend_session_id != attempted
    assert not any(method == "thread/resume" for method, _ in runtime.calls)
    refused = backend.create_session(session, turn=turn_control("already-ran"))
    assert refused.errors == ["codex_confined_thread_cannot_resume"]


@pytest.mark.parametrize("reply_lost", [True, False])
def test_confined_turn_start_ambiguity_keeps_binding(native, monkeypatch, reply_lost):
    backend, runtime, cwd = native
    request = runtime.request

    late_reply = []

    def lose_turn_reply(method, params, timeout=30, on_late=None):
        response = request(method, params, timeout, on_late)
        if method == "turn/start":
            if reply_lost:
                late_reply.append((on_late, {"result": response}))
                raise CodexRPCTimeout("codex_rpc_deadline_exceeded:turn/start", 7)
            raise CodexRPCError({"code": -32000, "message": "rejection after turn/started"})
        return response

    monkeypatch.setattr(runtime, "request", lose_turn_reply)
    session = _restricted(cwd)
    unknown = backend.create_session(session, turn=turn_control("uncertain"))
    assert unknown.error_class == "recovery_required"
    assert CodexOwnership().thread_for(session.session_id) == unknown.backend_session_id
    methods = list(runtime.calls)
    retried = backend.create_session(session, turn=turn_control("uncertain"))
    assert not retried.success and runtime.calls == methods
    for deliver, reply in late_reply:
        deliver(reply)
    assert backend._settle_hold(session.session_id)
    assert CodexOwnership().thread_for(session.session_id) == unknown.backend_session_id


def test_quota_does_not_write_permanent_confined_affinity(native):
    backend, _, cwd = native
    assert backend.prewarm_quota("no-marker", "Return only 0")["ok"]
    assert backend.create_session(_restricted(cwd), turn=turn_control("real-session")).success
    with CodexOwnership()._connect() as conn:
        rows = conn.execute("SELECT key FROM affinities WHERE key LIKE 'confined:%'").fetchall()
    assert rows == [("confined:restricted",)]
