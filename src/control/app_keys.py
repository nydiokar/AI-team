"""App keys (#475): what one app may ask for, and where its key works.

A key is ``aitk_<id>_<secret>``. Only its SHA-256 is stored (``MeshDB`` writes the
table), and the raw key exists once, in the output of the command that created it.
A key works on the three run routes and nowhere else:
:class:`AppKeyScopeMiddleware` answers every other request that carries one before
routing, so routes with their own login are covered too.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from urllib.parse import parse_qsl

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.control.body_cap import Refused
from src.core.access import AccessLevel, parse_access

KEY_PREFIX = "aitk_"
_KEY_RE = re.compile(r"aitk_([0-9a-f]{16})_[A-Za-z0-9_-]{43}")
_APP_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")

# The only requests an app key may make.
_ALLOWED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"/api/runs")),
    ("GET", re.compile(r"/api/runs/[^/]+")),
    ("POST", re.compile(r"/api/runs/[^/]+/cancel")),
)


class ReadFolder(BaseModel):
    """One folder of level ``read``: it exists on one node."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node: str = Field(min_length=1, max_length=256)
    path: str

    @field_validator("path")
    @classmethod
    def _resolved(cls, value: str) -> str:
        parse_access(AccessLevel.READ.value, value)
        return value


class AppKeyScope(BaseModel):
    """What the holder of a key may ask for. Fixed when the key is created."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    access: tuple[AccessLevel, ...] = Field(min_length=1)
    # backend -> the model names the app may pick
    engines: dict[str, tuple[str, ...]] = Field(min_length=1)
    read_folders: tuple[ReadFolder, ...] = ()
    max_parallel: int = Field(ge=1, le=64)
    max_per_day: int = Field(ge=1, le=100_000)


class AppKey(BaseModel):
    model_config = ConfigDict(frozen=True)

    key_id: str
    app: str
    scope: AppKeyScope
    created_at: str
    revoked_at: str | None = None


def clean_app_name(raw: str) -> str:
    if not _APP_RE.fullmatch(raw):
        raise ValueError("an app name is 1-40 of a-z, 0-9, '-' and '_', starting with a-z or 0-9")
    return raw


def new_key() -> tuple[str, str, str]:
    """``(key_id, raw_key, key_hash)``."""
    key_id = secrets.token_hex(8)
    raw = f"{KEY_PREFIX}{key_id}_{secrets.token_urlsafe(32)}"
    return key_id, raw, key_hash(raw)


def key_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()


def key_id_of(raw: str) -> str | None:
    """The id inside a well-formed key, else None."""
    match = _KEY_RE.fullmatch(raw)
    return match.group(1) if match else None


def key_matches(raw: str, stored_hash: str) -> bool:
    return hmac.compare_digest(key_hash(raw), stored_hash)


#: ``MeshDB.app_key_record``: the key and its stored hash.
KeyRecords = Callable[[str], tuple[AppKey, str] | None]


def live_key(records: KeyRecords, authorization: str) -> AppKey | None:
    """Blocking. The unrevoked key that ``Authorization`` carries, else None."""
    scheme, _, value = authorization.partition(" ")
    value = value.strip()
    key_id = key_id_of(value) if scheme.casefold() == "bearer" else None
    found = None if key_id is None else records(key_id)
    if found is None or found[0].revoked_at or not key_matches(value, found[1]):
        return None
    return found[0]


class AppBodyPlaces:
    """Places for large run bodies (``body_cap.Places``). Only a live key takes one,
    and each app has its own, so nobody else's stalled upload can use them up."""

    def __init__(self, records: Callable[[], KeyRecords | None], per_app: int) -> None:
        self.records = records
        self.per_app = per_app
        self.lock = threading.Lock()
        self.taken: Counter[str] = Counter()

    async def take(self, scope: Scope) -> Callable[[], None] | Refused:
        headers = dict(scope.get("headers") or [])
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        if not authorization.partition(" ")[2].strip().lower().startswith(KEY_PREFIX):
            return Refused(status=401, reason="not_authenticated")
        records = self.records()
        if records is None:
            return Refused(status=503, reason="run_store_unavailable")
        try:
            key = await asyncio.to_thread(live_key, records, authorization)
        except sqlite3.Error:
            return Refused(status=503, reason="run_store_unavailable")
        if key is None:
            return Refused(status=401, reason="invalid_app_key")
        with self.lock:
            if self.taken[key.app] >= self.per_app:
                return Refused(status=429, reason="concurrency_limit_reached")
            self.taken[key.app] += 1

        def release() -> None:
            with self.lock:
                self.taken[key.app] -= 1

        return release


# ------------------------------------------------------------------ scope

Scope = dict[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


def _is_key(word: str) -> bool:
    return word.lstrip("\"'").lower().startswith(KEY_PREFIX)


def _carries_app_key(scope: Scope) -> bool:
    """A header word or a query value that starts like an app key. Any header counts,
    so that a route with its own login scheme is covered."""
    for _, value in scope.get("headers") or []:
        if any(_is_key(word) for word in re.split(r"[\s,;=]+", value.decode("latin-1"))):
            return True
    query = (scope.get("query_string") or b"").decode("latin-1")
    return any(_is_key(value) for _, value in parse_qsl(query, keep_blank_values=True))


class AppKeyScopeMiddleware:
    """Pure ASGI, outermost. An allow list: a request with an app key passes only on
    the exact method and path of the three run routes. Everything else, unknown paths
    and other spellings of the run paths included, is ``403 app_key_scope``."""

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or not _carries_app_key(scope):
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path") or ""
        if scope["type"] == "http" and any(
            scope.get("method") == method and rule.fullmatch(path) for method, rule in _ALLOWED
        ):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            # A close before accept refuses the handshake with 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps({"detail": {"ok": False, "reason": "app_key_scope"}}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
