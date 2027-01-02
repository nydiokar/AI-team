"""
File-backed session store.

Layout:
  state/sessions/<session_id>.json       — one file per session
  state/telegram/active_bindings.json    — chat_id (str) -> session_id

  state/sessions/pending/<session_id>.json — changes the DB has not accepted yet
  state/sessions/pending/unreadable/      — such records that make no sense, for an operator

With the mesh DB configured (MESH_SHADOW_WRITE=true, the default) the DB row is the
record and the JSON file is a recovery copy, written after the commit. Without it
(file-only mode) the JSON file is the record.

No writer replaces a whole record. ``mutate`` is for commands: it reads, checks and
changes the record in one transaction, and raises when that fails. ``save`` is for turn
paths that must keep going: it writes only what the caller changed since it read the
session, and keeps a change the DB refused in ``pending``. Reads show pending changes,
and the next save of that session or ``reconcile_pending`` stores them, unless the row
got a newer value in the meantime.
"""

import copy
import json
import logging
import os
import socket
import sqlite3
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from pydantic import BaseModel

from src.control.db import SESSION_INSERT_ONLY
from src.control.turn_queue import BackingStoreError
from src.core.interfaces import APP_RUN_ORIGIN_KIND, Session, SessionOrigin, SessionStatus
from src.core.session_projection import (
    SessionListProjection,
    session_columns,
    session_values,
    storable_text,
)
from src.core.timeutil import now_iso

logger = logging.getLogger(__name__)

# Anchor to the project root (three levels up from this file: src/core/session_store.py)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_SESSIONS_DIR = _PROJECT_ROOT / "state" / "sessions"
_BINDINGS_FILE = _PROJECT_ROOT / "state" / "telegram" / "active_bindings.json"


# Guards read-modify-write of the files above. The gateway has two stores (orchestrator
# and Telegram) over the same directory, so the lock belongs to the module. Reentrant:
# a pending record that makes no sense is moved aside from inside a locked update.
_FILES_LOCK = threading.RLock()

_TASK_HISTORY_MAX = 20

_READ_ERRORS = (BackingStoreError, sqlite3.Error, OSError)
_BAD_RECORD = (AttributeError, KeyError, OverflowError, TypeError, ValueError)
_STORE_ERRORS = (*_READ_ERRORS, *_BAD_RECORD)

_APPENDED = frozenset({"task_history", "previous_backend_session_ids"})

# Written directly in the DB too (turn completion, driver loss, stop, close), with values
# that come back. "Still the value I changed" does not prove that nobody wrote them since.
_REWRITTEN = frozenset(
    {
        "status",
        "driver_type",
        "driver_status",
        "cache_health",
        "cache_unhealthy_count",
        "last_summary",
        "last_result_summary",
        "last_files_modified",
        "last_artifact_path",
    }
)


class FieldChange(BaseModel):
    """One column a writer changed, when, and the value it changed it from."""

    value: str | int | None
    at: str
    base: str | int | None = None
    known_base: bool = True


class SaveOutcome(BaseModel):
    """What became of a ``save``. ``pending``: the DB refused it, the change is kept on
    disk and will be stored. ``failed``: it is stored nowhere. ``kept`` names the fields
    where another writer's newer value stayed."""

    state: Literal["saved", "pending", "failed"]
    kept: list[str] = []


class SessionEditRefused(Exception):
    """Raised by a ``mutate`` edit to refuse the command. Nothing is written."""

    def __init__(self, reason: str, session: Session) -> None:
        super().__init__(reason)
        self.reason = reason
        self.session = session


def _normalized(row: dict[str, Any]) -> dict[str, Any]:
    return session_columns(SimpleNamespace(**session_values(row)))


def _columns_of(row: dict[str, Any]) -> dict[str, Any]:
    """The columns of a stored record in comparable form, limited to those it has."""
    try:
        columns = _normalized(row)
    except _BAD_RECORD:
        return dict(row)  # unreadable, e.g. an unknown status: compare it as it is
    return {name: value for name, value in columns.items() if name in row}


def _changes_of(session: Session) -> dict[str, FieldChange]:
    """What the caller changed since the session was read. An object that was not read
    from the store has no base, so all of it counts as changed."""
    columns = session_columns(session)
    base = _columns_of(session.loaded_row) if session.loaded_row is not None else {}
    at = now_iso()
    return {
        name: FieldChange(value=value, at=at, base=base.get(name), known_base=name in base)
        for name, value in columns.items()
        if name not in SESSION_INSERT_ONLY and (name not in base or base[name] != value)
    }


def _append_new(current: str, change: FieldChange) -> str:
    """Add the entries a writer appended to a list that someone else also changed."""
    before = json.loads(str(change.base or "[]"))
    merged = json.loads(current or "[]")
    merged += [
        entry
        for entry in json.loads(str(change.value))
        if entry not in before and entry not in merged
    ]
    return json.dumps(merged)


def _storable(change: FieldChange) -> FieldChange:
    """``change`` with a value SQLite accepts. Raises ``ValueError`` when there is none:
    one such value would make the DB refuse every later command on the session."""
    if isinstance(change.value, str):
        return change.model_copy(update={"value": storable_text(change.value)})
    if change.value is not None and not -(2**63) <= change.value < 2**63:
        raise ValueError("number too large to store")
    return change


def _parse_pending(body: bytes) -> dict[str, FieldChange]:
    """Read a pending record. Raises one of ``_BAD_RECORD`` unless every value is one that
    ``save`` could have written, so that a damaged record fails here and nowhere else."""
    record = {name: _storable(FieldChange(**c)) for name, c in json.loads(body).items()}
    if not record:
        raise ValueError("empty record")
    blank = dict.fromkeys(("session_id", "backend", "repo_path", "created_at", "updated_at"), "")
    default = _normalized({**blank, "status": "idle"})
    values = {name: change.value for name, change in record.items()}
    bases = {n: c.base for n, c in record.items() if n in _APPENDED and c.known_base}
    for columns in (values, bases):
        normal = _normalized({**default, **columns})
        for name, value in columns.items():
            if (
                name not in default
                or name in SESSION_INSERT_ONLY
                or normal[name] != value
                or (value is None and default[name] is not None)
            ):
                raise ValueError(f"unusable value for {name}")
    return record


def _merge(
    current: dict[str, Any], changes: dict[str, FieldChange], *, replay: bool = False
) -> tuple[dict[str, Any], list[str]]:
    """Columns to write so that ``changes`` hold on top of ``current``, and the columns
    left alone because ``current`` already has another writer's newer value.

    ``replay``: the changes were made earlier. A ``_REWRITTEN`` field then also stays as
    it is when the row was written after the change."""
    updates: dict[str, Any] = {}
    kept: list[str] = []
    for name, change in changes.items():
        if name not in current or current[name] == change.value:
            continue
        if replay and name in _REWRITTEN and str(current.get("updated_at") or "") > change.at:
            kept.append(name)
        elif not change.known_base or current[name] == change.base:
            updates[name] = change.value
        elif name in _APPENDED:
            merged = _append_new(current[name], change)
            if name == "task_history":
                merged = json.dumps(json.loads(merged)[-_TASK_HISTORY_MAX:])
            updates[name] = merged
        elif name == "updated_at":
            updates[name] = max(str(current[name]), str(change.value))
        else:
            kept.append(name)
    return updates, kept


def _write_file(path: Path, text: str, *, sync: bool = False) -> None:
    """Replace a file in one step, so a reader or a crash never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(text)
            if sync:
                handle.flush()
                os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _is_app_run_file(path: Path) -> bool:
    """Whether a JSON copy is an app run's session (#475): there is no attempts table
    to ask when the database is gone. An unreadable file is left to the reader."""
    try:
        origin = json.loads(path.read_text(encoding="utf-8")).get("origin") or {}
        return origin.get("kind") == "app"
    except (OSError, ValueError, AttributeError):
        return False


class SessionListRead(BaseModel):
    """Read provenance; recovered or skipped rows do not establish a live inventory."""

    sessions: list[SessionListProjection]
    source: Literal["database", "json"]
    partial: bool = False


class SessionStore:
    def __init__(self):
        _SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        _BINDINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        # session_id -> last status value we emitted a change event for. Lets
        # save() push a `session_status_changed` event ONLY on a real transition
        # (the single choke point — every status write funnels through save(), so
        # the push can never drift out of sync with a new transition site).
        self._last_status: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Session CRUD
    # ------------------------------------------------------------------

    def new_session(
        self,
        backend: str,
        repo_path: str,
        telegram_chat_id: int | None = None,
        owner_user_id: int | None = None,
        machine_id: str | None = None,
        session_id: str | None = None,
        *,
        origin: SessionOrigin | None = None,
        model: str | None = None,
        role_boot: str | None = None,
        continued_from: str | None = None,
        access: str | None = None,
        access_read_root: str | None = None,
    ) -> Session:
        """The record ``create`` inserts. Stores nothing: for a writer that inserts
        it in its own transaction."""
        # A11: stamp the pinned node atomically at create time. Previously this
        # always wrote `socket.gethostname()` (the local host) and callers that
        # wanted a remote pin had to set `machine_id` and `save()` afterwards —
        # a window in which the just-written JSON/DB row named the LOCAL host.
        # A concurrent read (e.g. the gateway's own worker pool picking the task
        # off the queue) in that window saw machine_id=<local host>, so the
        # affinity check ran the remote-pinned task locally. Accepting the pin
        # here closes that window: the row never transiently names the wrong node.
        pinned = (machine_id or "").strip() or socket.gethostname()
        return Session(
            # [A82 Stage 4e] an explicit id makes a respawn's create convergent.
            session_id=session_id or uuid.uuid4().hex[:12],
            backend=backend,
            repo_path=repo_path,
            status=SessionStatus.IDLE,
            created_at=now_iso(),
            updated_at=now_iso(),
            machine_id=pinned,
            telegram_chat_id=telegram_chat_id,
            owner_user_id=owner_user_id,
            origin=origin,
            model=model or None,
            role_boot=role_boot or None,
            continued_from=continued_from or None,
            access=access,
            access_read_root=access_read_root,
        )

    def create(
        self,
        backend: str,
        repo_path: str,
        telegram_chat_id: int | None = None,
        owner_user_id: int | None = None,
        machine_id: str | None = None,
        session_id: str | None = None,
        *,
        origin: SessionOrigin | None = None,
        model: str | None = None,
        role_boot: str | None = None,
        continued_from: str | None = None,
        access: str | None = None,
        access_read_root: str | None = None,
    ) -> Session:
        """Insert a session with everything fixed at creation. Raises
        ``BackingStoreError`` when it could not be stored. An explicit ``session_id``
        that already exists returns the stored session unchanged."""
        session = self.new_session(
            backend,
            repo_path,
            telegram_chat_id,
            owner_user_id,
            machine_id,
            session_id,
            origin=origin,
            model=model,
            role_boot=role_boot,
            continued_from=continued_from,
            access=access,
            access_read_root=access_read_root,
        )
        pinned = session.machine_id
        columns = session_columns(session)
        try:
            row, _ = self._commit(session.session_id, lambda row: None if row else columns)
        except OSError as e:
            raise BackingStoreError(
                f"session not stored: {e}", session_id=session.session_id
            ) from e
        stored = self._from_row(row or columns)
        if (stored.access, stored.access_read_root) != (access, access_read_root):
            # A session that lost its level on the way to disk would have full access.
            raise BackingStoreError(
                "session stored without its access level", session_id=session.session_id
            )
        self._emit_status_change(stored)
        logger.info(
            f"session_created id={session.session_id} backend={backend} path={repo_path} machine_id={pinned}"
        )
        return stored

    def get(self, session_id: str, *, strict: bool = False) -> Session | None:
        """Read a session. The JSON copy answers when the DB cannot.

        None normally means the session does not exist, but it also results when the DB
        read failed and there is no usable JSON copy. A caller that ends, replaces or
        discards something because a session is missing or finished must pass
        ``strict=True``: any failed read then raises ``BackingStoreError``.
        """
        try:
            pending = self._read_pending(session_id)
        except OSError as e:
            if strict:
                raise BackingStoreError(
                    f"pending changes unreadable: {e}", session_id=session_id
                ) from e
            pending = {}
        try:
            db = self._database()
            row = db.get_session(session_id) if db is not None else None
        except _READ_ERRORS as e:
            if strict:
                raise BackingStoreError(f"session read failed: {e}", session_id=session_id) from e
            logger.warning("event=session_db_read_failed id=%s err=%s", session_id, e)
            row = None
        if row:
            try:
                return self._from_row(row, pending)
            except _BAD_RECORD as e:
                if strict:
                    raise BackingStoreError(
                        f"session row unreadable: {e}", session_id=session_id
                    ) from e
                logger.warning(
                    "session_db_row_parse_failed id=%s err=%s — falling back to JSON",
                    session_id,
                    e,
                )
        # Fall back to JSON file when DB is unavailable or row is missing.
        try:
            stored = self._read_json(session_id)
            return self._from_row(stored, pending) if stored is not None else None
        except (OSError, *_BAD_RECORD) as e:
            if strict:
                raise BackingStoreError(
                    f"session file unreadable: {e}", session_id=session_id
                ) from e
            logger.warning(f"session_load_failed id={session_id} error={e}")
            return None

    def mutate(
        self,
        session_id: str,
        edit: Callable[[Session], None],
        *,
        touch: bool = True,
    ) -> Session | None:
        """Run one command on the current record: read, check and write in one
        transaction. Only the fields ``edit`` changes are written.

        ``edit`` may raise ``SessionEditRefused``. Returns the stored session, or None
        when there is none. Raises ``BackingStoreError`` when it could not be stored;
        nothing is then written or kept for later.
        """
        pending: dict[str, FieldChange] = {}

        def change(row: dict[str, Any] | None) -> dict[str, Any] | None:
            nonlocal pending
            if row is None:
                return None
            # Read under the write lock: a save refused while this waited belongs here.
            pending = self._pending_or_empty(session_id)
            session = self._from_row(row, pending)
            edit(session)
            if touch:
                session.updated_at = now_iso()
            stored = _columns_of(row)
            return {
                name: value
                for name, value in session_columns(session).items()
                if name not in SESSION_INSERT_ONLY and (name not in stored or stored[name] != value)
            }

        try:
            row, _ = self._commit(session_id, change)
        except (OSError, *_BAD_RECORD) as e:
            raise BackingStoreError(f"session not stored: {e}", session_id=session_id) from e
        if row is None:
            return None
        self._settle_pending(session_id, pending)
        session = self._from_row(row)
        self._emit_status_change(session)
        return session

    def save(self, session: Session, *, touch: bool = True) -> SaveOutcome:
        """Store what the caller changed on ``session`` since it was read.

        For turn paths: it does not raise on a storage failure. A field that another
        writer changed in the meantime keeps that newer value, except that entries
        appended to the histories are added. A change the DB refuses is kept in
        ``pending`` and the outcome says so.

        `touch=True` (default) stamps `updated_at = now` — the session's
        last-ACTIVITY time (new message, turn outcome, status change, close).
        `touch=False` persists an internal/bookkeeping change (e.g. a restart
        marking a pooled SDK client `driver_status='lost'`) WITHOUT rewriting
        `updated_at`, so gateway restarts never float idle conversations to the
        top or lie about when the operator last acted. Empty `updated_at` is
        still initialized once so the field is never blank.
        """
        if touch or not session.updated_at:
            session.updated_at = now_iso()
        session_id = session.session_id
        columns = session_columns(session)
        changes = _changes_of(session)
        pending: dict[str, FieldChange] = {}
        kept: list[str] = []

        def change(row: dict[str, Any] | None) -> dict[str, Any] | None:
            nonlocal pending
            if row is None:
                return columns
            pending = self._pending_or_empty(session_id)
            current = _columns_of(row)
            replayed, _ = _merge(current, pending, replay=True)
            updates, newer = _merge({**current, **replayed}, changes)
            kept[:] = newer
            return {**replayed, **updates}

        state: Literal["saved", "pending", "failed"] = "saved"
        try:
            self._commit(session_id, change)
            self._settle_pending(session_id, pending)
        except _STORE_ERRORS as e:
            state = self._keep_pending(session_id, changes, session.loaded_row)
            logger.warning(
                "event=session_save_degraded session_id=%s state=%s fields=%s err=%s",
                session_id,
                state,
                ",".join(changes),
                e,
            )
            from src.core.observability import emit_event

            emit_event(
                "session_save_degraded", session_id=session_id, state=state, fields=list(changes)
            )
        if kept:
            logger.info(
                "event=session_save_kept_newer session_id=%s fields=%s", session_id, ",".join(kept)
            )
        if state != "failed":
            session.loaded_row = columns
            if "status" not in kept:
                self._emit_status_change(session)
        return SaveOutcome(state=state, kept=kept)

    def reconcile_pending(self, limit: int = 100) -> int:
        """Store pending changes, for at most ``limit`` sessions. Returns how many.

        A field changed by someone else since then keeps the newer value. A record that
        cannot be stored is skipped and takes no part of the limit. A database outage
        ends the pass: the remaining records would wait for it one by one.
        """
        settled = 0
        for session_id in self._pending_ids():
            if settled >= limit:
                break
            try:
                settled += self._reconcile_one(session_id)
            except _STORE_ERRORS as e:
                # Refused data is about this row; every other DB error is an outage.
                outage = isinstance(e, (BackingStoreError, sqlite3.Error)) and not isinstance(
                    e.__cause__ or e, (sqlite3.IntegrityError, sqlite3.DataError)
                )
                logger.warning(
                    "event=session_reconcile_%s id=%s err=%s",
                    "stopped" if outage else "skipped",
                    session_id,
                    e,
                )
                if outage:
                    break
        return settled

    def _reconcile_one(self, session_id: str) -> bool:
        pending = self._read_pending(session_id)
        if not pending:
            return False
        row, _ = self._commit(
            session_id,
            lambda row: _merge(_columns_of(row), pending, replay=True)[0] if row else None,
        )
        self._settle_pending(session_id, pending)
        logger.info(
            "event=session_reconciled id=%s fields=%s found=%s",
            session_id,
            ",".join(pending),
            row is not None,
        )
        return True

    def _emit_status_change(self, session: Session) -> None:
        """Push a `session_status_changed` SSE event when (and only when) the
        session's status actually transitioned since the last save.

        This is the missing half of the push contract: status writes previously
        persisted silently, so the UI only caught up on a poll or a remount (the
        operator's "frozen until I leave and come back"). Any event carrying a
        ``session_id`` drives the frontend's live invalidation of that session's
        read-models (incl. the durable-state panel). Best-effort: observability
        must never break a persist."""
        try:
            sid = session.session_id
            if not sid:
                return
            status = getattr(session.status, "value", None) or str(session.status)
            prev = self._last_status.get(sid)
            if prev == status:
                return
            self._last_status[sid] = status
            from src.core.observability import emit_event

            emit_event(
                "session_status_changed",
                session_id=sid,
                status=status,
                previous_status=prev,
            )
        except Exception as e:
            logger.debug(
                "session_status_emit_failed id=%s err=%s", getattr(session, "session_id", "?"), e
            )

    def list_all(
        self, limit: int = 10000, *, keep_pinned: bool | None = None, app_runs: bool = True
    ) -> list[Session]:
        """Whole records, for lifecycle work. A surface that shows them to a person
        passes ``app_runs=False``."""
        # Read from DB first when available (DB is canonical state source).
        waiting = set(self._pending_ids())
        try:
            db = self._database()
            if db is not None:
                rows = db.list_sessions(limit=limit, keep_pinned=keep_pinned, app_runs=app_runs)
                sessions = []
                for row in rows:
                    try:
                        sessions.append(self._from_row(row, self._pending_for(row, waiting)))
                    except Exception as e:
                        sid = row.get("session_id", "unknown")
                        logger.warning(
                            "session_db_row_parse_failed id=%s err=%s — skipping",
                            sid,
                            e,
                        )
                return sessions
        except _READ_ERRORS as e:
            logger.warning("event=session_db_list_failed err=%s", e)
        # Fall back to JSON directory scan when DB is unavailable.
        sessions = []
        for p in sorted(
            _SESSIONS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True
        ):
            if len(sessions) >= limit:
                break
            try:
                stored = json.loads(p.read_text(encoding="utf-8"))
                session = self._from_row(stored, self._pending_for(stored, waiting))
                if keep_pinned is not None and bool(session.keep_pinned) != keep_pinned:
                    continue
                if not app_runs and session.origin and session.origin.kind == APP_RUN_ORIGIN_KIND:
                    continue
                sessions.append(session)
            except Exception:
                pass
        return sessions

    def list_summaries(
        self, limit: int = 200, *, keep_pinned: bool | None = None
    ) -> list[SessionListProjection]:
        """Compatibility reader; callers needing availability use read_summaries."""
        return self.read_summaries(limit, keep_pinned=keep_pinned).sessions

    def read_summaries(
        self,
        limit: int = 200,
        *,
        keep_pinned: bool | None = None,
        session_ids: list[str] | None = None,
        app_runs: bool = False,
    ) -> SessionListRead:
        """Compact rows plus explicit fallback/parse-failure provenance."""
        partial: bool = False
        db = None
        waiting = set(self._pending_ids())
        # Read from DB first when available (DB is canonical state source).
        try:
            db = self._database()
            if db is not None:
                rows = db.list_session_summaries(
                    limit=limit,
                    keep_pinned=keep_pinned,
                    session_ids=session_ids,
                    app_runs=app_runs,
                )
                sessions: list[SessionListProjection] = []
                for row in rows:
                    try:
                        pending = self._pending_for(row, waiting)
                        sessions.append(SessionListProjection.from_row(self._overlay(row, pending)))
                    except Exception as e:
                        partial = True
                        sid = row.get("session_id", "unknown")
                        logger.warning(
                            "session_db_row_parse_failed id=%s err=%s — skipping",
                            sid,
                            e,
                        )
                return SessionListRead(sessions=sessions, source="database", partial=partial)
        except sqlite3.OperationalError:
            if db is not None and getattr(db._local, "read_deadline", None) is not None:
                raise  # cancellation/SQL failure cannot become an unbudgeted fallback
            logger.warning("event=session_db_list_failed", exc_info=True)
        except _READ_ERRORS as e:
            logger.warning("event=session_db_list_failed err=%s", e)
        # Fall back to JSON directory scan when DB is unavailable.
        sessions = []
        for p in sorted(
            _SESSIONS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True
        ):
            if len(sessions) >= limit:
                break
            try:
                if session_ids is not None and p.stem not in session_ids:
                    continue
                if session_ids is None and not app_runs and _is_app_run_file(p):
                    continue
                stored = json.loads(p.read_text(encoding="utf-8"))
                session = SessionListProjection.from_row(
                    self._overlay(stored, self._pending_for(stored, waiting))
                )
                if keep_pinned is not None and bool(session.keep_pinned) != keep_pinned:
                    continue
                sessions.append(session)
            except Exception:
                partial = True
        return SessionListRead(sessions=sessions, source="json", partial=partial)

    def delete(self, session_id: str) -> None:
        with _FILES_LOCK:
            (_SESSIONS_DIR / f"{session_id}.json").unlink(missing_ok=True)
            self._pending_path(session_id).unlink(missing_ok=True)
        # Drop the status-change cache entry so it can't grow unbounded over the
        # process lifetime (one entry per session ever saved).
        self._last_status.pop(session_id, None)

    def prune_empty_closed_sessions(
        self, limit: int = 100, *, dry_run: bool = True
    ) -> dict[str, Any]:
        """Prune closed sessions that have no durable conversation/evidence.

        DB rows are canonical for this operation. The DB layer owns the strict
        eligibility predicate and rechecks it at delete time; this store removes
        the JSON mirrors and stale Telegram bindings for rows actually deleted.
        """
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return {"matched": 0, "deleted": 0, "session_ids": [], "dry_run": dry_run}

        bounded_limit: int = max(1, int(limit))
        rows = db.list_empty_closed_sessions(limit=bounded_limit)
        session_ids: list[str] = [str(row["session_id"]) for row in rows]
        if dry_run or not session_ids:
            return {
                "matched": len(session_ids),
                "deleted": 0,
                "session_ids": session_ids,
                "dry_run": dry_run,
            }

        deleted_ids = db.delete_empty_closed_sessions(session_ids)
        for sid in deleted_ids:
            self.delete(sid)
        if deleted_ids:
            with _FILES_LOCK:
                bindings = self._load_bindings()
                keep = {
                    chat_id: sid for chat_id, sid in bindings.items() if sid not in set(deleted_ids)
                }
                if keep != bindings:
                    self._save_bindings(keep)
        return {
            "matched": len(session_ids),
            "deleted": len(deleted_ids),
            "session_ids": deleted_ids,
            "dry_run": dry_run,
        }

    # ------------------------------------------------------------------
    # Telegram active binding  (chat_id -> session_id)
    # ------------------------------------------------------------------

    def bind(self, chat_id: int, session_id: str) -> None:
        with _FILES_LOCK:
            bindings = self._load_bindings()
            bindings[str(chat_id)] = session_id
            self._save_bindings(bindings)

    def unbind(self, chat_id: int, session_id: str | None = None) -> bool:
        """Remove the chat's binding; with ``session_id``, only while it still names
        that session. False ⇒ it names another one now and was left alone."""
        with _FILES_LOCK:
            bindings = self._load_bindings()
            bound = bindings.get(str(chat_id))
            if session_id is not None and bound not in (None, session_id):
                return False
            bindings.pop(str(chat_id), None)
            self._save_bindings(bindings)
        return True

    def bound_session_id(self, chat_id: int) -> str | None:
        """The session the chat is bound to. Reads one small file: no database."""
        return self._load_bindings().get(str(chat_id)) or None

    def open_binding(self, chat_id: int, session_id: str) -> Session | None:
        """The session a binding named, or None when it is gone. A closed session is
        unbound, unless the chat has been bound elsewhere meanwhile."""
        session = self.get(session_id)
        if session and session.status == SessionStatus.CLOSED:
            # Stale binding — clean it up and treat as no active session
            self.unbind(chat_id, session_id)
            return None
        return session

    def get_active(self, chat_id: int) -> Session | None:
        while session_id := self.bound_session_id(chat_id):
            session = self.open_binding(chat_id, session_id)
            if session or self.bound_session_id(chat_id) in (None, session_id):
                return session
        return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _database(self) -> Any:
        """The configured DB, or None in file-only mode. Raises when the DB is
        configured but cannot be opened: that is an outage, not file-only mode."""
        from src.control.db import db_open_failed, get_db

        db = get_db()
        if db is None and db_open_failed():
            raise BackingStoreError("session database could not be opened")
        return db

    def _commit(
        self,
        session_id: str,
        change: Callable[[dict[str, Any] | None], dict[str, Any] | None],
        *,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Apply ``change`` to the stored record and return the record after it, with
        whether anything was written. The commit is the acknowledgement; a failed JSON
        copy only logs. With ``connection`` the write joins the caller's transaction,
        and the caller mirrors the row once that committed."""
        db = self._database()
        if db is None:
            with _FILES_LOCK:
                stored = self._read_json_or_none(session_id)
                columns = change(stored)
                if not columns:
                    return stored, False
                merged = {**(stored or {}), **columns}
                self._write(self._from_dict(merged))
                return merged, True

        after: dict[str, Any] | None = None

        def in_transaction(row: dict[str, Any] | None) -> dict[str, Any] | None:
            nonlocal after
            stored = row if row is not None else self._read_json_or_none(session_id)
            columns = change(stored)
            after = {**(stored or {}), **(columns or {})} or None
            if row is None and after is not None:
                return session_columns(self._from_dict(after))  # known only to the JSON file
            return columns

        if connection is not None:
            return after, db.write_session(session_id, in_transaction, connection=connection)
        written = db.write_session(session_id, in_transaction)
        if written:
            self._mirror(db, session_id)
        return after, written

    def insert_on(self, connection: sqlite3.Connection, session: Session) -> None:
        """Insert a ``new_session`` record in the caller's open write transaction."""
        columns = session_columns(session)
        self._commit(
            session.session_id,
            lambda row: None if row else columns,
            connection=connection,
        )

    def mirror(self, session_id: str) -> None:
        """Refresh the JSON copy of a row another writer committed."""
        db = self._database()
        if db is not None:
            self._mirror(db, session_id)

    def _mirror(self, db: Any, session_id: str) -> None:
        """Refresh the JSON copy from the committed row. Reading the row under the file
        lock keeps an older commit from overwriting the copy of a newer one."""
        try:
            with _FILES_LOCK:
                row = db.get_session(session_id)
                if row is not None:
                    self._write(self._from_dict(row))
        except (sqlite3.Error, OSError, *_BAD_RECORD) as e:
            logger.warning("event=session_mirror_failed id=%s err=%s", session_id, e)

    def _write(self, session: Session) -> None:
        _write_file(
            _SESSIONS_DIR / f"{session.session_id}.json",
            json.dumps(self._to_dict(session), indent=2, ensure_ascii=False),
        )

    def _read_json(self, session_id: str) -> dict[str, Any] | None:
        path = _SESSIONS_DIR / f"{session_id}.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _read_json_or_none(self, session_id: str) -> dict[str, Any] | None:
        """For a write: a file that does not parse holds nothing to preserve."""
        try:
            return self._read_json(session_id)
        except ValueError as e:
            logger.warning("session_load_failed id=%s error=%s", session_id, e)
            return None

    # --- changes the DB has not accepted yet ---

    def _pending_path(self, session_id: str) -> Path:
        return _SESSIONS_DIR / "pending" / f"{session_id}.json"

    def _pending_ids(self) -> list[str]:
        return sorted(path.stem for path in (_SESSIONS_DIR / "pending").glob("*.json"))

    def _pending_for(self, row: dict[str, Any], waiting: set[str]) -> dict[str, FieldChange]:
        session_id = str(row.get("session_id") or "")
        return self._pending_or_empty(session_id) if session_id in waiting else {}

    def _pending_or_empty(self, session_id: str) -> dict[str, FieldChange]:
        try:
            return self._read_pending(session_id)
        except OSError:
            return {}  # logged; the record stays for a later pass

    def _read_pending(self, session_id: str) -> dict[str, FieldChange]:
        """The pending changes of a session. A record that makes no sense is moved aside.
        Raises ``OSError`` when the record cannot be read or moved."""
        path = self._pending_path(session_id)
        try:
            body = path.read_bytes()
            try:
                return _parse_pending(body)
            except _BAD_RECORD as e:
                reason = repr(e)
            with _FILES_LOCK:
                if path.read_bytes() != body:
                    return self._read_pending(session_id)
                aside = path.parent / "unreadable" / f"{session_id}.{uuid.uuid4().hex[:8]}.json"
                aside.parent.mkdir(exist_ok=True)
                path.replace(aside)
        except FileNotFoundError:
            return {}
        except OSError as e:
            logger.error("event=session_pending_unreadable id=%s err=%s", session_id, e)
            raise
        logger.error(
            "event=session_pending_quarantined id=%s file=%s err=%s", session_id, aside, reason
        )
        from src.core.observability import emit_event

        emit_event("session_pending_quarantined", session_id=session_id, file=str(aside))
        return {}

    def _keep_pending(
        self,
        session_id: str,
        changes: dict[str, FieldChange],
        loaded_row: dict[str, Any] | None,
    ) -> Literal["pending", "failed"]:
        """Add ``changes`` to the pending record. Each field keeps the base of its first
        pending change: that is the value the DB still has. The exception is a writer who
        read a row that was already newer than that change."""
        seen = str((loaded_row or {}).get("updated_at") or "")
        try:
            with _FILES_LOCK:
                record = self._read_pending(session_id)
                updates, _ = _merge({name: c.value for name, c in record.items()}, changes)
                for name, change in changes.items():
                    held = record.get(name)
                    if held is None or (name in _REWRITTEN and seen > held.at):
                        record[name] = change
                    elif name in updates or held.value == change.value:
                        value = updates.get(name, held.value)
                        record[name] = held.model_copy(update={"value": value, "at": change.at})
                self._write_pending(session_id, record)
            return "pending"
        except OSError as e:
            logger.error("event=session_pending_write_failed id=%s err=%s", session_id, e)
            return "failed"

    def _settle_pending(self, session_id: str, stored: dict[str, FieldChange]) -> None:
        """Drop what was just stored. A change added meanwhile stays, now based on the
        stored value. A failure here only logs: the data is committed, and replaying it
        finds the stored values already in place."""
        if not stored:
            return
        try:
            with _FILES_LOCK:
                rest = {
                    name: change.model_copy(update={"base": stored[name].value})
                    if name in stored
                    else change
                    for name, change in self._read_pending(session_id).items()
                    if change != stored.get(name)
                }
                self._write_pending(session_id, rest)
        except OSError as e:
            logger.warning("event=session_pending_settle_failed id=%s err=%s", session_id, e)

    def _write_pending(self, session_id: str, record: dict[str, FieldChange]) -> None:
        path = self._pending_path(session_id)
        if not record:
            path.unlink(missing_ok=True)
            return
        text = json.dumps({name: change.model_dump() for name, change in record.items()})
        _write_file(path, text, sync=True)

    def _overlay(self, row: dict[str, Any], pending: dict[str, FieldChange]) -> dict[str, Any]:
        if not pending:
            return row
        return {**row, **_merge(_columns_of(row), pending, replay=True)[0]}

    def _from_row(
        self, row: dict[str, Any], pending: dict[str, FieldChange] | None = None
    ) -> Session:
        """Build a session that remembers what it was read from. The copy keeps lists
        from a JSON file from changing together with the session's own."""
        row = self._overlay(row, pending or {})
        own = {k: copy.deepcopy(v) if isinstance(v, list) else v for k, v in row.items()}
        session = self._from_dict(own)
        session.loaded_row = row
        return session

    def _load_bindings(self) -> dict[str, str]:
        if not _BINDINGS_FILE.exists():
            return {}
        try:
            return json.loads(_BINDINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_bindings(self, bindings: dict[str, str]) -> None:
        # Replaced in one step: a reader that holds no lock never sees half of it.
        _write_file(_BINDINGS_FILE, json.dumps(bindings, indent=2, ensure_ascii=False))

    @staticmethod
    def _to_dict(s: Session) -> dict:
        return {
            "session_id": s.session_id,
            "backend": s.backend,
            "repo_path": s.repo_path,
            "status": s.status.value,
            "created_at": s.created_at,
            "updated_at": s.updated_at,
            "machine_id": s.machine_id,
            "backend_session_id": s.backend_session_id,
            "model": s.model,
            "effort": s.effort,
            "last_task_id": s.last_task_id,
            "last_artifact_path": s.last_artifact_path,
            "last_summary": s.last_summary,
            "last_user_message": s.last_user_message,
            "last_result_summary": s.last_result_summary,
            "last_files_modified": s.last_files_modified or [],
            "telegram_chat_id": s.telegram_chat_id,
            "telegram_thread_id": s.telegram_thread_id,
            "owner_user_id": s.owner_user_id,
            "task_history": s.task_history or [],
            "origin": {
                "channel": (s.origin or SessionOrigin()).channel,
                "kind": (s.origin or SessionOrigin()).kind,
            },
            "driver_type": s.driver_type,
            "driver_status": s.driver_status,
            "cache_health": s.cache_health,
            "cache_unhealthy_count": s.cache_unhealthy_count,
            "previous_backend_session_ids": s.previous_backend_session_ids or [],
            "continued_from": s.continued_from,
            "access": s.access,
            "access_read_root": s.access_read_root,
            "keep_pinned": bool(getattr(s, "keep_pinned", False)),
            "keep_note": getattr(s, "keep_note", "") or "",
        }

    @staticmethod
    def _from_dict(d: dict) -> Session:
        return Session(**session_values(d))
