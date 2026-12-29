"""
File-backed session store.

Layout:
  state/sessions/<session_id>.json       — one file per session
  state/telegram/active_bindings.json    — chat_id (str) -> session_id

Shadow writes: if the mesh DB is initialised (MESH_SHADOW_WRITE=true, the
default), every save() also calls MeshDB.upsert_session() so the DB stays in
sync.  The JSON files remain authoritative — the DB is a queryable mirror.
"""

import json
import logging
import socket
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from src.core.interfaces import Session, SessionOrigin, SessionStatus
from src.core.session_projection import SessionListProjection, session_values
from src.core.timeutil import now_iso

logger = logging.getLogger(__name__)

# Anchor to the project root (three levels up from this file: src/core/session_store.py)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_SESSIONS_DIR = _PROJECT_ROOT / "state" / "sessions"
_BINDINGS_FILE = _PROJECT_ROOT / "state" / "telegram" / "active_bindings.json"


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

    def create(
        self,
        backend: str,
        repo_path: str,
        telegram_chat_id: int | None = None,
        owner_user_id: int | None = None,
        machine_id: str | None = None,
        session_id: str | None = None,
    ) -> Session:
        # A11: stamp the pinned node atomically at create time. Previously this
        # always wrote `socket.gethostname()` (the local host) and callers that
        # wanted a remote pin had to set `machine_id` and `save()` afterwards —
        # a window in which the just-written JSON/DB row named the LOCAL host.
        # A concurrent read (e.g. the gateway's own worker pool picking the task
        # off the queue) in that window saw machine_id=<local host>, so the
        # affinity check ran the remote-pinned task locally. Accepting the pin
        # here closes that window: the row never transiently names the wrong node.
        pinned = (machine_id or "").strip() or socket.gethostname()
        session = Session(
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
        )
        self._write(session)
        self._shadow_write(session)
        logger.info(
            f"session_created id={session.session_id} backend={backend} path={repo_path} machine_id={pinned}"
        )
        return session

    def get(self, session_id: str) -> Session | None:
        # Read from DB first when available (DB is canonical state source).
        try:
            from src.control.db import get_db

            db = get_db()
            if db is not None:
                row = db.get_session(session_id)
                if row:
                    try:
                        return self._from_dict(row)
                    except Exception as e:
                        logger.warning(
                            "session_db_row_parse_failed id=%s err=%s — falling back to JSON",
                            session_id,
                            e,
                        )
        except Exception:
            pass
        # Fall back to JSON file when DB is unavailable or row is missing.
        path = _SESSIONS_DIR / f"{session_id}.json"
        if not path.exists():
            return None
        try:
            return self._from_dict(json.loads(path.read_text(encoding="utf-8")))
        except Exception as e:
            logger.warning(f"session_load_failed id={session_id} error={e}")
            return None

    def save(self, session: Session, *, touch: bool = True) -> None:
        """Persist a session.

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
        self._write(session)
        self._shadow_write(session)
        self._emit_status_change(session)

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

    def _shadow_write(self, session: Session) -> None:
        """Mirror session into the mesh DB if shadow writes are enabled."""
        try:
            from src.control.db import get_db

            db = get_db()
            if db is not None:
                db.upsert_session(session)
        except Exception as e:
            logger.debug("shadow_write_failed session_id=%s err=%s", session.session_id, e)

    def list_all(self, limit: int = 10000, *, keep_pinned: bool | None = None) -> list[Session]:
        # Read from DB first when available (DB is canonical state source).
        try:
            from src.control.db import get_db

            db = get_db()
            if db is not None:
                rows = db.list_sessions(limit=limit, keep_pinned=keep_pinned)
                sessions = []
                for row in rows:
                    try:
                        sessions.append(self._from_dict(row))
                    except Exception as e:
                        sid = row.get("session_id", "unknown")
                        logger.warning(
                            "session_db_row_parse_failed id=%s err=%s — skipping",
                            sid,
                            e,
                        )
                return sessions
        except Exception:
            pass
        # Fall back to JSON directory scan when DB is unavailable.
        sessions = []
        for p in sorted(
            _SESSIONS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True
        ):
            if len(sessions) >= limit:
                break
            try:
                session = self._from_dict(json.loads(p.read_text(encoding="utf-8")))
                if keep_pinned is not None and bool(session.keep_pinned) != keep_pinned:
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
    ) -> SessionListRead:
        """Compact rows plus explicit fallback/parse-failure provenance."""
        partial: bool = False
        db = None
        # Read from DB first when available (DB is canonical state source).
        try:
            from src.control.db import get_db

            db = get_db()
            if db is not None:
                rows = db.list_session_summaries(
                    limit=limit, keep_pinned=keep_pinned, session_ids=session_ids
                )
                sessions: list[SessionListProjection] = []
                for row in rows:
                    try:
                        sessions.append(SessionListProjection.from_row(row))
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
        except Exception:
            pass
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
                session = SessionListProjection.from_row(json.loads(p.read_text(encoding="utf-8")))
                if keep_pinned is not None and bool(session.keep_pinned) != keep_pinned:
                    continue
                sessions.append(session)
            except Exception:
                partial = True
        return SessionListRead(sessions=sessions, source="json", partial=partial)

    def delete(self, session_id: str) -> None:
        path = _SESSIONS_DIR / f"{session_id}.json"
        if path.exists():
            path.unlink()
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
        bindings = self._load_bindings()
        bindings[str(chat_id)] = session_id
        self._save_bindings(bindings)

    def unbind(self, chat_id: int) -> None:
        bindings = self._load_bindings()
        bindings.pop(str(chat_id), None)
        self._save_bindings(bindings)

    def get_active(self, chat_id: int) -> Session | None:
        bindings = self._load_bindings()
        session_id = bindings.get(str(chat_id))
        if not session_id:
            return None
        session = self.get(session_id)
        if session and session.status == SessionStatus.CLOSED:
            # Stale binding — clean it up and treat as no active session
            self.unbind(chat_id)
            return None
        return session

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _write(self, session: Session) -> None:
        path = _SESSIONS_DIR / f"{session.session_id}.json"
        path.write_text(
            json.dumps(self._to_dict(session), indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _load_bindings(self) -> dict[str, str]:
        if not _BINDINGS_FILE.exists():
            return {}
        try:
            return json.loads(_BINDINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_bindings(self, bindings: dict[str, str]) -> None:
        _BINDINGS_FILE.write_text(
            json.dumps(bindings, indent=2, ensure_ascii=False), encoding="utf-8"
        )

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
            "keep_pinned": bool(getattr(s, "keep_pinned", False)),
            "keep_note": getattr(s, "keep_note", "") or "",
        }

    @staticmethod
    def _from_dict(d: dict) -> Session:
        return Session(**session_values(d))
