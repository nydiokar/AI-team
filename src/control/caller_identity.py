"""Who is calling: the owner, one agent, or something that only holds a shared secret.

Four credentials reach the APIs, and each one proves something different:

* ``Bearer aitk_…``: an app key (``app_keys``). It proves one app, and works only on that
  app's runs.

* ``AITeamSender <credential>``: one live agent session. The carrier receives it at the
  managed claim; the database keeps its hash (``mesh_sender_capabilities``).
* ``Bearer <owner device credential>``: a browser or CLI the owner signed in. It is signed
  with a key derived from ``DASHBOARD_TOKEN``, so rotating that token signs everyone out.
* ``Bearer DASHBOARD_TOKEN`` / ``Bearer WORKER_TOKEN``: shared secrets. They prove access
  and not identity, because any process on a carrier can read them.

The raw owner token is for signing in. Every other use is counted
(``record_owner_token_use``) until it has been quiet long enough to refuse
(``owner_token_watch``). This module holds no HTTP code and only reads the database;
``MeshDB`` writes the tables.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

CallerKind = Literal["owner", "agent", "owner_token", "node", "app"]

OWNER_DEVICE_PREFIX = "aitd1"
OWNER_DEVICE_TTL = timedelta(days=90)
OWNER_TOKEN_RETIRED_FLAG = "OWNER_TOKEN_RETIRED"  # noqa: S105 — a flag name
DEFAULT_OWNER_NAME = "owner"
MAX_NAME_CHARS = 40
AUDIT_RETENTION = timedelta(days=90)
_MAX_DEVICE_CHARS = 80
_MAX_CREDENTIAL_CHARS = 1024
_MAX_PENDING_USES = 500
# A name is shown in logs, chat and Markdown, so it cannot carry markup or control text.
_NAME_RE = re.compile(r"[^\W_][\w .'-]*", re.UNICODE)

_ADJECTIVES = (
    "amber ancient bold brave brisk bronze calm candid clever copper coral cosmic crimson "
    "curious daring deft eager early earnest ember fabled fleet frosty gentle gilded golden "
    "hardy hazel hidden honest humble indigo ivory jade jolly keen kind lively loyal lucid "
    "lunar mellow merry mighty misty modest nimble noble opal patient plucky proud quick "
    "quiet rapid royal rustic sable sage scarlet silent silver sly solar spry steady stout "
    "sunny swift tidal tidy topaz velvet vivid wandering warm wily witty young zesty"
).split()
_ANIMALS = (
    "badger bat bear beaver bison bobcat buffalo camel caribou cheetah cobra condor cougar "
    "coyote crane crow deer dingo dolphin eagle egret elk falcon ferret finch fox gazelle "
    "gecko gibbon goose gull hare hawk hedgehog heron hornet husky ibex iguana jackal jaguar "
    "kestrel kiwi koala lemur leopard lion llama lynx magpie marmot marten mole moose narwhal "
    "newt ocelot octopus orca osprey otter owl panda panther parrot pelican penguin pike puffin "
    "puma quail rabbit raccoon raven robin salmon seal shark sparrow stork swan tapir tiger "
    "toucan turtle viper walrus weasel whale wolf wombat wren yak zebra"
).split()


class Caller(BaseModel):
    """One authenticated caller. ``name`` is for people; ``id`` is what never changes."""

    model_config = ConfigDict(frozen=True)

    kind: CallerKind
    id: str
    name: str
    device: str = ""

    @property
    def label(self) -> str:
        """Value stored where a record says who did it, e.g. ``agent:brisk-otter:1f9b…``."""
        if self.kind == "agent":
            return f"agent:{self.name}:{self.id}"
        if self.kind == "owner":
            return f"owner:{self.name}"
        if self.kind == "app":
            return f"app:{self.name}:{self.id}"
        return f"unidentified:{self.kind}"


class _DevicePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    d: str
    t: int


# ------------------------------------------------------------------ owner devices


def _device_key(owner_token: str) -> bytes:
    return hmac.new(owner_token.encode(), b"ai-team owner device v1", hashlib.sha256).digest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def issue_owner_device(owner_token: str, device: str, *, now: float | None = None) -> str:
    """Credential for one signed-in device. It holds no secret that could sign another."""
    payload = _DevicePayload(
        d=" ".join(device.split())[:_MAX_DEVICE_CHARS],
        t=int(time.time() if now is None else now),
    )
    body = _b64(payload.model_dump_json().encode())
    signature = hmac.new(_device_key(owner_token), body.encode(), hashlib.sha256).digest()
    return f"{OWNER_DEVICE_PREFIX}.{body}.{_b64(signature)}"


def read_owner_device(
    owner_token: str, credential: str | None, *, now: float | None = None
) -> str | None:
    """Device name behind a valid, unexpired credential, else None."""
    if not owner_token or not credential or len(credential) > _MAX_CREDENTIAL_CHARS:
        return None
    prefix, _, rest = credential.partition(".")
    body, _, signature = rest.partition(".")
    if prefix != OWNER_DEVICE_PREFIX or not body or not signature or not credential.isascii():
        return None
    expected = _b64(hmac.new(_device_key(owner_token), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = _DevicePayload.model_validate_json(_unb64(body))
    except (ValueError, ValidationError):
        return None
    age = (time.time() if now is None else now) - payload.t
    # A minute of clock skew; anything further in the future was not issued by us.
    if not -60 <= age <= OWNER_DEVICE_TTL.total_seconds():
        return None
    return payload.d


# ------------------------------------------------------------------ names


def clean_name(raw: str) -> str:
    """A displayable name, or ValueError."""
    name = " ".join(raw.split())
    if not name or len(name) > MAX_NAME_CHARS or not _NAME_RE.fullmatch(name):
        raise ValueError(
            f"a name is 1-{MAX_NAME_CHARS} letters, digits, spaces or . ' - and starts "
            "with a letter or digit"
        )
    return name


def owner_name(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT name FROM caller_names WHERE kind = 'owner' AND subject_id = 'owner'"
    ).fetchone()
    return str(row[0]) if row is not None else DEFAULT_OWNER_NAME


def agent_name(conn: sqlite3.Connection, session_id: str) -> str | None:
    row = conn.execute(
        "SELECT name FROM caller_names WHERE kind = 'agent' AND subject_id = ?", (session_id,)
    ).fetchone()
    return str(row[0]) if row is not None else None


def agent_names(conn: sqlite3.Connection, session_ids: list[str]) -> dict[str, str]:
    """Names of the given sessions, in one query."""
    rows = conn.execute(
        "SELECT subject_id, name FROM caller_names WHERE kind = 'agent' "
        "AND subject_id IN (SELECT value FROM json_each(?))",
        (json.dumps(session_ids),),
    ).fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


def draw_agent_name(attempt: int) -> str:
    """A random name. ``attempt`` counts the names already found taken."""
    name = f"{secrets.choice(_ADJECTIVES)}-{secrets.choice(_ANIMALS)}"
    # The plain pairs are running out after this many collisions.
    return name if attempt < 20 else f"{name}-{secrets.randbelow(9000) + 1000}"


# ------------------------------------------------------------------ audit


class AuditEntry(BaseModel):
    """One write request and who made it."""

    at: str
    caller_kind: CallerKind
    caller_id: str
    caller_name: str
    device: str
    component: str
    method: str
    route: str
    target: str
    status: int
    peer: str


def list_audit(
    conn: sqlite3.Connection, *, caller: str = "", route: str = "", limit: int = 100
) -> list[AuditEntry]:
    """Newest first. ``caller`` matches a name or an id; ``route`` is a path prefix."""
    rows = conn.execute(
        "SELECT at, caller_kind, caller_id, caller_name, device, component, method, route, "
        "target, status, peer FROM caller_audit "
        "WHERE (? = '' OR caller_name = ? COLLATE NOCASE OR caller_id = ?) "
        "AND (? = '' OR substr(target, 1, length(?)) = ?) ORDER BY id DESC LIMIT ?",
        (caller, caller, caller, route, route, route, limit),
    ).fetchall()
    return [AuditEntry.model_validate(dict(row)) for row in rows]


# ------------------------------------------------------------------ raw owner token uses


class OwnerTokenUse(BaseModel):
    """One place the raw owner token is still used from."""

    source: str
    peer: str
    client: str
    session_claim: str
    route: str
    refused: bool
    first_seen: str
    last_seen: str
    uses: int


_pending_lock = threading.Lock()
_pending: dict[tuple[str, str, str, str, bool], tuple[str, str, int]] = {}


def record_owner_token_use(
    *, peer: str, client: str, session_claim: str, route: str, refused: bool
) -> None:
    """Count one use in memory: a browser polls, so a write per request would be too
    many. ``flush_owner_token_uses`` stores the counts."""
    key = (peer[:64], client[:120], session_claim[:128], route[:160], refused)
    now = _now()
    with _pending_lock:
        if key not in _pending and len(_pending) >= _MAX_PENDING_USES:
            key = (peer[:64], "(many clients)", "", "(many routes)", refused)
        first, _, uses = _pending.get(key, (now, now, 0))
        _pending[key] = (first, now, uses + 1)


def flush_owner_token_uses(store: Callable[[list[OwnerTokenUse]], None]) -> None:
    """Hand the counted uses to ``store``. They stay counted if it fails."""
    with _pending_lock:
        batch = dict(_pending)
        _pending.clear()
    if not batch:
        return
    try:
        store(
            [
                OwnerTokenUse(
                    source=hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16],
                    peer=key[0],
                    client=key[1],
                    session_claim=key[2],
                    route=key[3],
                    refused=key[4],
                    first_seen=first,
                    last_seen=last,
                    uses=uses,
                )
                for key, (first, last, uses) in batch.items()
            ]
        )
    except Exception:
        with _pending_lock:
            for key, (first, last, uses) in batch.items():
                _, newest, more = _pending.get(key, (first, last, 0))
                _pending[key] = (first, newest, uses + more)
        raise


def list_owner_token_uses(conn: sqlite3.Connection, *, limit: int = 100) -> list[OwnerTokenUse]:
    rows = conn.execute(
        "SELECT source, peer, client, session_claim, route, refused, first_seen, last_seen, uses "
        "FROM owner_token_uses ORDER BY last_seen DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [OwnerTokenUse.model_validate(dict(row)) for row in rows]


def _now() -> str:
    return datetime.now(UTC).isoformat()
