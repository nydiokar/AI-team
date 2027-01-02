"""#475 — no silent replacement of a requested model or of the configured Claude CLI.

No network, no model call, no CLI process.
"""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import src.backends.claude_driver as cd
import src.worker.agent as agent_mod
from config import config
from config.settings import Config, sdk_cli_path_problem
from src.control.turn_queue import ManagedTurnOwnership
from src.core.interfaces import ExecutionResult
from src.core.turn_liveness import turn_control

# --- worker: a model its catalog lacks ---------------------------------------


class _RecordingBackend:
    def __init__(self) -> None:
        self.ran: list[str | None] = []

    def holds_conversation(self, session_id: str) -> bool:
        return True

    def create_session(self, session: Any, **kwargs: Any) -> ExecutionResult:
        self.ran.append(session.model)
        return ExecutionResult(success=True, output="done")


def _run_worker_turn(backend_name: str, model: str | None) -> tuple[dict[str, Any], list]:
    backend = _RecordingBackend()
    row = {
        "id": "t",
        "backend": backend_name,
        "action": "create_session",
        "payload": {
            "prompt": "p",
            "session": {"session_id": "s", "backend": backend_name, "model": model},
        },
    }
    ownership = ManagedTurnOwnership(
        task_id="t", session_id="s", node_id="n", claim_token="tok", turn_uuid="u"
    )
    out = asyncio.run(agent_mod._execute_task(row, {backend_name: backend}, ownership=ownership))
    return out, backend.ran


def test_worker_fails_a_turn_for_a_model_its_catalog_lacks() -> None:
    out, ran = _run_worker_turn("claude", "claude-sonnet-5-6")

    assert ran == []
    assert out["success"] is False and out["error_class"] == "unknown_model"
    assert "claude-sonnet-5-6" in out["errors"][0]
    assert "sonnet, opus, haiku, fable" in out["errors"][0]


@pytest.mark.parametrize(
    ("backend", "model"), [("claude", "opus"), ("claude", None), ("codex", "some/custom")]
)
def test_worker_runs_known_empty_and_other_backends_models(backend, model) -> None:
    out, ran = _run_worker_turn(backend, model)

    assert out["success"] is True
    assert ran == [model]


# --- the configured CLI path -------------------------------------------------


@pytest.mark.parametrize("value", [None, ""])
def test_unset_cli_path_means_the_bundled_cli(monkeypatch, value) -> None:
    if value is None:
        monkeypatch.delenv("CLAUDE_SDK_CLI_PATH", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_SDK_CLI_PATH", value)

    assert Config().claude.sdk_cli_path is None
    assert sdk_cli_path_problem(None) is None


def test_missing_cli_path_is_kept_not_dropped(monkeypatch, tmp_path) -> None:
    """The gateway keeps starting; nothing may read it as "use the bundled CLI"."""
    missing = str(tmp_path / "claude")
    monkeypatch.setenv("CLAUDE_SDK_CLI_PATH", missing)

    assert Config().claude.sdk_cli_path == missing


def test_cli_path_must_be_an_executable_file(tmp_path) -> None:
    plain = tmp_path / "plain"
    plain.write_text("x")
    runnable = tmp_path / "claude"
    runnable.write_text("#!/bin/sh\n")
    runnable.chmod(0o755)

    assert sdk_cli_path_problem(str(runnable)) is None
    for bad in (str(tmp_path / "missing"), str(plain), str(tmp_path)):
        problem = sdk_cli_path_problem(bad)
        assert problem and "CLAUDE_SDK_CLI_PATH" in problem and bad in problem


class _Started(Exception):
    pass


def _worker_main(monkeypatch, cli_path: str | None) -> None:
    import src.core.observability as observability

    def started() -> None:
        raise _Started

    monkeypatch.setattr(config.claude, "sdk_cli_path", cli_path)
    monkeypatch.setattr(observability, "init_logging", lambda **kwargs: None)
    monkeypatch.setattr(agent_mod, "_install_controller_state", lambda http: None)
    # Registration happens inside the agent, so not building one means none.
    monkeypatch.setattr(agent_mod, "WorkerAgent", started)
    monkeypatch.setenv("WORKER_NODE_ID", "n")
    monkeypatch.setenv("WORKER_TOKEN", "t")
    monkeypatch.setenv("WORKER_TAILSCALE_IP", "127.0.0.1")
    monkeypatch.setenv("CONTROLLER_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("WORKER_BACKENDS", "claude")
    agent_mod.main()


def test_worker_exits_before_registering_on_a_bad_cli_path(monkeypatch, tmp_path) -> None:
    missing = str(tmp_path / "claude")

    with pytest.raises(SystemExit) as exit_info:
        _worker_main(monkeypatch, missing)

    assert "CLAUDE_SDK_CLI_PATH" in str(exit_info.value.code)
    assert missing in str(exit_info.value.code)


def test_worker_starts_with_the_bundled_cli_when_unset(monkeypatch) -> None:
    with pytest.raises(_Started):
        _worker_main(monkeypatch, None)


def test_quota_readers_do_not_fall_back_from_a_missing_cli(tmp_path) -> None:
    from claude_agent_sdk import CLINotFoundError

    from src.services.claude_usage_control import (
        claude_code_version,
        read_claude_usage_raw_with_new_client,
    )

    missing = tmp_path / "claude"

    assert claude_code_version(cli_path=missing) is None
    with pytest.raises(CLINotFoundError):
        asyncio.run(read_claude_usage_raw_with_new_client(cli_path=missing, timeout=5))


# --- an unreadable SDK setting -----------------------------------------------


class _FakeSDKSession:
    made: list["_FakeSDKSession"] = []

    def __init__(self, key, cwd, model, proc_env, **kwargs) -> None:
        self.kwargs = kwargs
        self.effort = kwargs.get("effort")
        self.backend_session_id = "native-1"
        self._closed = False
        self._reader_ended = False
        _FakeSDKSession.made.append(self)

    def start(self) -> None:
        pass

    def close(self) -> None:
        self._closed = True

    def retire_if_quiescent(self) -> bool:
        self.close()
        return True

    def process_identity(self) -> None:
        return None

    def send(self, message: str, **kwargs: Any) -> Any:
        return SimpleNamespace(
            is_error=False, output="ok", backend_session_id="native-1", raw_ndjson=""
        )


def test_unreadable_sdk_settings_fail_the_turn_and_the_next_one_works(monkeypatch) -> None:
    _FakeSDKSession.made = []
    monkeypatch.setattr(cd, "_SDKSession", _FakeSDKSession)
    driver = cd.ClaudeSDKClientDriver()
    monkeypatch.setattr(driver, "_role_boot", lambda session: (None, None))
    monkeypatch.setattr(driver, "_manager_access", lambda session: None)
    session = SimpleNamespace(
        session_id="s", repo_path="/repo", effort="low", driver_type="", driver_status=""
    )

    def turn() -> ExecutionResult:
        return driver._run_turn(
            session,
            "m",
            turn=turn_control("u"),
            model=None,
            effort=session.effort,
            proc_env={},
        )

    def broken() -> None:
        raise OSError("settings store unreadable")

    assert turn().success is True
    # An effort change replaces the process: the failure must not lose it.
    session.effort = "high"
    with monkeypatch.context() as patched:
        patched.setattr("src.control.db.sdk_governor_ceilings", broken)
        failed = turn()

    assert failed.success is False
    assert "could not read the Claude SDK settings" in failed.errors[0]
    assert "settings store unreadable" in failed.errors[0]
    assert len(_FakeSDKSession.made) == 1 and not _FakeSDKSession.made[0]._closed
    assert turn().success is True
    assert _FakeSDKSession.made[1].kwargs["resume"] == "native-1"
