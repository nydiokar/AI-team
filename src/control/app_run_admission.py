"""Admit an app run (#475): check it against the key, then store it in one transaction.

The checks that need no database are in ``app_runs``; the transaction is
``MeshDB.create_app_run``. A run that is admitted waits in the ordinary turn queue.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from typing import Any

from config.models import unknown_model_detail
from src.control import turn_admission
from src.control.app_keys import AppKey
from src.control.app_runs import (
    MAX_KEY_CHARS,
    AppRunRecord,
    NewAppRun,
    RunCreate,
    RunRefused,
    checked_content,
    request_digest,
)
from src.control.turn_queue import CapacityError
from src.control.turn_scheduler import notify_turn_queue_changed
from src.core.access import AccessLevel
from src.core.interfaces import SessionOrigin
from src.services.session_store import SessionStore

logger = logging.getLogger(__name__)

# The origin that marks a run's session.
RUN_ORIGIN_KIND = "app"


def _idempotency_key(raw: str | None) -> str:
    key = (raw or "").strip()
    if not key:
        raise RunRefused(422, "idempotency_key_required", "send an Idempotency-Key header")
    if len(key) > MAX_KEY_CHARS or not (key.isascii() and key.isprintable()):
        raise RunRefused(
            422, "invalid_idempotency_key", f"1-{MAX_KEY_CHARS} printable ASCII characters"
        )
    return key


def _check_scope(key: AppKey, body: RunCreate) -> tuple[str | None, tuple[str, ...]]:
    """``(read folder, nodes that have it)`` when the key allows what is asked."""
    scope = key.scope
    if body.access not in scope.access:
        raise RunRefused(403, "not_allowed", "this key does not allow that access level")
    if body.engine.model not in scope.engines.get(body.engine.backend, ()):
        raise RunRefused(403, "not_allowed", "this key does not allow that engine and model")
    if body.access != AccessLevel.READ:
        if body.folder is not None:
            raise RunRefused(422, "invalid_folder", "only access 'read' takes a folder")
        return None, ()
    nodes = tuple(f.node for f in scope.read_folders if f.path == body.folder)
    if not nodes:
        raise RunRefused(403, "not_allowed", "this key does not allow that folder")
    return body.folder, nodes


def admit_run(
    db: Any,
    store: SessionStore,
    key: AppKey,
    body: RunCreate,
    idempotency_key: str | None,
    *,
    fleet_cap: int,
) -> tuple[AppRunRecord, bool]:
    """Blocking. ``(run, whether it is new)``; raises ``RunRefused`` or a
    ``TurnQueueError``, and then nothing was stored."""
    request_key = _idempotency_key(idempotency_key)
    digest = request_digest(body)

    # A repeat is answered from what is stored: also when the queue is full, no worker
    # is left or the model catalog has changed since.
    found = db.app_run_for_key(key.app, request_key)
    if found is not None:
        run_id, stored_digest = found
        if stored_digest != digest:
            raise RunRefused(409, "idempotency_key_reused")
        record = db.get_app_run(key.app, run_id)
        assert record is not None
        return record, False

    read_root, read_nodes = _check_scope(key, body)
    unknown = unknown_model_detail(body.engine.backend, body.engine.model)
    if unknown:
        raise RunRefused(422, "unknown_model", unknown)
    content = checked_content(body)
    run = NewAppRun(
        run_id=f"run_{uuid.uuid4().hex}",
        app=key.app,
        key_id=key.key_id,
        idempotency_key=request_key,
        body_digest=digest,
        access=body.access,
        read_root=read_root,
        read_nodes=read_nodes,
        backend=body.engine.backend,
        model=body.engine.model,
        max_parallel=key.scope.max_parallel,
        max_per_day=key.scope.max_per_day,
        content=content,
    )

    def insert_session(conn: sqlite3.Connection, node_id: str) -> str:
        session = store.new_session(
            run.backend,
            # Level ``read`` works in the folder; the worker makes one for the others.
            read_root or "",
            machine_id=node_id,
            origin=SessionOrigin(channel="api", kind=RUN_ORIGIN_KIND),
            model=run.model,
            access=run.access.value,
            access_read_root=read_root,
        )
        store.insert_on(conn, session)
        return session.session_id

    # [step 5] Waiting runs share the fleet allowance with people's turns here.
    try:
        with turn_admission.ALLOWANCE.reserve(fleet_cap) as slot:
            record, created = db.create_app_run(
                run, insert_session, fleet_cap=fleet_cap, external_waiting=slot["legacy"]
            )
            if created:
                slot["committed"] = 1
    except CapacityError as exc:
        raise RunRefused(429, "run_queue_full", "too many turns are waiting") from exc
    if created:
        store.mirror(record.attempts[-1].session_id)
        notify_turn_queue_changed()
        logger.info("event=app_run_admitted run_id=%s app=%s", record.run_id, record.app)
    return record, created
