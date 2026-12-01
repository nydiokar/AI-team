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
    assert native_outcome({"data": data, "cursor": {}}, "msg_owner", "turn", compaction=False, predecessor="msg_old").state == "running"
    result = native_outcome({"data": [idle, *data], "cursor": {}}, "msg_owner", "turn", compaction=False, predecessor="msg_old")
    assert result.state == "completed"
    assert result.assistants == (tools, answer)


@pytest.mark.parametrize("intrusion", [
    {"id": "msg_foreign", "type": "user", "metadata": {OWNER_KEY: "another-turn"}},
    {"id": "msg_foreign", "type": "synthetic", "text": "continue"},
    {"id": "msg_foreign", "type": "idle", "outcome": "succeeded"},
])
def test_competing_ingress_is_a_recovery_condition(intrusion: dict) -> None:
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    assistant = {"id": "msg_answer", "type": "assistant", "finish": "stop"}
    with pytest.raises(InvalidTranscript, match="unexpected native message"):
        native_outcome({"data": [idle, assistant, intrusion, user()], "cursor": {}},
                       "msg_owner", "turn", compaction=False, predecessor="")


def test_metadata_mismatch_cannot_adopt_a_foreign_attempt() -> None:
    with pytest.raises(InvalidTranscript, match="input identity mismatch"):
        native_outcome({"data": [user()], "cursor": {}}, "msg_owner", "different", compaction=False, predecessor="")


def test_manual_compaction_has_exact_native_message_identity() -> None:
    compact = {"id": "msg_compact", "type": "compaction", "reason": "manual", "status": "completed"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    result = native_outcome({"data": [idle, compact, user()], "cursor": {}},
                            "msg_compact", "turn", compaction=True, predecessor="msg_owner")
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
        native_outcome({"data": data, "cursor": {}}, "msg_owner", "turn",
                       compaction=False, predecessor="msg_checkpoint")


def test_recovery_reads_committed_history_after_idle_observation(tmp_path, monkeypatch) -> None:
    from src.backends.opencode import OpenCodeServerBackend, _ManagedTurn
    from src.backends.opencode_v2 import NativeOutcome
    from src.core.interfaces import Session, SessionStatus

    monkeypatch.setenv("OPENCODE_V2_DATA_HOME", str(tmp_path))
    backend = OpenCodeServerBackend()
    session = Session(session_id="test", backend="opencode-server", repo_path=str(tmp_path), status=SessionStatus.IDLE,
                      created_at="", updated_at="")
    entry = _ManagedTurn(turn_uuid="turn", session_id="test", oc_session_id="ses_owned")
    monkeypatch.setattr(backend, "_managed_native_session", lambda *_: None)
    observed = []

    def native_status(*_args):
        observed.append("idle")
        return "idle"

    def history(*_args):
        assert observed == ["idle"]
        return NativeOutcome(state="completed", terminal={"outcome": "succeeded"},
                             assistants=({"content": [{"type": "text", "text": "owned"}], "finish": "stop"},))

    monkeypatch.setattr(backend, "_native_status", native_status)
    monkeypatch.setattr(backend, "_v2_history", history)
    result = backend._recover_v2_entry(entry, session, cancel_requested=False)
    assert result is not None and result.success and result.output == "owned"


def test_recovery_holds_an_admitted_input_without_idle_even_when_status_is_idle(tmp_path, monkeypatch) -> None:
    from src.backends.opencode import OpenCodeServerBackend, _ManagedTurn
    from src.backends.opencode_v2 import NativeOutcome
    from src.control.turn_queue import RecoveryRequiredError
    from src.core.interfaces import Session, SessionStatus

    monkeypatch.setenv("OPENCODE_V2_DATA_HOME", str(tmp_path))
    backend = OpenCodeServerBackend()
    entry = _ManagedTurn(turn_uuid="turn", session_id="test", oc_session_id="ses_owned")
    session = Session(session_id="test", backend="opencode-server", repo_path=str(tmp_path), status=SessionStatus.IDLE,
                      created_at="", updated_at="")
    monkeypatch.setattr(backend, "_managed_native_session", lambda *_: None)
    monkeypatch.setattr(backend, "_native_status", lambda *_: "idle")
    monkeypatch.setattr(backend, "_v2_history", lambda *_: NativeOutcome(state="running"))
    monkeypatch.setattr(backend, "_v2_inbox", lambda *_: [])
    with pytest.raises(RecoveryRequiredError, match="without a committed outcome"):
        backend._recover_v2_entry(entry, session, cancel_requested=False)
