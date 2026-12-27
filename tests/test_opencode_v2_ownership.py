"""Regression tests for gateway attribution using the documented native turn boundary."""

import pytest

from src.backends.opencode_v2 import OWNER_KEY, InvalidTranscript, native_outcome


def user(identity: str = "msg_owner") -> dict:
    return {"id": identity, "type": "user", "metadata": {OWNER_KEY: "turn"}}


def test_multiple_owned_steps_require_terminal_native_idle() -> None:
    tools = {"id": "msg_tools", "type": "assistant", "finish": "tool-calls"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    data = [answer, tools, user(), user("msg_old")]
    assert (
        native_outcome(
            {"data": data, "cursor": {}},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="msg_old",
        ).state
        == "running"
    )
    result = native_outcome(
        {"data": [idle, *data], "cursor": {}},
        "msg_owner",
        "turn",
        compaction=False,
        predecessor="msg_old",
    )
    assert result.state == "completed"
    assert result.assistants == (tools, answer)


@pytest.mark.parametrize(
    "intrusion",
    [
        {"id": "msg_foreign", "type": "user", "metadata": {OWNER_KEY: "another-turn"}},
        {"id": "msg_foreign", "type": "synthetic", "text": "continue"},
        {"id": "msg_foreign", "type": "idle", "outcome": "succeeded"},
    ],
)
def test_competing_ingress_is_a_recovery_condition(intrusion: dict) -> None:
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    assistant = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    with pytest.raises(InvalidTranscript, match="unexpected native message"):
        native_outcome(
            {"data": [idle, assistant, intrusion, user()], "cursor": {}},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="",
        )


def test_metadata_mismatch_cannot_adopt_a_foreign_attempt() -> None:
    with pytest.raises(InvalidTranscript, match="input identity mismatch"):
        native_outcome(
            {"data": [user()], "cursor": {}},
            "msg_owner",
            "different",
            compaction=False,
            predecessor="",
        )


def test_manual_compaction_has_exact_native_message_identity() -> None:
    compact = {"id": "msg_compact", "type": "compaction", "reason": "manual", "status": "completed"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    result = native_outcome(
        {"data": [idle, compact, user()], "cursor": {}},
        "msg_compact",
        "turn",
        compaction=True,
        predecessor="msg_owner",
    )
    assert result.compaction == compact


def test_native_snapshot_preserves_committed_wal_and_original(tmp_path) -> None:
    import sqlite3
    from contextlib import closing

    from scripts.prepare_opencode_v2_store import prepare

    source = tmp_path / "source"
    origin = source / "opencode" / "opencode.db"
    origin.parent.mkdir(parents=True)
    target = tmp_path / "snapshot"
    with closing(sqlite3.connect(origin)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO session VALUES ('ses_before')")
        conn.commit()
        prepare(source, target)
        conn.execute("INSERT INTO session VALUES ('ses_after')")
        conn.commit()
    with closing(sqlite3.connect(target / "opencode" / "opencode.db")) as conn:
        assert conn.execute("SELECT id FROM session").fetchall() == [("ses_before",)]
    assert target.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        prepare(source, target)


def test_competing_input_delivered_before_ours_invalidates_checkpoint() -> None:
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    data = [idle, answer, user(), {"id": "msg_foreign", "type": "user"}, user("msg_checkpoint")]
    with pytest.raises(InvalidTranscript, match="admission checkpoint"):
        native_outcome(
            {"data": data, "cursor": {}},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="msg_checkpoint",
        )


def test_benign_unknown_message_kind_inside_owned_interval_is_ignored() -> None:
    # Regression for issue #345: additive protocol kinds must not abort a turn
    # when ownership is already proven.
    unknown = {"id": "msg_step", "type": "step-finish", "role": "assistant"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    result = native_outcome(
        {"data": [idle, answer, unknown, user()], "cursor": {}},
        "msg_owner",
        "turn",
        compaction=False,
        predecessor="",
    )
    assert result.state == "completed"
    assert result.assistants == (answer,)


def test_benign_unknown_kind_after_checkpoint_still_requires_ownership() -> None:
    unknown = {"id": "msg_reason", "type": "reasoning", "role": "assistant"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    result = native_outcome(
        {"data": [idle, unknown, answer, user(), user("msg_old")], "cursor": {}},
        "msg_owner",
        "turn",
        compaction=False,
        predecessor="msg_old",
    )
    assert result.state == "completed"
    assert result.assistants == (answer,)


def test_benign_auto_compaction_reason_variant_is_ignored() -> None:
    # Non-manual compaction reasons are benign context during a normal turn;
    # only manual compaction is an ownership-relevant foreign admission.
    auto = {"id": "msg_compact", "type": "compaction", "reason": "overflow"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    result = native_outcome(
        {"data": [idle, answer, auto, user()], "cursor": {}},
        "msg_owner",
        "turn",
        compaction=False,
        predecessor="",
    )
    assert result.state == "completed"
    assert result.assistants == (answer,)


def test_unknown_kind_with_owner_metadata_still_fails_closed() -> None:
    foreign = {"id": "msg_foreign", "type": "future-kind", "metadata": {OWNER_KEY: "other"}}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    with pytest.raises(InvalidTranscript, match="ownership metadata"):
        native_outcome(
            {"data": [idle, answer, foreign, user()], "cursor": {}},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="",
        )


def test_foreign_manual_compaction_still_fails_closed() -> None:
    foreign = {"id": "msg_compact", "type": "compaction", "reason": "manual", "status": "completed"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    with pytest.raises(InvalidTranscript, match="foreign manual compaction"):
        native_outcome(
            {"data": [idle, answer, foreign, user()], "cursor": {}},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="",
        )


def test_invalid_transcript_includes_bounded_diagnostics() -> None:
    foreign = {"id": "msg_foreign", "type": "synthetic", "text": "continue"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    with pytest.raises(InvalidTranscript) as exc:
        native_outcome(
            {"data": [idle, answer, foreign, user()], "cursor": {}},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="",
        )
    msg = str(exc.value)
    assert "synthetic" in msg
    assert "msg_foreign" in msg
    assert "continue" not in msg  # no message content/text leaked


def test_recovery_reads_committed_history_after_idle_observation(tmp_path, monkeypatch) -> None:
    from src.backends.opencode import OpenCodeServerBackend, _ManagedTurn
    from src.backends.opencode_v2 import NativeOutcome
    from src.core.interfaces import Session, SessionStatus

    monkeypatch.setenv("OPENCODE_V2_DATA_HOME", str(tmp_path))
    backend = OpenCodeServerBackend()
    session = Session(
        session_id="test",
        backend="opencode-server",
        repo_path=str(tmp_path),
        status=SessionStatus.IDLE,
        created_at="",
        updated_at="",
    )
    entry = _ManagedTurn(turn_uuid="turn", session_id="test", oc_session_id="ses_owned")
    monkeypatch.setattr(backend, "_managed_native_session", lambda *_: None)
    observed = []

    def native_status(*_args):
        observed.append("idle")
        return "idle"

    def history(*_args):
        assert observed == ["idle"]
        return NativeOutcome(
            state="completed",
            terminal={"outcome": "succeeded"},
            assistants=({"content": [{"type": "text", "text": "owned"}], "finish": "stop"},),
        )

    monkeypatch.setattr(backend, "_native_status", native_status)
    monkeypatch.setattr(backend, "_native_outcome", history)
    monkeypatch.setattr(backend, "_native_inbox", lambda *_: [])
    result = backend._recover_native_entry(entry, session, cancel_requested=False)
    assert result is not None and result.success and result.output == "owned"
    assert observed == ["idle", "idle"]


def test_recovery_holds_an_admitted_input_without_idle_even_when_status_is_idle(
    tmp_path, monkeypatch
) -> None:
    from src.backends.opencode import OpenCodeServerBackend, _ManagedTurn
    from src.backends.opencode_v2 import NativeOutcome
    from src.control.turn_queue import RecoveryRequiredError
    from src.core.interfaces import Session, SessionStatus

    monkeypatch.setenv("OPENCODE_V2_DATA_HOME", str(tmp_path))
    backend = OpenCodeServerBackend()
    entry = _ManagedTurn(turn_uuid="turn", session_id="test", oc_session_id="ses_owned")
    session = Session(
        session_id="test",
        backend="opencode-server",
        repo_path=str(tmp_path),
        status=SessionStatus.IDLE,
        created_at="",
        updated_at="",
    )
    monkeypatch.setattr(backend, "_managed_native_session", lambda *_: None)
    monkeypatch.setattr(backend, "_native_status", lambda *_: "idle")
    monkeypatch.setattr(backend, "_native_outcome", lambda *_: NativeOutcome(state="running"))
    monkeypatch.setattr(backend, "_native_inbox", lambda *_: [])
    with pytest.raises(RecoveryRequiredError, match="without a committed outcome"):
        backend._recover_native_entry(entry, session, cancel_requested=False)


@pytest.mark.parametrize("created_before_disconnect", [True, False])
def test_first_session_reuses_native_format_id_after_lost_create_ack(
    tmp_path,
    monkeypatch,
    created_before_disconnect: bool,
) -> None:
    import re
    import time

    from src.backends.opencode import OpenCodeServerBackend, _ManagedTurn
    from src.core.interfaces import Session, SessionStatus

    monkeypatch.setenv("WORKER_STATE_DIR", str(tmp_path / "carrier"))
    monkeypatch.setenv("OPENCODE_V2_DATA_HOME", str(tmp_path / "native"))
    first = OpenCodeServerBackend()
    successor = OpenCodeServerBackend()
    for backend in (first, successor):
        monkeypatch.setattr(backend, "_ensure_server", lambda *_: None)
    creates: list[dict] = []

    def lose_create_ack(_key, method, _url, body):
        assert method == "POST"
        creates.append(body)
        return None, "transport disconnected"

    def reconcile(_key, method, url, body=None, **_):
        if method == "GET":
            assert url.endswith(creates[0]["id"])
            return (
                ({"data": creates[0]}, None)
                if created_before_disconnect
                else (None, "HTTP 404 absent")
            )
        creates.append(body)
        return {"data": body}, None

    monkeypatch.setattr(first, "_http", lose_create_ack)
    monkeypatch.setattr(successor, "_http", reconcile)
    session = Session(
        session_id="gateway-session",
        backend="opencode-server",
        repo_path=str(tmp_path),
        status=SessionStatus.IDLE,
        created_at="",
        updated_at="",
    )
    attempt = _ManagedTurn(
        turn_uuid="turn", session_id=session.session_id, key=first._server_key(str(tmp_path))
    )
    start = time.time()
    failure = first._managed_create_native(attempt, session, start)
    assert failure is not None and not failure.success
    assert session.backend_session_id == ""
    native_id = creates[0]["id"]
    assert re.fullmatch(r"ses_[0-9a-f]{12}[0-9A-Za-z]{14}", native_id)
    native_epoch_ms = ((~int(native_id[4:16], 16)) & ((1 << 48) - 1)) // 4096
    assert (
        (int(start * 1000) & ((1 << 36) - 1))
        <= native_epoch_ms
        <= (int(time.time() * 1000) & ((1 << 36) - 1))
    )

    recovered = _ManagedTurn(turn_uuid="turn", session_id=session.session_id)
    assert successor._managed_native_session(recovered, session, start) is None
    if not created_before_disconnect:
        assert not recovered.oc_session_id
        assert successor._managed_create_native(recovered, session, start) is None
        assert [create["id"] for create in creates] == [native_id, native_id]
    else:
        assert len(creates) == 1
    assert recovered.oc_session_id == session.backend_session_id == native_id


def test_pinned_instruction_and_auto_compaction_remain_inside_original_interval() -> None:
    # Redacted shapes from the Kanebra session_message projection and the
    # pinned V2.4.2 Session.Message schema. IDs and content are placeholders.
    time = {"created": 1796808283000}
    instruction = {
        "id": "msg_instruction",
        "type": "synthetic",
        "time": time,
        "text": "[redacted]",
        "description": "[redacted]",
        "metadata": {"instruction": {"paths": ["[redacted]"]}},
    }
    shell_notice = {
        "id": "msg_shell",
        "type": "synthetic",
        "time": time,
        "text": "[redacted]",
        "metadata": {"source": "shell", "state": "completed"},
    }
    compaction = {
        "id": "msg_auto",
        "type": "compaction",
        "time": time,
        "reason": "auto",
        "status": "completed",
        "summary": "[redacted]",
    }
    answer = {
        "id": "msg_answer",
        "type": "assistant",
        "finish": "stop",
        "content": [{"type": "text", "text": "owned answer"}],
    }
    later = {**answer, "id": "msg_later", "content": [{"type": "text", "text": "later answer"}]}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    data = [
        {**idle, "id": "msg_later_idle"},
        later,
        shell_notice,
        idle,
        answer,
        compaction,
        instruction,
        user(),
    ]
    result = native_outcome(
        {"data": data, "cursor": {}},
        "msg_owner",
        "turn",
        compaction=False,
        predecessor="",
        private_writer=True,
    )
    assert result.terminal == idle
    assert result.assistants == (answer,)


def test_same_synthetic_shape_on_unverified_writer_is_unattributed() -> None:
    item = {
        "id": "msg_synthetic",
        "type": "synthetic",
        "text": "[redacted]",
        "metadata": {"instruction": {"paths": ["[redacted]"]}},
    }
    with pytest.raises(InvalidTranscript, match="unverified"):
        native_outcome(
            {"data": [item, user()], "cursor": {}},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="",
        )


@pytest.mark.parametrize("cursor", [{"next": []}, {"previous": "invalid"}, {"next": "broken"}])
def test_malformed_cursor_cannot_prove_ownership(cursor: dict) -> None:
    with pytest.raises(InvalidTranscript, match="cursor"):
        native_outcome(
            {"data": [user("msg_checkpoint"), user()], "cursor": cursor},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="msg_checkpoint",
        )


def test_private_writer_does_not_override_competing_managed_admission() -> None:
    synthetic = {
        "id": "msg_intrusion",
        "type": "synthetic",
        "text": "[redacted]",
        "metadata": {"instruction": {"paths": ["[redacted]"]}, OWNER_KEY: "another-attempt"},
    }
    with pytest.raises(InvalidTranscript, match="competing AI-Team ownership metadata"):
        native_outcome(
            {"data": [synthetic, user()], "cursor": {}},
            "msg_owner",
            "turn",
            compaction=False,
            predecessor="",
            private_writer=True,
        )


def _after_checkpoint(*between: dict) -> str:
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    answer = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    return native_outcome(
        {"data": [idle, answer, user(), *between, user("msg_old")], "cursor": {}},
        "msg_owner",
        "turn",
        compaction=False,
        predecessor="msg_old",
    ).state


def test_an_instruction_notice_before_the_input_is_not_foreign() -> None:
    # Observed on 2.6.7 when a session's tools changed between two turns.
    notice = {
        "id": "msg_notice",
        "type": "system",
        "text": "Code Mode catalog updated.",
        "metadata": {"notice": "instructions", "instructionSources": ["core/codemode"]},
    }
    assert _after_checkpoint(notice) == "completed"
    assert _after_checkpoint({**notice, "id": "msg_2"}, notice) == "completed"
    for foreign in (
        {**notice, "id": "msg_foreign", "type": "synthetic"},
        {**notice, "id": "msg_foreign", "metadata": {}},
        {**notice, "id": "msg_foreign", "metadata": {"notice": "instructions", OWNER_KEY: "other"}},
        {"id": "msg_foreign", "type": "user"},
    ):
        with pytest.raises(InvalidTranscript, match="admission checkpoint"):
            _after_checkpoint(foreign)
        with pytest.raises(InvalidTranscript, match="admission checkpoint"):
            _after_checkpoint(notice, foreign)
