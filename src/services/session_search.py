"""Global session search: filter, rank, count and page the whole session history.

One indexed scan answers every request. There is no second copy of the searched text to
keep in step: titles come from the live ``session_metadata`` row, or from the same preview
the session card shows. ``idx_sessions_search`` covers the columns read here, so the scan
never walks the large history columns of ``sessions``.
"""

from __future__ import annotations

import base64
import binascii
import json
import threading
import time
import weakref
from collections import Counter, OrderedDict
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, Field

from src.control.db import MeshDB
from src.control.work_read_model import case_title
from src.core.session_projection import SessionListProjection
from src.services.native_session_status import native_session_views
from src.services.session_metadata import display_metadata

SessionFilter = Literal["active", "waiting", "kept", "idle", "closed"]
# Browse order. A running or waiting kept session stays with its live state.
SECTIONS: tuple[SessionFilter, ...] = ("active", "waiting", "kept", "idle", "closed")
MAX_QUERY_CHARS = 200
MAX_TERMS = 8

_PREVIEW_CHUNK = 32
_PREVIEW_BUDGET_SEC = 1.0
_CACHE_MAX = 20_000

# Mirrors deriveLifecycle/deriveOpState/deriveNeedsAttention in the Web session adapter:
# an enrolled session is active only while the turn ledger has a turn in flight, or while
# its carrier reports activity.
_BUCKET = """
    CASE
        WHEN s.status = 'closed' THEN 'closed'
        WHEN s.active_turn = 'recovery_required' OR s.native = 'waiting' THEN 'waiting'
        WHEN s.active_turn IN ('claimed', 'running') OR s.native = 'active' THEN 'active'
        WHEN s.native = 'idle' THEN 'idle'
        WHEN s.status = 'busy' THEN CASE WHEN s.turn_queue_enrolled = 1 THEN 'idle' ELSE 'active' END
        WHEN s.status = 'paused_pinned_node_offline' THEN 'active'
        WHEN s.status IN ('awaiting_input', 'error', 'pinned_node_offline') THEN 'waiting'
        ELSE 'idle'
    END
"""


class InvalidCursorError(ValueError):
    """The page cursor was not issued by this module."""


class SessionQuery(BaseModel):
    text: str = ""
    filters: frozenset[SessionFilter] = frozenset()
    project: str | None = None
    backend: str | None = None
    limit: int = 50
    cursor: str | None = None
    # Titles and summaries are shown only to the dashboard credential, so a match on them
    # must not be observable to any other caller.
    navigation: bool = False
    # App run sessions (#475) are left out unless this asks for them.
    app_runs: bool = False


class Facet(BaseModel):
    name: str
    count: int


class SessionPage(BaseModel):
    ids: list[str] = Field(default_factory=list)
    sections: dict[str, SessionFilter] = Field(default_factory=dict)
    total: int = 0
    counts: dict[str, int] = Field(default_factory=dict)
    section_counts: dict[str, int] = Field(default_factory=dict)
    projects: list[Facet] = Field(default_factory=list)
    backends: list[Facet] = Field(default_factory=list)
    next_cursor: str | None = None
    # Sessions whose first-prompt preview has not been read yet. Repeat the request to
    # continue; zero means that the search covered the complete history.
    indexing: int = 0


class _DerivedText:
    """Bounded cache of the search text that SQL cannot read from an indexed column."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Display text of sessions without generated metadata, keyed by their last change.
        self._items: OrderedDict[tuple[str, str], tuple[str, str]] = OrderedDict()
        # A Case objective is written once, so its title never changes.
        self._cases: OrderedDict[str, str] = OrderedDict()

    def case_titles(self, db: MeshDB) -> dict[str, str]:
        """Return the title of every Case that has a session."""
        conn = db._conn()
        linked = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT flow_run_id FROM flow_links WHERE entity_type = 'session'"
            )
        ]
        with self._lock:
            titles = {case_id: self._cases[case_id] for case_id in linked if case_id in self._cases}
        missing = [case_id for case_id in linked if case_id not in titles]
        if missing:
            for case_id, objective in conn.execute(
                "SELECT flow_run_id, objective_lock FROM flow_runs "
                "WHERE flow_run_id IN (SELECT value FROM json_each(?))",
                (json.dumps(missing),),
            ):
                titles[case_id] = case_title(objective, case_id)
            with self._lock:
                self._cases.update((c, titles[c]) for c in missing if c in titles)
                while len(self._cases) > _CACHE_MAX:
                    self._cases.popitem(last=False)
        return titles

    def previews(self, db: MeshDB) -> tuple[dict[str, tuple[str, str]], int]:
        """Return ``{session_id: (title, summary)}`` and the number still unread."""
        rows = db._conn().execute(
            """
            SELECT s.session_id, s.updated_at, s.continued_from IS NOT NULL
            FROM sessions s INDEXED BY idx_sessions_search
            LEFT JOIN session_metadata m ON m.session_id = s.session_id
                AND m.session_created = s.created_at AND m.parent_id IS s.continued_from
            WHERE COALESCE(m.manual_title, m.generated_title) IS NULL
               OR m.generated_summary IS NULL
            ORDER BY s.updated_at DESC
            """
        )
        found: dict[str, tuple[str, str]] = {}
        missing: list[tuple[str, str, bool]] = []
        with self._lock:
            for session_id, updated_at, forked in rows:
                key = (session_id, updated_at)
                if (hit := self._items.get(key)) is None:
                    missing.append((session_id, updated_at, bool(forked)))
                    continue
                self._items.move_to_end(key)
                found[session_id] = hit
        deadline = time.monotonic() + _PREVIEW_BUDGET_SEC
        done = 0
        while done < len(missing) and (done == 0 or time.monotonic() < deadline):
            chunk = missing[done : done + _PREVIEW_CHUNK]
            display = display_metadata(db, [item[0] for item in chunk])
            with self._lock:
                for session_id, updated_at, forked in chunk:
                    entry = display.get(session_id, {})
                    text = (str(entry.get("title") or ""), str(entry.get("summary") or ""))
                    found[session_id] = text
                    # A fork can inherit its parent's title, which changes independently.
                    if not forked:
                        self._items[(session_id, updated_at)] = text
                while len(self._items) > _CACHE_MAX:
                    self._items.popitem(last=False)
            done += len(chunk)
        return found, len(missing) - done


_derived: weakref.WeakKeyDictionary[MeshDB, _DerivedText] = weakref.WeakKeyDictionary()
_derived_lock = threading.Lock()


def _derived_text(db: MeshDB) -> _DerivedText:
    with _derived_lock:
        return _derived.setdefault(db, _DerivedText())


def _encode_cursor(tier: int, updated_at: str, session_id: str) -> str:
    raw = json.dumps([tier, updated_at, session_id], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[int, str, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        tier, updated_at, session_id = json.loads(raw)
    except (ValueError, TypeError, binascii.Error, RecursionError):
        raise InvalidCursorError("invalid_cursor") from None
    if type(tier) is not int or not isinstance(updated_at, str) or not isinstance(session_id, str):
        raise InvalidCursorError("invalid_cursor")
    if not 0 <= tier < 100:
        raise InvalidCursorError("invalid_cursor")
    return tier, updated_at, session_id


def _native_states(db: MeshDB) -> dict[str, SessionFilter]:
    """The filter state that each open session's carrier reports, where it reports one."""
    rows = db._conn().execute(
        """
        SELECT session_id, backend, status, machine_id, backend_session_id
        FROM sessions WHERE session_id IN (
            SELECT session_id FROM sessions INDEXED BY idx_sessions_search
            WHERE status <> 'closed' AND backend = 'claude'
        )
        """
    )
    sessions = [SessionListProjection.model_construct(**dict(row)) for row in rows]
    states: dict[str, SessionFilter] = {}
    for session_id, view in native_session_views(db, sessions).items():
        if view.state == "needs_input":
            states[session_id] = "waiting"
        elif view.state == "working" or (view.state == "idle" and view.background_jobs):
            states[session_id] = "active"
        else:
            states[session_id] = "idle"
    return states


def _section(bucket: SessionFilter, kept: bool) -> SessionFilter:
    return "kept" if kept and bucket in ("idle", "closed") else bucket


def _project_name(path: str) -> str:
    # The same name as the `project` column of the search query.
    return path.replace("\\", "/").rstrip("/").rpartition("/")[2]


def _facets(entries: Iterable[tuple[str, int]]) -> list[Facet]:
    totals: Counter[str] = Counter()
    for name, count in entries:
        totals[name] += count
    return [
        Facet(name=name, count=count)
        for name, count in sorted(totals.items(), key=lambda item: (-item[1], item[0]))
        if name
    ]


def search_sessions(db: MeshDB, query: SessionQuery) -> SessionPage:
    """Return one ranked page plus counts over every session that matches ``query``.

    With text, results are ordered by match quality and then by last activity. Without
    text, they are ordered by section (``SECTIONS``) and then by last activity.
    """
    needle = " ".join(query.text.replace("\\", "/").casefold().split())
    terms = list(dict.fromkeys(needle.split(" ")))[:MAX_TERMS] if needle else []
    conn = db._conn()
    params: dict[str, object] = {
        "project": query.project,
        "backend": query.backend,
        "limit": query.limit + 1,
        "app_runs": query.app_runs,
    }
    where = [
        "(:project IS NULL OR project = :project)",
        "(:backend IS NULL OR backend = :backend)",
        # App run sessions (#475) only on request.
        "(:app_runs OR session_id NOT IN (SELECT session_id FROM inference_run_attempts))",
    ]
    conn.create_function("native_state", 1, _native_states(db).get)
    text_columns = text_joins = ""
    ctes: list[str] = []
    indexing = 0

    if terms:
        # SQLite lower() folds ASCII only, which is exact for an ASCII needle and avoids a
        # Python call per column.
        fold = "lower"
        if not needle.isascii():
            fold = "text_fold"
            conn.create_function(fold, 1, str.casefold, deterministic=True)

        def folded(column: str) -> str:
            return f"{fold}(replace(COALESCE({column}, ''), char(92), '/'))"

        from config.models import resolved_default_model

        # Model discovery can call a backend, so it must finish before the timed read.
        defaults = {
            row[0]: resolved_default_model(row[0])
            for row in conn.execute(
                "SELECT DISTINCT backend FROM sessions INDEXED BY idx_sessions_search"
            )
        }
        derived = _derived_text(db)
        case_titles = derived.case_titles(db)
        conn.create_function("default_model", 1, defaults.get)
        conn.create_function("case_display_title", 1, lambda cid: case_titles.get(cid, ""))
        title = summary = "NULL"
        if query.navigation:
            previews, indexing = derived.previews(db)
            blank = ("", "")
            conn.create_function("preview_title", 1, lambda sid: previews.get(sid, blank)[0])
            conn.create_function("preview_summary", 1, lambda sid: previews.get(sid, blank)[1])
            title = "COALESCE(m.manual_title, m.generated_title, preview_title(s.session_id))"
            summary = "COALESCE(m.generated_summary, preview_summary(s.session_id))"
            text_joins = """
                LEFT JOIN session_metadata m ON m.session_id = s.session_id
                    AND m.session_created = s.created_at AND m.parent_id IS s.continued_from
            """
        ctes.append(
            """
            session_cases AS MATERIALIZED (
                SELECT entity_id AS session_id, group_concat(
                    flow_run_id || ' ' || case_display_title(flow_run_id), char(10)
                ) AS reference
                FROM flow_links WHERE entity_type = 'session' GROUP BY entity_id
            )
            """
        )
        text_joins += " LEFT JOIN session_cases k ON k.session_id = s.session_id"
        identity = " || char(10) || ".join(
            [
                "s.session_id",
                "s.repo_path",
                "s.backend",
                "COALESCE(NULLIF(s.model, ''), default_model(s.backend), '')",
                "s.machine_id",
                "COALESCE(s.keep_note, '')",
                "COALESCE(k.reference, '')",
            ]
        )
        text_columns = f""",
            {folded(title)} AS title_text,
            {folded(summary)} AS summary_text,
            {folded("s.project")} AS project_text,
            {folded(identity)} AS identity_text
        """
        params["needle"] = needle
        params |= {f"t{i}": term for i, term in enumerate(terms)}

        def every(*columns: str) -> str:
            return " AND ".join(
                "(" + " OR ".join(f"instr({c}, :t{i}) > 0" for c in columns) + ")"
                for i in range(len(terms))
            )

        where.append(every("title_text", "project_text", "identity_text", "summary_text"))
        tier = f"""
            CASE
                WHEN title_text = :needle OR lower(session_id) = :needle THEN 0
                WHEN project_text = :needle THEN 1
                WHEN instr(title_text, :needle) > 0 THEN 2
                WHEN {every("title_text")} THEN 3
                WHEN {every("title_text", "project_text")} THEN 4
                WHEN {every("title_text", "project_text", "identity_text")} THEN 5
                ELSE 6
            END
        """
    else:
        order = " ".join(f"WHEN '{name}' THEN {i}" for i, name in enumerate(SECTIONS))
        tier = (
            "CASE CASE WHEN kept AND bucket IN ('idle', 'closed') THEN 'kept' ELSE bucket END "
            f"{order} END"
        )

    page_where = ["1"]
    if query.filters:
        states = sorted(query.filters - {"kept"})
        options = [f"bucket IN ({', '.join(repr(state) for state in states)})"] if states else []
        if "kept" in query.filters:
            options.append("kept")
        page_where.append(f"({' OR '.join(options)})")
    if query.cursor is not None:
        after_tier, after_updated, after_id = _decode_cursor(query.cursor)
        params |= {"c_tier": after_tier, "c_updated": after_updated, "c_id": after_id}
        page_where.append(
            "(tier > :c_tier OR (tier = :c_tier AND (updated_at, session_id) < (:c_updated, :c_id)))"
        )

    ctes += [
        # The trimmed path, then the part after its last separator.
        """
        base AS (
            SELECT *, substr(path, length(rtrim(path, replace(path, '/', ''))) + 1) AS project
            FROM (
                SELECT session_id, updated_at, created_at, status, continued_from, repo_path,
                       backend, model, machine_id, keep_note, turn_queue_enrolled,
                       COALESCE(keep_pinned, 0) AS kept,
                       rtrim(replace(repo_path, char(92), '/'), '/') AS path,
                       CASE WHEN turn_queue_enrolled = 1 AND status <> 'closed' THEN (
                           SELECT a.status FROM mesh_tasks a
                           WHERE a.session_id = sessions.session_id AND a.queue_protocol = 1
                             AND a.status IN ('pending', 'claimed', 'running', 'recovery_required')
                           LIMIT 1
                       ) END AS active_turn,
                       CASE WHEN status <> 'closed' THEN native_state(session_id) END AS native
                FROM sessions INDEXED BY idx_sessions_search
            )
        )
        """,
        f"""
        docs AS (
            SELECT s.session_id, s.updated_at, s.kept, s.project, s.backend, {_BUCKET} AS bucket
                   {text_columns}
            FROM base s {text_joins}
            LIMIT -1  -- Keeps SQLite from inlining, and so repeating, the text expressions.
        )
        """,
        f"""
        hits AS MATERIALIZED (
            SELECT session_id, updated_at, kept, bucket, {tier} AS tier
            FROM docs WHERE {" AND ".join(where)}
        )
        """,
        f"""
        page AS (
            SELECT * FROM hits WHERE {" AND ".join(page_where)}
            ORDER BY tier, updated_at DESC, session_id DESC LIMIT :limit
        )
        """,
    ]
    with db.read_snapshot():
        rows = conn.execute(
            f"""
            WITH {", ".join(ctes)}
            SELECT 'count' AS kind, bucket AS name, kept, COUNT(*) AS n, NULL AS updated_at,
                   NULL AS session_id
            FROM hits GROUP BY bucket, kept
            UNION ALL SELECT 'hit', bucket, kept, tier, updated_at, session_id FROM page
            """,
            params,
        ).fetchall()
        locations = conn.execute(
            "SELECT repo_path, backend, COUNT(*) FROM sessions INDEXED BY idx_sessions_search "
            "WHERE :app_runs OR session_id NOT IN (SELECT session_id FROM inference_run_attempts) "
            "GROUP BY repo_path, backend",
            params,
        ).fetchall()

    result = SessionPage(
        counts=dict.fromkeys(("all", *SECTIONS), 0),
        section_counts=dict.fromkeys(SECTIONS, 0),
        projects=_facets((_project_name(path), n) for path, _, n in locations),
        backends=_facets((backend, n) for _, backend, n in locations),
        indexing=indexing,
    )
    hits = []
    for row in rows:
        if row["kind"] == "hit":
            hits.append(row)
            continue
        name, kept, n = row["name"], bool(row["kept"]), row["n"]
        result.counts["all"] += n
        result.counts[name] += n
        if kept:
            result.counts["kept"] += n
        if not query.filters or name in query.filters or (kept and "kept" in query.filters):
            result.total += n
            result.section_counts[_section(name, kept)] += n
    for row in hits[: query.limit]:
        result.ids.append(row["session_id"])
        result.sections[row["session_id"]] = _section(row["name"], bool(row["kept"]))
    if len(hits) > query.limit:
        last = hits[query.limit - 1]
        result.next_cursor = _encode_cursor(last["n"], last["updated_at"], last["session_id"])
    return result
