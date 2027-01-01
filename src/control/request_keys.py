"""Durable request keys: what a repeat of an ``Idempotency-Key`` request is answered from.

One row per ``(scope, key)`` in the ``request_keys`` table, written by ``MeshDB``. ``scope``
names the route and digests the caller's identity, so one caller never reads another's answer
and no credential is stored.
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

MAX_KEY_LENGTH: int = 256
MAX_ANSWER_BYTES: int = 64 * 1024
# How long a completed key answers repeats. Unfinished reservations are never removed.
RETENTION_DAYS: int = 7
PRUNE_BATCH: int = 100


class RequestKey(BaseModel):
    model_config = ConfigDict(frozen=True)

    scope: str
    key: str
    body_digest: str


class RequestKeyRecord(BaseModel):
    """A stored key, as a repeat finds it."""

    state: Literal["reserved", "completed"]
    resource_id: str | None = None
    answer: JsonValue = None


class RequestKeyReused(Exception):
    """The key was already used for a request with a different body."""


def body_digest(body: BaseModel) -> str:
    """Digest of a request body. Defaults are left out, so that a field added to the body
    later does not change the digest of a request that never set it."""
    canonical: str = json.dumps(
        body.model_dump(mode="json", exclude_defaults=True),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def request_scope(route: str, caller: str) -> str:
    return f"{route}:{hashlib.sha256(caller.encode('utf-8', 'surrogatepass')).hexdigest()}"
