"""HTTP side of durable request keys: build the key from a request and word the refusals."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException, Request
from pydantic import BaseModel

from src.control.db import MeshDB, get_db
from src.control.request_keys import (
    MAX_KEY_LENGTH,
    RequestKey,
    RequestKeyRecord,
    RequestKeyReused,
    body_digest,
    request_scope,
)
from src.control.turn_queue import BackingStoreError

logger = logging.getLogger(__name__)

# ``create_session`` refusals decided before anything is written: the corrected
# request may use the same key. ``session_store_unavailable`` is a write that failed
# before any effect; ``outcome_unknown`` is not in this set.
NOTHING_CHANGED: frozenset[str] = frozenset(
    {
        "unknown_backend",
        "backend_retired",
        "unknown_model",
        "invalid_repo_path",
        "session_store_unavailable",
    }
)


def request_key(
    route: str, request: Request, header: str | None, body: BaseModel
) -> RequestKey | None:
    """The key of this request, or None when the caller sent none."""
    if not header:
        return None
    if len(header) > MAX_KEY_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"Idempotency-Key is longer than {MAX_KEY_LENGTH} characters",
        )
    capability = getattr(request.state, "case_capability", None)
    # A Case capability is reissued per turn; its holder is not.
    caller: str = (
        f"case:{capability.case_id}:{capability.role}:{capability.principal_id}"
        if capability is not None
        else request.headers.get("authorization", "")
    )
    return RequestKey(scope=request_scope(route, caller), key=header, body_digest=body_digest(body))


def reused() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "ok": False,
            "reason": "request_key_reused",
            "detail": "This Idempotency-Key was already used for a different request. "
            "Send the new request with a new key.",
        },
    )


def store_unavailable() -> HTTPException:
    """Nothing was done: the key could not be looked up or reserved."""
    return HTTPException(
        status_code=503,
        detail={"ok": False, "reason": "request_key_store_unavailable"},
    )


def lock_name(key: RequestKey | None) -> str | None:
    """Name of the in-process lock that makes a concurrent repeat wait."""
    return None if key is None else f"{key.scope}\x00{key.key}"


def _store() -> MeshDB:
    db = get_db()
    if db is None:
        raise store_unavailable()
    return db


def reserve(key: RequestKey, resource_id: str | None) -> RequestKeyRecord | None:
    """None: this call holds the key and runs the request. Blocking."""
    try:
        return _store().reserve_request_key(key, resource_id)
    except RequestKeyReused:
        raise reused() from None
    except BackingStoreError as exc:
        raise store_unavailable() from exc


def complete(key: RequestKey, answer: dict[str, Any]) -> None:
    """Best effort, after the side effect: a key left reserved is never run again."""
    try:
        _store().complete_request_key(key, answer)
    except (BackingStoreError, HTTPException) as exc:
        logger.warning("event=request_key_not_completed scope=%s err=%s", key.scope, exc)


def release(key: RequestKey) -> None:
    """Best effort: a key that stays reserved only makes the caller use a new one."""
    try:
        _store().release_request_key(key)
    except (BackingStoreError, HTTPException) as exc:
        logger.warning("event=request_key_not_released scope=%s err=%s", key.scope, exc)


def unfinished(session_id: str | None = None, case_id: str | None = None) -> HTTPException:
    """A reservation nobody is running: crashed, or failed with an unknown outcome."""
    made: str = " and ".join(
        f"{label} {value}" for label, value in (("session", session_id), ("Case", case_id)) if value
    )
    detail: dict[str, Any] = {
        "ok": False,
        "reason": "request_key_unfinished",
        "detail": "An earlier request with this Idempotency-Key did not finish, so it is "
        f"not run again. Look at {made or 'the session list'} before sending it with a new key.",
    }
    if session_id:
        detail["session_id"] = session_id
    if case_id:
        detail["case_id"] = case_id
    return HTTPException(status_code=409, detail=detail)
