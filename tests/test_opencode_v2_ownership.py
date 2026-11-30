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
    assert native_outcome({"data": data, "cursor": {}}, "msg_owner", "turn", compaction=False).state == "running"
    result = native_outcome({"data": [idle, *data], "cursor": {}}, "msg_owner", "turn", compaction=False)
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
                       "msg_owner", "turn", compaction=False)


def test_metadata_mismatch_cannot_adopt_a_foreign_attempt() -> None:
    with pytest.raises(InvalidTranscript, match="input identity mismatch"):
        native_outcome({"data": [user()], "cursor": {}}, "msg_owner", "different", compaction=False)


def test_manual_compaction_has_exact_native_message_identity() -> None:
    compact = {"id": "msg_compact", "type": "compaction", "reason": "manual", "status": "completed"}
    idle = {"id": "msg_idle", "type": "idle", "outcome": "succeeded"}
    result = native_outcome({"data": [idle, compact, user()], "cursor": {}},
                            "msg_compact", "turn", compaction=True)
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
