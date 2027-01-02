"""#475 stage 2: a session's access level is enforced or refused at every layer.

Real pieces: a file-backed ``MeshDB``, ``SessionService``, managed admission and
activation, the task-server app, the worker's poll/claim/execute code, the Claude
adapter and driver, and the SDK's ``ClaudeAgentOptions``. Only the CLI process is
faked; no model is ever called.
"""

import asyncio
import contextlib
import dataclasses
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    SystemMessage,
    TextBlock,
)
from fastapi.testclient import TestClient

import src.control.db as db_mod
import src.control.node_registry as nr_mod
import src.control.task_server as ts
import src.core.test_guard as test_guard
import src.worker.agent as agent_mod
from src.backends import claude_access, claude_driver
from src.backends.claude_code import ClaudeCodeBackend
from src.backends.claude_driver import ClaudeSDKClientDriver, TurnOutcome
from src.control import turn_admission as ta
from src.control import turn_queue as tq
from src.control import turn_scheduler
from src.control.db import MeshDB
from src.core.access import AccessError, AccessLevel, AccessPolicy, parse_access
from src.core.interfaces import CodingBackend, Session, SessionStatus
from src.core.turn_liveness import turn_control
from src.orchestrator import TaskOrchestrator, _session_dispatch_payload
from src.services.session_service import SessionService
from src.services.session_store import SessionStore
from tests.test_turn_queue_carrier_integration import NODE, _ClientHTTP, _row, _worker
from tests.test_turn_queue_producer1 import _managed_rows, _setup
from tests.test_turn_queue_sdk_ownership import _FakeClient, _result, _start_fake_session

INIT_VERSION = "2.1.358"
_REAL_INHERITED = claude_access._inherited_env
_REAL_GET_OR_CREATE = ClaudeSDKClientDriver._get_or_create
# What the worker would pass down in these tests.
_WORKER_ENV = {
    "PATH": "/usr/bin",
    "HOME": "/home/worker",
    "ANTHROPIC_API_KEY": "key",
    "WORKER_TOKEN": "secret",
    "GATEWAY_TELEGRAM_BOT_TOKEN": "secret",
    "AI_TEAM_AGENT_CREDENTIAL_DIR": "/secret",
}


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #
@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())
    # No test reads the operator's ~/.claude.json or starts a CLI.
    monkeypatch.setattr(claude_driver, "_mcp_jobs_configured", lambda: True)
    monkeypatch.setattr(claude_driver, "_registered_manager_env", lambda: {})
    monkeypatch.setattr(claude_driver, "_read_spawn_settings", lambda: (None, None, None))
    monkeypatch.delenv("CLAUDE_NATIVE_SESSION_STATUS", raising=False)
    monkeypatch.setattr(test_guard, "assert_live_calls_allowed", lambda name: None)
    monkeypatch.setattr(claude_access, "_inherited_env", lambda: dict(_WORKER_ENV))


def _init(tools: list[str], **over: Any) -> SystemMessage:
    data = {
        "tools": tools,
        "mcp_servers": [],
        "permissionMode": "dontAsk",
        "claude_code_version": INIT_VERSION,
        "plugins": [{"name": "own", "path": "builtin"}],
        **over,
    }
    return SystemMessage(subtype="init", data=data)


@pytest.fixture()
def engine(monkeypatch):
    """The process boundary: ``start`` records the options the SDK would get and
    ``send`` answers without a CLI."""
    built: list[ClaudeAgentOptions] = []
    sent: list[str] = []

    def start(self) -> None:
        built.append(self._sdk_options())

    def send(self, message, **_kw):
        sent.append(message)
        return TurnOutcome(output="answer", backend_session_id="native-1", raw_ndjson="")

    monkeypatch.setattr(claude_driver._SDKSession, "start", start)
    monkeypatch.setattr(claude_driver._SDKSession, "send", send)
    return SimpleNamespace(built=built, sent=sent)


def _set_options(options: ClaudeAgentOptions) -> dict[str, Any]:
    """Every field of ``options`` that differs from the SDK default, so that a
    pin fails when ANY field is added to the build."""
    default = ClaudeAgentOptions()
    changed: dict[str, Any] = {}
    for field in dataclasses.fields(options):
        value = getattr(options, field.name)
        if field.name in ("stderr", "debug_stderr"):
            continue
        if value != getattr(default, field.name):
            changed[field.name] = value
    return changed


def _session(**over: Any) -> Session:
    base: dict[str, Any] = {
        "session_id": "s-1",
        "backend": "claude",
        "repo_path": "/tmp/repo",
        "status": SessionStatus.IDLE,
        "created_at": "2027-01-02T00:00:00+00:00",
        "updated_at": "2027-01-02T00:00:00+00:00",
    }
    return Session(**{**base, **over})


def _options_for(engine, session: Session, model: str | None = "sonnet") -> dict[str, Any]:
    driver = ClaudeSDKClientDriver()
    driver._get_or_create(session, model, None, {"PATH": "/bin", "SESSION_ID": session.session_id})
    return _set_options(engine.built[-1])


# --------------------------------------------------------------------------- #
# Policy
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "level,root",
    [
        ("", None),
        ("None", None),
        ("full", None),
        (0, None),
        (False, None),
        ([], None),
        ({"level": "none"}, None),
        (None, "/srv/x"),
        ("none", "/srv/x"),
        ("web", "/srv/x"),
        ("read", None),
        ("read", "relative/path"),
        ("read", "/srv/../etc"),
        ("read", "/srv//x"),
        ("read", "/"),
    ],
)
def test_unreadable_level_raises_and_is_never_ordinary(level, root):
    with pytest.raises(AccessError):
        parse_access(level, root)


def test_only_an_absent_level_is_ordinary():
    assert parse_access(None) is None
    assert parse_access("none") == AccessPolicy(level=AccessLevel.NONE)
    assert parse_access("read", "/srv/x").read_root == "/srv/x"


# --------------------------------------------------------------------------- #
# Options: restricted
# --------------------------------------------------------------------------- #
_RESTRICTED_ENV = {
    "PATH": "/bin",
    "WORKER_TOKEN": "",
    "GATEWAY_TELEGRAM_BOT_TOKEN": "",
    "AI_TEAM_AGENT_CREDENTIAL_DIR": "",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
}


def _restricted_pin(cwd: str, tools: list[str], allowed: list[str]) -> dict[str, Any]:
    pin: dict[str, Any] = {
        "cwd": cwd,
        "tools": tools,
        "permission_mode": "dontAsk",
        "strict_mcp_config": True,
        "setting_sources": [],
        "verbatim_prompts": True,
        "env": _RESTRICTED_ENV,
        "max_buffer_size": claude_driver._STREAM_BUFFER_BYTES,
        "model": "sonnet",
        "extra_args": {"replay-user-messages": None},
    }
    if allowed:
        pin["allowed_tools"] = allowed
    return pin


@pytest.mark.parametrize(
    "level,tools",
    [("none", []), ("web", ["WebSearch"])],
)
def test_restricted_options_are_exactly_these(engine, level, tools):
    # A Case role, a role boot and capabilities on the row change nothing.
    session = _session(access=level, case_role="manager", role_boot="worker")
    driver = ClaudeSDKClientDriver()
    driver.provision_sender_capability("s-1", "sender-secret")
    driver.provision_case_capability("s-1", "case-secret", birth=True)
    driver._get_or_create(session, "sonnet", None, {"PATH": "/bin", "SESSION_ID": "s-1"})
    assert _set_options(engine.built[-1]) == _restricted_pin("/tmp/repo", tools, tools)
    assert driver._manager_access(session) is None


def test_read_options_are_exactly_these(engine, tmp_path):
    root = os.path.realpath(tmp_path)
    got = _options_for(engine, _session(access="read", access_read_root=root))
    hooks = got.pop("hooks")
    assert got == _restricted_pin(root, ["Read", "Grep", "Glob"], [])
    assert list(hooks) == ["PreToolUse"]
    (matcher,) = hooks["PreToolUse"]
    assert matcher.matcher is None and len(matcher.hooks) == 1


# --------------------------------------------------------------------------- #
# Options: ordinary, Manager and Worker sessions are what origin/main built
# --------------------------------------------------------------------------- #
# Literal lists taken from the origin/main build, so that adding a tool or an MCP
# server to any of these sessions fails here.
_BASE_TOOLS = ["Read", "Edit", "MultiEdit", "LS", "Grep", "Glob", "Bash"] + [
    f"mcp__jobs__{name}"
    for name in ("whoami", "watch_job", "job_result", "cancel_job", "assignment_disposition")
]
_MANAGER_TOOLS = [
    f"mcp__manager__{name}"
    for name in (
        "list_nodes dispatch_worker wait_for_worker whoami check_inbox open_case "
        "revise_case_contract get_case read_session_history close_case record_review "
        "reconcile_waits arm_wait_group get_case_brief resume_assignment publish_spec "
        "publish_artifact record_spec_review decompose_case release_worker"
    ).split()
]
_SENDER_TOOLS = [
    f"mcp__ai_team_sender__{name}"
    for name in ("send_instruction", "discover_peers", "request_capacity", "capacity_status")
]


@pytest.mark.parametrize(
    "over,granted,role_tools,servers,capable",
    [
        pytest.param({}, False, [], [], False, id="ordinary"),
        pytest.param({"case_role": "worker"}, False, [], [], False, id="joined-worker"),
        pytest.param({"case_role": "manager"}, True, _MANAGER_TOOLS, ["manager"], False, id="mgr"),
        pytest.param(
            {"case_role": "manager"},
            True,
            _MANAGER_TOOLS + _SENDER_TOOLS,
            ["ai_team_sender", "manager"],
            True,
            id="manager-case",
        ),
        pytest.param({"role_boot": "worker"}, True, [], [], False, id="worker"),
        pytest.param(
            {"role_boot": "worker", "case_role": "worker"},
            True,
            ["mcp__manager__submit_case_evidence", *_SENDER_TOOLS],
            ["ai_team_sender", "manager"],
            True,
            id="worker-case",
        ),
    ],
)
def test_unrestricted_session_options_are_unchanged(
    engine, monkeypatch, over, granted, role_tools, servers, capable
):
    monkeypatch.setattr(os, "environ", {})
    session = _session(**over)
    driver = ClaudeSDKClientDriver()
    if capable:
        driver.provision_case_capability("s-1", "cap")
        driver.provision_sender_capability("s-1", "snd")
    driver._get_or_create(session, "sonnet", None, {"PATH": "/bin", "SESSION_ID": "s-1"})
    got = _set_options(engine.built[-1])
    assert sorted(got.pop("mcp_servers", {})) == servers
    expected: dict[str, Any] = {
        "cwd": "/tmp/repo",
        "allowed_tools": _BASE_TOOLS + role_tools,
        "permission_mode": "bypassPermissions",
        "env": {"PATH": "/bin", "SESSION_ID": "s-1"},
        "max_buffer_size": claude_driver._STREAM_BUFFER_BYTES,
        "model": "sonnet",
        "extra_args": {"replay-user-messages": None},
    }
    if granted:
        system_prompt, _tools = driver._role_boot(session)
        assert system_prompt is not None
        expected |= {"system_prompt": system_prompt, "setting_sources": ["user", "project"]}
    assert got == expected


# --------------------------------------------------------------------------- #
# Whole path: service → row → admission → claim route → worker → SDK options
# --------------------------------------------------------------------------- #
def _gateway(tmp_path, monkeypatch) -> tuple[MeshDB, TaskOrchestrator]:
    db, o = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ts, "get_db", lambda: db)
    monkeypatch.setattr(nr_mod, "_registry", nr_mod.NodeRegistry())
    monkeypatch.setattr(ts, "_worker_token", lambda: "tok")
    return db, o


def _claude_worker(tmp_path, *, unproven: bool = False):
    http = _ClientHTTP(TestClient(ts.app))
    w = _worker(tmp_path, http, managed=False)
    w._backends = {"claude": ClaudeCodeBackend("sdk")}
    w.cfg.offer_unproven_access = unproven
    w._register()
    return w, http


def _create(o: TaskOrchestrator, **kw: Any):
    return SessionService(o.session_store).create_session(
        backend="claude", repo_path=kw.pop("repo_path", "/tmp/repo"), node_id=NODE, **kw
    )


def _submit(o: TaskOrchestrator, session_id: str, **kw: Any):
    return asyncio.run(
        o.submit_instruction(
            description="untrusted text @/etc/passwd",
            session_id=session_id,
            cwd="/tmp/repo",
            source="web_session",
            **kw,
        )
    )


def _activate(db: MeshDB, o: TaskOrchestrator):
    return asyncio.run(
        turn_scheduler.run_scheduler_pass(
            db,
            o._prepare_managed_turn,
            allowance=ta.SharedWaitingAllowance(),
            recover_lineage=o._recover_managed_lineage,
            void_lineage=o._void_withdrawn_lineage_async,
        )
    )


def _work(w, task_id: str) -> None:
    async def run() -> None:
        (row,) = [r for r in await w._fetch_pending() if r["id"] == task_id]
        await w._handle_task(row)

    asyncio.run(run())


def test_whole_path_builds_the_restricted_options(tmp_path, monkeypatch, engine):
    db, o = _gateway(tmp_path, monkeypatch)
    w, _http = _claude_worker(tmp_path)
    assert db.node_offers_access(NODE, "claude", "none")
    assert db.node_offers_access(NODE, "claude", "web")
    assert db.node_offers_access(NODE, "claude", "read")  # Linux live check passed.

    created = _create(o, access="none", model="sonnet")
    assert created.ok, created.reason
    sid = created.session.session_id
    assert SessionStore().get(sid).access == "none"
    tid = _submit(o, sid)
    assert _activate(db, o).activated == 1
    _work(w, tid)

    assert _row(db, tid)["status"] == "completed", _row(db, tid)["error"]
    assert engine.sent == ["untrusted text @/etc/passwd"]
    (options,) = engine.built
    assert options.tools == [] and options.allowed_tools == []
    assert options.permission_mode == "dontAsk" and options.strict_mcp_config is True
    assert options.setting_sources == [] and options.verbatim_prompts is True
    assert options.mcp_servers == {} and options.system_prompt is None


def test_json_mirror_keeps_the_level_when_the_database_is_gone(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    sid = _create(o, access="web").session.session_id
    monkeypatch.setattr(db_mod, "get_db", lambda: None)
    assert SessionStore().get(sid).access == "web"


def test_a_save_cannot_change_the_level(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    sid = _create(o, access="none").session.session_id
    stored = o.session_store.get(sid)
    stored.access = None
    stored.last_summary = "changed"
    o.session_store.save(stored)
    stored.access = "read"
    db.upsert_session(stored)
    row = db.get_session(sid)
    assert row["access"] == "none" and row["last_summary"] == "changed"


def test_create_refuses_a_level_it_cannot_read(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    before = len(db.list_sessions())
    for kw in (
        {"access": ""},
        {"access": "full"},
        {"access": "read"},
        {"access": "none", "role_boot": "worker"},
        {"access_read_root": "/srv/x"},
    ):
        result = _create(o, **kw)
        assert not result.ok and result.reason == "invalid_access", kw
    assert len(db.list_sessions()) == before


def test_continuing_a_restricted_session_cannot_widen_it(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    sid = _create(o, access="none").session.session_id
    for kw in ({}, {"access": "web"}):
        result = _create(o, continued_from=sid, **kw)
        assert not result.ok and result.reason == "access_widening", kw
    assert _create(o, continued_from=sid, access="none").ok


# --------------------------------------------------------------------------- #
# Advertising, admission, claim
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("offered", [None, {}, {"claude": ["web"]}, {"codex": ["none"]}])
def test_admission_refuses_a_level_no_carrier_offers_and_stores_nothing(
    tmp_path, monkeypatch, offered
):
    db, o = _gateway(tmp_path, monkeypatch)
    sid = _create(o, access="none").session.session_id
    db.upsert_node(
        node_id=NODE,
        tailscale_ip="",
        api_port=1,
        backends=["claude"],
        max_concurrent=1,
        managed_backends=["claude"],
        access_levels=offered,
        incarnation_id="inc-1",
    )
    before = db._conn().execute("SELECT COUNT(*) FROM mesh_tasks").fetchone()[0]
    with pytest.raises(tq.AccessUnavailableError) as refused:
        _submit(o, sid)
    assert refused.value.status_code == 409 and refused.value.code == "access_unavailable"
    assert db._conn().execute("SELECT COUNT(*) FROM mesh_tasks").fetchone()[0] == before
    assert o.session_store.get(sid).last_user_message == ""


def test_a_restricted_turn_is_not_queued_for_an_offline_carrier(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    _claude_worker(tmp_path)
    sid = _create(o, access="none").session.session_id
    db._conn().execute("UPDATE nodes SET status = 'offline' WHERE node_id = ?", (NODE,))
    with pytest.raises(tq.AccessUnavailableError):
        _submit(o, sid)
    assert _managed_rows(db) == []


def test_a_downgrade_before_activation_withdraws_the_turn(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    _claude_worker(tmp_path)
    tid = _submit(o, _create(o, access="none").session.session_id)
    db._conn().execute("UPDATE nodes SET access_levels = '{}' WHERE node_id = ?", (NODE,))
    _activate(db, o)
    assert _row(db, tid)["status"] == "withdrawn"


@pytest.mark.parametrize("old_worker", [True, False])
def test_a_downgrade_between_admission_and_claim_is_refused_in_the_claim(
    tmp_path, monkeypatch, engine, old_worker
):
    db, o = _gateway(tmp_path, monkeypatch)
    w, http = _claude_worker(tmp_path)
    tid = _submit(o, _create(o, access="none").session.session_id)
    assert _activate(db, o).activated == 1
    if old_worker:  # registers exactly as a worker from before this change
        http.post(
            "/nodes/register",
            {
                "node_id": NODE,
                "incarnation_id": "inc-1",
                "capabilities": {
                    "backends": ["claude"],
                    "queue_protocols": [0, 1],
                    "managed_backends": ["claude"],
                },
            },
        )
    else:
        w._backends["claude"].access_levels = lambda unproven=False: ("web",)
        w._register()
    _work(w, tid)
    row = _row(db, tid)
    assert row["status"] == "withdrawn", row["status"]
    assert row["blocked_reason"].startswith("access_unavailable")
    assert engine.built == [] and engine.sent == []
    assert db.get_active_turn(row["session_id"]) is None


@pytest.mark.parametrize(
    "sent",
    [{}, {"access": None}, {"access": ""}, {"access": "web"}, {"access": "none "}],
)
def test_claim_refuses_a_payload_that_lost_or_changed_the_level(tmp_path, monkeypatch, sent):
    db, o = _gateway(tmp_path, monkeypatch)
    _claude_worker(tmp_path)
    tid = _submit(o, _create(o, access="none").session.session_id)
    assert _activate(db, o).activated == 1
    db._conn().execute(
        "UPDATE mesh_tasks SET payload = json_set("
        "json_remove(payload, '$.session.access'), '$.session.x', 1) WHERE id = ?",
        (tid,),
    )
    for key, value in sent.items():
        db._conn().execute(
            f"UPDATE mesh_tasks SET payload = json_set(payload, '$.session.{key}', ?) WHERE id = ?",
            (value, tid),
        )
    with pytest.raises(tq.AccessUnavailableError):
        db.claim_turn(tid, NODE, "worker_daemon", "inc-1")
    assert _row(db, tid)["status"] == "withdrawn"


def test_no_case_sender_or_assignment_authority(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    _claude_worker(tmp_path)
    sid = _create(o, access="none").session.session_id
    db.set_session_case(sid, "case-1", "manager")
    assert db.get_session(sid)["current_case_id"] is None
    for extra in ({"flow_run_id": "case-1"}, {"expected_deliverable": "x"}):
        with pytest.raises(tq.ScopeForbiddenError):
            db.enqueue_turn(
                task_id="t-case",
                session_id=sid,
                backend="claude",
                payload={"prompt": "p"},
                turn_source="system",
                machine_id=NODE,
                **extra,
            )
    tid = _submit(o, sid)
    assert _activate(db, o).activated == 1
    token = db.claim_turn(tid, NODE, "worker_daemon", "inc-1")
    assert db.issue_sender_capability(tid, str(token), NODE, "inc-1") is None
    assert db.issue_case_capability_for_claim(tid, str(token), NODE, "inc-1") is None


@pytest.mark.parametrize("restricted", [True, False])
def test_claim_hands_out_no_authority_even_if_earlier_refusals_fail(
    tmp_path, monkeypatch, restricted
):
    """A Manager role and an assignment forced onto the rows with plain SQL. The
    unrestricted run shows that the same state does earn both credentials."""
    db, o = _gateway(tmp_path, monkeypatch)
    _claude_worker(tmp_path)
    sid = _create(o, **({"access": "none"} if restricted else {})).session.session_id
    tid = _submit(o, sid)
    assert _activate(db, o).activated == 1
    db._conn().execute("UPDATE sessions SET case_role = 'manager' WHERE session_id = ?", (sid,))
    db._conn().execute(
        "UPDATE mesh_tasks SET turn_source = 'human', actor_identity = 'operator:web:t', "
        "assignment_id = 'a-1' WHERE id = ?",
        (tid,),
    )
    token = db.claim_turn(tid, NODE, "worker_daemon", "inc-1")
    grant = db.issue_case_capability_for_claim(tid, str(token), NODE, "inc-1")
    assert (grant is None) is restricted
    assert ("turn_proof" in str(token.payload["prompt"])) is not restricted


def test_the_bulk_session_writer_keeps_the_level(tmp_path, monkeypatch):
    db, _o = _gateway(tmp_path, monkeypatch)
    db.upsert_session(_session(session_id="imported", access="read", access_read_root="/srv/x"))
    row = db.get_session("imported")
    assert (row["access"], row["access_read_root"]) == ("read", "/srv/x")


def test_a_restricted_session_cannot_be_compacted(tmp_path, monkeypatch, engine):
    db, o = _gateway(tmp_path, monkeypatch)
    _claude_worker(tmp_path)
    session = _create(o, access="none").session
    with pytest.raises(tq.AccessUnavailableError):
        asyncio.run(o._admit_managed_compaction(session, None))
    result = ClaudeSDKClientDriver().compact_session(session, turn=turn_control("c"))
    assert result.error_class == "access_unavailable" and engine.built == []
    assert _managed_rows(db) == []


# --------------------------------------------------------------------------- #
# The worker: every path that is not a claimed turn on an enforcing adapter
# --------------------------------------------------------------------------- #
class _NoLevels(CodingBackend):
    """OpenCode, Codex before its translation, or any older adapter."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    def create_session(self, session, **_kw):
        self.ran.append("create")

    def resume_session(self, session, message, **_kw):
        self.ran.append("resume")

    def compact_session(self, session, **_kw):
        self.ran.append("compact")

    def run_oneoff(self, cwd, message, **_kw):
        self.ran.append("oneoff")

    def cancel(self, session):
        pass

    def close(self, session):
        pass


class _AllLevels(_NoLevels):
    def access_levels(self, *, unproven=False):
        return ("none", "web", "read")


def _execute(action: str, session: dict[str, Any], backend, *, claimed=True, name="claude"):
    ownership = tq.ManagedTurnOwnership(
        task_id="t", session_id="s", node_id=NODE, claim_token="k", turn_uuid="u"
    )
    row = {
        "id": "t",
        "backend": name,
        "action": action,
        "payload": {"prompt": "p", "session": {"session_id": "s", "backend": name, **session}},
    }
    return asyncio.run(
        agent_mod._execute_task(row, {name: backend}, ownership=ownership if claimed else None)
    )


@pytest.mark.parametrize("name", ["claude", "codex", "opencode", "opencode-server"])
@pytest.mark.parametrize("action", ["create_session", "resume_session"])
def test_an_adapter_without_the_level_is_never_called(name, action):
    backend = _NoLevels()
    out = _execute(action, {"access": "none"}, backend, name=name)
    assert out["error_class"] == "access_unavailable" and backend.ran == []


@pytest.mark.parametrize("level", ["", "full", 1, False, [], {}])
def test_an_unreadable_level_in_the_payload_runs_nothing(level):
    backend = _AllLevels()
    out = _execute("create_session", {"access": level}, backend)
    assert not out["success"] and backend.ran == []
    assert out["error_class"] == "access_unavailable"


@pytest.mark.parametrize(
    "action,claimed",
    [
        ("compact_session", True),
        ("run_oneoff", False),
        ("create_session", False),
        ("resume_session", False),
    ],
)
def test_other_engine_paths_refuse_a_restricted_session(action, claimed):
    backend = _AllLevels()
    out = _execute(action, {"access": "none"}, backend, claimed=claimed)
    assert not out["success"] and backend.ran == []


def test_the_worker_refuses_a_level_lost_while_rebuilding(monkeypatch):
    real = agent_mod._make_session_from_payload

    def lossy(payload):
        session = real(payload)
        session.access = None
        return session

    monkeypatch.setattr(agent_mod, "_make_session_from_payload", lossy)
    backend = _AllLevels()
    out = _execute("create_session", {"access": "none"}, backend)
    assert out["error_class"] == "access_unavailable" and backend.ran == []


def test_linux_proven_access_is_offered_by_default(monkeypatch):
    backend = ClaudeCodeBackend("sdk")
    monkeypatch.setattr(claude_access.sys, "platform", "linux")
    assert backend.access_levels() == ("none", "web", "read")
    assert backend.access_levels(unproven=True) == ("none", "web", "read")
    monkeypatch.setattr(claude_access.sys, "platform", "darwin")
    assert backend.access_levels() == ("none", "web")
    assert backend.access_levels(unproven=True) == ("none", "web", "read")
    assert _NoLevels().access_levels(unproven=True) == ()


def test_the_unproven_setting_is_read_from_the_environment(monkeypatch):
    from src.worker.config import WorkerConfig

    for key, value in {
        "WORKER_NODE_ID": "n",
        "WORKER_TOKEN": "t",
        "WORKER_TAILSCALE_IP": "127.0.0.1",
        "CONTROLLER_URL": "http://c",
        "WORKER_BACKENDS": "claude",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("WORKER_OFFER_UNPROVEN_ACCESS", raising=False)
    assert WorkerConfig.from_env().offer_unproven_access is False
    monkeypatch.setenv("WORKER_OFFER_UNPROVEN_ACCESS", "1")
    assert WorkerConfig.from_env().offer_unproven_access is True


def test_dispatch_payload_carries_an_unreadable_level_unchanged():
    payload = _session_dispatch_payload(_session(access=""))
    assert payload["access"] == ""
    assert agent_mod._make_session_from_payload({"session": payload}).access == ""


# --------------------------------------------------------------------------- #
# Driver: refusals and later turns
# --------------------------------------------------------------------------- #
def test_the_driver_refuses_an_unknown_level_and_starts_nothing(engine):
    driver = ClaudeSDKClientDriver()
    for level in ("", "full", 0):
        with pytest.raises(AccessError):
            driver._get_or_create(_session(access=level), None, None, {})
    assert engine.built == []


def test_later_turns_keep_the_level_and_cannot_widen_it(engine):
    driver = ClaudeSDKClientDriver()
    session = _session(access="none", backend_session_id="native-1")
    first = driver._get_or_create(session, "sonnet", None, {})
    # A model change reuses the process; an effort change and a dead process
    # respawn, both resuming under the same level.
    assert driver._get_or_create(session, "opus", None, {}) is first
    driver._get_or_create(session, "sonnet", "high", {})
    driver._sessions["s-1"]._closed = True
    driver._get_or_create(session, "sonnet", "high", {})
    assert [o.tools for o in engine.built] == [[], [], []]
    assert engine.built[-1].permission_mode == "dontAsk"
    # A Case or role attached later adds nothing.
    session.case_role = "manager"
    assert driver._role_boot(session) == (None, None)
    for lost in (None, "web"):
        with pytest.raises(claude_driver.PolicyNotEnforcedError):
            driver._get_or_create(_session(access=lost), "sonnet", "high", {})
    assert len(engine.built) == 3


def test_a_configured_old_cli_is_refused_before_it_starts(engine, tmp_path, monkeypatch):
    cli = tmp_path / "claude"
    cli.write_text("#!/bin/sh\necho '2.1.247 (Claude Code)'\n")
    cli.chmod(0o755)
    monkeypatch.setattr(claude_driver, "_read_spawn_settings", lambda: (None, None, str(cli)))
    result = ClaudeSDKClientDriver().send_turn(_session(access="none"), "p", turn=turn_control("u"))
    assert result.error_class == "policy_not_enforced" and engine.built == []


def test_a_read_folder_reached_through_a_symlink_is_refused(engine, tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    for root in (tmp_path / "link", tmp_path / "missing"):
        result = ClaudeSDKClientDriver().send_turn(
            _session(access="read", access_read_root=str(root)), "p", turn=turn_control("u")
        )
        assert result.error_class == "policy_not_enforced" and not result.output
    assert engine.built == []


# --------------------------------------------------------------------------- #
# The init message, checked on every turn through the real reader
# --------------------------------------------------------------------------- #
SECRET = "SECRET-FROM-AN-UNCONFINED-TURN"


def _say(text: str) -> AssistantMessage:
    return AssistantMessage(
        content=[TextBlock(text=text)],
        model="claude-sonnet",
        usage={"input_tokens": 1, "output_tokens": 1},
        session_id="sid-1",
    )


@contextlib.contextmanager
def _restricted_process(level: str, monkeypatch, *turns):
    """A real ``_SDKSession`` reader over a scripted CLI stream."""
    fake = _FakeClient()
    sess = _start_fake_session(fake)
    sess.access = AccessPolicy(level=AccessLevel(level))
    killed: list[int] = []
    monkeypatch.setattr(
        claude_driver,
        "process_tree_snapshot",
        lambda pid: [SimpleNamespace(kill=lambda: killed.append(pid))],
    )
    for index, frames in enumerate(turns):
        fake.replies[f"q{index}"] = list(frames)
    proactive: list[Any] = []
    sess._on_proactive = lambda key, outcome: proactive.append(outcome)
    driver = ClaudeSDKClientDriver()
    driver._sessions["key"] = sess
    monkeypatch.setattr(ClaudeSDKClientDriver, "_get_or_create", lambda self, *a, **k: sess)
    seen_usage: list[Any] = []

    def ask(index: int):
        sink = SimpleNamespace(emit_deferred=seen_usage.append)
        context = SimpleNamespace(
            session_id="key",
            turn_id=f"t{index}",
            node_id="n",
            backend="claude",
            model="sonnet",
            invocation_id="i",
        )
        return driver._run_turn(
            _session(session_id="key", access=level),
            f"q{index}",
            turn=turn_control(f"u{index}", stall_override=5),
            model=None,
            effort=None,
            proc_env={},
            telemetry_context=context,
            telemetry_sink=sink,
        )

    try:
        yield SimpleNamespace(
            ask=ask,
            driver=driver,
            sess=sess,
            fake=fake,
            killed=killed,
            usage=seen_usage,
            proactive=proactive,
        )
    finally:
        sess._closed = True


def _good_turn(level: str = "web"):
    tools = list(claude_access.CLAUDE_TOOLS[AccessLevel(level)])
    return [_init(tools), _say("fine"), _result("fine")]


def test_a_checked_turn_is_served(monkeypatch):
    with _restricted_process("web", monkeypatch, _good_turn(), _good_turn()) as p:
        assert p.ask(0).output == "fine"
        assert p.ask(1).output == "fine"
        assert p.killed == []


@pytest.mark.parametrize(
    "frames",
    [
        pytest.param([_init(["WebSearch", "Bash"])], id="extra-tool"),
        pytest.param([_init([])], id="missing-tool"),
        pytest.param([_init(["WebSearch", "StructuredOutput"])], id="schema-tool-without-schema"),
        pytest.param([_init(["WebSearch"], mcp_servers=[{"name": "jobs"}])], id="mcp"),
        pytest.param([_init(["WebSearch"], permissionMode="bypassPermissions")], id="mode"),
        pytest.param([_init(["WebSearch"], claude_code_version="2.1.100")], id="old-cli"),
        pytest.param([SystemMessage(subtype="init", data={})], id="empty-init"),
        pytest.param([], id="no-init"),
        pytest.param([_say(SECRET), _init(["WebSearch"])], id="late-init"),
        pytest.param(
            [_init(["WebSearch"], plugins=[{"name": "p", "path": "/home/x/plugin"}])], id="plugin"
        ),
        pytest.param([_init(["WebSearch"], plugins=None)], id="no-plugin-list"),
    ],
)
def test_a_turn_without_a_proven_policy_returns_nothing(monkeypatch, frames):
    turn = [*frames, _say(SECRET), _result(SECRET)]
    with _restricted_process("web", monkeypatch, turn) as p:
        result = p.ask(0)
        assert not result.success and result.error_class == "policy_not_enforced"
        assert SECRET not in repr(result)
        assert result.output == "" and result.raw_stdout == "" and not result.backend_session_id
        assert SECRET not in repr(p.usage) and p.usage == []
        assert p.sess._closed and p.killed, "the process was not stopped at once"
        assert p.proactive == []


def test_the_next_turn_is_checked_again(monkeypatch):
    second = [_say(SECRET), _result(SECRET)]  # the first turn's init does not count
    with _restricted_process("web", monkeypatch, _good_turn(), second) as p:
        assert p.ask(0).success
        result = p.ask(1)
        assert result.error_class == "policy_not_enforced" and SECRET not in repr(result)


def test_unsolicited_output_of_a_restricted_session_is_dropped(monkeypatch):
    with _restricted_process("none", monkeypatch, _good_turn("none")) as p:
        assert p.ask(0).success
        for frame in (_init([]), _say(SECRET), _result(SECRET)):
            p.sess._loop.call_soon_threadsafe(p.fake.q.put_nowait, frame)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.2), p.sess._loop).result(timeout=5)
        assert p.proactive == []


def test_structured_output_is_expected_only_with_a_schema():
    policy = AccessPolicy(level=AccessLevel.NONE)
    data = _init(["StructuredOutput"]).data
    assert claude_access.init_violation(data, policy, structured_output=True) is None
    assert claude_access.init_violation(data, policy) is not None


def test_a_restricted_turn_takes_no_worktree_snapshot(monkeypatch, engine, tmp_path):
    from src.backends import claude_code

    seen: list[str] = []
    monkeypatch.setattr(claude_code, "_snapshot_worktree", lambda cwd: seen.append(cwd) or {})
    ClaudeCodeBackend("sdk").resume_session(_session(access="none"), "p", turn=turn_control("u"))
    assert seen == []


# --------------------------------------------------------------------------- #
# read: the path rule
# --------------------------------------------------------------------------- #
@pytest.fixture()
def folder(tmp_path):
    base = Path(os.path.realpath(tmp_path))
    root = base / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "a.txt").write_text("a")
    (base / "outside").mkdir()
    (base / "outside" / "secret").write_text("s")
    (base / "root-sibling").mkdir()
    (root / "way-out").symlink_to(base / "outside")
    (root / "file-out").symlink_to(base / "outside" / "secret")
    (root / "way-in").symlink_to(root / "sub")
    return str(root)


@pytest.mark.parametrize(
    "tool,tool_input",
    [
        ("Read", {"file_path": "sub/a.txt"}),
        ("Read", {"file_path": "{root}/sub/a.txt"}),
        ("Read", {"file_path": "way-in/a.txt"}),
        ("Grep", {"pattern": r"\.\./"}),
        ("Grep", {"pattern": "a", "path": "sub", "glob": "*.{txt,md}"}),
        ("Glob", {"pattern": "**/*.txt"}),
        ("Glob", {"pattern": "sub/*", "path": "{root}"}),
    ],
)
def test_read_allows_paths_inside_the_folder(folder, tool, tool_input):
    tool_input = {k: v.replace("{root}", folder) for k, v in tool_input.items()}
    assert claude_access.read_refusal(folder, tool, tool_input) is None


@pytest.mark.parametrize(
    "tool,tool_input",
    [
        ("Read", {"file_path": "/etc/passwd"}),
        ("Read", {"file_path": "../outside/secret"}),
        ("Read", {"file_path": "{root}/../outside/secret"}),
        ("Read", {"file_path": "{root}-sibling/x"}),
        ("Read", {"file_path": "way-out/secret"}),
        ("Read", {"file_path": "file-out"}),
        ("Read", {"file_path": "~/.ssh/id_rsa"}),
        ("Read", {"file_path": " /etc/passwd"}),
        ("Read", {"file_path": ""}),
        ("Read", {}),
        ("Grep", {"pattern": "a", "path": "/etc"}),
        ("Grep", {"pattern": "a", "path": ".."}),
        ("Grep", {"pattern": "a", "path": "way-out"}),
        ("Grep", {"pattern": "a", "path": "file-out"}),
        ("Grep", {"pattern": "--follow"}),
        ("Grep", {"pattern": "a", "glob": "../outside/*"}),
        ("Grep", {"pattern": "a", "glob": "/etc/*"}),
        ("Glob", {"pattern": "*", "path": "/"}),
        ("Glob", {"pattern": "*", "path": "way-out"}),
        ("Glob", {"pattern": "/etc/*"}),
        ("Glob", {"pattern": "../*"}),
        ("Glob", {"pattern": "sub/../../outside/*"}),
        ("Glob", {"pattern": "*/../../outside/*"}),
        ("Grep", {"pattern": "a", "glob": "**/../../outside/*"}),
        ("Glob", {"pattern": "way-out/*"}),
        ("Glob", {"pattern": "way-out/**/*"}),
        ("Glob", {"pattern": "~/*"}),
        ("Glob", {"pattern": "{sub,/etc}/*"}),
        ("Glob", {"pattern": "{.,.}./outside/*"}),
        ("Glob", {"pattern": "\\.\\./*"}),
        ("Glob", {"pattern": None}),
        ("Bash", {"command": "id"}),
        ("WebSearch", {"query": "q"}),
        ("Read", "not a dict"),
    ],
)
def test_read_refuses_anything_outside_the_folder(folder, tool, tool_input):
    if isinstance(tool_input, dict):
        tool_input = {
            k: v.replace("{root}", folder) if isinstance(v, str) else v
            for k, v in tool_input.items()
        }
    assert claude_access.read_refusal(folder, tool, tool_input)


def test_the_hook_answers_every_call_and_denies_on_error(folder, monkeypatch):
    hook = claude_access.read_hook(AccessPolicy(level=AccessLevel.READ, read_root=folder))

    def decide(payload: Any) -> str:
        answer = asyncio.run(hook(payload, "id", None))
        return answer["hookSpecificOutput"]["permissionDecision"]

    assert decide({"tool_name": "Read", "tool_input": {"file_path": "sub/a.txt"}}) == "allow"
    assert decide({"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}}) == "deny"
    assert decide(None) == "deny"
    monkeypatch.setattr(claude_access, "read_refusal", lambda *a, **kwargs: 1 / 0)
    assert decide({"tool_name": "Read", "tool_input": {"file_path": "sub/a.txt"}}) == "deny"


@pytest.mark.parametrize(
    "tool,tool_input",
    [
        ("Bash", {"command": "id"}),
        ("Write", {"file_path": "new.txt", "content": "x"}),
        ("mcp__private__tool", {}),
        ("structuredoutput", {}),
        ("Read", {"file_path": "../outside/secret"}),
    ],
)
def test_schema_read_hook_allows_only_the_exact_structured_output_tool(folder, tool, tool_input):
    policy = AccessPolicy(level=AccessLevel.READ, read_root=folder)
    schema_hook = claude_access.read_hook(policy, structured_output=True)
    ordinary_hook = claude_access.read_hook(policy)

    def decision(hook, name, value):
        answer = asyncio.run(hook({"tool_name": name, "tool_input": value}, "id", None))
        return answer["hookSpecificOutput"]["permissionDecision"]

    assert decision(schema_hook, "StructuredOutput", {}) == "allow"
    assert decision(schema_hook, tool, tool_input) == "deny"
    assert decision(ordinary_hook, "StructuredOutput", {}) == "deny"


# --------------------------------------------------------------------------- #
# Review findings (.ai/dispatch/evidence/A131_STAGE2_REVIEW.md)
# --------------------------------------------------------------------------- #
def test_b1_the_json_seed_keeps_the_level(tmp_path, monkeypatch):
    from scripts.seed_db_from_json import _DictSession

    db, o = _gateway(tmp_path, monkeypatch)
    sid = _create(o, access="none").session.session_id
    mirror = o.session_store._to_dict(o.session_store.get(sid))
    mirror["session_id"] = "restored"
    db.upsert_session(_DictSession(mirror))
    assert db.get_session("restored")["access"] == "none"


def test_b1_an_object_without_a_level_is_not_stored_as_ordinary(tmp_path, monkeypatch):
    db, _o = _gateway(tmp_path, monkeypatch)
    incomplete = SimpleNamespace(**{**_session().__dict__, "session_id": "incomplete"})
    del incomplete.access
    with pytest.raises(AttributeError):
        db.upsert_session(incomplete)
    assert db.get_session("incomplete") is None


def test_b2_the_same_process_is_not_respawned(monkeypatch):
    bad = [_say(SECRET), _result(SECRET)]  # no init for this turn
    with _restricted_process("web", monkeypatch, _good_turn(), bad) as p:
        assert p.ask(0).success
        assert p.ask(1).error_class == "policy_not_enforced"
        spawned: list[str] = []
        monkeypatch.setattr(
            claude_driver._SDKSession, "start", lambda self: spawned.append(self.session_key)
        )
        monkeypatch.setattr(ClaudeSDKClientDriver, "_get_or_create", _REAL_GET_OR_CREATE)
        session = _session(session_id="key", access="web")
        third = p.driver.send_turn(session, "again", turn=turn_control("u-3"))
        assert third.error_class == "policy_not_enforced" and not third.success
        assert SECRET not in repr(third) and spawned == []


def test_b2_a_refused_session_stays_refused_for_a_new_worker(tmp_path, monkeypatch, engine):
    db, o = _gateway(tmp_path, monkeypatch)
    w, _http = _claude_worker(tmp_path)
    sid = _create(o, access="none").session.session_id
    first = _submit(o, sid)
    assert _activate(db, o).activated == 1
    _work(w, first)

    def violate(self, message, **_kw):
        raise claude_driver.SessionRevokedError("init tools differ from the level")

    monkeypatch.setattr(claude_driver._SDKSession, "send", violate)
    second = _submit(o, sid)
    assert _activate(db, o).activated == 1
    queued = _submit(o, sid)  # already waiting when the violation is reported
    _work(w, second)
    assert _row(db, second)["error_class"] == "policy_not_enforced"
    assert db.get_session(sid)["access"] == "violated"

    with pytest.raises(tq.AccessViolatedError) as refused:
        _submit(o, sid)
    assert refused.value.code == "policy_not_enforced"
    _activate(db, o)
    assert _row(db, queued)["status"] == "withdrawn"

    # A new driver instance, as after a worker restart, starts nothing either.
    built = len(engine.built)
    stored = o.session_store.get(sid)
    result = ClaudeSDKClientDriver().send_turn(stored, "again", turn=turn_control("u-n"))
    assert result.error_class == "policy_not_enforced" and len(engine.built) == built
    assert (
        not SessionService(o.session_store)
        .create_session(backend="claude", repo_path="/tmp/repo", node_id=NODE, continued_from=sid)
        .ok
    )


@pytest.mark.parametrize("cause", ["old-cli", "ordinary-error"])
def test_b2_other_refusals_do_not_retire_the_session(tmp_path, monkeypatch, engine, cause):
    db, o = _gateway(tmp_path, monkeypatch)
    w, _http = _claude_worker(tmp_path)
    sid = _create(o, access="none").session.session_id

    def fail(self, message, **_kw):
        raise AccessError("too old") if cause == "old-cli" else RuntimeError("boom")

    monkeypatch.setattr(claude_driver._SDKSession, "send", fail)
    tid = _submit(o, sid)
    assert _activate(db, o).activated == 1
    _work(w, tid)
    assert db.get_session(sid)["access"] == "none"


@pytest.mark.parametrize("respawn", ["dead-process", "effort-change"])
def test_b2_a_restricted_session_never_resumes_the_stored_native_id(engine, respawn):
    """The process ended before it reported a conversation id, so only the id on
    the stored row is left. Ordinary sessions resume it; restricted ones do not."""
    driver = ClaudeSDKClientDriver()

    def second_spawn(session: Session) -> ClaudeAgentOptions:
        driver._get_or_create(session, None, None, {})
        first = driver._sessions[session.session_id]
        first.close = lambda: None
        if respawn == "dead-process":
            first._closed = True
        driver._get_or_create(session, None, None if respawn == "dead-process" else "high", {})
        return engine.built[-1]

    old = "old-native-id"
    assert second_spawn(_session(access="none", backend_session_id=old)).resume is None
    assert second_spawn(_session(session_id="s-2", backend_session_id=old)).resume == old
    assert len(engine.built) == 4


def test_i1_i2_only_allowed_names_keep_a_value(monkeypatch):
    import re

    text = (Path(__file__).parents[1] / ".env.example").read_text()
    names = set(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", text, re.M))
    assert {"GATEWAY_TELEGRAM_BOT_TOKEN", "VAPID_PRIVATE_KEY", "DASHBOARD_TOKEN"} <= names
    names |= {"CLAUDE_CODE_PLUGIN_DIRS", "CLAUDE_CODE_EXTRA_BODY", "SOME_INVENTED_NAME"}
    allowed = {"PATH", "HOME", "LANG", "LC_ALL", "ANTHROPIC_BASE_URL", "HTTPS_PROXY"}
    worker = dict.fromkeys(names | allowed, "value")
    monkeypatch.setattr(claude_access, "_inherited_env", lambda: worker)
    overrides = claude_access.restricted_env(dict(worker))
    effective = {**worker, **overrides}
    flags = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY", "CLAUDE_CODE_DISABLE_CLAUDE_MDS"}
    assert {k for k, v in effective.items() if v} == (allowed | flags)


def test_i1_windows_names_are_compared_without_case(monkeypatch):
    worker = {"SystemRoot": "C:\\Windows", "Path": "p", "Secret_Token": "s", "=C:": "C:\\"}
    monkeypatch.setattr(claude_access, "_inherited_env", lambda: worker)
    monkeypatch.setattr(claude_access.sys, "platform", "win32")
    overrides = claude_access.restricted_env({})
    assert set(overrides) - {k for k in overrides if k.startswith("CLAUDE_")} == {"Secret_Token"}


def test_i1_the_environment_is_read_when_the_process_starts(monkeypatch):
    monkeypatch.setattr(claude_access, "_inherited_env", _REAL_INHERITED)
    monkeypatch.setenv("LOADED_LATER_FROM_DOTENV", "secret")  # after import
    assert claude_access.restricted_env({})["LOADED_LATER_FROM_DOTENV"] == ""


def test_u1_a_host_with_managed_settings_offers_no_read(tmp_path, monkeypatch, engine, folder):
    monkeypatch.setattr(claude_access, "managed_settings_dir", lambda: str(tmp_path))
    monkeypatch.setattr(claude_access.sys, "platform", "linux")
    assert ClaudeCodeBackend("sdk").access_levels() == ("none", "web")
    assert ClaudeCodeBackend("sdk").access_levels(unproven=True) == ("none", "web")
    with pytest.raises(AccessError):  # the folder appeared after registration
        ClaudeSDKClientDriver()._get_or_create(
            _session(access="read", access_read_root=folder), None, None, {}
        )
    assert engine.built == []
    monkeypatch.setattr(claude_access, "managed_settings_dir", lambda: str(tmp_path / "none"))
    assert ClaudeCodeBackend("sdk").access_levels() == ("none", "web", "read")


@pytest.mark.parametrize(
    "platform,folder_name",
    [
        ("linux", "/etc/claude-code"),
        ("darwin", "/Library/Application Support/ClaudeCode"),
        ("win32", "C:\\Program Files\\ClaudeCode"),
    ],
)
def test_u1_the_documented_folder_per_system(monkeypatch, platform, folder_name):
    monkeypatch.setattr(claude_access.sys, "platform", platform)
    assert claude_access.managed_settings_dir() == folder_name


def _open_case(db: MeshDB, session_id: str) -> str:
    return db.open_protected_case(
        "objective",
        session_id,
        owner_input="do it",
        source_kind="web",
        source_ref="r",
        actor_identity="operator:web:t",
        invocation_id=f"i-{session_id}",
        obligations=[{"obligation_id": "o", "requirement": "r"}],
    )


def test_m6_opening_a_case_refuses_a_restricted_manager(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    sid = _create(o, access="none").session.session_id
    with pytest.raises(tq.ScopeForbiddenError):
        _open_case(db, sid)
    assert db.get_session(sid)["case_role"] is None
    assert db._conn().execute("SELECT COUNT(*) FROM flow_runs").fetchone()[0] == 0
    assert _open_case(db, _create(o).session.session_id)


def test_m6_a_respawn_refuses_a_restricted_manager(tmp_path, monkeypatch):
    db, o = _gateway(tmp_path, monkeypatch)
    dead = _create(o).session.session_id
    restricted = _create(o, access="none").session.session_id
    ordinary = _create(o).session.session_id
    case_id = _open_case(db, dead)
    token = db_mod.respawn_task_id(case_id, 0)
    db.enqueue_task(token, None, NODE, "claude", db_mod.RESPAWN_ACTION, {})

    def link(session_id: str):
        return db.record_respawn_link(
            token, case_id=case_id, new_session_id=session_id, dead_session_id=dead
        )

    with pytest.raises(tq.ScopeForbiddenError):
        link(restricted)
    row = db.get_session(restricted)
    assert row["case_role"] is None and row["current_case_id"] is None
    assert link(ordinary) == ordinary


def test_m7_a_closed_session_is_forgotten_and_an_open_one_is_not(engine):
    driver = ClaudeSDKClientDriver()
    kept, closed = _session(access="none"), _session(session_id="s-2", access="web")
    driver._get_or_create(kept, None, None, {})
    driver._get_or_create(closed, None, None, {})
    driver.mark_lost(kept.session_id)  # the process is gone, the session is open
    driver._sessions.pop(closed.session_id).close = lambda: None
    driver.close(closed)
    assert set(driver._access_levels) == {kept.session_id}
    with pytest.raises(claude_driver.PolicyNotEnforcedError):
        driver._get_or_create(_session(access="web"), None, None, {})
