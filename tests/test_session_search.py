"""Global session search: ranking, filters, paging, activity order and authorization."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.control import control_api
from src.control import db as db_module
from src.control.db import MeshDB
from src.core.interfaces import Session, SessionStatus
from src.core.native_session_status import NativeSessionState, NativeSessionView
from src.core.session_projection import SessionListProjection
from src.services import session_store as store_module
from src.services.session_metadata import display_metadata
from src.services.session_search import (
    InvalidCursorError,
    SessionPage,
    SessionQuery,
    search_sessions,
)
from src.services.session_service import SessionService
from src.services.session_store import SessionStore

CREATED = "2026-10-01T00:00:00+00:00"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[MeshDB]:
    instance = MeshDB(str(tmp_path / "search.db"))
    yield instance
    instance.close()


def add(
    db: MeshDB,
    session_id: str,
    *,
    title: str | None = None,
    summary: str | None = "Generated summary.",
    status: SessionStatus = SessionStatus.CLOSED,
    day: int = 1,
    repo: str = "/home/me/dev/alpha",
    **fields: object,
) -> None:
    db.upsert_session(
        Session(
            session_id,
            str(fields.pop("backend", "claude")),
            repo,
            status,
            created_at=CREATED,
            updated_at=f"2026-10-{day:02d}T00:00:00+00:00",
            **fields,
        )
    )
    if title is not None:
        with db._write() as conn:
            conn.execute(
                """
                INSERT INTO session_metadata(session_id, session_created, parent_id, historical,
                    queued_at, state, generated_title, generated_summary)
                VALUES (?, ?, ?, 0, 0, 'applied', ?, ?)
                """,
                (session_id, CREATED, fields.get("continued_from"), title, summary),
            )


def find(db: MeshDB, text: str = "", *filters: str, **fields: object) -> SessionPage:
    fields.setdefault("navigation", True)
    return search_sessions(db, SessionQuery(text=text, filters=frozenset(filters), **fields))


def test_ranking_puts_titles_and_projects_before_paths_and_summaries(db: MeshDB) -> None:
    # The best match is the oldest, so activity cannot produce this order by accident.
    add(db, "exact", title="Billing", day=1)
    add(db, "project", title="Something else", repo="/srv/billing", day=2)
    add(db, "phrase", title="Repair billing export", day=3)
    add(db, "path", title="Other work", repo="/srv/billing/worker", day=4)
    add(db, "summary", title="Other work", summary="Repair the billing export.", day=5)
    add(db, "unrelated", title="Other work", day=6)
    assert find(db, "billing").ids == ["exact", "project", "phrase", "path", "summary"]


def test_every_term_must_match_in_any_field_and_order(db: MeshDB) -> None:
    add(db, "both", title="Export repair", summary="Fix the nightly run.")
    add(db, "across", title="Export", repo="/srv/nightly")
    add(db, "one", title="Export repair", summary="Other.")
    assert set(find(db, "nightly EXPORT").ids) == {"both", "across"}
    assert find(db, "nightly   export repair").ids == ["both"]


@pytest.mark.parametrize(
    "text",
    [
        "projects\\ingest",
        "Projects/ingest",
        "gpt-6.1-sol",
        "codex",
        "KEEP FOR AUDIT",
        "sess-identity",
        "case-77",
        "ledger migration",
        "Проверка",
        "horse",
    ],
)
def test_identity_fields_are_searchable(db: MeshDB, text: str) -> None:
    add(
        db,
        "sess-identity",
        title="ПРОВЕРКА плана",
        repo="C:\\Users\\me\\Projects\\ingest",
        backend="codex",
        model="gpt-6.1-sol",
        machine_id="Horse",
        keep_pinned=True,
        keep_note="keep for audit",
    )
    add(db, "other", title="Unrelated")
    with db._write() as conn:
        conn.execute(
            "INSERT INTO flow_runs(flow_run_id, objective_lock, created_at) VALUES (?, ?, ?)",
            ("case-77", "Ledger migration\nDetails", CREATED),
        )
        conn.execute(
            "INSERT INTO flow_links(flow_run_id, entity_type, entity_id, role, created_at)"
            " VALUES ('case-77', 'session', 'sess-identity', 'worker', ?)",
            (CREATED,),
        )
    assert find(db, text).ids == ["sess-identity"]


def test_search_uses_the_title_that_the_card_shows(db: MeshDB) -> None:
    add(db, "parent", title="Quarterly forecast")
    add(db, "fork", continued_from="parent")
    add(db, "prompted")
    db.enqueue_task(
        "task",
        "prompted",
        None,
        "claude",
        "create_session",
        {"prompt": "Compare warehouse suppliers"},
        status="completed",
    )
    shown = display_metadata(db, ["fork", "prompted"])
    assert set(find(db, str(shown["fork"]["title"])).ids) == {"parent", "fork"}
    for _ in range(2):  # The second read comes from the preview cache.
        page = find(db, "warehouse suppliers")
        assert page.ids == ["prompted"] and page.indexing == 0

    # A generated or manual title replaces the cached preview at once.
    with db._write() as conn:
        conn.execute(
            """
            INSERT INTO session_metadata(session_id, session_created, historical, queued_at,
                state, manual_title, generated_summary)
            VALUES ('prompted', ?, 0, 0, 'applied', 'Vendor review', 'Pick a vendor.')
            """,
            (CREATED,),
        )
    assert find(db, "warehouse suppliers").ids == []
    assert find(db, "vendor review").ids == ["prompted"]


def test_unread_previews_are_disclosed_and_finish_on_repeat(
    db: MeshDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.services import session_search

    monkeypatch.setattr(session_search, "_PREVIEW_CHUNK", 1)
    monkeypatch.setattr(session_search, "_PREVIEW_BUDGET_SEC", 0)
    for i in range(3):
        add(db, f"s{i}", day=i + 1)
    assert [find(db, "alpha").indexing for _ in range(3)] == [2, 1, 0]


@pytest.mark.parametrize(
    ("status", "turn", "enrolled", "expected"),
    [
        (SessionStatus.IDLE, None, 1, "idle"),
        (SessionStatus.CANCELLED, None, 1, "idle"),
        (SessionStatus.AWAITING_INPUT, None, 1, "waiting"),
        (SessionStatus.ERROR, None, 1, "waiting"),
        (SessionStatus.PINNED_NODE_OFFLINE, None, 1, "waiting"),
        (SessionStatus.PAUSED_PINNED_NODE_OFFLINE, None, 1, "active"),
        (SessionStatus.BUSY, None, 1, "idle"),  # stale persisted BUSY; the ledger is idle
        (SessionStatus.BUSY, None, 0, "active"),
        (SessionStatus.AWAITING_INPUT, "running", 1, "active"),
        (SessionStatus.IDLE, "claimed", 1, "active"),
        (SessionStatus.IDLE, "pending", 1, "idle"),
        (SessionStatus.IDLE, "recovery_required", 1, "waiting"),
        (SessionStatus.CLOSED, "running", 1, "closed"),
    ],
)
def test_filter_state_matches_the_web_status_rules(
    db: MeshDB, status: SessionStatus, turn: str | None, enrolled: int, expected: str
) -> None:
    add(db, "s", status=status)
    with db._write() as conn:
        conn.execute("UPDATE sessions SET turn_queue_enrolled = ?", (enrolled,))
    if turn:
        db.enqueue_task(
            "t", "s", None, "claude", "resume_session", {"prompt": "x"}, status="completed"
        )
        with db._write() as conn:
            conn.execute(
                "UPDATE mesh_tasks SET queue_protocol=1, queue_sequence=1, status=?", (turn,)
            )
    assert find(db).sections == {"s": expected}
    assert find(db, "", expected).ids == ["s"]


@pytest.mark.parametrize(
    ("native", "jobs", "turn", "expected"),
    [
        ("working", 0, None, "active"),
        ("needs_input", 0, "running", "waiting"),
        ("needs_input", 0, "recovery_required", "waiting"),
        ("working", 0, "recovery_required", "waiting"),
        ("idle", 0, None, "idle"),
        ("idle", 2, None, "active"),
        ("idle", 0, "running", "active"),
        ("unknown", 0, None, "idle"),
    ],
)
def test_filter_state_follows_the_carrier_report(
    db: MeshDB,
    monkeypatch: pytest.MonkeyPatch,
    native: NativeSessionState,
    jobs: int,
    turn: str | None,
    expected: str,
) -> None:
    from src.services import session_search

    add(db, "s", status=SessionStatus.AWAITING_INPUT, backend_session_id="n")
    add(db, "done", status=SessionStatus.CLOSED, backend_session_id="n")
    if turn:
        db.enqueue_task(
            "t", "s", None, "claude", "resume_session", {"prompt": "x"}, status="completed"
        )
        with db._write() as conn:
            conn.execute(
                "UPDATE mesh_tasks SET queue_protocol=1, queue_sequence=1, status=?", (turn,)
            )

    def views(_db: MeshDB, sessions: list[SessionListProjection]) -> dict[str, NativeSessionView]:
        assert [s.session_id for s in sessions] == ["s"]
        assert sessions[0].backend_session_id == "n"
        return {"s": NativeSessionView(state=native, background_jobs=jobs)}

    monkeypatch.setattr(session_search, "native_session_views", views)
    assert find(db).sections == {"s": expected, "done": "closed"}


@pytest.fixture
def mixed(db: MeshDB) -> MeshDB:
    add(db, "closed-new", title="Report", day=9)
    add(db, "closed-old", title="Report", day=1, backend="codex")
    add(db, "kept-closed", title="Report", day=2, keep_pinned=True)
    add(db, "idle", title="Report", day=3, status=SessionStatus.IDLE, repo="/srv/beta")
    add(db, "waiting", title="Report", day=4, status=SessionStatus.AWAITING_INPUT)
    add(
        db,
        "kept-active",
        title="Report",
        day=5,
        status=SessionStatus.PAUSED_PINNED_NODE_OFFLINE,
        keep_pinned=True,
    )
    return db


def test_browse_order_is_by_section_then_activity(mixed: MeshDB) -> None:
    page = find(mixed)
    assert page.ids == ["kept-active", "waiting", "kept-closed", "idle", "closed-new", "closed-old"]
    assert list(page.sections.values()) == [
        "active",
        "waiting",
        "kept",
        "idle",
        "closed",
        "closed",
    ]
    assert page.section_counts == {"active": 1, "waiting": 1, "kept": 1, "idle": 1, "closed": 2}


@pytest.mark.parametrize("text", ["", "report"])
def test_filters_work_alone_and_together(mixed: MeshDB, text: str) -> None:
    assert find(mixed, text, "waiting").ids == ["waiting"]
    assert set(find(mixed, text, "waiting", "active").ids) == {"waiting", "kept-active"}
    assert set(find(mixed, text, "kept").ids) == {"kept-active", "kept-closed"}
    assert set(find(mixed, text, "kept", "idle").ids) == {"kept-active", "kept-closed", "idle"}
    assert set(find(mixed, text, "closed", backend="codex").ids) == {"closed-old"}
    assert find(mixed, text, project="beta").ids == ["idle"]
    # Each filter count is what that filter shows alone, whatever else is selected.
    page = find(mixed, text, "waiting")
    assert page.total == 1
    assert page.counts == {"all": 6, "active": 1, "waiting": 1, "kept": 2, "idle": 1, "closed": 3}
    for name in ("active", "waiting", "kept", "idle", "closed"):
        assert find(mixed, text, name).total == page.counts[name]
    assert [(f.name, f.count) for f in page.projects] == [("alpha", 5), ("beta", 1)]


@pytest.mark.parametrize("text", ["", "report"])
def test_pages_cover_every_match_once_while_rows_move(mixed: MeshDB, text: str) -> None:
    expected = find(mixed, text).ids
    first = find(mixed, text, limit=2)
    # An already returned session moves to the front between the two page reads.
    with mixed._write() as conn:
        conn.execute(
            "UPDATE sessions SET updated_at='2026-10-30T00:00:00+00:00' WHERE session_id=?",
            (first.ids[1],),
        )
    seen, cursor = list(first.ids), first.next_cursor
    while cursor:
        page = find(mixed, text, limit=2, cursor=cursor)
        assert page.total == 6
        seen += page.ids
        cursor = page.next_cursor
    assert seen == expected


def test_metadata_changes_keep_the_order(mixed: MeshDB) -> None:
    before = find(mixed).ids
    with mixed._write() as conn:
        conn.execute(
            "UPDATE session_metadata SET generated_title='Renamed', finished_at='2026-12-01'"
            " WHERE session_id='closed-old'"
        )
    assert find(mixed).ids == before
    assert find(mixed, "renamed").ids == ["closed-old"]


@pytest.mark.parametrize("cursor", ["x", "e30", "W10", "WyIxIiwiYSIsImIiXQ", "é"])
def test_foreign_cursor_is_rejected(db: MeshDB, cursor: str) -> None:
    with pytest.raises(InvalidCursorError):
        find(db, cursor=cursor)


@pytest.mark.parametrize("text", ["%", "_", "'", '"', "* OR 1", "\x00"])
def test_punctuation_is_literal(db: MeshDB, text: str) -> None:
    add(db, "plain", title="Plain title")
    assert find(db, text).ids == []


def test_history_scan_never_reads_the_wide_session_rows(mixed: MeshDB) -> None:
    statements: list[str] = []
    conn = mixed._conn()
    conn.set_trace_callback(statements.append)
    find(mixed, "report")
    conn.set_trace_callback(None)
    # Open sessions are few and are looked up by key for the carrier report.
    reads = [s for s in statements if "FROM sessions" in s and "backend_session_id" not in s]
    assert reads
    for statement in reads:
        for step in conn.execute("EXPLAIN QUERY PLAN " + statement):
            if "sessions" in step["detail"]:
                assert "COVERING INDEX idx_sessions_search" in step["detail"]


@pytest.fixture
def client(db: MeshDB, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(db_module, "get_db", lambda: db)
    monkeypatch.setattr(store_module, "_SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(store_module, "_BINDINGS_FILE", tmp_path / "bindings.json")
    monkeypatch.setattr(control_api, "_db", lambda: db)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: "operator")
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "operator")
    monkeypatch.setattr(control_api, "_worker_token", lambda: "worker")

    class Orchestrator:
        session_service = SessionService(SessionStore())
        quota_coordinator = None

    return TestClient(control_api.build_control_api(Orchestrator()))


def _auth(token: str = "operator") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_history_outside_the_loaded_window_is_found_and_opens(
    client: TestClient, db: MeshDB
) -> None:
    add(db, "ancient", title="Warehouse supplier audit", summary="Compare the offers.", day=1)
    for i in range(205):
        add(db, f"recent-{i:03}", title="Routine", day=20)
    window = client.get("/api/sessions?limit=200", headers=_auth()).json()["sessions"]
    assert "ancient" not in {s["session_id"] for s in window}

    for text in ("supplier audit", "compare offers"):
        body = client.get("/api/sessions/search", params={"q": text}, headers=_auth()).json()
        assert [s["session_id"] for s in body["sessions"]] == ["ancient"]
    hit = body["sessions"][0]
    assert hit["section"] == "closed"
    assert hit["navigation_metadata"]["title"] == "Warehouse supplier audit"

    single = client.get("/api/sessions/ancient", headers=_auth())
    assert single.status_code == 200
    assert single.json()["session"] == {k: v for k, v in hit.items() if k != "section"}
    assert client.get("/api/sessions/unknown", headers=_auth()).status_code == 404


def test_titles_are_searchable_only_with_the_dashboard_credential(
    client: TestClient, db: MeshDB
) -> None:
    add(db, "s", title="Confidential plan", repo="/srv/visible")
    search = "/api/sessions/search?q="
    assert client.get(search + "visible").status_code == 401
    assert client.get("/api/sessions/s").status_code == 401
    assert client.get(search + "confidential", headers=_auth()).json()["total"] == 1
    hidden = client.get(search + "confidential", headers=_auth("worker")).json()
    assert hidden["total"] == 0 and hidden["counts"]["all"] == 0
    visible = client.get(search + "visible", headers=_auth("worker")).json()["sessions"]
    assert [s["session_id"] for s in visible] == ["s"]
    assert "Confidential" not in json.dumps(visible)


def test_api_limits_and_failures(
    client: TestClient, db: MeshDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.control.routes import sessions as routes

    url = "/api/sessions/search"
    for query in ("status=busy", "limit=101", "cursor=x", "q=" + "x" * 201):
        assert client.get(f"{url}?{query}", headers=_auth()).status_code == 422, query
    combined = client.get(f"{url}?status=active&status=waiting", headers=_auth())
    assert combined.status_code == 200 and combined.json()["sessions"] == []

    class Full:
        def acquire(self, blocking: bool) -> bool:
            return False

    with monkeypatch.context() as patch:
        patch.setattr(routes, "_SEARCH_READ_SLOTS", Full())
        busy = client.get(url, headers=_auth())
        assert (busy.status_code, busy.json()) == (429, {"detail": "session_search_busy"})
    with monkeypatch.context() as patch:
        patch.setattr(control_api, "_db", lambda: None)
        assert client.get(url, headers=_auth()).status_code == 503

    def fail(*_args: object) -> None:
        raise sqlite3.OperationalError("/private/path")

    for _ in range(5):  # A failure must release its slot.
        with monkeypatch.context() as patch:
            patch.setattr(routes, "search_sessions", fail)
            broken = client.get(url, headers=_auth())
            assert broken.json() == {"detail": "session_search_unavailable"}
    assert client.get(url, headers=_auth()).status_code == 200
