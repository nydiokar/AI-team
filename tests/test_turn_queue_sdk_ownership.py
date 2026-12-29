"""A82 Stage 1 — SDK backend ownership RED acceptance tests (SDK01-04 + Stage 0 traces).

These drive the REAL `_SDKSession` reader/submit/dispatch machinery
(`src/backends/claude_driver.py`) with a fake `claude_agent_sdk` client that
emits real SDK message objects (`AssistantMessage`, `ResultMessage`, and the
background-task lifecycle messages `TaskNotificationMessage`/`TaskUpdatedMessage`
that ship in the installed SDK 0.2.110).

They encode A82 §15 Manager decision 1 and design §6:

  * A managed (protocol-1) turn whose session lock is occupied must return a
    typed ownership conflict WITHOUT calling `cancel_inflight()`. Current
    `_SDKSession.send` (claude_driver.py:~1109) unconditionally interrupts on
    lock conflict — so any test asserting "no interrupt on a managed conflict"
    fails on the current code.
  * A native background task finishing MUST NOT be handed back as the reply to
    the wrong explicit request (no autonomous result misattribution). The driver
    routes an unsolicited terminal `ResultMessage` to the proactive sink when
    `_pending` is empty; there is currently NO lifecycle-aware ownership so a
    held native task does not retain the session slot.
  * Quiescence: A "task-finished notification" alone, and an empty `_pending`
    deque alone, are each individually INSUFFICIENT to prove the session is
    idle (Stage 0 §3). A real quiescence oracle requires ALL of: `_pending`
    empty AND no non-terminal tracked background task AND the terminal
    `ResultMessage` of the last query observed. Current code exposes no such
    oracle — the tests assert its target contract and fail (assertion or
    AttributeError-red).

All assertions target contracts the current driver LACKS; they are meaningful
red against `main`.
"""

import asyncio
import threading
import time

import pytest

from src.backends.claude_driver import _SDKSession
from src.core.turn_liveness import turn_control

sdk = pytest.importorskip("claude_agent_sdk")
from claude_agent_sdk import (  # noqa: E402
    TERMINAL_TASK_STATUSES,
    AssistantMessage,
    ResultMessage,
    TaskNotificationMessage,
    TaskUpdatedMessage,
    TextBlock,
    UserMessage,
)


# --------------------------------------------------------------------------- #
# Real SDK message factories (mirror tests/test_sdk_driver_proactive.py)
# --------------------------------------------------------------------------- #
def _assistant(text: str, sid: str = "sid-1") -> AssistantMessage:
    return AssistantMessage(
        content=[TextBlock(text=text)],
        model="claude-test",
        parent_tool_use_id=None,
        error=None,
        usage=None,
        message_id="m",
        stop_reason=None,
        session_id=sid,
        uuid="u",
    )


def _result(text: str, sid: str = "sid-1", is_error: bool = False) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=1,
        session_id=sid,
        stop_reason=None,
        total_cost_usd=0.0,
        usage=None,
        result=text,
        structured_output=None,
        model_usage=None,
        permission_denials=[],
        deferred_tool_use=None,
        errors=None,
        api_error_status=None,
        uuid="u",
    )


@pytest.mark.parametrize(
    "cancel_requested,is_error,status,expected",
    [
        (False, True, None, "backend_error"),
        (True, True, None, "cancelled"),
        (True, False, None, ""),  # success won the finish/stop race
        (True, True, 429, "usage_limit"),  # retain a structured provider refusal
    ],
)
def test_terminal_classification_uses_exact_owner_cancel(
    cancel_requested, is_error, status, expected
):
    from types import SimpleNamespace

    from src.backends.claude_driver import _TurnAccumulator

    session = _SDKSession("ownership", "/tmp", None, {})
    session._turn_owner = SimpleNamespace(cancel_requested=cancel_requested)
    acc = _TurnAccumulator(backend_session_id="sid-1")
    message = _result("[ede_diagnostic] result_type=user", is_error=is_error)
    message.api_error_status = status
    outcome = session._outcome_from_result(acc, message)
    assert outcome.error_class == expected
    assert outcome.is_error is is_error


def _task_notification(
    task_id: str, status: str = "completed", sid: str = "sid-1"
) -> TaskNotificationMessage:
    """A background task reached a terminal status (completed/failed/stopped)."""
    return TaskNotificationMessage(
        subtype="task_notification",
        data={},
        task_id=task_id,
        status=status,
        output_file=f"/tmp/{task_id}.out",
        summary=f"task {task_id} {status}",
        uuid="tn",
        session_id=sid,
        tool_use_id=None,
        usage=None,
    )


def _task_updated(task_id: str, status: str, sid: str = "sid-1") -> TaskUpdatedMessage:
    """A background task changed status (pending/running/paused/... /terminal)."""
    return TaskUpdatedMessage(
        subtype="task_updated",
        data={},
        task_id=task_id,
        patch={"status": status},
        status=status,
        session_id=sid,
        uuid="tu",
    )


# --------------------------------------------------------------------------- #
# Fake SDK client + session boot (mirror the existing proactive harness, but
# also record whether interrupt() was ever called so we can assert NO interrupt)
# --------------------------------------------------------------------------- #
class _FakeClient:
    """Fake claude_agent_sdk client. Emulates `--replay-user-messages` as
    verified live (A82 §15 spike): when the CLI begins the turn for a prompt it
    echoes a `UserMessage` carrying the prompt's uuid — the caller's uuid for
    the AsyncIterable form, a CLI-minted one for the string form — before the
    reply frames. `defer_echo=True` models a prompt queued behind a turn that is
    already running: the test emits the echo itself (via `echo_for`)."""

    def __init__(self) -> None:
        self.q: asyncio.Queue = asyncio.Queue()
        self.replies: dict = {}
        self.queries_sent: list = []
        self.query_uuids: list = []
        self.priorities: list = []
        self.interrupts: int = 0
        self.echo = True
        self.defer_echo = False

    async def query(self, message, session_id: str = "default") -> None:
        import uuid as _uuid

        if isinstance(message, str):
            text, uid = message, str(_uuid.uuid4())
        else:
            text, uid = None, None
            async for m in message:
                text = m["message"]["content"]
                uid = m.get("uuid") or str(_uuid.uuid4())
                self.priorities.append(m.get("priority"))
        self.queries_sent.append(text)
        self.query_uuids.append(uid)
        if self.echo and not self.defer_echo:
            self.q.put_nowait(UserMessage(content=text, uuid=uid))
        for m in self.replies.get(text, []):
            self.q.put_nowait(m)

    def echo_for(self, index: int = -1) -> "UserMessage":
        return UserMessage(content=self.queries_sent[index], uuid=self.query_uuids[index])

    async def receive_messages(self):
        while True:
            yield await self.q.get()

    async def interrupt(self) -> None:
        self.interrupts += 1


def _start_fake_session(fake: _FakeClient) -> _SDKSession:
    sess = _SDKSession("key", "/tmp", None, {})
    sess._client = fake
    sess._replay_user_messages = True  # managed-capable session (echo correlation)

    def run() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        sess._loop = loop

        async def boot() -> None:
            sess._reader_task = asyncio.create_task(sess._reader_loop())
            sess._ready.set()
            while not sess._closed:
                await asyncio.sleep(0.02)
            sess._reader_task.cancel()
            # Await the reader so its `finally` fails any still-pending turn —
            # otherwise a thread blocked in send()/send_managed() never returns
            # and the interpreter hangs at exit (A87 round-2 P5 hang).
            try:
                await sess._reader_task
            except BaseException:  # noqa: BLE001
                pass
            pending = [
                task
                for task in asyncio.all_tasks()
                if task is not asyncio.current_task() and not task.done()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        loop.run_until_complete(boot())
        loop.close()

    t = threading.Thread(target=run, daemon=True)
    sess._thread = t
    t.start()
    assert sess._ready.wait(timeout=3), "fake session never became ready"
    return sess


def _emit_autonomous(sess: _SDKSession, fake: _FakeClient, *msgs) -> None:
    sess._loop.call_soon_threadsafe(lambda: [fake.q.put_nowait(m) for m in msgs])


class _ManagedSendMissing(Exception):
    """Retained for backward-compat with callers that reference the sentinel;
    the managed no-interrupt send is now the single ``_SDKSession.send``."""


def _managed_send(
    sess: _SDKSession, message: str, *, stall: float = 0.6, turn_uuid: str = "u-managed"
):
    """[A102] The ONE send, echo-correlated, no-interrupt. ``stall`` sets the
    no-progress window (replaces the old ``_managed_stall_sec`` monkeypatch)."""
    return sess.send(message, turn=turn_control(turn_uuid, stall_override=stall))


def _quiescence_oracle(sess: _SDKSession):
    for name in ("is_quiescent", "quiescent", "is_idle", "session_quiescent"):
        fn = getattr(sess, name, None)
        if callable(fn):
            return fn
    return None


# --------------------------------------------------------------------------- #
# SDK01 — managed turn: NO implicit interrupt on lock conflict
# --------------------------------------------------------------------------- #
def test_SDK01_managed_send_lock_conflict_does_not_interrupt():
    """A82 §15 dec.1 / design §6: an occupied lock on the MANAGED path returns a
    typed ownership conflict and MUST NOT call cancel_inflight().

    RED: no managed send path exists; the legacy send() interrupts on conflict
    (claude_driver.py:~1133). Asserts the target contract → red.
    """
    fake = _FakeClient()
    started = threading.Event()

    def _first():
        started.set()
        try:
            sess.send("hold the lock", turn=turn_control("u-hold", stall_override=5.0))
        except Exception:
            pass

    sess = _start_fake_session(fake)
    try:
        holder = threading.Thread(target=_first, daemon=True)
        holder.start()
        assert started.wait(timeout=2)
        time.sleep(0.2)  # let the first turn acquire the lock

        conflict = None
        try:
            _managed_send(sess, "second managed turn")
        except Exception as e:  # noqa: BLE001
            conflict = e

        assert conflict is not None, "managed send accepted a turn on a busy session"
        assert "conflict" in type(conflict).__name__.lower() or "ownership" in str(conflict).lower()
        assert fake.interrupts == 0, (
            "managed send called cancel_inflight/interrupt on lock conflict "
            "(forbidden by A82 decision 1)"
        )
    finally:
        sess.close()


# --------------------------------------------------------------------------- #
# SDK02 — no autonomous result misattribution
# --------------------------------------------------------------------------- #
def test_SDK02_background_result_not_served_as_explicit_reply():
    """An unsolicited background terminal result must NOT be returned as the
    reply to a later explicit prompt (design §6: background results cannot
    fulfil the wrong explicit request).

    RED by assertion: with a prompt pending, an unsolicited background result
    arriving first is popped off `_pending` and mis-served as that prompt's
    reply on current code.

    [A82 Stage 3 rework — fixture correction, recorded in packet §15] The
    explicit prompt is submitted through the MANAGED (protocol-1) send. Design §6
    correlation is a managed-path contract; the legacy protocol-0 `send` must stay
    byte-identical (§15 decision 1) and a bare `ResultMessage` there is
    indistinguishable from a legitimate result-only reply, which the legacy path
    MUST keep serving (see SDK05b — the Stage-3 attempt to gate the shared
    `_dispatch` deadlocked legacy bare replies and hit `cancel_inflight`). The
    assertion is unchanged and strengthened: the managed caller must also return
    promptly (no deadlock), never interrupt, and the output must not be lost.
    """
    fake = _FakeClient()
    fake.replies["explicit question"] = []  # its real reply arrives later
    # [Stage 3 rework 4] Real CLI ordering (A82 §15 spike): a turn already
    # running when the prompt is written finishes first; our prompt's echo only
    # appears when the CLI begins OUR turn.
    fake.defer_echo = True

    proactive: list = []
    sess = _start_fake_session(fake)
    sess._on_proactive = lambda key, outcome: proactive.append((key, outcome))

    def _ask():
        try:
            _ask.result = _managed_send(sess, "explicit question", stall=5.0)
        except Exception as e:  # noqa: BLE001
            _ask.result = e

    _ask.result = None
    try:
        asker = threading.Thread(target=_ask, daemon=True)
        asker.start()
        time.sleep(0.2)  # let the explicit prompt register as pending
        _emit_autonomous(sess, fake, _result("BACKGROUND JOB OUTPUT — not your answer"))
        time.sleep(0.3)

        assert getattr(_ask.result, "output", None) != "BACKGROUND JOB OUTPUT — not your answer", (
            "background result was misattributed as the explicit prompt's reply"
        )
        # Strengthened: the background output reaches the proactive sink, the
        # managed turn is still waiting (not failed), never interrupted …
        assert [o.output for _k, o in proactive] == ["BACKGROUND JOB OUTPUT — not your answer"]
        assert asker.is_alive() and len(sess._pending) == 1
        assert fake.interrupts == 0, "managed path interrupted the backend"
        # … and its OWN turn (echo, then reply) is served to it.
        _emit_autonomous(sess, fake, fake.echo_for(), _assistant("mine"), _result("MY ANSWER"))
        asker.join(timeout=2)
        assert not asker.is_alive()
        assert getattr(_ask.result, "output", None) == "MY ANSWER"
        assert sess.is_quiescent() is True
    finally:
        sess.close()


# --------------------------------------------------------------------------- #
# SDK03 — held native work retains ownership
# --------------------------------------------------------------------------- #
def test_SDK03_held_native_background_task_retains_ownership():
    """While a native background task is non-terminal, the session must report
    itself as NOT quiescent / still owned (design §6 driver reservation).

    RED: no ownership/quiescence oracle exists on _SDKSession.
    """
    fake = _FakeClient()
    fake.replies["kick off background"] = [
        _assistant("Launching a background task."),
        _result("Launched (running in background)."),
    ]
    sess = _start_fake_session(fake)
    try:
        r1 = sess.send("kick off background", turn=turn_control("u-bg"))
        assert r1.output == "Launched (running in background)."
        _emit_autonomous(sess, fake, _task_updated("bg-1", "running"))
        time.sleep(0.2)

        oracle = _quiescence_oracle(sess)
        assert oracle is not None, "no quiescence oracle on _SDKSession (contract missing)"
        assert oracle() is False, (
            "session reported quiescent while a background task is still running "
            "— held native work must retain ownership"
        )
        assert sess.busy_reason() == "background_jobs"
        _emit_autonomous(sess, fake, _assistant("Continuing on my own."))
        time.sleep(0.2)
        assert sess.busy_reason() == "agent_working"
    finally:
        sess.close()


# --------------------------------------------------------------------------- #
# SDK04 — quiescence oracle traces (Stage 0 §3): each signal alone insufficient
# --------------------------------------------------------------------------- #
def test_SDK04a_empty_pending_alone_is_not_quiescence():
    """Empty `_pending` deque alone does NOT prove quiescence (Stage 0 §3).

    After a turn completes `_pending` is empty, but a still-running background
    task means the session is NOT idle. RED: oracle missing.
    """
    fake = _FakeClient()
    fake.replies["start"] = [_assistant("ok"), _result("ok")]
    sess = _start_fake_session(fake)
    try:
        sess.send("start", turn=turn_control("u-start"))
        _emit_autonomous(sess, fake, _task_updated("bg-9", "running"))
        time.sleep(0.2)
        assert len(sess._pending) == 0  # empty _pending
        oracle = _quiescence_oracle(sess)
        assert oracle is not None, "no quiescence oracle on _SDKSession (contract missing)"
        assert oracle() is False, (
            "empty _pending was treated as quiescence while a background task runs"
        )
    finally:
        sess.close()


def test_SDK04b_task_finished_notification_alone_is_not_quiescence():
    """A single task-finished notification does NOT prove the ensuing model
    continuation ended (Stage 0 §3). Quiescence also needs the terminal
    ResultMessage of the last query observed. RED: oracle missing.
    """
    fake = _FakeClient()
    fake.replies["go"] = [_assistant("dispatching"), _result("dispatched")]
    sess = _start_fake_session(fake)
    try:
        sess.send("go", turn=turn_control("u-go"))
        notif = _task_notification("bg-terminal", status="completed")
        assert notif.status in TERMINAL_TASK_STATUSES
        # Task finished, THEN the agent autonomously continues (assistant text
        # only, NO terminal result yet).
        _emit_autonomous(sess, fake, notif, _assistant("Continuing after the task…"))
        time.sleep(0.2)
        oracle = _quiescence_oracle(sess)
        assert oracle is not None, "no quiescence oracle on _SDKSession (contract missing)"
        assert oracle() is False, (
            "a task-finished notification alone was treated as quiescence while "
            "a model continuation is still in flight"
        )
    finally:
        sess.close()


def test_SDK04c_quiescence_requires_all_three_signals():
    """Positive oracle contract: quiescent iff `_pending` empty AND no
    non-terminal tracked background task AND the last query's terminal
    ResultMessage observed (Stage 0 §3 conjunction). RED: oracle missing.
    """
    fake = _FakeClient()
    fake.replies["work"] = [_assistant("done"), _result("done")]
    sess = _start_fake_session(fake)
    try:
        sess.send("work", turn=turn_control("u-work"))
        _emit_autonomous(
            sess,
            fake,
            _task_updated("bg-x", "running"),
            _task_notification("bg-x", status="completed"),
        )
        time.sleep(0.3)
        oracle = _quiescence_oracle(sess)
        assert oracle is not None, "no quiescence oracle on _SDKSession (contract missing)"
        assert oracle() is True, (
            "oracle failed to recognise genuine quiescence when all three signals hold"
        )
        assert sess.busy_reason() == ""
    finally:
        sess.close()


# --------------------------------------------------------------------------- #
# [A82 Stage 3 rework] M5/M6 — bare-result routing: legacy unchanged, managed
# fail-closed; M4 — reservation on the SDK loop thread.
# --------------------------------------------------------------------------- #
def _init_frame():
    from claude_agent_sdk import SystemMessage

    return SystemMessage(subtype="init", data={})


def test_SDK06a_managed_correlated_reply_is_served():
    """MANAGED: a reply whose own response stream began (init / assistant frame)
    is served to the managed turn."""
    fake = _FakeClient()
    fake.replies["m1"] = [_init_frame(), _result("managed answer")]
    fake.replies["m2"] = [_assistant("working"), _result("second answer")]
    sess = _start_fake_session(fake)
    try:
        assert sess.send("m1", turn=turn_control("u-m1")).output == "managed answer"
        assert sess.send("m2", turn=turn_control("u-m2")).output == "second answer"
        assert fake.interrupts == 0
        assert sess.is_quiescent() is True
    finally:
        sess.close()


def test_SDK06b_managed_bare_result_closing_our_echoed_turn_is_served():
    """[Stage 3 rework 4] MANAGED echo correlation: a result-only reply that
    closes the turn begun by OUR echoed prompt IS our reply (served, no
    deadlock, no interrupt); a bare result arriving BEFORE our echo belongs to
    another turn and goes to the proactive sink while we keep waiting."""
    fake = _FakeClient()
    fake.replies["bare"] = [_result("bare managed")]
    proactive: list = []
    sess = _start_fake_session(fake)
    sess._on_proactive = lambda key, outcome: proactive.append(outcome)
    try:
        t0 = time.monotonic()
        assert sess.send("bare", turn=turn_control("u-bare")).output == "bare managed"
        assert time.monotonic() - t0 < 2
        assert proactive == [] and fake.interrupts == 0
        assert sess.is_quiescent() is True
    finally:
        sess.close()


def test_SDK06c_managed_deadline_raises_typed_recovery_without_interrupt():
    """MANAGED: deadline expiry never calls cancel_inflight (§15 dec.1); it
    raises RecoveryRequiredError and keeps the session held."""
    from src.control.turn_queue import RecoveryRequiredError

    fake = _FakeClient()
    fake.replies["never"] = []
    sess = _start_fake_session(fake)
    try:
        with pytest.raises(RecoveryRequiredError):
            sess.send("never", turn=turn_control("u-never", stall_override=0.3))
        assert fake.interrupts == 0
        assert sess.is_quiescent() is False
    finally:
        sess.close()


def test_SDK06d_working_turn_longer_than_the_stall_window_is_never_cut_off():
    """A managed turn whose CLI keeps streaming messages runs to its real result;
    only a turn with NO native message for the stall window goes to recovery."""
    fake = _FakeClient()
    fake.replies["long"] = []
    sess = _start_fake_session(fake)
    out: dict = {}

    def _send() -> None:
        try:
            out["r"] = sess.send("long", turn=turn_control("u-long", stall_override=0.6))
        except BaseException as e:  # noqa: BLE001
            out["exc"] = e

    th = threading.Thread(target=_send, daemon=True)
    try:
        th.start()
        for _ in range(9):  # 1.8 s = 3x the stall window, a message every 0.2 s
            time.sleep(0.2)
            sess._loop.call_soon_threadsafe(fake.q.put_nowait, _assistant("still working"))
        assert out == {}, f"a progressing turn was given up on: {out}"
        sess._loop.call_soon_threadsafe(fake.q.put_nowait, _result("done"))
        th.join(5)
        assert out["r"].output == "done" and fake.interrupts == 0
    finally:
        sess.close()


def test_SDK07_managed_quiescence_reserved_on_sdk_loop_thread():
    """M4: the managed quiescence check runs ON the SDK loop thread and the
    pending reservation is registered in the same loop step (no await between),
    so no reader frame can interleave (no caller-thread TOCTOU)."""
    fake = _FakeClient()
    fake.replies["r"] = [_assistant("a"), _result("ok")]
    sess = _start_fake_session(fake)
    seen: dict = {}
    real = sess.is_quiescent

    def _spy() -> bool:
        seen["thread"] = threading.get_ident()
        seen["loop_running_here"] = sess._loop.is_running() and (
            asyncio.get_running_loop() is sess._loop
        )
        seen["pending_before"] = len(sess._pending)
        return real()

    def _loop_ident() -> None:
        seen["loop_thread"] = threading.get_ident()

    try:
        sess._loop.call_soon_threadsafe(_loop_ident)
        time.sleep(0.1)
        sess.is_quiescent = _spy  # type: ignore[method-assign]
        assert sess.send("r", turn=turn_control("u-r1")).output == "ok"
        assert seen["thread"] == seen["loop_thread"] != threading.get_ident()
        assert seen["loop_running_here"] is True
        assert seen["pending_before"] == 0

        # Atomicity: a background task registered on the loop BEFORE the managed
        # reservation step makes the reservation fail closed (the check reads
        # loop-owned state, not a caller-thread snapshot).
        sess.is_quiescent = real  # type: ignore[method-assign]
        _emit_autonomous(sess, fake, _task_updated("bg-late", "running"))
        time.sleep(0.2)
        with pytest.raises(Exception) as ei:
            sess.send("r", turn=turn_control("u-r2"))
        assert "quiescent" in str(ei.value)
        assert fake.interrupts == 0
    finally:
        sess.close()


@pytest.mark.asyncio
async def test_native_session_status_tracks_autonomous_frames(monkeypatch):
    monkeypatch.setenv("CLAUDE_NATIVE_SESSION_STATUS", "1")
    session = _SDKSession("status", "/tmp", None, {})
    session._client = fake = _FakeClient()
    reader = asyncio.create_task(session._reader_loop())
    try:
        assert session.native_status().state == "unknown"
        fake.q.put_nowait(sdk.SystemMessage("session_state_changed", {"state": "running"}))
        await asyncio.sleep(0)
        assert session.native_status().state == "working"

        assistant = _assistant("")
        assistant.content = [sdk.ToolUseBlock(id="tool", name="Bash", input={})]
        fake.q.put_nowait(assistant)
        await asyncio.sleep(0)
        assert session.native_status().tool == "Bash"

        fake.q.put_nowait(sdk.SystemMessage("session_state_changed", {"state": "requires_action"}))
        await asyncio.sleep(0)
        assert session.native_status().state == "needs_input"

        fake.q.put_nowait(
            sdk.SystemMessage(
                "background_tasks_changed",
                {"tasks": [{"task_id": "job", "task_type": "local_bash"}]},
            )
        )
        fake.q.put_nowait(sdk.SystemMessage("session_state_changed", {"state": "idle"}))
        fake.q.put_nowait(_result("autonomous"))
        await asyncio.sleep(0)
        assert session.native_status().state == "idle"
        assert session.native_status().background_jobs == 1
        assert session.native_status().tool is None
        assert not session.is_quiescent()

        fake.q.put_nowait(sdk.SystemMessage("background_tasks_changed", {"tasks": []}))
        await asyncio.sleep(0)
        assert session.native_status().background_jobs == 0
        assert session.is_quiescent()
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
    assert session.native_status().state == "unknown"


def test_native_stop_is_fenced_to_current_autonomous_activity(monkeypatch):
    monkeypatch.setenv("CLAUDE_NATIVE_SESSION_STATUS", "1")
    fake = _FakeClient()
    session = _start_fake_session(fake)

    async def frames(*messages):
        for message in messages:
            fake.q.put_nowait(message)
        await asyncio.sleep(0)

    def send_frames(*messages):
        asyncio.run_coroutine_threadsafe(frames(*messages), session._loop).result(timeout=2)

    try:
        send_frames(_assistant("first autonomous turn"))
        first_id = session.native_status().activity_id
        assert first_id
        send_frames(_result("first done"), _assistant("second autonomous turn"))
        second_id = session.native_status().activity_id
        assert second_id and second_id != first_id
        assert not session.stop_autonomous(first_id)
        assert fake.interrupts == 0
        assert session.stop_autonomous(second_id)
        assert fake.interrupts == 1
        assert not session.stop_autonomous(second_id)
        assert fake.interrupts == 1
    finally:
        session.close()
        session._thread.join(timeout=3)


@pytest.mark.asyncio
async def test_next_input_joins_autonomous_turn_and_attributes_by_uuid(monkeypatch):
    monkeypatch.setenv("CLAUDE_NATIVE_SESSION_STATUS", "1")
    monkeypatch.setenv("CLAUDE_NATIVE_NEXT_INPUT", "1")
    session = _SDKSession("status", "/tmp", None, {})
    session._client = fake = _FakeClient()
    session._replay_user_messages = True
    fake.defer_echo = True
    delivered = []
    session._on_proactive = lambda _, outcome: delivered.append(outcome.output)
    reader = asyncio.create_task(session._reader_loop())
    try:
        # A previous result proved this native process reports received UUIDs.
        previous = _result("earlier reply")
        previous.user_message_uuids = ["previous"]
        fake.q.put_nowait(previous)
        fake.q.put_nowait(_task_updated("server", "running"))
        fake.q.put_nowait(sdk.SystemMessage("session_state_changed", {"state": "running"}))
        await asyncio.sleep(0)
        assert not session.is_quiescent()
        assert session.can_accept_input()

        request = asyncio.create_task(
            session._reserve_and_submit("next instruction", turn_control("own-request"))
        )
        await asyncio.sleep(0)
        assert fake.priorities == ["next"]
        assert not session.can_accept_input()

        unrelated = _result("unrelated autonomous reply")
        unrelated.user_message_uuids = []
        fake.q.put_nowait(unrelated)
        await asyncio.sleep(0)
        assert not request.done()

        absorbed = _result("reply to the new instruction")
        absorbed.user_message_uuids = ["task-notification", "own-request"]
        fake.q.put_nowait(
            sdk.SystemMessage(
                "command_lifecycle", {"command_uuid": "own-request", "state": "completed"}
            )
        )
        notice = _result("")
        notice.num_turns = 0
        fake.q.put_nowait(notice)
        await asyncio.sleep(0)
        assert not request.done()
        fake.q.put_nowait(absorbed)
        assert (await asyncio.wait_for(request, timeout=1)).output == "reply to the new instruction"
        assert not session.is_quiescent()
        assert session.can_accept_input()
        assert fake.interrupts == 0
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


@pytest.mark.asyncio
async def test_next_input_discarded_by_cli_has_a_visible_terminal_result(monkeypatch):
    monkeypatch.setenv("CLAUDE_NATIVE_SESSION_STATUS", "1")
    monkeypatch.setenv("CLAUDE_NATIVE_NEXT_INPUT", "1")
    session = _SDKSession("status", "/tmp", None, {})
    session._client = fake = _FakeClient()
    session._replay_user_messages = True
    fake.defer_echo = True
    reader = asyncio.create_task(session._reader_loop())
    try:
        previous = _result("earlier reply")
        previous.user_message_uuids = ["previous"]
        fake.q.put_nowait(previous)
        fake.q.put_nowait(sdk.SystemMessage("session_state_changed", {"state": "running"}))
        await asyncio.sleep(0)
        request = asyncio.create_task(
            session._reserve_and_submit("drop this instruction", turn_control("dropped-request"))
        )
        await asyncio.sleep(0)
        fake.q.put_nowait(
            sdk.SystemMessage(
                "command_lifecycle",
                {"command_uuid": "dropped-request", "state": "completed"},
            )
        )
        await asyncio.sleep(0)
        assert not request.done()
        fake.q.put_nowait(_result("autonomous turn ended"))
        result = await asyncio.wait_for(request, timeout=1)
        assert result.is_error
        assert result.error_class == "prompt_discarded"
        assert session.can_accept_input()
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


def test_discarded_cli_command_is_visible_to_the_continuous_reader():
    from claude_agent_sdk._internal.message_parser import parse_message

    from src.backends.claude_driver import _stream_prompt_disposition

    raw = {"type": "command_lifecycle", "command_uuid": "request", "state": "discarded"}
    message = parse_message(_stream_prompt_disposition(raw))
    assert isinstance(message, sdk.SystemMessage)
    assert message.subtype == "command_lifecycle"
    assert message.data["command_uuid"] == "request"
    assert _stream_prompt_disposition({**raw, "state": "completed"})["type"] == "system"
    assert _stream_prompt_disposition({**raw, "state": "queued"})["type"] == "command_lifecycle"


@pytest.mark.parametrize("disconnect", ["during_write", "after_pickup"])
@pytest.mark.asyncio
async def test_next_input_disconnect_holds_the_request_without_salvaging_autonomous_text(
    monkeypatch, disconnect
):
    from src.control.turn_queue import RecoveryRequiredError

    monkeypatch.setenv("CLAUDE_NATIVE_SESSION_STATUS", "1")
    monkeypatch.setenv("CLAUDE_NATIVE_NEXT_INPUT", "1")

    class DisconnectingClient(_FakeClient):
        async def query(self, message, session_id="default"):
            await super().query(message, session_id)
            if disconnect == "during_write":
                raise OSError("ambiguous CLI write")

    session = _SDKSession("status", "/tmp", None, {})
    session._client = fake = DisconnectingClient()
    session._replay_user_messages = True
    fake.defer_echo = True
    reader = asyncio.create_task(session._reader_loop())
    try:
        previous = _result("earlier reply")
        previous.user_message_uuids = ["previous"]
        fake.q.put_nowait(previous)
        fake.q.put_nowait(sdk.SystemMessage("session_state_changed", {"state": "running"}))
        fake.q.put_nowait(_assistant("unrelated autonomous text"))
        await asyncio.sleep(0)
        request = asyncio.create_task(
            session._reserve_and_submit("next instruction", turn_control("own-request"))
        )
        await asyncio.sleep(0)
        if disconnect == "after_pickup":
            picked_up = _assistant("working on request")
            picked_up.user_message_uuids = ["own-request"]
            fake.q.put_nowait(picked_up)
            await asyncio.sleep(0)
            reader.cancel()
        with pytest.raises(RecoveryRequiredError):
            await asyncio.wait_for(request, timeout=1)
        assert fake.queries_sent == ["next instruction"]
        assert fake.interrupts == 0
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


@pytest.mark.asyncio
async def test_next_input_idle_before_result_keeps_late_attribution(monkeypatch):
    from src.control.turn_queue import RecoveryRequiredError

    monkeypatch.setenv("CLAUDE_NATIVE_SESSION_STATUS", "1")
    monkeypatch.setenv("CLAUDE_NATIVE_NEXT_INPUT", "1")
    session = _SDKSession("status", "/tmp", None, {})
    session._client = fake = _FakeClient()
    session._replay_user_messages = True
    fake.defer_echo = True
    reader = asyncio.create_task(session._reader_loop())
    try:
        previous = _result("earlier reply")
        previous.user_message_uuids = ["previous"]
        fake.q.put_nowait(previous)
        fake.q.put_nowait(sdk.SystemMessage("session_state_changed", {"state": "running"}))
        await asyncio.sleep(0)
        request = asyncio.create_task(
            session._reserve_and_submit("next instruction", turn_control("own-request"))
        )
        await asyncio.sleep(0)
        fake.q.put_nowait(
            sdk.SystemMessage(
                "command_lifecycle", {"command_uuid": "own-request", "state": "completed"}
            )
        )
        fake.q.put_nowait(sdk.SystemMessage("session_state_changed", {"state": "idle"}))
        with pytest.raises(RecoveryRequiredError):
            await asyncio.wait_for(request, timeout=1)
        assert not session.can_accept_input()

        loop = asyncio.get_running_loop()
        late_seen = asyncio.Event()
        replies = []

        def proactive(_, outcome):
            replies.append(outcome)
            loop.call_soon_threadsafe(late_seen.set)

        session._on_proactive = proactive
        late = _result("late attributed reply")
        late.user_message_uuids = ["own-request"]
        fake.q.put_nowait(late)
        await asyncio.wait_for(late_seen.wait(), timeout=1)
        [reply] = replies
        assert reply.late_managed and reply.managed_turn_uuid == "own-request"
        assert reply.output == "late attributed reply"
        assert fake.queries_sent == ["next instruction"]
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader


@pytest.mark.parametrize("capture", ["delivered", "hook_blocked"])
@pytest.mark.asyncio
async def test_native_next_replays_real_cli_control_frames(monkeypatch, capture):
    import json
    from pathlib import Path

    from claude_agent_sdk._internal.message_parser import parse_message

    from src.backends.claude_driver import _stream_prompt_disposition

    monkeypatch.setenv("CLAUDE_NATIVE_SESSION_STATUS", "1")
    monkeypatch.setenv("CLAUDE_NATIVE_NEXT_INPUT", "1")
    path = Path(__file__).parent / "fixtures" / "claude_native_next" / f"{capture}.ndjson"
    session = _SDKSession("status", "/tmp", None, {})
    session._client = fake = _FakeClient()
    session._replay_user_messages = True
    fake.defer_echo = True
    reader = asyncio.create_task(session._reader_loop())
    request = None
    try:
        # The captures were reduced to attribution and activity fields. Add
        # irrelevant result fields supplied by the normal SDK message shape.
        for line in path.read_text().splitlines():
            raw = json.loads(line)
            if raw.get("command_uuid") == "next" and request is None:
                assert session.can_accept_input()
                request = asyncio.create_task(
                    session._reserve_and_submit("next instruction", turn_control("next"))
                )
                await asyncio.sleep(0)
            if raw["type"] == "result":
                raw.update(duration_ms=1, duration_api_ms=1, session_id="native", result="reply")
            message = parse_message(_stream_prompt_disposition(raw))
            if message is not None:
                fake.q.put_nowait(message)
                await asyncio.sleep(0)
        assert request is not None
        outcome = await asyncio.wait_for(request, timeout=1)
        assert fake.priorities == ["next"]
        assert outcome.error_class == ("prompt_discarded" if capture == "hook_blocked" else "")
        assert outcome.is_error == (capture == "hook_blocked")
    finally:
        reader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reader
