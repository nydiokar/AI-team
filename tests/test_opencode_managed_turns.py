"""Offline v2 carrier admission, recovery fencing, and session identity."""

import re
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.backends.opencode import (
    OpenCodeServerBackend,
    _ManagedTurn,
    _native_store,
    _native_store_path,
    _stored_native,
    managed_message_id,
)
from src.control.turn_queue import RecoveryRequiredError
from src.core.interfaces import Session, SessionStatus
from src.core.turn_liveness import turn_control


@pytest.fixture
def backend(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENCODE_V2_DATA_HOME", raising=False)
    monkeypatch.setenv("WORKER_STATE_DIR", str(tmp_path / "carrier"))
    return OpenCodeServerBackend()


def session(workspace: Path, native: str = "") -> Session:
    return Session(
        session_id="gateway",
        backend="opencode-server",
        repo_path=str(workspace),
        status=SessionStatus.IDLE,
        created_at="",
        updated_at="",
        backend_session_id=native,
    )


def test_managed_message_id_is_deterministic_and_native_shaped():
    message_id = managed_message_id("example-turn")
    assert re.fullmatch(r"msg_[0-9a-f]{12}[0-9A-Za-z]{14}", message_id)
    assert managed_message_id("example-turn") == message_id
    assert managed_message_id("different-turn") != message_id


def test_v2_is_the_default_and_uses_the_carrier_store(backend, tmp_path):
    store = tmp_path / "carrier" / "opencode-data"
    assert backend._server_key(str(tmp_path)) == str(store)
    assert backend._session_route("ses_abc") == "/api/session/ses_abc"
    assert _native_store_path().parent == store.parent


def test_absent_saved_native_session_is_held_without_new_session(backend, tmp_path, monkeypatch):
    ensure = Mock(return_value=None)
    requests = Mock(return_value=({}, "HTTP 404 from OpenCode"))
    monkeypatch.setattr(backend, "_ensure_server", ensure)
    monkeypatch.setattr(backend, "_http", requests)
    result = backend.resume_session(
        session(tmp_path, "ses_saved"), "follow up", turn=turn_control("turn")
    )
    assert not result.success and result.error_class == "recovery_required"
    assert result.backend_session_id == "ses_saved"
    requests.assert_called_once_with(
        backend._server_key(str(tmp_path)), "GET", "/api/session/ses_saved", timeout=10
    )


def test_migrated_write_ahead_mapping_keeps_its_original_native_id(backend, tmp_path, monkeypatch):
    requests = Mock(
        return_value=(
            {"data": {"id": "ses_imported", "location": {"directory": str(tmp_path)}}},
            None,
        )
    )
    monkeypatch.setattr(backend, "_ensure_server", Mock(return_value=None))
    monkeypatch.setattr(backend, "_http", requests)
    _native_store(
        "INSERT INTO native_sessions VALUES (?, ?, ?)", ("gateway", str(tmp_path), "ses_imported")
    )
    current = session(tmp_path)
    entry = _ManagedTurn(turn_uuid="turn", session_id="gateway")
    assert backend._managed_native_session(entry, current, 0) is None
    assert entry.oc_session_id == current.backend_session_id == "ses_imported"
    requests.assert_called_once_with(
        backend._server_key(str(tmp_path)), "GET", "/api/session/ses_imported", timeout=10
    )


def test_mapping_from_another_store_is_held(backend, tmp_path):
    _native_store(
        "INSERT INTO native_sessions VALUES (?, ?, ?)", ("gateway", "/other/store", "ses_other")
    )
    with pytest.raises(RecoveryRequiredError, match="different native store"):
        _stored_native("gateway", backend._server_key(str(tmp_path)), str(tmp_path))


@pytest.mark.parametrize(
    ("status", "inbox", "expected"),
    [
        ("idle", [], True),
        ("busy", [], False),
        (None, [], False),
        ("idle", None, False),
        ("idle", [{"id": "msg_pending"}], False),
    ],
)
def test_cold_quiescence_checks_both_status_and_inbox(
    backend, tmp_path, monkeypatch, status, inbox, expected
):
    ensure = Mock(return_value=None)
    monkeypatch.setattr(backend, "_ensure_server", ensure)
    monkeypatch.setattr(backend, "_native_status", Mock(return_value=status))
    monkeypatch.setattr(backend, "_native_inbox", Mock(return_value=inbox))
    assert backend.is_quiescent(session(tmp_path, "ses_saved")) is expected
    ensure.assert_called_once_with(backend._server_key(str(tmp_path)), str(tmp_path))


def test_unavailable_native_store_refuses_quiescence(backend, tmp_path, monkeypatch):
    monkeypatch.setattr(backend, "_ensure_server", Mock(return_value="native store fenced"))
    status = Mock()
    monkeypatch.setattr(backend, "_native_status", status)
    assert not backend.is_quiescent(session(tmp_path, "ses_saved"))
    status.assert_not_called()


def test_claim_without_durable_callback_is_refused_before_submit(backend):
    from src.control.turn_queue import ManagedTurnOwnership, OwnershipConflictError

    ownership = ManagedTurnOwnership(
        task_id="task",
        session_id="gateway",
        node_id="node",
        claim_token="token",
        incarnation_id="inc",
        turn_uuid="turn",
    )
    with pytest.raises(OwnershipConflictError, match="durable process callback"):
        backend._record_managed_process(
            _ManagedTurn(turn_uuid="turn", session_id="gateway"),
            turn_control("turn", ownership=ownership),
        )


def test_close_preserves_native_history(backend, tmp_path, monkeypatch):
    http = Mock()
    monkeypatch.setattr(backend, "_http", http)
    backend.close(session(tmp_path, "ses_keep"))
    http.assert_not_called()
