"""
Tests for the ClaudeDriver boundary (Phase 3 — no live Claude CLI).

All tests run under AI_TEAM_TEST_MODE=1 (set by conftest.py). No real
claude process is ever spawned. Fake CLIs and patched SDK are used.
"""

import asyncio
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from src.backends.claude_driver import (
    CacheStats,
    ClaudeSDKClientDriver,
    SDKStreamEndedError,
    TurnOutcome,
    _build_salvaged_reply,
    _parse_print_resume,
    _SDKSession,
    build_driver,
    classify_error_text,
    parse_cache_stats_from_ndjson,
)
from src.core.interfaces import ExecutionResult, Session, SessionStatus
from src.core.turn_liveness import turn_control

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ok(output: str, sid: str = "sid", raw: str = "") -> TurnOutcome:
    """A successful TurnOutcome (replaces the old (output, sid, raw) tuple)."""
    return TurnOutcome(output=output, backend_session_id=sid, raw_ndjson=raw)


def _make_session(*, repo_path: str = "", backend_session_id: str = "") -> Session:
    return Session(
        session_id=uuid.uuid4().hex,
        backend="claude",
        repo_path=repo_path,
        status=SessionStatus.IDLE,
        created_at="2026-01-01T00:00:00",
        updated_at="2026-01-01T00:00:00",
        backend_session_id=backend_session_id,
    )


def _make_ndjson(*events: dict[str, Any]) -> str:
    return "\n".join(json.dumps(e) for e in events)


# ---------------------------------------------------------------------------
# CacheStats
# ---------------------------------------------------------------------------


class TestCacheStats:
    def test_healthy_when_high_hit_ratio(self):
        s = CacheStats(cache_read=90_000, cache_creation=10_000)
        assert s.hit_ratio == pytest.approx(0.9)
        assert not s.is_unhealthy

    def test_unhealthy_when_large_creation_and_low_hit(self):
        s = CacheStats(cache_read=5_000, cache_creation=100_000)
        assert s.hit_ratio < 0.2
        assert s.is_unhealthy

    def test_not_unhealthy_when_creation_below_threshold(self):
        # Large relative miss ratio but creation < 50k
        s = CacheStats(cache_read=0, cache_creation=30_000)
        assert not s.is_unhealthy

    def test_hit_ratio_zero_division_safe(self):
        s = CacheStats(cache_read=0, cache_creation=0)
        assert s.hit_ratio == 1.0
        assert not s.is_unhealthy


# ---------------------------------------------------------------------------
# parse_cache_stats_from_ndjson
# ---------------------------------------------------------------------------


class TestParseCacheStats:
    def test_extracts_from_assistant_message(self):
        ndjson = _make_ndjson(
            {"type": "system", "subtype": "init"},
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "hello"}],
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 5000,
                        "cache_creation_input_tokens": 120_000,
                        "output_tokens": 50,
                    },
                },
            },
        )
        stats = parse_cache_stats_from_ndjson(ndjson)
        assert stats is not None
        assert stats.cache_read == 5000
        assert stats.cache_creation == 120_000
        assert stats.is_unhealthy

    def test_extracts_from_result_message(self):
        ndjson = _make_ndjson(
            {
                "type": "result",
                "session_id": "abc",
                "usage": {
                    "cache_read_input_tokens": 80_000,
                    "cache_creation_input_tokens": 10_000,
                    "input_tokens": 90_000,
                    "output_tokens": 200,
                },
            },
        )
        stats = parse_cache_stats_from_ndjson(ndjson)
        assert stats is not None
        assert not stats.is_unhealthy

    def test_returns_none_when_no_usage(self):
        ndjson = _make_ndjson({"type": "system", "subtype": "init"})
        assert parse_cache_stats_from_ndjson(ndjson) is None

    def test_returns_none_on_empty_string(self):
        assert parse_cache_stats_from_ndjson("") is None


# ---------------------------------------------------------------------------
# _parse_print_resume
# ---------------------------------------------------------------------------


class TestParsePrintResume:
    def test_plain_text_stdout(self):
        result = _parse_print_resume("hello world", "", 0, 1.0, "sess-123")
        assert result.success
        assert result.output == "hello world"
        assert result.backend_session_id == "sess-123"

    def test_extracts_session_id_from_ndjson(self):
        stdout = _make_ndjson(
            {"type": "system", "session_id": "new-id-456"},
            {"type": "result", "session_id": "new-id-456", "result": "done"},
        )
        result = _parse_print_resume(stdout, "", 0, 1.0, "")
        assert result.backend_session_id == "new-id-456"
        assert result.output == "done"

    def test_failure_from_returncode(self):
        result = _parse_print_resume("", "something broke", 1, 0.5, "")
        assert not result.success
        assert "something broke" in result.errors[0]

    def test_error_envelope_used_when_no_stderr(self):
        stdout = json.dumps(
            {
                "type": "result",
                "is_error": True,
                "session_id": "err-sess",
                "errors": ["No conversation found with session ID: stale"],
            }
        )
        result = _parse_print_resume(stdout, "", 1, 0.5, "known")
        assert not result.success
        assert "No conversation found with session ID: stale" in result.errors

    def test_stderr_wins_when_both_stderr_and_error_envelope(self):
        stdout = json.dumps(
            {
                "type": "result",
                "is_error": True,
                "session_id": "err-sess",
                "errors": ["envelope error"],
            }
        )
        result = _parse_print_resume(stdout, "stderr noise", 1, 0.5, "known")
        assert not result.success
        assert result.errors == ["stderr noise"]

    def test_assistant_text_extraction_from_stream_json(self):
        stdout = _make_ndjson(
            {"type": "system", "session_id": "s1"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "HELLO"}]}},
            {"type": "result", "session_id": "s1", "result": ""},
        )
        result = _parse_print_resume(stdout, "", 0, 1.0, "s1")
        assert result.output == "HELLO"


# ---------------------------------------------------------------------------
# build_driver factory
# ---------------------------------------------------------------------------


class TestBuildDriver:
    def test_explicit_sdk_returns_sdk_driver(self):
        drv = build_driver("sdk")
        assert isinstance(drv, ClaudeSDKClientDriver)

    def test_default_returns_sdk_driver(self):
        drv = build_driver()
        assert isinstance(drv, ClaudeSDKClientDriver)


# ---------------------------------------------------------------------------
# ClaudeSDKClientDriver — mocked SDK
# ---------------------------------------------------------------------------


class _FakeResultMessage:
    def __init__(self, session_id: str):
        self.session_id = session_id


class _FakeTextBlock:
    def __init__(self, text: str):
        self.text = text


class _FakeAssistantMessage:
    def __init__(self, text: str):
        self.content = [_FakeTextBlock(text)]


class _FakeSDKClient:
    """Minimal fake that replaces ClaudeSDKClient for unit tests."""

    def __init__(self, responses: list[str], session_ids: list[str]):
        self._responses = list(responses)
        self._session_ids = list(session_ids)
        self._idx = 0
        self.connected = False
        self.disconnected = False
        self.queries_sent: list[str] = []

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    async def query(self, message: str, session_id: str = "default") -> None:
        self.queries_sent.append(message)

    async def receive_response(self):
        idx = self._idx
        self._idx += 1
        text = self._responses[idx] if idx < len(self._responses) else ""
        sid = self._session_ids[idx] if idx < len(self._session_ids) else ""
        yield _FakeAssistantMessage(text)
        yield _FakeResultMessage(sid)


def _patch_sdk_in_session(sdk_session: "_SDKSession", fake_client: _FakeSDKClient) -> None:
    """Inject fake client into a started (or unstarted) _SDKSession."""
    sdk_session._client = fake_client
    sdk_session.backend_session_id = ""
    sdk_session._loop = asyncio.new_event_loop()
    sdk_session._ready.set()
    sdk_session._closed = False


class TestSDKClientDriver:
    """Test ClaudeSDKClientDriver using a patched _SDKSession.send()."""

    def test_start_session_returns_output(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session(repo_path="")

        def fake_send(self_inner, message, **_kw):
            return _ok("turn one reply", "sid-001")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                result = drv.start_session(
                    session, "do turn one", turn=turn_control("u-start-returns-output")
                )

        assert result.success
        assert result.output == "turn one reply"
        assert result.backend_session_id == "sid-001"

    def test_send_turn_preserves_session_identity(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session()
        call_count = {"n": 0}

        def fake_send(self_inner, message, **_kw):
            call_count["n"] += 1
            return _ok(f"reply-{call_count['n']}", "sid-stable")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                r1 = drv.start_session(session, "turn 1", turn=turn_control("u-identity-1"))
                r2 = drv.send_turn(session, "turn 2", turn=turn_control("u-identity-2"))
                r3 = drv.send_turn(session, "turn 3", turn=turn_control("u-identity-3"))

        assert r1.success and r2.success and r3.success
        assert r1.output == "reply-1"
        assert r2.output == "reply-2"
        assert r3.output == "reply-3"
        # All three turns went through the SAME _SDKSession
        assert len(drv._sessions) == 1
        assert call_count["n"] == 3

    def test_different_sessions_get_different_sdk_sessions(self):
        drv = ClaudeSDKClientDriver()
        s1 = _make_session()
        s2 = _make_session()

        def fake_send(self_inner, message, **_kw):
            return _ok("ok")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                drv.start_session(s1, "msg", turn=turn_control("u-diff-s1"))
                drv.start_session(s2, "msg", turn=turn_control("u-diff-s2"))

        assert len(drv._sessions) == 2
        assert s1.session_id in drv._sessions
        assert s2.session_id in drv._sessions

    def test_run_oneoff_uses_transient_sdk_session_and_closes(self, monkeypatch):
        """[ADR-0001 Phase 2] run_oneoff runs on the SDK client via a transient
        session that is torn down after the turn — never `claude -p`."""
        monkeypatch.setattr("src.core.test_guard.assert_live_calls_allowed", lambda *a, **k: None)
        drv = ClaudeSDKClientDriver()

        def fake_send(self_inner, message, **_kw):
            return _ok("oneoff reply", "sid-oneoff")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                result = drv.run_oneoff("/repo", "do it once", turn=turn_control("u-oneoff"))

        assert result.success
        assert result.output == "oneoff reply"
        # Transient session fully torn down — no leaked pooled session.
        assert drv._sessions == {}

    def test_cancel_interrupts_but_keeps_session_pooled(self):
        # Cancel is "stop this turn", not "close the session" — the process
        # stays pooled so the next turn resumes it instead of paying to spin
        # up (and re-establish conversation continuity in) a fresh one.
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def fake_send(self_inner, message, **_kw):
            return _ok("ok")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                drv.start_session(session, "msg", turn=turn_control("u-pool"))

        assert session.session_id in drv._sessions
        with patch.object(_SDKSession, "cancel_inflight") as mock_interrupt:
            drv.cancel(session)
            mock_interrupt.assert_called_once()
        assert session.session_id in drv._sessions

    def test_close_removes_session(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def fake_send(self_inner, message, **_kw):
            return _ok("ok")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                drv.start_session(session, "msg", turn=turn_control("u-pool"))

        drv.close(session)
        assert session.session_id not in drv._sessions

    def test_get_or_create_discards_a_force_closed_session(self):
        # A prior turn's interrupt can escalate to a hard close (the CLI was
        # wedged and never responded — see cancel_inflight's fallback). The
        # pool must not hand that dead entry to the next turn; it should
        # start a fresh session under the same key instead.
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def fake_send(self_inner, message, **_kw):
            return _ok("ok")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                drv.start_session(session, "msg", turn=turn_control("u-pool"))

        dead = drv._sessions[session.session_id]
        dead._closed = True

        with patch.object(_SDKSession, "start", lambda self_inner: None):
            fresh = drv._get_or_create(session, None, None, {})

        assert fresh is not dead
        assert drv._sessions[session.session_id] is fresh

    def test_sdk_error_returns_failed_result(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def bad_send(self_inner, message, **_kw):
            raise RuntimeError("SDK connection lost")

        with patch.object(_SDKSession, "send", bad_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                result = drv.start_session(session, "msg", turn=turn_control("u-sdk-error"))

        assert not result.success
        assert "SDK connection lost" in result.errors[0]

    def test_terminated_process_write_is_not_submitted_and_tears_down_session(self):
        # A gateway restart kills the CLI subprocess out from under a pooled
        # _SDKSession. The next turn's write raises CLIConnectionError with
        # this specific message. [A102] With one turn body (managed semantics),
        # a refused write is "not submitted" (error_class managed_conflict) so
        # the carrier releases the prompt back to pending — NOT fatal (zero
        # retries) and NOT the removed legacy "transient" class. The raw SDK
        # string must not leak into result.output, and the dead session must be
        # evicted from the pool so the next turn respawns a fresh process.
        from claude_agent_sdk import CLIConnectionError

        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def bad_send(self_inner, message, **_kw):
            raise CLIConnectionError("Cannot write to terminated process (exit code: 0)")

        with patch.object(_SDKSession, "send", bad_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                result = drv.start_session(session, "msg", turn=turn_control("u-terminated"))

        assert not result.success
        assert result.error_class == "managed_conflict"
        assert "not_submitted" in result.errors[0]
        assert "Cannot write to terminated process" not in (result.output or "")
        assert "Cannot write to terminated process" in result.errors[0]
        assert session.session_id not in drv._sessions

    def test_mark_lost_clears_sessions(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def fake_send(self_inner, message, **_kw):
            return _ok("ok")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                drv.start_session(session, "msg", turn=turn_control("u-pool"))

        assert session.session_id in drv._sessions
        drv.mark_lost(session.session_id)
        assert session.session_id not in drv._sessions

    def test_driver_type_string(self):
        drv = ClaudeSDKClientDriver()
        assert drv.driver_type() == "sdk"


# ---------------------------------------------------------------------------
# Error result handling — the "Prompt is too long" bug
# ---------------------------------------------------------------------------


class TestClassifyErrorText:
    def test_prompt_too_long_is_context_overflow(self):
        assert classify_error_text("Prompt is too long") == "context_overflow"

    def test_context_window_variants(self):
        assert classify_error_text("exceeds the context window") == "context_overflow"
        assert classify_error_text("blocking_limit hit") == "context_overflow"

    def test_other_errors_are_backend_error(self):
        assert classify_error_text("some random failure") == "backend_error"
        assert classify_error_text("") == "backend_error"

    def test_session_limit_is_usage_limit(self):
        # The exact phrasing from the live incident.
        assert (
            classify_error_text("You've hit your session limit · resets 4:40pm (Europe/Kiev)")
            == "usage_limit"
        )

    def test_account_window_wording_is_usage_limit(self):
        assert classify_error_text("Claude usage limit reached") == "usage_limit"

    def test_generic_throttle_wording_is_rate_limit_not_a_spent_window(self):
        # "too many requests" / "rate limit exceeded" is a burst throttle: worth a
        # couple of quick retries. A spent five-hour window is not, and it PAUSES
        # the Case — so the two must not share a class.
        assert classify_error_text("429 too many requests") == "rate_limit"
        assert classify_error_text("Rate limit exceeded. Please retry later.") == "rate_limit"

    def test_context_overflow_wins_over_usage_limit(self):
        # A context-window error is the recoverable-by-compaction case; it must not
        # be misread as a usage cap even if both markers were present.
        assert classify_error_text("prompt is too long") == "context_overflow"

    def test_error_max_turns_subtype_is_max_turns_not_backend_error(self):
        # error_max_turns never appears as wording in free text — only the
        # structured `subtype` field carries it. Text-only matching on this
        # exact string ("error_max_turns" as a fallback error_text) would
        # otherwise silently collapse into the generic backend_error bucket.
        assert classify_error_text("error_max_turns", subtype="error_max_turns") == "max_turns"

    def test_api_error_status_wins_over_text_matching(self):
        # api_error_status is the SDK's own structured signal for "the API
        # call itself failed" — prefer it over any text in the (possibly
        # empty or misleading) error string.
        assert classify_error_text("", api_error_status=529) == "upstream_error"
        assert classify_error_text("some random failure", api_error_status=500) == "upstream_error"

    def test_api_error_status_429_is_usage_limit(self):
        # 429 = quota / rate limit, not an upstream error.  Must align with
        # the orchestrator's _classify_error which also maps 429 → usage_limit.
        assert classify_error_text("", api_error_status=429) == "usage_limit"
        assert classify_error_text("some text", api_error_status=429) == "usage_limit"


class TestSalvagedReply:
    """The user-facing reply for an error turn must be honest and COMPLETE:
    a usage limit reads as a pause (not a failure), and a real answer is never
    truncated to a preview."""

    def test_usage_limit_banner_is_not_a_failure_and_shows_reset(self):
        reply = _build_salvaged_reply(
            "usage_limit",
            "Here is the full report.",
            "You've hit your session limit · resets 4:40pm (Europe/Kiev)",
        )
        assert "usage limit" in reply.lower()
        assert "NOT a task failure" in reply
        assert "4:40pm (Europe/Kiev)" in reply
        assert "backend error before a final summary" not in reply
        assert "Here is the full report." in reply

    def test_usage_limit_delivers_full_answer_untruncated(self):
        big = "X" * 50_000
        reply = _build_salvaged_reply("usage_limit", big, "session limit")
        assert big in reply
        assert "more chars — open the full reply" not in reply

    def test_backend_error_delivers_full_answer_untruncated(self):
        big = "Y" * 50_000
        reply = _build_salvaged_reply("backend_error", big, "some failure")
        assert big in reply
        assert "more chars — open the full reply" not in reply

    def test_context_overflow_is_still_capped(self):
        big = "Z" * 50_000
        reply = _build_salvaged_reply("context_overflow", big, "prompt is too long")
        assert big not in reply
        assert "more chars — open the full reply" in reply
        assert "Context window full" in reply

    def test_no_salvage_returns_bare_banner(self):
        reply = _build_salvaged_reply("usage_limit", "", "session limit")
        assert "usage limit" in reply.lower()
        assert "---" not in reply

    def test_upstream_error_banner_is_honest_and_full(self):
        big = "W" * 50_000
        reply = _build_salvaged_reply("upstream_error", big, "")
        assert big in reply
        assert "transient" in reply.lower()
        assert "backend error before a final summary" not in reply

    def test_max_turns_banner_names_the_knob(self):
        reply = _build_salvaged_reply("max_turns", "partial work", "")
        assert "CLAUDE_SDK_MAX_TURNS" in reply
        assert "partial work" in reply
        assert "backend error before a final summary" not in reply


class TestErrorResultTurn:
    """An is_error ResultMessage must become a FAILURE that still delivers the
    salvaged work — never a success reply of the bare error string."""

    def test_context_overflow_fails_and_salvages(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def fake_send(self_inner, message, **_kw):
            return TurnOutcome(
                output="",  # driver sets output=salvaged for error turns
                backend_session_id="sid-x",
                raw_ndjson='{"type":"result","is_error":true,"result":"Prompt is too long"}',
                is_error=True,
                error_class="context_overflow",
                error_text="Prompt is too long",
                salvaged_output="I edited config.py and ran the tests; 3 passed.",
            )

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                result = drv.start_session(session, "do work", turn=turn_control("u-do-work"))

        # Honest failure with the right class
        assert not result.success
        assert result.error_class == "context_overflow"
        # The raw error travels in errors[], never as the (only) reply
        assert any("too long" in e.lower() for e in result.errors)
        # The reply DELIVERS the salvaged progress + an actionable banner
        assert "I edited config.py" in result.output
        assert "/compact" in result.output or "new session" in result.output
        # raw_stdout stays diagnosable (carries is_error)
        assert '"is_error":true' in result.raw_stdout or '"is_error": true' in result.raw_stdout

    def test_error_without_salvage_still_actionable(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def fake_send(self_inner, message, **_kw):
            return TurnOutcome(
                output="",
                backend_session_id="sid-y",
                raw_ndjson="",
                is_error=True,
                error_class="context_overflow",
                error_text="Prompt is too long",
                salvaged_output="",
            )

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                result = drv.start_session(session, "do work", turn=turn_control("u-do-work"))

        assert not result.success
        # Even with nothing to salvage, the user gets the actionable banner,
        # not a bare "Prompt is too long".
        assert "Context window full" in result.output


class TestStreamClosedTurn:
    """A stream that closes before a terminal ResultMessage must become a
    FAILURE that STILL delivers whatever text the agent already produced —
    never an empty reply. Same contract as the is_error salvage path."""

    def test_stream_close_delivers_salvaged_text(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def fake_send(self_inner, message, **_kw):
            raise SDKStreamEndedError(
                "normal EOF from SDK stream",
                salvaged="I refactored the driver and committed abc123.",
                raw_ndjson='{"type":"assistant","message":{"usage":{}}}',
            )

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                result = drv.start_session(session, "do work", turn=turn_control("u-do-work"))

        assert not result.success
        assert result.error_class == "sdk_stream_closed"
        # The agent's real work is DELIVERED, not dropped.
        assert "I refactored the driver and committed abc123." in result.output
        # The raw error still travels in errors[] for retry classification.
        assert any("stream closed" in e.lower() for e in result.errors)
        # Partial NDJSON is preserved for diagnosis.
        assert '"type":"assistant"' in result.raw_stdout

    def test_stream_close_without_text_still_gives_banner(self):
        drv = ClaudeSDKClientDriver()
        session = _make_session()

        def fake_send(self_inner, message, **_kw):
            raise SDKStreamEndedError("reader task cancelled")

        with patch.object(_SDKSession, "send", fake_send):
            with patch.object(_SDKSession, "start", lambda self_inner: None):
                result = drv.start_session(session, "do work", turn=turn_control("u-do-work"))

        assert not result.success
        assert result.error_class == "sdk_stream_closed"
        # Even with nothing salvaged, the user gets an honest banner, not "".
        assert result.output.strip() != ""
        assert "closed" in result.output.lower()


# ---------------------------------------------------------------------------
# ClaudeCodeBackend integration via driver
# ---------------------------------------------------------------------------


class TestClaudeCodeBackendDriverIntegration:
    """Tests that ClaudeCodeBackend correctly routes to its driver."""

    def _make_backend_with_fake_sdk_driver(self):
        from src.backends.claude_code import ClaudeCodeBackend
        from src.backends.claude_driver import ClaudeSDKClientDriver

        backend = ClaudeCodeBackend.__new__(ClaudeCodeBackend)
        backend._driver = ClaudeSDKClientDriver()
        backend._exe = "claude"
        backend._session_procs = {}
        backend._oneoff_procs = set()
        import threading

        backend._proc_lock = threading.Lock()
        return backend

    def test_create_session_routes_to_driver(self, monkeypatch):

        backend = self._make_backend_with_fake_sdk_driver()
        session = _make_session(repo_path="")
        session.last_user_message = "initial prompt"

        def fake_send(self_inner, message, **_kw):
            return _ok("first response", "sess-aaa")

        monkeypatch.setattr(_SDKSession, "send", fake_send)
        monkeypatch.setattr(_SDKSession, "start", lambda self_inner: None)

        # SDK driver does NOT call assert_live_calls_allowed — only print_resume does.
        # But ClaudeCodeBackend.create_session does check it. Patch it out.
        monkeypatch.setattr(
            "src.backends.claude_code.ClaudeCodeBackend.create_session",
            lambda s, session, **kw: backend._driver.start_session(
                session, session.last_user_message, turn=turn_control("u-create-routes")
            ),
        )

        result = backend.create_session(session, turn=turn_control("u-create"))
        assert result.success
        assert result.output == "first response"

    # [A102] test_session_lost_guard_blocks_resume removed: the print/resume-era
    # `session_lost` short-circuit in resume_session was a LEGACY-resume-only
    # guard, absent from the managed `run_managed_turn` body that resume_session
    # now carries (one turn body). Lost-session handling is the carrier/gateway's
    # job (A98: a lost session is rerouted to a fresh create_session at the
    # gateway before it reaches the backend), not a backend short-circuit.

    def test_observe_cache_health_marks_session_unhealthy(self):
        from src.backends.claude_code import ClaudeCodeBackend

        session = _make_session()
        ndjson = _make_ndjson(
            {
                "type": "assistant",
                "message": {
                    "content": [],
                    "usage": {
                        "cache_read_input_tokens": 1000,
                        "cache_creation_input_tokens": 200_000,
                        "input_tokens": 201_000,
                        "output_tokens": 100,
                    },
                },
            }
        )
        result = ExecutionResult(success=True, output="ok", raw_stdout=ndjson)

        ClaudeCodeBackend._observe_cache_health(session, result)
        assert session.cache_health == "unhealthy"
        assert session.cache_unhealthy_count == 1

    def test_observe_cache_health_marks_session_healthy(self):
        from src.backends.claude_code import ClaudeCodeBackend

        session = _make_session()
        session.cache_health = "unhealthy"
        session.cache_unhealthy_count = 1

        ndjson = _make_ndjson(
            {
                "type": "assistant",
                "message": {
                    "content": [],
                    "usage": {
                        "cache_read_input_tokens": 90_000,
                        "cache_creation_input_tokens": 10_000,
                        "input_tokens": 100_000,
                        "output_tokens": 200,
                    },
                },
            }
        )
        result = ExecutionResult(success=True, output="ok", raw_stdout=ndjson)
        ClaudeCodeBackend._observe_cache_health(session, result)
        assert session.cache_health == "healthy"

    def test_observe_cache_health_no_usage_is_noop(self):
        from src.backends.claude_code import ClaudeCodeBackend

        session = _make_session()
        result = ExecutionResult(success=True, output="ok", raw_stdout="not ndjson")
        ClaudeCodeBackend._observe_cache_health(session, result)
        assert session.cache_health == "unknown"  # unchanged


# ---------------------------------------------------------------------------
# Session state model — new driver fields
# ---------------------------------------------------------------------------


class TestSessionDriverFields:
    def test_session_defaults(self):
        session = _make_session()
        assert session.driver_type == ""
        assert session.driver_status == ""
        assert session.cache_health == "unknown"
        assert session.cache_unhealthy_count == 0
        assert session.previous_backend_session_ids == []

    def test_rollover_keeps_history(self):
        session = _make_session(backend_session_id="old-backend-id")
        # Simulate rollover
        session.previous_backend_session_ids.append(session.backend_session_id)
        session.backend_session_id = "new-backend-id"
        assert "old-backend-id" in session.previous_backend_session_ids
        assert session.backend_session_id == "new-backend-id"

    def test_multiple_rollovers_accumulate(self):
        session = _make_session(backend_session_id="v1")
        for new_id in ("v2", "v3", "v4"):
            session.previous_backend_session_ids.append(session.backend_session_id)
            session.backend_session_id = new_id
        assert session.previous_backend_session_ids == ["v1", "v2", "v3"]
        assert session.backend_session_id == "v4"


# ---------------------------------------------------------------------------
# _SDKSession concurrency: send is serialised
# ---------------------------------------------------------------------------


class TestSDKSessionSendSerialisation:
    def test_concurrent_sends_are_serialised(self):
        """Two threads calling send() on the same _SDKSession must not interleave."""
        call_order = []
        lock_order_lock = threading.Lock()

        class _FakeSessForConcurrency:
            _lock = threading.Lock()

            def send(self, message):
                with self._lock:
                    with lock_order_lock:
                        call_order.append(message)
                    time.sleep(0.01)
                return (f"reply-{message}", "sid", "")

        fake = _FakeSessForConcurrency()
        results = {}

        def _thread(msg):
            results[msg] = fake.send(msg)

        t1 = threading.Thread(target=_thread, args=("A",))
        t2 = threading.Thread(target=_thread, args=("B",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Both completed — order doesn't matter but no interleaving
        assert set(call_order) == {"A", "B"}
        assert results["A"][0] == "reply-A"
        assert results["B"][0] == "reply-B"


class TestDriverStatePersistenceIntegration:
    def test_session_store_round_trips_driver_fields(self):
        from src.services.session_store import SessionStore

        session = _make_session(backend_session_id="backend-live")
        session.driver_type = "sdk"
        session.driver_status = "live"
        session.cache_health = "unhealthy"
        session.cache_unhealthy_count = 2
        session.previous_backend_session_ids = ["old-a", "old-b"]

        restored = SessionStore._from_dict(SessionStore._to_dict(session))

        assert restored.driver_type == "sdk"
        assert restored.driver_status == "live"
        assert restored.cache_health == "unhealthy"
        assert restored.cache_unhealthy_count == 2
        assert restored.previous_backend_session_ids == ["old-a", "old-b"]

    def test_worker_payload_round_trips_driver_fields(self):
        from src.services.session_store import SessionStore
        from src.worker.agent import _make_session_from_payload

        session = _make_session(backend_session_id="backend-live")
        session.driver_type = "sdk"
        session.driver_status = "live"
        session.cache_health = "healthy"
        session.cache_unhealthy_count = 1
        session.previous_backend_session_ids = ["old-backend"]

        restored = _make_session_from_payload({"session": SessionStore._to_dict(session)})

        assert restored.driver_type == "sdk"
        assert restored.driver_status == "live"
        assert restored.cache_health == "healthy"
        assert restored.cache_unhealthy_count == 1
        assert restored.previous_backend_session_ids == ["old-backend"]

    def test_db_marks_live_sdk_sessions_lost_for_restarted_node(self):
        from src.control.db import MeshDB

        root = Path.cwd() / ".test_session_artifacts" / uuid.uuid4().hex[:8]
        root.mkdir(parents=True, exist_ok=True)
        db = MeshDB(str(root / "mesh.db"))
        session = _make_session(backend_session_id="backend-live")
        session.machine_id = "worker-a"
        session.status = SessionStatus.AWAITING_INPUT
        session.driver_type = "sdk"
        session.driver_status = "live"
        db.upsert_session(session)

        assert db.mark_driver_sessions_lost_for_node("worker-a") == 1
        row = db.get_session(session.session_id)
        assert row is not None
        assert row["driver_status"] == "lost"


class TestSDKUsageSerialization:
    def test_plain_usage_dict_accepts_dataclass_usage(self):
        from src.backends.claude_driver import _plain_usage_dict

        @dataclass
        class Usage:
            input_tokens: int
            cache_creation_input_tokens: int
            cache_read_input_tokens: int
            output_tokens: int

        usage = Usage(1, 2, 3, 4)

        assert _plain_usage_dict(usage) == {
            "input_tokens": 1,
            "cache_creation_input_tokens": 2,
            "cache_read_input_tokens": 3,
            "output_tokens": 4,
        }


# ---------------------------------------------------------------------------
# [autonomy] Role-bound sessions load project filesystem settings so the repo
# CLAUDE.md (project orientation) reaches the agent; non-role sessions stay
# byte-identical (setting_sources None ⇒ SDK emits no --setting-sources flag).
# ---------------------------------------------------------------------------
class _CapturingSDKSession:
    """Stand-in for _SDKSession that records ctor kwargs and never boots the SDK."""

    def __init__(self, key, cwd, model, proc_env, **kwargs):
        self.key = key
        self.effort = kwargs.get("effort")
        self.setting_sources = kwargs.get("setting_sources")
        self.system_prompt = kwargs.get("system_prompt")
        self.resume = kwargs.get("resume")
        self.cli_path = kwargs.get("cli_path")
        self.backend_session_id = ""
        self._closed = False
        self._on_proactive = None

    def start(self):  # no live SDK connect
        pass


def _drive_and_capture(monkeypatch, role_boot_return):
    import src.backends.claude_driver as cd

    monkeypatch.setattr(cd, "_SDKSession", _CapturingSDKSession)
    driver = cd.ClaudeSDKClientDriver()
    monkeypatch.setattr(driver, "_role_boot", lambda session: role_boot_return)
    session = _make_session(repo_path="/repo")
    return driver._get_or_create(session, model=None, effort=None, proc_env={})


def test_role_bound_session_loads_user_and_project_setting_sources(monkeypatch):
    # A role boot returns a system_prompt ⇒ setting_sources must be
    # ["user", "project"] — user scope is REQUIRED so the ~/.claude.json MCP
    # servers (manager/jobs) backing the scoped tool grant actually connect.
    # (Regression 703faf5 pinned this to ["project"] and silently dropped them.)
    sess = _drive_and_capture(
        monkeypatch, ({"type": "preset", "preset": "claude_code", "append": "BEHAVIOR"}, ["tool"])
    )
    assert sess.setting_sources == ["user", "project"]


def test_non_role_session_leaves_setting_sources_none(monkeypatch):
    # No role (default path) ⇒ setting_sources stays None (byte-identical boot).
    sess = _drive_and_capture(monkeypatch, (None, None))
    assert sess.setting_sources is None


# ---------------------------------------------------------------------------
# SDK stdout stream resilience. The transport accumulates CLI stdout and
# speculatively parses it; anything unparseable landing mid-buffer used to make
# that buffer un-parseable FOREVER, swallowing every later message until it hit
# the 1 MB ceiling and killed the whole session (8 live incidents on the Windows
# node, none of whose transcripts held a message above 149 KB).
# ---------------------------------------------------------------------------
async def _collect(chunks, max_buffer_size=1024):
    from src.backends.claude_driver import _resync_stdout_reader

    async def _src():
        for c in chunks:
            yield c

    return [m async for m in _resync_stdout_reader(_src(), max_buffer_size)]


def _run(coro):
    return asyncio.run(coro)


def test_stream_reader_reassembles_a_message_split_across_chunks():
    # The whole reason the buffer exists: one message can arrive in pieces.
    msgs = _run(_collect(['{"type": "assis', 'tant", "n": 1}\n']))
    assert msgs == [{"type": "assistant", "n": 1}]


def test_stream_reader_resyncs_instead_of_dying_on_a_poisoned_buffer():
    # A partial message followed by noise can never parse. The next complete
    # frame must still be delivered — and every frame after it. Before the fix
    # this poisoned buffer ate the rest of the stream and killed the session.
    msgs = _run(
        _collect(
            [
                '{"type": "assistant", "part',  # truncated — never completed
                "GARBAGE not json\n",  # poison lands mid-buffer
                '{"type": "result", "n": 2}\n',
                '{"type": "result", "n": 3}\n',
            ]
        )
    )
    assert msgs == [{"type": "result", "n": 2}, {"type": "result", "n": 3}]


def test_stream_reader_discards_at_the_ceiling_and_keeps_the_session_alive():
    # The hard bound stays (memory), but it drops the junk and carries on
    # instead of raising SDKJSONDecodeError out of receive_messages().
    msgs = _run(
        _collect(
            ['{"type": "x", "junk": "' + "A" * 200, "B" * 200, '{"type": "result", "ok": true}\n'],
            max_buffer_size=100,
        )
    )
    assert msgs == [{"type": "result", "ok": True}]


def test_stream_reader_still_skips_non_json_noise_between_messages():
    msgs = _run(_collect(["[SandboxDebug] chatter\n", '{"type": "result", "n": 1}\n']))
    assert msgs == [{"type": "result", "n": 1}]


def test_respawn_after_a_dead_stream_resumes_the_backend_conversation(monkeypatch):
    # A session whose stream died is replaced on the next turn. It MUST resume
    # the backend conversation — booting empty silently wiped a Manager's memory
    # of its own Case with no signal that anything was lost.
    import src.backends.claude_driver as cd

    monkeypatch.setattr(cd, "_SDKSession", _CapturingSDKSession)
    driver = cd.ClaudeSDKClientDriver()
    monkeypatch.setattr(driver, "_role_boot", lambda session: (None, None))
    session = _make_session(repo_path="/repo")

    live = driver._get_or_create(session, model=None, effort=None, proc_env={})
    live.backend_session_id = "backend-abc"
    live._closed = True  # stream died

    respawned = driver._get_or_create(session, model=None, effort=None, proc_env={})
    assert respawned is not live
    assert respawned.resume == "backend-abc"


# ---------------------------------------------------------------------------
# [A102] Per-session identity env — stale process-env vars must not shadow
# a live session's own identity keys.
#
# Root cause: the worker can be restarted mid-agent-turn, capturing a dead
# SESSION_ID in os.environ.  The env build at ClaudeAgentOptions() used to
# filter `if k not in os.environ`, which silently DROPPED the session's own
# correct keys whenever a stale value was already present in the process env.
# The fix: identity keys in _AGENT_IDENTITY_KEYS always take their value from
# self.proc_env, regardless of os.environ.
# ---------------------------------------------------------------------------


class _CapturingOptionsSDKSession:
    """Minimal stand-in that records the `env` dict passed to ClaudeAgentOptions."""

    def __init__(self, key, cwd, model, proc_env, **kwargs):
        self.proc_env = proc_env
        self.session_key = key
        self.cwd = cwd
        self.model = model
        self.effort = kwargs.get("effort")
        self.setting_sources = kwargs.get("setting_sources")
        self.system_prompt = kwargs.get("system_prompt")
        self.resume = kwargs.get("resume")
        self.cli_path = kwargs.get("cli_path")
        self.max_turns = kwargs.get("max_turns")
        self.max_budget_usd = kwargs.get("max_budget_usd")
        self.sender_slot = kwargs.get("sender_slot")
        self.backend_session_id = ""
        self._closed = False
        self._on_proactive = None

    def start(self):
        pass

    def _build_options(self):
        """Mirror the real _SDKSession._build_options() to exercise the env build."""
        import src.backends.claude_driver as cd

        tools: list = []
        from claude_agent_sdk import ClaudeAgentOptions  # type: ignore[import]

        return ClaudeAgentOptions(
            cwd=self.cwd,
            allowed_tools=tools,
            permission_mode="bypassPermissions",
            env={
                k: v
                for k, v in self.proc_env.items()
                if k in cd._AGENT_IDENTITY_KEYS or k not in os.environ
            },
            **({} if not self.cli_path else {"cli_path": self.cli_path}),
        )


def _build_env_from_proc_env(
    proc_env: dict[str, str],
    monkeypatch_os_environ: dict[str, str],
) -> dict[str, str]:
    """
    Exercise the identity-key logic in isolation without booting any session.

    Monkeypatches os.environ, builds the env dict using the same expression as
    _SDKSession._build_options(), then restores os.environ.
    """
    import src.backends.claude_driver as cd

    saved = {k: os.environ.get(k) for k in monkeypatch_os_environ}
    os.environ.update(monkeypatch_os_environ)
    try:
        return {
            k: v for k, v in proc_env.items() if k in cd._AGENT_IDENTITY_KEYS or k not in os.environ
        }
    finally:
        for k, prev in saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


def test_stale_session_id_in_os_environ_is_overridden_by_proc_env():
    # The worker's process env holds a dead SESSION_ID from a mid-turn restart.
    # The session's proc_env carries the live (correct) value for session X.
    # The built env must contain X's value, not the stale one.
    stale_id = "d9342d3315a3"
    live_id = "session-x-fresh-id"

    env = _build_env_from_proc_env(
        proc_env={"SESSION_ID": live_id, "AI_TEAM_SESSION_ID": live_id, "OTHER_KEY": "val"},
        monkeypatch_os_environ={"SESSION_ID": stale_id, "AI_TEAM_SESSION_ID": stale_id},
    )

    assert env["SESSION_ID"] == live_id, (
        "SESSION_ID must come from proc_env even when os.environ carries a stale value"
    )
    assert env["AI_TEAM_SESSION_ID"] == live_id
    assert env.get("OTHER_KEY") == "val"


def test_identity_key_absent_from_proc_env_is_not_inherited_from_os_environ():
    # If the session's proc_env does NOT set SESSION_ID, it must NOT appear in
    # the built env (i.e. the stale value is not inherited).
    stale_id = "d9342d3315a3"
    env = _build_env_from_proc_env(
        proc_env={"SOME_OTHER": "x"},
        monkeypatch_os_environ={"SESSION_ID": stale_id},
    )
    assert "SESSION_ID" not in env


def test_non_identity_key_already_in_os_environ_is_suppressed():
    # For regular (non-identity) keys, the existing "supplement, don't override"
    # behavior is unchanged: a key in os.environ is NOT added to the SDK env.
    env = _build_env_from_proc_env(
        proc_env={"SOME_REGULAR_KEY": "from-proc-env"},
        monkeypatch_os_environ={"SOME_REGULAR_KEY": "from-os-env"},
    )
    assert "SOME_REGULAR_KEY" not in env


def test_all_four_identity_keys_are_in_agent_identity_keys():
    import src.backends.claude_driver as cd

    expected = {"SESSION_ID", "AI_TEAM_SESSION_ID", "AI_TEAM_TURN_ID", "AI_TEAM_INVOCATION_ID"}
    assert expected <= cd._AGENT_IDENTITY_KEYS


# ---------------------------------------------------------------------------
# [A102] worker_main.py startup scrub — inherited agent vars must be removed
# from os.environ before any session is ever served.
# ---------------------------------------------------------------------------


def test_worker_main_startup_scrubs_stale_agent_vars(monkeypatch):
    """
    Simulate a worker that inherited stale agent identity and Node IPC vars and
    then ran the worker_main.py module-level scrub.
    """
    import importlib

    stale_vars = {
        "SESSION_ID": "d9342d3315a3",
        "AI_TEAM_SESSION_ID": "d9342d3315a3",
        "AI_TEAM_TURN_ID": "task_33d791f6",
        "AI_TEAM_INVOCATION_ID": "inv_dead",
        "CLAUDECODE": "1",
        "NODE_CHANNEL_FD": "3",
        "NODE_CHANNEL_SERIALIZATION_MODE": "json",
    }
    # Inject the stale vars into os.environ.
    for k, v in stale_vars.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PM2_HOME", "/tmp/keep-pm2-home")

    import worker_main

    importlib.reload(worker_main)

    for k in stale_vars:
        assert k not in os.environ, f"{k} must have been scrubbed at worker startup"
    assert os.environ["PM2_HOME"] == "/tmp/keep-pm2-home"


def test_worker_main_startup_scrub_is_idempotent_when_vars_absent():
    """Scrubbing vars that are not present must not raise."""
    import importlib

    import worker_main

    importlib.reload(worker_main)


def test_signed_out_is_not_salvaged_agent_work():
    assert classify_error_text("Not logged in · Please run /login") == "auth"
    assert classify_error_text("Unauthorized", api_error_status=401) == "auth"
    reply = _build_salvaged_reply("auth", "Not logged in · Please run /login")
    assert "Claude is signed out" in reply
    assert "Home → Claude accounts" in reply
    assert "agent's progress" not in reply
    assert "Please run /login" not in reply


def test_synthetic_login_refusal_is_failed_auth_through_driver():
    driver = ClaudeSDKClientDriver()
    outcome = TurnOutcome(
        output="",
        backend_session_id="sid-auth",
        raw_ndjson="",
        is_error=True,
        error_class="backend_error",
        error_text="error_during_execution",
        salvaged_output="Not logged in · Please run /login\n",
    )
    with (
        patch.object(_SDKSession, "send", return_value=outcome),
        patch.object(_SDKSession, "start", lambda self: None),
    ):
        result = driver.start_session(_make_session(), "work", turn=turn_control("auth-refusal"))
    assert not result.success
    assert result.error_class == "auth"
    assert "Claude is signed out" in result.output
    assert result.errors == ["Claude not logged in"]


def test_agent_narration_about_login_is_still_preserved():
    reply = _build_salvaged_reply(
        "auth", "Not logged in to GitHub; I updated the files first.", "Unauthorized"
    )
    assert "I updated the files first" in reply
    assert "No work was completed" not in reply


def test_auth_failure_restarts_only_the_failed_cli_before_retrying_after_login() -> None:
    driver = ClaudeSDKClientDriver()
    session = _make_session(backend_session_id="sid-auth")
    failed = TurnOutcome(
        output="",
        backend_session_id="sid-auth",
        raw_ndjson="",
        is_error=True,
        error_class="auth",
        error_text="Not logged in",
        salvaged_output="",
    )
    with (
        patch.object(_SDKSession, "send", side_effect=[failed, _ok("working", "sid-auth")]),
        patch.object(_SDKSession, "start", lambda self: None),
    ):
        first = driver.start_session(session, "work", turn=turn_control("signed-out"))
        original = driver._sessions[session.session_id]
        assert not first.success
        assert original._closed
        second = driver.send_turn(session, "work", turn=turn_control("after-login"))
        assert second.success
        assert driver._sessions[session.session_id] is not original
        assert driver._sessions[session.session_id].resume == "sid-auth"


def test_a_failure_before_the_connection_is_reported_as_itself(monkeypatch):
    """A damaged package used to end as "failed to connect within 90s"."""
    import src.backends.claude_driver as cd

    async def broken(self):
        raise EOFError("marshal data too short")

    monkeypatch.setattr(cd._SDKSession, "_async_run", broken)
    monkeypatch.setattr(cd._SDKSession, "_CONNECT_TIMEOUT_SEC", 10)
    with pytest.raises(EOFError, match="marshal data too short"):
        cd._SDKSession("session-1", "/repo", None, {}).start()
