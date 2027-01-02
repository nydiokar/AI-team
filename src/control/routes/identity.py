"""Identity routes: sign a device in as the owner, name the owner, see who did what.

Mounted by ``control_api.build_control_api``. The rules live in ``caller_identity`` and
``owner_token_watch``.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from src.control import caller_identity, owner_token_watch
from src.control import control_api as core
from src.control.caller_identity import AuditEntry, Caller, OwnerTokenUse
from src.control.owner_token_watch import SIGN_IN_ROUTE


class OwnerSessionOut(BaseModel):
    """A signed-in device's own credential. It is shown once and not stored."""

    ok: bool
    credential: str
    device: str
    name: str
    expires_at: str


class CallerOut(BaseModel):
    """Who the gateway takes this request to come from."""

    kind: str
    id: str
    name: str
    device: str


class OwnerNameBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class OwnerNameOut(BaseModel):
    ok: bool
    name: str


class AuditOut(BaseModel):
    entries: list[AuditEntry]


class OwnerTokenUseOut(OwnerTokenUse):
    description: str


class OwnerTokenWatchOut(BaseModel):
    """Progress towards zero uses of the raw owner token."""

    retired: bool
    started_at: str | None
    quiet_since: str | None
    retires_at: str | None
    uses: list[OwnerTokenUseOut]


def _store() -> Any:
    db = core._db()
    if db is None:
        raise HTTPException(status_code=503, detail={"ok": False, "reason": "db_unavailable"})
    return db


def _require_owner(request: Request) -> Caller:
    caller = core._caller(request)
    shared_is_owner = caller is not None and caller.kind == "node" and not core._has_owner_token()
    if caller is None or not (caller.kind in ("owner", "owner_token") or shared_is_owner):
        raise HTTPException(status_code=403, detail={"ok": False, "reason": "owner_required"})
    return caller


async def _stored[Result](operation: Callable[[Any], Result]) -> Result:
    """Run one MeshDB operation off the event loop: 503 when the database is unavailable."""
    db = _store()
    try:
        return await asyncio.to_thread(operation, db)
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=503, detail={"ok": False, "reason": "db_unavailable"}
        ) from exc


def build_router(*, require_auth: Callable[..., Any]) -> APIRouter:
    router = APIRouter(dependencies=[Depends(require_auth)])

    @router.post(SIGN_IN_ROUTE)
    async def api_owner_sign_in(request: Request) -> OwnerSessionOut:
        """Exchange the owner token, or a credential that is still valid, for this
        device's own credential. It is the one route a retired token still opens."""
        _require_owner(request)
        now = datetime.now(UTC)
        peer = request.client.host if request.client else "unknown address"
        device = f"{core._client_label(request) or 'unknown client'} at {peer}"
        return OwnerSessionOut(
            ok=True,
            credential=caller_identity.issue_owner_device(
                core._dashboard_token(), device, now=now.timestamp()
            ),
            device=device,
            name=await asyncio.to_thread(core._stored_owner_name),
            expires_at=(now + caller_identity.OWNER_DEVICE_TTL).isoformat(),
        )

    @router.get("/api/identity/me")
    def api_identity_me(request: Request) -> CallerOut:
        caller = core._caller(request)
        if caller is None:
            raise HTTPException(status_code=401, detail={"ok": False, "reason": "unidentified"})
        return CallerOut(kind=caller.kind, id=caller.id, name=caller.name, device=caller.device)

    @router.put("/api/owner/name")
    async def api_set_owner_name(body: OwnerNameBody, request: Request) -> OwnerNameOut:
        """Choose the name that records and the UI show for the owner."""
        _require_owner(request)
        try:
            name = await _stored(lambda db: str(db.rename_owner(body.name)))
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"ok": False, "reason": "invalid_name", "message": str(exc)},
            ) from exc
        return OwnerNameOut(ok=True, name=name)

    @router.get("/api/identity/audit")
    async def api_identity_audit(
        caller: str = Query(default="", max_length=128),
        path: str = Query(default="", max_length=256),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> AuditOut:
        """Write requests, newest first, by caller name or id and by path prefix."""
        entries = await _stored(
            lambda db: db.list_caller_audit(caller=caller, route=path, limit=limit)
        )
        return AuditOut(entries=entries)

    @router.get("/api/identity/owner-token")
    async def api_owner_token_watch() -> OwnerTokenWatchOut:
        """Where the raw owner token is still used, and when it will be retired."""
        report = await _stored(lambda db: db.owner_token_report())
        state, now = report.state, datetime.now(UTC)
        quiet = timedelta(seconds=state.quiet_seconds) if state else None
        open_watch = state is not None and state.retired_at is None
        return OwnerTokenWatchOut(
            retired=core._owner_token_retired(),
            started_at=state.started_at.isoformat() if state else None,
            quiet_since=(now - quiet).isoformat() if quiet is not None else None,
            retires_at=(now - quiet + owner_token_watch.QUIET_PERIOD).isoformat()
            if open_watch and quiet is not None
            else None,
            uses=[
                OwnerTokenUseOut(**use.model_dump(), description=text) for use, text in report.uses
            ],
        )

    return router
