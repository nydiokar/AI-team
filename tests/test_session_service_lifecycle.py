"""U3.5 — SessionService lifecycle extraction tests (close/restore/set_model).

These cover the logic lifted off the Telegram class (P1–P3) so both Telegram and
the web API call one transport-neutral service. No paid backend: close uses a fake
backend spy; model resolution uses the real config.models tables.
"""

import socket

import pytest

from src.core.interfaces import SessionStatus
from src.services.session_service import SessionService
from src.services.session_store import SessionStore


@pytest.fixture
def svc():
    # Permissive repo-path validator: these lifecycle tests use placeholder paths
    # (e.g. "/tmp") that the real local-path policy (Feature #38) would reject for
    # being outside the configured allowed_root. Path validation is covered in
    # test_session_service.py; here we only exercise lifecycle transitions.
    return SessionService(SessionStore(), repo_path_validator=lambda _p: None)


class _FakeBackend:
    def __init__(self):
        self.closed = []

    def close(self, session):
        self.closed.append(session.session_id)


def _make(svc, **kw):
    res = svc.create_session(
        backend=kw.pop("backend", "claude"), repo_path=kw.pop("repo_path", "/tmp"), **kw
    )
    assert res.ok
    return res.session


# --- close_session ----------------------------------------------------------


def test_close_never_calls_a_gateway_backend_and_preserves_native_history(svc):
    s = _make(svc)
    s.backend_session_id = "bsid-123"
    s.machine_id = socket.gethostname()
    svc.store.save(s)
    fake = _FakeBackend()

    res = svc.close_session(s.session_id, backends={"claude": fake}, host=socket.gethostname())
    assert res.ok
    assert fake.closed == []  # native teardown belongs to carrier
    reloaded = svc.store.get(s.session_id)
    assert reloaded.status == SessionStatus.CLOSED
    assert reloaded.backend_session_id == ""  # cleared
    # ...but the native id is preserved for the Info panel / audit, and the read
    # model surfaces it as last_backend_session_id.
    assert "bsid-123" in reloaded.previous_backend_session_ids
    from src.core.view_models import SessionView

    assert SessionView.from_session(reloaded).last_backend_session_id == "bsid-123"


def test_close_remote_skips_backend(svc):
    s = _make(svc)
    s.backend_session_id = "bsid-remote"
    s.machine_id = "some-other-node"
    svc.store.save(s)
    fake = _FakeBackend()

    res = svc.close_session(s.session_id, backends={"claude": fake}, host=socket.gethostname())
    assert res.ok
    assert fake.closed == []  # remote → backend.close NOT called
    assert svc.store.get(s.session_id).status == SessionStatus.CLOSED


def test_close_no_backend_session_just_closes(svc):
    s = _make(svc)  # no backend_session_id
    res = svc.close_session(s.session_id, backends={})
    assert res.ok and svc.store.get(s.session_id).status == SessionStatus.CLOSED


def test_close_unknown_session(svc):
    res = svc.close_session("nope")
    assert not res.ok and res.reason == "session_not_found"


# --- restore_session --------------------------------------------------------


def test_restore_closed_to_idle(svc):
    s = _make(svc)
    svc.close_session(s.session_id, backends={})
    res = svc.restore_session(s.session_id)
    assert res.ok
    assert svc.store.get(s.session_id).status == SessionStatus.IDLE


def test_restore_non_closed_rejected(svc):
    s = _make(svc)  # IDLE
    res = svc.restore_session(s.session_id)
    assert not res.ok and res.reason == "not_closed"


# --- set_model --------------------------------------------------------------


def test_set_model_valid(svc):
    s = _make(svc, backend="claude")
    res = svc.set_model(s.session_id, "opus")
    assert res.ok
    assert svc.store.get(s.session_id).model == "opus"


def test_set_model_unknown_nonadvisory_rejected(svc):
    s = _make(svc, backend="claude")
    res = svc.set_model(s.session_id, "totally-made-up")
    assert not res.ok and res.reason == "unknown_model"


def test_set_model_advisory_passes_through(svc):
    # [A82 Stage 8a] the OpenCode CLI backend is retired; opencode-server is advisory too.
    s = _make(svc, backend="opencode-server")
    res = svc.set_model(s.session_id, "some/custom-model")
    assert res.ok
    assert svc.store.get(s.session_id).model == "some/custom-model"


def test_set_effort_persists_and_rejects_unknown(svc):
    s = _make(svc, backend="codex")
    res = svc.set_effort(s.session_id, "HIGH")
    assert res.ok
    assert svc.store.get(s.session_id).effort == "high"
    bad = svc.set_effort(s.session_id, "not-an-effort")
    assert not bad.ok and bad.reason == "unknown_effort"


def test_set_model_clear_to_default(svc):
    s = _make(svc, backend="claude")
    svc.set_model(s.session_id, "opus")
    res = svc.set_model(s.session_id, None)
    assert res.ok and svc.store.get(s.session_id).model is None


# --- mark_busy / mark_cancelled (dispatch-time status writes) ---------------


def test_mark_busy_sets_status_and_message(svc):
    s = _make(svc)
    res = svc.mark_busy(s.session_id, last_user_message="hello")
    assert res.ok
    r = svc.store.get(s.session_id)
    assert r.status == SessionStatus.BUSY and r.last_user_message == "hello"


def test_mark_cancelled_sets_status(svc):
    s = _make(svc)
    svc.mark_busy(s.session_id)
    res = svc.mark_cancelled(s.session_id)
    assert res.ok and svc.store.get(s.session_id).status == SessionStatus.CANCELLED


# --- unknown model refusal (#475) -------------------------------------------


@pytest.mark.parametrize("name", ["claude-sonnet-5-6", "claude-haiku-5-5"])
def test_create_session_refuses_unknown_claude_model_and_stores_nothing(svc, name):
    before = len(svc.store.list_all())

    res = svc.create_session(backend="claude", repo_path="/tmp", model=name)

    assert not res.ok and res.reason == "unknown_model"
    assert "sonnet, opus, haiku, fable" in res.detail
    assert len(svc.store.list_all()) == before


@pytest.mark.parametrize("backend", ["codex", "opencode-server"])
def test_create_session_passes_other_backends_models_through(svc, backend):
    assert _make(svc, backend=backend, model="some/custom-model").model == "some/custom-model"


@pytest.mark.parametrize(("given", "stored"), [("opus", "opus"), (None, None), ("", None)])
def test_create_session_keeps_known_and_empty_models(svc, given, stored):
    assert _make(svc, model=given).model == stored


def test_set_model_refusal_lists_accepted_names(svc):
    s = _make(svc, backend="claude", model="opus")

    res = svc.set_model(s.session_id, "claude-sonnet-5-6")

    assert res.reason == "unknown_model"
    assert "sonnet, opus, haiku, fable" in res.detail
    assert svc.store.get(s.session_id).model == "opus"
