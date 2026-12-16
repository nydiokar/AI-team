"""
Unit tests for OpenCodeServerBackend — HTTP transport behaviour, server
lifecycle, activity/telemetry emission, and the converged turn/compaction
entry points.

[A102 S1-OpenCode] The OpenCode CLI backend (``OpenCodeBackend``) was deleted
(R3), so its command-shape / stdout-parsing tests are gone. The server backend's
managed turn semantics (attribution, lost-ack reconcile, correlated reply,
expiry→recovery, late capture, cancel-only-ours, quiescence) are the safety net
in ``test_opencode_managed_turns.py``; this file covers the thin HTTP/lifecycle
seams. No real opencode binary is required; all transport is mocked.
"""

import json
import threading
from unittest.mock import patch

from src.backends.opencode import OpenCodeServerBackend
from src.core.interfaces import ExecutionResult
from src.core.telemetry import TelemetryContext
from src.core.turn_liveness import turn_control

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session(
    session_id: str = "gw-session-1",
    repo_path: str = "/repo",
    backend_session_id: str = "",
    last_user_message: str = "do the thing",
):
    from unittest.mock import MagicMock

    s = MagicMock()
    s.session_id = session_id
    s.repo_path = repo_path
    s.backend_session_id = backend_session_id
    s.last_user_message = last_user_message
    s.task_history = []
    return s


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------


def test_server_http_timeout_leaves_v2_admission_for_reconciliation():
    backend = OpenCodeServerBackend()
    key = backend._server_key("/repo")
    proc = object()
    backend._procs[key] = proc
    backend._base_urls[key] = "http://127.0.0.1:4096"
    with patch.object(backend, "_open_url", side_effect=TimeoutError) as request:
        response, err = backend._http(
            key, "POST", "/api/session/ses_1/prompt", {"text": "test"}, timeout=7
        )

    assert response == {} and "timed out" in err
    assert backend._procs[key] is proc
    assert request.call_count == 1
    assert request.call_args.args[0].get_method() == "POST"


# ---------------------------------------------------------------------------
# Natural turn / compaction entry points (converged, turn-driven)
# ---------------------------------------------------------------------------


def test_server_resume_transport_failure_preserves_backend_session_id(tmp_path):
    b = OpenCodeServerBackend()
    session = _make_session(
        repo_path=str(tmp_path),
        backend_session_id="ses_old",
        last_user_message="previous",
    )
    # The single turn body reported a non-success result; the native identity
    # must be preserved (never silently blanked).
    with patch.object(
        b,
        "_send_message",
        return_value=ExecutionResult(
            False,
            "",
            backend_session_id="ses_old",
            errors=["recovery"],
            error_class="recovery_required",
        ),
    ):
        result = b.resume_session(session, "continue", turn=turn_control("u-resume"))

    assert result.success is False
    assert session.backend_session_id == "ses_old"
    assert result.backend_session_id == "ses_old"


def test_server_resume_lost_native_session_is_server_unavailable_and_preserves_identity(tmp_path):
    backend = OpenCodeServerBackend()
    session = _make_session(repo_path=str(tmp_path), backend_session_id="ses_lost")
    # The server no longer knows the saved native id (lookup returns no id, not a
    # 404) ⇒ server_unavailable, and the id is NOT silently replaced.
    with (
        patch.object(backend, "_ensure_server", return_value=None),
        patch.object(backend, "_http", return_value=({}, None)),
    ):
        result = backend.resume_session(session, "continue", turn=turn_control("u-lost"))
    assert result.success is False
    assert result.error_class == "server_unavailable"
    assert session.backend_session_id == "ses_lost"
    assert result.backend_session_id == "ses_lost"


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------


def test_server_close_preserves_native_session_history():
    backend = OpenCodeServerBackend()
    session = _make_session(backend_session_id="ses_keep")
    with patch.object(backend, "_http") as http:
        backend.close(session)
    http.assert_not_called()


def test_server_startup_capacity_is_bounded(tmp_path):
    backend = OpenCodeServerBackend()
    backend._server_slots = threading.BoundedSemaphore(0)
    with (
        patch("src.core.test_guard.assert_live_calls_allowed", return_value=None),
        patch("src.backends.opencode.subprocess.Popen") as popen,
    ):
        error = backend._ensure_server(str(tmp_path), str(tmp_path))
    assert error and "capacity is full" in error
    popen.assert_not_called()


def test_v1_binary_never_launches_the_backend(tmp_path, monkeypatch):
    from subprocess import CompletedProcess

    monkeypatch.setenv("WORKER_STATE_DIR", str(tmp_path / "carrier"))
    monkeypatch.delenv("OPENCODE_V2_DATA_HOME", raising=False)
    backend = OpenCodeServerBackend()
    with (
        patch("src.core.test_guard.assert_live_calls_allowed", return_value=None),
        patch(
            "src.backends.opencode.subprocess.run",
            return_value=CompletedProcess(["opencode", "--version"], 0, stdout="1.18.32\n"),
        ),
        patch("src.backends.opencode.subprocess.Popen") as popen,
    ):
        error = backend._ensure_server(backend._server_key(str(tmp_path)), str(tmp_path))
    assert error and "required on the worker PATH" in error
    popen.assert_not_called()


# ---------------------------------------------------------------------------
# Activity / telemetry emission (structural, redacted)
# ---------------------------------------------------------------------------


def test_server_activity_emits_safe_tool_label_without_arguments(monkeypatch):
    backend = OpenCodeServerBackend()
    stop = threading.Event()
    ready = threading.Event()
    session_id = "ses_live"
    events = [
        {
            "type": "session.tool.input.started",
            "data": {"sessionID": session_id, "id": "call-1", "name": "bash"},
        },
        {
            "type": "session.tool.called",
            "data": {
                "sessionID": session_id,
                "id": "call-1",
                "input": {"command": "SECRET_COMMAND"},
            },
        },
    ]

    class _Stream:
        def __init__(self):
            self._lines = [b"data: " + json.dumps(event).encode() + b"\n" for event in events]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def readline(self, _limit):
            if self._lines:
                return self._lines.pop(0)
            stop.set()
            return b""

    emitted = []
    monkeypatch.setattr(backend, "_base_urls", {"/repo": "http://localhost"})
    monkeypatch.setattr(backend, "_open_url", lambda *_a, **_k: _Stream())
    monkeypatch.setattr(
        "src.core.observability.emit_event", lambda *a, **kw: emitted.append((a, kw))
    )
    context = TelemetryContext(
        turn_id="task-live",
        invocation_id="inv-live",
        node_id="worker",
        session_id="gateway-session",
    )
    turn = turn_control("u-activity")
    backend._read_activity_events("/repo", session_id, context, None, stop, ready, turn, {})
    assert emitted == [
        (
            ("task_activity",),
            {
                "session_id": "gateway-session",
                "task_id": "task-live",
                "turn_id": "task-live",
                "label": "Using Bash",
            },
        )
    ]
    assert "SECRET_COMMAND" not in str(emitted)


def test_server_tool_telemetry_is_structural_and_redacts_arguments():
    context = TelemetryContext.create(turn_id="turn-1", node_id="worker", session_id="session-1")

    class _Sink:
        def __init__(self):
            self.events = []

        def emit(self, event):
            self.events.append(event)

    sink = _Sink()
    progress = {}
    backend = OpenCodeServerBackend()
    backend._emit_tool_telemetry(context, sink, "bash", "call-1", "running", progress)
    backend._emit_tool_telemetry(context, sink, "bash", "call-1", "completed", progress)
    assert [event.event_name for event in sink.events] == [
        "tool.call.started",
        "tool.call.completed",
    ]
    assert all("command" not in str(event.attributes).lower() for event in sink.events)
    assert sink.events[1].attributes["duration_ms"] >= 0


def test_server_malformed_sse_is_reported_as_transport_error(monkeypatch):
    backend = OpenCodeServerBackend()
    ready = threading.Event()
    stop = threading.Event()

    class _Stream:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def readline(self, _limit):
            return b"data: {invalid-json}\n"

    reader_state = {}
    monkeypatch.setattr(backend, "_base_urls", {"/repo": "http://localhost"})
    monkeypatch.setattr(backend, "_open_url", lambda *_a, **_k: _Stream())
    backend._read_activity_events(
        "/repo", "ses_live", None, None, stop, ready, turn_control("u-mal"), reader_state
    )
    assert ready.is_set()
    assert "malformed" in reader_state["error"]
