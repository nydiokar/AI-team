"""
Unit tests for the per-backend model picker. All offline — no CLI invocations.

Covers (MODEL_PICKER_PLAN.md):
  - catalog defaults + validation policy (strict vs advisory)  [R5/R6/R10]
  - resolve_model precedence: session.model → config → catalog default
  - backend _build_cmd flag placement (--model / -m)            [R3]
  - Session ↔ store dict round-trip + DB round-trip carries model
  - mesh payload round-trips model (gateway → worker)           [R1]
"""

import pytest

from config import models as models_module
from config.models import (
    BACKEND_MODELS,
    available_options,
    default_model,
    effort_options,
    is_advisory,
    is_known,
    options,
    resolve_model,
    validate,
    validate_effort,
)
from src.core.interfaces import Session, SessionStatus


def _mk(backend, model=None):
    return Session(
        session_id="a" * 12,
        backend=backend,
        repo_path=".",
        status=SessionStatus.IDLE,
        created_at="t",
        updated_at="t",
        model=model,
    )


# --------------------------------------------------------------------------- catalog
def test_every_backend_has_exactly_one_default(monkeypatch):
    # OpenCode's live catalog is CLI-discovered; seed the cache with its static
    # offline fallback so this catalog-invariant test stays paid-free.
    monkeypatch.setattr(
        models_module, "_OPENCODE_MODEL_CACHE", (1.0, list(models_module._OPENCODE_MODELS))
    )
    for backend in BACKEND_MODELS:
        defaults = [o for o in options(backend) if o.is_default]
        if backend == "codex":
            assert defaults == []
            continue
        assert len(defaults) == 1, f"{backend} must have exactly one default"
        assert default_model(backend) == defaults[0].name


def test_claude_default_is_sonnet_not_opus():
    # Cost-hygiene guard: the last-resort *catalog* default for Claude must be the
    # cheaper sonnet, never opus. The opus flip once slipped in undispatched
    # (A17/d1556ad) and quietly routed every default-fallthrough session to the
    # expensive model. (The gateway-wide default is a separate operator config knob,
    # CLAUDE_DEFAULT_MODEL — this asserts only the code-level safety net.)
    assert default_model("claude") == "sonnet"


def test_opencode_cli_and_server_share_one_list():
    assert options("opencode") is options("opencode-server")


def test_opencode_default_comes_from_live_catalog(monkeypatch):
    monkeypatch.setattr(models_module.time, "monotonic", lambda: 1000.0)
    live_catalog = [
        models_module.ModelOption("provider/current-model"),
        models_module.ModelOption("provider/current-default", is_default=True),
    ]
    monkeypatch.setattr(models_module, "_OPENCODE_MODEL_CACHE", (1.0, live_catalog))

    assert default_model("opencode") == "provider/current-default"
    assert default_model("opencode-server") == "provider/current-default"


def test_opencode_default_uses_first_live_model_without_marked_default(monkeypatch):
    monkeypatch.setattr(models_module.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(
        models_module,
        "_OPENCODE_MODEL_CACHE",
        (1.0, [models_module.ModelOption("provider/current-model")]),
    )

    assert default_model("opencode-server") == "provider/current-model"


def test_validation_policy_strict_vs_advisory():
    # Claude rejects unknown names; Codex accepts newly published local models.
    assert validate("claude", "bogus") is None
    assert validate("codex", "gpt-5.6-luna") == "gpt-5.6-luna"
    assert not is_advisory("claude")
    assert is_advisory("codex")
    # advisory backend passes unknown through unchanged
    assert validate("opencode", "some/custom-model") == "some/custom-model"
    assert is_advisory("opencode")
    # known names pass through on any backend
    assert validate("claude", "opus") == "opus"
    assert not is_known("codex", "gpt-5.5")
    # empty/None → None
    assert validate("claude", None) is None
    assert validate("claude", "   ") is None


def test_codex_validation_accepts_advertised_model_without_warning(monkeypatch, caplog):
    monkeypatch.setattr(
        models_module,
        "_CODEX_MODEL_CACHE",
        (1.0, [models_module.ModelOption("gpt-5.6-terra")]),
    )

    with caplog.at_level("WARNING"):
        assert validate("codex", "gpt-5.6-terra") == "gpt-5.6-terra"

    assert "model_unknown_passthrough" not in caplog.text


def test_codex_validation_passes_through_when_catalog_unavailable(monkeypatch, caplog):
    models_module._warn_passthrough_once.cache_clear()
    monkeypatch.setattr(models_module, "_CODEX_MODEL_CACHE", (1.0, []))

    with caplog.at_level("WARNING"):
        assert validate("codex", "gpt-future") == "gpt-future"

    assert "model_unknown_passthrough" in caplog.text


def test_unknown_model_warns_once_per_model(monkeypatch, caplog):
    models_module._warn_passthrough_once.cache_clear()
    monkeypatch.setattr(models_module, "_CODEX_MODEL_CACHE", (1.0, []))

    with caplog.at_level("WARNING"):
        for _ in range(30):
            assert validate("codex", "gpt-repeated") == "gpt-repeated"
        validate("codex", "gpt-other")

    assert caplog.text.count("event=model_unknown_passthrough") == 2


def test_codex_picker_uses_only_machine_catalog(monkeypatch):
    monkeypatch.setattr(
        models_module,
        "_read_codex_model_list",
        lambda: [
            models_module.ModelOption("gpt-5.6-sol", is_default=True),
            models_module.ModelOption("gpt-5.6-terra"),
            models_module.ModelOption("gpt-5.6-luna"),
        ],
    )
    monkeypatch.setattr(models_module, "_CODEX_MODEL_CACHE", (0.0, []))

    names = [item.name for item in available_options("codex")]
    assert names[:3] == ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"]
    assert names == ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"]


def test_codex_picker_keeps_last_good_catalog_on_refresh_failure(monkeypatch):
    """A transient Codex app-server/auth failure must not make newer picker
    models disappear after the cache TTL expires."""
    reads = iter(
        [
            [
                models_module.ModelOption("gpt-5.6-sol", is_default=True),
                models_module.ModelOption("gpt-5.6-terra"),
            ],
            [],
        ]
    )
    monkeypatch.setattr(models_module, "_read_codex_model_list", lambda: next(reads))
    monkeypatch.setattr(models_module, "_CODEX_MODEL_CACHE", (0.0, []))

    first = [item.name for item in available_options("codex")]
    assert first[:2] == ["gpt-5.6-sol", "gpt-5.6-terra"]

    monkeypatch.setattr(
        models_module, "_CODEX_MODEL_CACHE", (0.0, list(models_module._CODEX_MODEL_CACHE[1]))
    )
    second = [item.name for item in available_options("codex")]
    assert second[:2] == ["gpt-5.6-sol", "gpt-5.6-terra"]
    assert second == ["gpt-5.6-sol", "gpt-5.6-terra"]


def test_codex_model_discovery_does_not_start_a_runtime():
    assert models_module._read_codex_model_list() == []


def test_effort_catalog_is_backend_specific_and_optional():
    assert effort_options("claude") == ["low", "medium", "high", "xhigh", "max"]
    assert "ultra" in effort_options("codex")
    assert validate_effort("codex", "HIGH") == "high"
    assert validate_effort("claude", "bogus") is None
    assert validate_effort("codex", None) is None


# --------------------------------------------------------------------------- resolve
def test_resolve_precedence_pinned_wins():
    assert resolve_model(_mk("claude", "opus")) == "opus"


def _clear_config_defaults(monkeypatch):
    # These tests exercise the *catalog* fallback, so neutralize the gateway-wide
    # config default (loaded from the ambient .env, e.g. CLAUDE_DEFAULT_MODEL) —
    # otherwise the assertion silently tracks whatever the host .env pins.
    from config import config as _cfg

    for backend_cfg in (_cfg.claude, _cfg.codex):
        monkeypatch.setattr(backend_cfg, "default_model", None, raising=False)


def test_resolve_falls_back_to_catalog_default_when_unpinned(monkeypatch):
    _clear_config_defaults(monkeypatch)
    assert resolve_model(_mk("claude")) == default_model("claude")
    assert resolve_model(_mk("codex")) == default_model("codex")


def test_resolve_invalid_strict_model_falls_back_to_default(monkeypatch):
    # a garbage stored model must never reach a strict CLI
    _clear_config_defaults(monkeypatch)
    assert resolve_model(_mk("claude", "bogus")) == default_model("claude")


def test_resolve_advisory_passes_unknown_through():
    assert resolve_model(_mk("opencode", "ollama-local/qwen3-coder")) == "ollama-local/qwen3-coder"


# --------------------------------------------------------------------------- backend model propagation
# [A102/R2] test_claude_build_cmd_{model,effort}_placement removed: the Claude
# print/resume CLI driver (ClaudePrintResumeDriver) and its `_build_cmd` were
# deleted — the SDK driver passes model/effort via ClaudeAgentOptions, not a CLI
# flag. The SDK driver is the only Claude driver now.
def test_codex_app_server_turn_forwards_model_and_effort():
    from src.backends.codex_app_server import CodexAppServerClient

    calls = []

    class RecordingClient(CodexAppServerClient):
        def request(self, method, params, timeout=30, on_late=None):
            calls.append((method, params, timeout))
            return {}

    client = object.__new__(RecordingClient)
    client.start_turn("thread1", "work", "/repo", "gpt-5.5", "high")

    assert calls == [
        (
            "turn/start",
            {
                "threadId": "thread1",
                "input": [{"type": "text", "text": "work"}],
                "cwd": "/repo",
                "model": "gpt-5.5",
                "effort": "high",
            },
            30.0,
        )
    ]


# --------------------------------------------------------------------------- persistence
def test_store_dict_round_trip_preserves_model():
    from src.services.session_store import SessionStore

    s = _mk("codex", "gpt-5.5")
    s.effort = "high"
    restored = SessionStore._from_dict(SessionStore._to_dict(s))
    assert restored.model == "gpt-5.5"
    assert restored.effort == "high"
    # None survives too
    assert SessionStore._from_dict(SessionStore._to_dict(_mk("claude"))).model is None


def test_db_round_trip_preserves_model(tmp_path):
    import src.control.db as dbmod

    db = dbmod.MeshDB(str(tmp_path / "mesh.db"))
    s = _mk("opencode", "opencode/deepseek-v4.1-flash-free")
    s.effort = "high"
    db.upsert_session(s)
    row = db.get_session(s.session_id)
    assert row["model"] == "opencode/deepseek-v4.1-flash-free"
    assert row["effort"] == "high"


# --------------------------------------------------------------------------- mesh payload (R1)
def test_mesh_payload_round_trips_model():
    """The gateway hand-builds payload['session'] and the worker hand-rebuilds it;
    both must carry `model` or remote workers silently run the default."""
    from src.worker.agent import _make_session_from_payload

    s = _mk("claude", "opus")
    s.machine_id = "worker-1"
    payload_session = {
        "session_id": s.session_id,
        "backend": s.backend,
        "repo_path": s.repo_path,
        "backend_session_id": s.backend_session_id,
        "model": s.model,
        "machine_id": s.machine_id,
        "telegram_chat_id": None,
        "telegram_thread_id": None,
        "owner_user_id": None,
        "last_user_message": "",
    }
    rebuilt = _make_session_from_payload({"session": payload_session})
    assert rebuilt.model == "opus"


# --------------------------------------------------------------------------- telegram markup (B4/B7/R7)
def _iter_callbacks(markup):
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data:
                yield btn.callback_data


def test_model_set_callbacks_pin_session_id_and_fit_budget():
    """B4: each /model button must carry the session_id so a click can't be
    mis-applied to a different active session. R7: stay under 64 bytes."""
    from src.telegram.interface import TELEGRAM_AVAILABLE, TelegramInterface

    if not TELEGRAM_AVAILABLE:
        pytest.skip("python-telegram-bot not installed")
    iface = TelegramInterface.__new__(TelegramInterface)  # no bot needed for a pure builder
    s = _mk("opencode")  # longest model names → worst case
    markup = iface._build_model_set_markup(s)
    cbs = list(_iter_callbacks(markup))
    assert cbs, "expected at least the default button"
    for cb in cbs:
        assert cb.startswith(f"model_set:{s.session_id}:"), cb
        assert len(cb.encode()) <= 64, f"callback over 64 bytes: {cb!r} ({len(cb.encode())})"


def test_effective_model_label_strips_backticks():
    """B9: a free-text model name with backticks must not break the Markdown
    code span in the confirmation message."""
    from src.telegram.interface import TelegramInterface

    s = _mk("opencode", "weird`name`")
    label = TelegramInterface._effective_model_label(s)
    # exactly two backticks (the wrapping code span), none from the name
    assert label.count("`") == 2
