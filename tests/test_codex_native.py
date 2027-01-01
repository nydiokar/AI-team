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

from src.backends.codex_app_server import CodexAppServerClient, CodexProtocolError, CodexRPCError
from src.backends.codex_native import CodexBackend, _ManagedCall
from src.core.interfaces import CodingBackend
from src.core.telemetry import TelemetryContext
from src.core.turn_liveness import turn_control


class Channel:
    def __init__(self, runtime):
        self.runtime = runtime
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

    def subscribe(self, thread_id):
        assert thread_id not in self.channels
        channel = Channel(self)
        self.channels[thread_id] = channel
        return channel

    def unsubscribe(self, thread_id):
        self.channels.pop(thread_id, None)

    def close(self):
        self.dead = True

    def emit(self, thread_id, method, **params):
        self.channels[thread_id].queue.put(
            {"method": method, "params": {"threadId": thread_id, **params}}
        )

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
        if method == "config/read":
            return {"config": {}}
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
                },
                "model": params["model"],
                "serviceTier": params["config"].get("service_tier"),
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
