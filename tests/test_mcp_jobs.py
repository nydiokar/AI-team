from __future__ import annotations

from typing import Any


def test_watch_job_defaults_to_agent_followup(monkeypatch, tmp_path):
    from scripts import mcp_jobs

    payloads: list[dict[str, Any]] = []

    def _post_job(payload: dict[str, Any]) -> dict[str, Any]:
        payloads.append(payload)
        return {"job_id": "job_abc123"}

    monkeypatch.delenv("AI_TEAM_SESSION_ID", raising=False)
    monkeypatch.setenv("WORKER_NODE_ID", "Horse")
    monkeypatch.setenv("SESSION_ID", "sess_123")
    monkeypatch.setattr(mcp_jobs, "_post_job", _post_job)
    monkeypatch.chdir(tmp_path)

    text = mcp_jobs._watch_job({"command": "echo ok", "label": "noop"})

    assert payloads == [
        {
            "node_id": "Horse",
            "label": "noop",
            "command": "echo ok",
            "cwd": str(tmp_path),
            "session_id": "sess_123",
            "notify": True,
            "notify_agent": True,
            "expected_runtime_sec": None,
            "cache_heartbeat": "auto",
        }
    ]
    assert "Agent follow-up: yes" in text
    assert "Info tab" in text
    assert "Telegram" not in text


def test_whoami_reports_session_and_node(monkeypatch):
    """whoami (available to workers too) reports the caller's OWN session id + node
    from the env — no network, no arguments."""
    from scripts import mcp_jobs

    monkeypatch.delenv("NODE_ID", raising=False)
    monkeypatch.setenv("AI_TEAM_SESSION_ID", "sess_xyz")
    monkeypatch.setenv("WORKER_NODE_ID", "Horse")
    out = mcp_jobs._whoami({})
    assert "sess_xyz" in out and "Horse" in out


def test_whoami_without_identity(monkeypatch):
    from scripts import mcp_jobs

    monkeypatch.delenv("AI_TEAM_SESSION_ID", raising=False)
    monkeypatch.delenv("SESSION_ID", raising=False)
    out = mcp_jobs._whoami({})
    assert "not present" in out


def test_windows_sleep_command_is_normalized(monkeypatch):
    from scripts import mcp_jobs

    # Patch the module's own platform check — NOT the global os.name, which would
    # make pathlib build WindowsPath everywhere and crash on non-Windows CI.
    monkeypatch.setattr(mcp_jobs, "_is_windows", lambda: True)

    command = mcp_jobs._normalize_worker_command("echo Test job started && sleep 10 && echo done")

    assert "sleep 10" not in command
    assert 'powershell -NoProfile -Command "Start-Sleep -Seconds 10"' in command


def test_watch_job_rejects_oversized_command(monkeypatch):
    from scripts import mcp_jobs

    def _post_job(payload: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("invalid payload must not be posted")

    monkeypatch.setattr(mcp_jobs, "_post_job", _post_job)

    try:
        mcp_jobs._watch_job({"command": "x" * 8001, "label": "too big"})
    except ValueError as exc:
        assert "command is too long" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_job_result_resolves_caller_and_uses_bounded_id(monkeypatch):
    import json

    import pytest

    from scripts import mcp_jobs

    calls = []
    monkeypatch.setenv("AI_TEAM_SESSION_ID", "current")
    monkeypatch.setenv("SESSION_ID", "stale")
    monkeypatch.setenv("NODE_ID", "stale-node")
    monkeypatch.setenv("WORKER_NODE_ID", "worker-a")

    def post(payload, path="/jobs"):
        calls.append((payload, path))
        return {"status": "done", "consumed": True}

    monkeypatch.setattr(mcp_jobs, "_post_job", post)
    assert json.loads(mcp_jobs._job_result({"job_id": "job_123"}))["consumed"]
    assert calls == [({"session_id": "current", "node_id": "worker-a"}, "/jobs/job_123/result")]
    with pytest.raises(ValueError):
        mcp_jobs._job_result({"job_id": "../../other"})
    assert len(calls) == 1


def test_watch_job_prefers_canonical_identity_and_explains_consumption(monkeypatch):
    from scripts import mcp_jobs

    monkeypatch.setenv("AI_TEAM_SESSION_ID", "current")
    monkeypatch.setenv("SESSION_ID", "stale")
    monkeypatch.setenv("NODE_ID", "stale-node")
    monkeypatch.setenv("WORKER_NODE_ID", "worker-a")
    calls = []
    monkeypatch.setattr(mcp_jobs, "_post_job", lambda p: calls.append(p) or {"job_id": "job_123"})
    text = mcp_jobs._watch_job({"command": "echo test", "label": "test"})
    assert calls[0]["session_id"] == "current"
    assert calls[0]["node_id"] == "worker-a"
    assert "job_result" in text
    description = next(t["description"] for t in mcp_jobs._TOOLS if t["name"] == "watch_job")
    assert "turn ends immediately" not in description


def test_only_watch_job_loads_upfront_and_names_its_companions():
    from scripts import mcp_jobs

    tools = {tool["name"]: tool for tool in mcp_jobs._TOOLS}
    upfront = [n for n, t in tools.items() if t.get("_meta", {}).get("anthropic/alwaysLoad")]
    assert upfront == ["watch_job"]
    description = tools["watch_job"]["description"]
    assert "job_result" in description and "cancel_job" in description
    assert len(description) < 1200  # it is in the context of every Claude session
