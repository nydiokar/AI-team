"""Real handler bodies must match the response models their routes declare.

``test_response_model_coverage.py`` checks that a schema is declared. Handlers
return ``JSONResponse`` directly, which skips validation, so these tests call
representative routes over seeded data and compare the actual JSON.

A declared field a handler leaves out on purpose is named per request in
``omitted``. An unlisted absence, or a listed one that is now sent, fails.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field

from src.control import control_api
from src.control.db import MeshDB, get_db
from src.orchestrator import TaskOrchestrator
from src.services.quota_scheduler import QuotaScheduler
from src.services.quota_window_coordinator import (
    QuotaWindowCoordinator,
    QuotaWindowStore,
)
from src.services.session_service import SessionService
from src.services.session_store import SessionStore
from tests import response_shape
from tests.response_shape import CoverageError, shape_problems
from tests.test_cost_read_model import _seed

TOKEN: str = "test-conformance-token"
CASE: str = "case-0000000000000001"
TASK: str = "task_conformance"


class _Orchestrator(TaskOrchestrator):
    """The real read methods over real services, without the runtime around them."""

    def __init__(self, repo: Path) -> None:
        self.session_service = SessionService(
            SessionStore(), repo_path_validator=lambda _path: None
        )
        self.session_store = self.session_service.store
        self.quota_coordinator = None
        self.quota_scheduler = None


@dataclass
class World:
    client: TestClient
    orchestrator: _Orchestrator
    session_id: str
    root: Path

    def url(self, template: str) -> str:
        return template.format(session=self.session_id, case=CASE, task=TASK)


def _seed_world(db: MeshDB, session_id: str) -> None:
    _seed(db)
    with db._conn() as con:
        con.execute("UPDATE sessions SET status='idle' WHERE status='active'")
        # The projection writes a list here; the cost seed's object is filler.
        con.execute("UPDATE llm_turns SET data_quality_json='[]'")
    db.create_flow_link(CASE, "session", session_id, "manager")
    db.create_flow_link(CASE, "task", TASK, "root_task")
    db.append_flow_event(CASE, "review.accepted", "manager")
    db.register_job("job_x", "gateway-host", "label", session_id="mgr-1", command="sleep 1")
    db.upsert_node("n1", "100.0.0.1", 9100, ["claude"], 2)
    db.create_approval("approval-1", "deploy", session_id=session_id)
    db.enroll_session(session_id)
    db.enqueue_turn(
        TASK,
        session_id,
        "claude",
        "resume_session",
        {},
        body="hi",
        turn_source="human",
        flow_run_id=CASE,
    )
    with db._conn() as con:
        con.execute("UPDATE mesh_tasks SET sender_session_id='mgr-1' WHERE id=?", (TASK,))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: TOKEN)
    # Sends navigation metadata. Set here: a developer .env must not decide this.
    monkeypatch.setenv("SESSION_METADATA_ENABLED", "1")
    orchestrator = _Orchestrator(tmp_path)
    session_id: str = orchestrator.session_service.create_session(
        backend="claude", repo_path=str(tmp_path)
    ).session.session_id
    _seed_world(get_db(), session_id)
    client = TestClient(control_api.build_control_api(orchestrator))
    client.headers["Authorization"] = f"Bearer {TOKEN}"
    return World(client, orchestrator, session_id, tmp_path)


def _declared_model(client: TestClient, path: str) -> Any:
    def walk(routes: list[Any]) -> Any:
        for route in routes:
            nested = getattr(route, "original_router", None)
            if nested is not None:
                found = walk(nested.routes)
                if found is not None:
                    return found
            elif "GET" in (getattr(route, "methods", None) or ()):
                if route.path_regex.match(path):
                    return route.response_model or (route.responses or {}).get(200, {}).get("model")
        return None

    model = walk(client.app.routes)
    assert model is not None, f"no declared model for GET {path}"
    return model


def _check(world: World, template: str, populated: str = "", omitted: str = "") -> dict[str, Any]:
    url: str = world.url(template)
    response = world.client.get(url)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    # An empty list would pass without comparing a single row.
    for key in populated.split():
        assert body[key], f"{url}: seed data no longer populates {key!r}"
    model = _declared_model(world.client, url.partition("?")[0])
    problems: list[str] = shape_problems(model, response.content)
    # Rows share one shape, so omissions are compared without their position.
    assert {re.sub(r"\[\d+\]", "[]", problem) for problem in problems} == {
        f"missing {path}" for path in omitted.split()
    }, problems
    return body


# Only an enrolled session has a turn queue, and a name once it ran a turn; no carrier has
# reported native status.
UNENROLLED: str = "$.sessions[].agent_name $.sessions[].native_status $.sessions[].turn_queue"

# (route, keys that must hold data, declared fields this request leaves out)
ROUTES: list[tuple[str, str, str]] = [
    # sessions
    ("/api/sessions", "sessions", f"$.read_state {UNENROLLED}"),
    ("/api/sessions/search?q=", "sessions", UNENROLLED),
    ("/api/sessions/{session}", "session", "$.session.agent_name $.session.native_status"),
    ("/api/sessions/{session}/timeline", "items", ""),
    ("/api/sessions/mgr-1/usage", "tokens", ""),
    ("/api/sessions/{session}/messages", "", ""),
    ("/api/cache-heartbeats", "", ""),
    # cases
    ("/api/cases/{case}/brief", "brief", "$.reason $.brief.acceptance"),
    ("/api/cases/{case}/resume-state", "quota", ""),
    ("/api/cases/{case}/usage", "sessions", ""),
    ("/api/agent/inbox?session_id=mgr-1", "", "$.reason $.watched_jobs"),
    # work
    ("/api/work", "cases", ""),
    ("/api/work/{case}", "record", ""),
    ("/api/work/{case}/timeline", "events", ""),
    ("/api/work/{case}/graph", "nodes", ""),
    ("/api/work/{case}/roster", "sessions jobs", ""),
    ("/api/work/affiliations/sessions", "affiliations", ""),
    ("/api/flows", "flows", ""),
    ("/api/flows/{case}", "flow", ""),
    # monitoring
    ("/api/tasks", "tasks", "$.sections"),
    ("/api/tasks?sectioned=true", "sections", "$.tasks"),
    ("/api/nodes", "nodes", ""),
    ("/api/jobs", "running", ""),
    ("/api/turns", "turns", ""),
    ("/api/turns/turn-1", "observed_models", ""),
    ("/api/turns/turn-1/diagnostics", "invocations model_requests", ""),
    ("/api/turns/turn-1/graph", "nodes edges", ""),
    ("/api/events", "events", ""),
    ("/api/mesh/health", "current", ""),
    ("/api/backends/usage", "backends", ""),
    ("/api/flags", "flags", "$.reason"),
    ("/api/approvals", "approvals", ""),
    ("/api/push/status", "", ""),
    ("/api/system-alerts", "", ""),
    ("/api/metrics/system", "", ""),
    ("/api/metrics/health", "", ""),
    # turn requests
    ("/api/sessions/{session}/turn-requests", "turns", ""),
    ("/api/turn-requests/{task}", "", ""),
    # cost
    ("/api/cost/explorer", "series", ""),
    ("/api/cost/top", "rows", ""),
    ("/api/cost/projects", "projects", ""),
    ("/api/cost/alerts", "budgets", ""),
]


@pytest.mark.parametrize("template,populated,omitted", ROUTES, ids=[route[0] for route in ROUTES])
def test_response_body_matches_declared_model(
    world: World, template: str, populated: str, omitted: str
) -> None:
    _check(world, template, populated, omitted)


def test_push_status_when_available(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.services import push_service

    monkeypatch.setattr(push_service, "push_available", lambda _cfg, _db: (True, None))
    assert _check(world, "/api/push/status")["reason"] is None


def test_degraded_quota_windows_without_a_coordinator(world: World) -> None:
    body = _check(world, "/api/quota-windows", omitted="$.prewarm $.quota_policy")
    assert body["enabled"] is False


def test_unified_quota_views(world: World) -> None:
    coordinator = QuotaWindowCoordinator(
        store=QuotaWindowStore(world.root / "quota.db"), adapters=[], enabled=True
    )
    world.orchestrator.quota_coordinator = coordinator
    world.orchestrator.quota_scheduler = QuotaScheduler(
        coordinator, get_db(), {}, local_execution=False, notifier=None
    )
    # Only a provider with a legacy prewarm path reports the legacy switch.
    providers: tuple[str, ...] = ("codex", "opencode")
    _check(
        world,
        "/api/quota-config",
        "providers",
        " ".join(f"$.providers.{name}.legacy_prewarm_enabled" for name in providers),
    )
    _check(
        world,
        "/api/quota-windows",
        "quota_policy",
        " ".join(f"$.quota_policy.providers.{name}.legacy_prewarm_enabled" for name in providers),
    )


def test_degraded_session_list_from_partial_storage(world: World) -> None:
    """One malformed row is skipped and the response says the list is partial."""
    with get_db()._conn() as con:
        con.execute("UPDATE sessions SET status='nonsense' WHERE session_id='mgr-1'")
    body = _check(world, "/api/sessions", "sessions", UNENROLLED)
    assert body["read_state"] == "partial"


# --- the comparison itself ---------------------------------------------------


class _Row(BaseModel):
    name: str
    count: int
    note: str | None = None


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")
    node: str


class _Page(BaseModel):
    rows: list[_Row]
    by_key: dict[str, _Row] = Field(default_factory=dict)
    best: _Row | None = None
    ratio: float = 0.0
    cursor: str | None = Field(default=None, alias="next")
    raw: _Open | None = None


def _page(**changes: Any) -> bytes:
    row: dict[str, Any] = {"name": "a", "count": 1, "note": None}
    page: dict[str, Any] = {
        "rows": [row],
        "by_key": {"k": row},
        "best": row,
        "ratio": 0.5,
        "next": None,
        "raw": {"node": "n"},
    }
    return json.dumps(page | changes).encode()


def test_shape_defects_are_all_reported() -> None:
    bad: dict[str, Any] = {"name": "a", "count": "1", "extra": 2}
    assert shape_problems(_Page, _page(rows=[bad], best=bad, surprise=1)) == [
        "invalid $.best.count: int_type",
        "invalid $.rows.0.count: int_type",
        "missing $.best.note",
        "missing $.rows[0].note",
        "undeclared $.best.extra",
        "undeclared $.rows[0].extra",
        "undeclared $.surprise",
    ]


def test_shape_legitimate_near_matches_are_accepted() -> None:
    assert shape_problems(_Page, _page()) == []
    assert shape_problems(_Page, _page(ratio=1, best=None)) == []
    assert shape_problems(_Page, _page(raw={"node": "n", "anything": 1})) == []


def test_shape_follows_the_wire_alias() -> None:
    renamed: bytes = _page().replace(b'"next"', b'"cursor"')
    assert shape_problems(_Page, renamed) == [
        "missing $.next",
        "undeclared $.cursor",
    ]


@pytest.mark.parametrize(
    "body",
    [b"{", b"\xff", b"[" * 100_000, b" " * (response_shape.MAX_BODY_BYTES + 1)],
    ids=["malformed", "not-utf8", "too-deep", "oversized"],
)
def test_shape_unreadable_body_is_a_coverage_error(body: bytes) -> None:
    with pytest.raises(CoverageError):
        shape_problems(_Page, body)


def test_shape_report_is_bounded() -> None:
    problems = shape_problems(_Page, _page(rows=[{}] * 5_000))
    assert len(problems) == response_shape.MAX_PROBLEMS
