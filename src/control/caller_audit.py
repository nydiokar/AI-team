"""Record who made each write request (pure ASGI, after the response started).

Authentication puts the ``Caller`` on ``request.state``; this middleware only reads it, so
a route cannot forget to report its caller. A failed write never changes the response: it
is logged, because a record that is missing without a trace would be worse than none.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.control.caller_identity import AuditEntry, Caller

logger = logging.getLogger(__name__)

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Hints that our own processes send each other, several a second. They change nothing.
_INTERNAL = "/internal/"


class CallerAuditMiddleware:
    def __init__(self, app: ASGIApp, component: str, get_db: Callable[[], Any]) -> None:
        self.app = app
        self.component = component
        self.get_db = get_db

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] in _READ_METHODS
            or scope["path"].startswith(_INTERNAL)
        ):
            await self.app(scope, receive, send)
            return
        status = 500

        async def _send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            caller = scope.get("state", {}).get("caller")
            if isinstance(caller, Caller):
                await asyncio.shield(asyncio.to_thread(self._record, scope, caller, status))

    def _record(self, scope: Scope, caller: Caller, status: int) -> None:
        client = scope.get("client")
        entry = AuditEntry(
            at=datetime.now(UTC).isoformat(),
            caller_kind=caller.kind,
            caller_id=caller.id,
            caller_name=caller.name,
            device=caller.device,
            component=self.component,
            method=scope["method"],
            route=getattr(scope.get("route"), "path", None) or "unmatched",
            target=str(scope.get("path", ""))[:512],
            status=status,
            peer=str(client[0]) if client else "",
        )
        db = self.get_db()
        if db is None:
            return
        try:
            db.record_caller_audit(entry)
        except (sqlite3.Error, OSError):
            logger.warning(
                "event=caller_audit_failed caller=%s method=%s target=%s status=%s",
                caller.label,
                entry.method,
                entry.target,
                status,
                exc_info=True,
            )
