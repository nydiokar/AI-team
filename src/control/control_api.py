"""Control API — the gateway's own in-process HTTP interface.

U1 of docs/CONTROL_SURFACE_UNIFICATION.md. This replaces the standalone
``dashboard.py`` + ``dashboard_main.py`` process. Built by ``build_control_api``
with the **live orchestrator**, so read handlers call the orchestrator's
in-process services and singletons — never a second ``SessionStore`` and never a
file/DB side-read where an in-process source exists.

Why in-process matters (same argument as ``embedded_server.py``): the gateway's
``get_registry()`` singleton and ``SessionService`` are populated in *this*
process. A separate dashboard process could only re-read ``state/mesh.db`` and
re-derive node liveness by hand; sharing the process removes that whole class of
staleness. Telegram and this HTTP surface are now siblings over the same services.

U3 adds the write surface: thin HTTP adapters over the SAME services Telegram
calls (``submit_instruction`` / ``SessionService`` / ``cancel_task`` /
``compact_session``) — no new business logic. Web sessions are tagged
``SessionOrigin(channel="web")``. WS/SSE push is U4; static serving is U5.

All ``/api/*`` endpoints authenticate. Who may call, and as whom, is described in
docs/RUNBOOKS/CALLER_IDENTITY.md.
"""

from __future__ import annotations

import asyncio
import errno
import functools
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC
from pathlib import Path
from typing import Any, BinaryIO

from fastapi import FastAPI, HTTPException, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    BaseModel,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

# [A82 Stage 5] Authorization scheme of the scoped agent sender capability.
from src.control import caller_identity
from src.control.agent_sender import SENDER_AUTH_SCHEME as _SENDER_AUTH_SCHEME
from src.control.app_keys import AppKeyScopeMiddleware
from src.control.app_metrics import RequestTimingMiddleware
from src.control.caller_audit import CallerAuditMiddleware
from src.control.owner_token_watch import SIGN_IN_ROUTE
from src.control.turn_queue import MAX_TURN_ATTACHMENTS, StagedFileRef, staged_file_refs
from src.core import observability


def _scrub_surrogates(obj: Any) -> Any:
    """Recursively replace lone UTF-16 surrogates in any string within ``obj``.

    A lone surrogate (e.g. ``\\udc81`` from mojibake) cannot be encoded to UTF-8, so
    it crashes ``JSONResponse.render`` (``ensure_ascii=False`` → ``.encode("utf-8")``).
    ``backslashreplace`` keeps the audit faithful (the offending code point survives as
    a printable escape) while making every string safely encodable. Clean strings
    round-trip byte-identically."""
    if isinstance(obj, str):
        return obj.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(obj, dict):
        return {_scrub_surrogates(k): _scrub_surrogates(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_scrub_surrogates(v) for v in obj]
    return obj


_MAX_ERRORS = 20
_MAX_ERROR_TEXT = 300


def _bounded_errors(errors: Sequence[Any]) -> list[dict[str, Any]]:
    """The errors of a ``422``: at most ``_MAX_ERRORS``, without the input, and with
    long names cut. Encoding runs on the event loop, and one body can make hundreds
    of thousands of errors."""

    def cut(value: Any) -> Any:
        return _scrub_surrogates(value[:_MAX_ERROR_TEXT]) if isinstance(value, str) else value

    return [
        {
            "type": error.get("type"),
            "loc": [cut(part) for part in error.get("loc", ())[:_MAX_ERRORS]],
            "msg": cut(error.get("msg", "")),
        }
        for error in errors[:_MAX_ERRORS]
    ]


# Map a CommandResult.reason (stable machine code) to an HTTP status. The body
# always still carries {ok, reason} so the client owns the wording (no prose here).
_REASON_STATUS = {
    "unknown_backend": 400,
    # [A82 Stage 8a] retired backend (e.g. the OpenCode CLI): use opencode-server
    "backend_retired": 410,
    "manager_backend_unsupported": 422,
    "unknown_model": 400,
    "unknown_effort": 400,
    "invalid_repo_path": 400,
    "session_not_found": 404,
    "not_closed": 409,
    # [A82 Stage 4b] managed close could not reach the turn ledger (fail closed)
    "turn_queue_unavailable": 503,
    # The session store did not accept a command; nothing changed.
    "session_store_unavailable": 503,
    # The Manager's Case could not be stored; its new session was closed.
    "open_case_failed": 503,
    "session_closed": 409,
    # [#475] An app run's session takes no model or effort change.
    "app_run_session": 409,
    # Move H — approvals
    "not_found": 404,
    "already_resolved": 409,
    # The approvals table could not be read or written; nothing was decided.
    "approval_store_unavailable": 503,
    # The write itself may or may not be stored: read the state before repeating it.
    "outcome_unknown": 503,
    "invalid_decision": 400,
    "missing_action": 400,
    # Upload
    "no_repo_path": 400,
    "dangerous_extension": 400,
    "upload_not_found": 404,
    "file_too_large": 413,
}

# Human copy for the admission block. The backend owns a single sentence; the
# client may still map the stable `reason` to its own richer UI treatment.
_HARNESS_BLOCK_DETAIL = (
    "This task was refused at admission on this gateway. Retrying will not help."
)


def _harness_blocked_http(blocked: Exception) -> HTTPException:
    """Build the 409 for an admission block (``HarnessAdmissionBlocked``).

    Mirrors the ``invalid_repo_path`` envelope shape: a stable machine ``reason``
    plus a human ``detail`` the client can surface verbatim. ``task_id`` echoes the
    refused task's id for logs/telemetry — no queue side-effect happened.
    """
    reason = getattr(blocked, "reason", "local_execution_disabled")
    return HTTPException(
        status_code=_REASON_STATUS.get(reason, 409),
        detail={
            "ok": False,
            "reason": reason,
            "detail": _HARNESS_BLOCK_DETAIL,
            "task_id": getattr(blocked, "task_id", None),
        },
    )


# [Session-fork] Max chars for a `continue_inline` fork digest across the API. A
# generous working budget (~12k tokens) — a real forked conversation carries in
# full — while still bounding the field so an oversized payload can't be a DoS
# vector (§7). Mirrors web `FORK_DIGEST_MAX_CHARS` + the orchestrator prior-context
# clamp; override the clamp at runtime via AI_TEAM_COMPACT_PREFIX_MAX_CHARS.
_CONTINUE_INLINE_MAX = 48000
# [A72/P2-3] Generous server-side bound on the control-API write surface. The MCP
# tool caps objective at 8k and the compact-context budget is 48k — 256 KB is 32x
# that, so no realistic caller (web composer, MCP Manager, Manager-internal
# dispatch) can hit it; it only blunts runaway/accidental oversized posts.
_MAX_INSTRUCTION_CHARS = 262144
# [A82 Stage 4a] Compatibility-route serialized request ceiling (design §8),
# DERIVED from the existing character limits so no previously valid request is
# refused: the worst JSON encoding of one character is 12 bytes (a non-BMP char
# ASCII-escaped as a surrogate pair, e.g. \ud83d\ude00), applied to the prompt and
# carry limits, plus a 256 KiB allowance for the envelope/other fields. ≈3.8 MiB
# — a documented deviation from design §8's 2 MiB (which would refuse valid
# 262144-char prompts of escaped non-BMP text).
_JSON_MAX_BYTES_PER_CHAR = 12
_INSTRUCTIONS_ENVELOPE_ALLOWANCE = 256 * 1024
_INSTRUCTIONS_MAX_REQUEST_BYTES = (
    _JSON_MAX_BYTES_PER_CHAR * (_MAX_INSTRUCTION_CHARS + _CONTINUE_INLINE_MAX)
    + _INSTRUCTIONS_ENVELOPE_ALLOWANCE
)
# Case intake permits two independently bounded instruction-sized text fields
# (objective and completion criteria), so its raw JSON cap must cover both.
_CASE_INTAKE_MAX_REQUEST_BYTES = (
    2 * _JSON_MAX_BYTES_PER_CHAR * _MAX_INSTRUCTION_CHARS + _INSTRUCTIONS_ENVELOPE_ALLOWANCE
)
# Case spec authoring reuses the bounded instruction-sized text field, so its
# route needs the matching serialized JSON allowance before schema validation.
_CASE_SPEC_MAX_REQUEST_BYTES = (
    _JSON_MAX_BYTES_PER_CHAR * _MAX_INSTRUCTION_CHARS + _INSTRUCTIONS_ENVELOPE_ALLOWANCE
)
# New turn-request route (Stage 6) whole-request cap (design §8: 256 KiB).
_TURN_REQUESTS_MAX_REQUEST_BYTES = 256 * 1024
# Body-read deadline for the capped routes (design §8 "Time").
_BODY_READ_DEADLINE_SEC = 5.0


async def _session_turn_queue_enrolled(session_id: str) -> bool:
    """[A82 Stage 4a] Durable enrollment marker. No read while no session is
    enrolled; else one offloaded read; unreadable ⇒ typed 503 (fail closed)."""
    from src.control.db import get_db
    from src.control.turn_admission import session_enrollment
    from src.control.turn_queue import TurnQueueError

    try:
        return await session_enrollment(get_db(), session_id)
    except TurnQueueError as err:
        raise _turn_queue_http(err)


def _turn_queue_http(err: Exception) -> HTTPException:
    """[A82 Stage 4a] Map a typed managed-queue outcome to a structured HTTP
    error (design §6 table); 429 carries Retry-After."""
    status = int(getattr(err, "status_code", 503) or 503)
    code = str(getattr(err, "code", "turn_queue_error"))
    ctx = getattr(err, "context", {}) or {}
    headers = None
    if status == 429:
        headers = {"Retry-After": str(int(ctx.get("retry_after", 1) or 1))}
    return HTTPException(
        status_code=status,
        detail={"ok": False, "reason": code, "message": str(getattr(err, "detail", err))[:300]},
        headers=headers,
    )


# [A82 Stage 4b rework 2] Caller self-declaration on /api/instructions. An
# in-repo automation caller (Manager MCP dispatch_worker) sends
# `X-AI-Team-Principal: automation`; its enrolled turn is then non-human and
# never releases an operator stop hold. Absent ⇒ operator (web UI). This is a
# trust-model LABEL, not authentication: both callers hold the same bearer token.
PRINCIPAL_HEADER = "X-AI-Team-Principal"
AUTOMATION_PRINCIPAL = "automation"


async def _submit_managed_instruction(
    orchestrator: Any,
    body: Any,
    session: Any,
    idempotency_key: str | None,
    principal: str | None = None,
    protected_actor_identity: str | None = None,
) -> str:
    """[A82 Stage 4a] Producer 1 (web) → managed admission. The web
    Idempotency-Key is the durable operation id (replay-safe across restarts)."""
    from src.control.turn_queue import TurnQueueError
    from src.orchestrator import HarnessAdmissionBlocked

    description: str = body.description
    if protected_actor_identity and body.case_id:
        from src.control.db import get_db

        db = get_db()
        if db is None:
            raise HTTPException(status_code=503, detail="Protected Case store unavailable")
        brief = await asyncio.to_thread(db.get_case_brief, body.case_id)
        acceptance = (brief or {}).get("acceptance")
        if not isinstance(acceptance, dict):
            raise HTTPException(
                status_code=409, detail="Protected Case contract context is unavailable"
            )
        obligations: list[dict[str, Any]] = list(acceptance.get("obligations") or [])
        inherited_context: dict[str, Any] = {
            "case_id": body.case_id,
            "owner_input": acceptance.get("owner_input"),
            "owner_digest": acceptance.get("owner_digest"),
            "contract_revision": acceptance.get("active_revision"),
            "interpretation": acceptance.get("interpretation"),
            "criteria": acceptance.get("criteria") or [],
            "parent_obligations": obligations,
            "remaining_required_obligations": [
                item.get("obligation_id")
                for item in obligations
                if item.get("required") and item.get("state") != "accepted"
            ],
            "subtask": {
                "objective": body.description,
                "expected_deliverable": body.expected_deliverable,
            },
            "instruction": (
                "This subtask contributes to the parent Case; it does not replace or satisfy it. "
                "Preserve the immutable owner input and current revision. Report material mismatch "
                "or missing evidence instead of narrowing the parent objective."
            ),
        }
        context_json: str = json.dumps(
            inherited_context,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        if len(context_json.encode("utf-8")) > 65536:
            raise HTTPException(
                status_code=413,
                detail="Protected Case binding context exceeds 64 KiB; revise the contract or evidence references",
            )
        description += (
            "\n\nController-bound protected Case dispatch context (JSON):\n" + context_json
        )
    try:
        return await orchestrator.submit_instruction(
            description=description,
            session_id=session.session_id,
            cwd=session.repo_path or body.cwd,
            target_files=body.target_files,
            source=(
                "automation_session"
                if (principal or "").strip().lower() == AUTOMATION_PRINCIPAL
                else "web_session"
            ),
            parent_flow_run_id=body.parent_flow_run_id,
            join_case_id=body.case_id,
            requester_session_id=(
                body.requester_session_id
                if (principal or "").strip().lower() == AUTOMATION_PRINCIPAL
                else None
            ),
            extra_metadata=_instruction_extra_metadata(body),
            operation_id=idempotency_key,
            turn_queue_enrolled=True,
            actor_identity=protected_actor_identity,
        )
    except HarnessAdmissionBlocked as blocked:
        raise _harness_blocked_http(blocked)
    except TurnQueueError as err:
        raise _turn_queue_http(err)


async def _validate_agent_sender(raw: str, target_session_id: str) -> Any:
    """[A82 Stage 5] Validate a scoped sender capability for ``target_session_id``
    (bounded offload; read-only). 401 unknown/revoked, 403 wrong scope, 503 DB."""
    from src.control.db import get_db
    from src.control.turn_admission import run_turn_mutation_async
    from src.control.turn_queue import TurnQueueError

    db = get_db()
    if db is None:
        raise HTTPException(status_code=503, detail={"ok": False, "reason": "mesh_db_unavailable"})
    try:
        return await run_turn_mutation_async(
            lambda: db.validate_sender_capability(raw, target_session_id)
        )
    except TurnQueueError as err:
        http = _turn_queue_http(err)
        if http.status_code == 401:
            http.headers = {"WWW-Authenticate": _SENDER_AUTH_SCHEME}
        raise http


async def _submit_agent_instruction(orchestrator: Any, body: Any, session: Any, sender: Any) -> Any:
    """Submit an attributed mesh instruction through managed admission."""
    from src.control.turn_queue import TurnQueueError
    from src.orchestrator import HarnessAdmissionBlocked

    try:
        return await orchestrator.submit_instruction(
            description=body.body,
            session_id=session.session_id,
            cwd=session.repo_path,
            source="agent_session",
            operation_id=body.operation_id,
            sender_session_id=sender.session_id,
            sender_capability_hash=sender.capability_hash,
            turn_queue_enrolled=True,
        )
    except HarnessAdmissionBlocked as blocked:
        raise _harness_blocked_http(blocked)
    except TurnQueueError as err:
        http = _turn_queue_http(err)
        if http.status_code == 401:  # stale capability at admission (rework F3)
            http.headers = {"WWW-Authenticate": _SENDER_AUTH_SCHEME}
        raise http


def _is_json_content_type(value: str | None) -> bool:
    """FastAPI's strict declared-body rule: ``application/json`` or any
    ``+json`` subtype (parameters such as charset allowed); missing ⇒ False."""
    if not value:
        return False
    import email.message

    msg = email.message.Message()
    msg["content-type"] = value
    if msg.get_content_maintype() != "application":
        return False
    subtype: str = msg.get_content_subtype()
    return subtype == "json" or subtype.endswith("+json")


def _parse_turn_request_body(raw: bytes, content_type: str | None = None) -> TurnRequestCreateBody:
    return _parse_json_model(TurnRequestCreateBody, raw, content_type)


def _parse_json_model[Model: BaseModel](
    model: type[Model], raw: bytes, content_type: str | None
) -> Model:
    """[A82 Stage 5 rework] Validate the create-route body AFTER the auth
    dependency ran (FastAPI decodes a declared body before dependencies, so
    unauthenticated garbage would be 422 instead of 401). Same 422 shape —
    including FastAPI's strict content-type rule: a non-JSON (or missing)
    media type is never decoded as JSON ⇒ 422, as on every declared body."""
    if not _is_json_content_type(content_type):
        raise RequestValidationError(
            [
                {
                    "type": "content_type",
                    "loc": ("body",),
                    "msg": "Content-Type must be application/json",
                    "input": content_type,
                }
            ]
        )
    try:
        return model.model_validate_json(raw)
    except ValidationError as e:
        raise RequestValidationError(
            [{**err, "loc": ("body", *err.get("loc", ()))} for err in e.errors(include_url=False)]
        )


# A run body up to this size is read without taking one of the large-body places.
_RUN_BODY_UNGATED_BYTES: int = 256 * 1024


def _app_key_records() -> Any:
    db = _db()
    return None if db is None else db.app_key_record


def _preparse_byte_guard(app: Any) -> None:
    """[A82 Stage 4a] Install the streamed pre-parse byte gate (design §8):
    bytes are counted as RECEIVED (chunked included) and a structured 413 is
    returned before JSON parsing for the operator recovery route and the
    ``/api/instructions`` admission route; a stalled body read fails at the
    deadline instead of holding the request open. The upload route is too large
    to buffer here and applies ``capped_receive`` itself."""
    from src.control.app_keys import AppBodyPlaces
    from src.control.app_runs import MAX_BODY_BYTES as MAX_RUN_BODY_BYTES
    from src.control.body_cap import BodyCapMiddleware

    app.add_middleware(
        BodyCapMiddleware,
        rules=[
            # Manager invocation persists the exact owner objective and runs a
            # bounded first-turn admission. Refuse excess bodies before buffering
            # or JSON parsing so concurrent large requests have a known ceiling.
            (r"/api/manager", _INSTRUCTIONS_MAX_REQUEST_BYTES, 2),
            (r"/api/cases", _CASE_INTAKE_MAX_REQUEST_BYTES, 1),
            (r"/api/cases/[^/]+/spec", _CASE_SPEC_MAX_REQUEST_BYTES, 1),
            (r"/api/cases/[^/]+/submissions", 64 * 1024, 4),
            (r"/api/cases/[^/]+/submissions/[^/]+/review", 64 * 1024, 2),
            (r"/api/cases/[^/]+/closure-review", 64 * 1024, 2),
            (r"/api/cases/[^/]+/contract", 64 * 1024, 4),
            (r"/api/cases/[^/]+(?:/.*)?", 256 * 1024, 4),
            (r"/api/nodes/[^/]+/backend-auth/[^/]+/(start|poll|input|cancel)", 8192),
            (r"/api/nodes/[^/]+/claude-auth/(start|poll|input|cancel)", 8192),
            (r"/api/turn-requests/[^/]+/resolve-recovery", 16 * 1024, 4),
            (r"/api/turn-requests/[^/]+/approve-recovery", 16 * 1024, 4),
            (r"/api/turn-requests/[^/]+/withdraw", 16 * 1024, 4),
            (r"/api/turn-requests/[^/]+", _TURN_REQUESTS_MAX_REQUEST_BYTES, 4),
            (r"/api/instructions", _INSTRUCTIONS_MAX_REQUEST_BYTES, 2),
            (r"/api/approvals", _APPROVAL_REQUEST_BODY_MAX_BYTES),
            (r"/api/approvals/[^/]+/resolve", _APPROVAL_RESOLVE_BODY_MAX_BYTES),
            (r"/api/agent/capacity-requests", _TURN_REQUESTS_MAX_REQUEST_BYTES, 4),
            (r"/api/sessions/[^/]+/turn-requests", _TURN_REQUESTS_MAX_REQUEST_BYTES, 4),
            # No middleware gate: the handlers bound the store work, which can
            # outlive the request.
            (r"/api/sessions/[^/]+/keep", _KEEP_BODY_MAX_BYTES),
            (r"/api/sessions/[^/]+/effort", _EFFORT_BODY_MAX_BYTES),
            (r"/api/sessions/[^/]+/turn-requests/(pause|resume|enroll|unenroll)", 16 * 1024, 4),
            # A declared body is parsed before the auth dependency runs, so every
            # route that has one needs a rule (check_route_contracts.py).
            (r"/api/sessions", _PATH_BODY_MAX_BYTES),
            (r"/api/sessions/[^/]+/inspect", _PATH_BODY_MAX_BYTES),
            (r"/api/sessions/[^/]+/(bind|model|cache-heartbeat)", _SMALL_BODY_MAX_BYTES),
            (r"/api/flags/[^/]+", _SMALL_BODY_MAX_BYTES),
            (r"/api/push/unsubscribe", _SMALL_BODY_MAX_BYTES),
            (r"/api/owner/name", _SMALL_BODY_MAX_BYTES),
            # [#475] Two large run bodies per app, for a live key only; small ones
            # are not gated.
            (
                r"/api/runs",
                MAX_RUN_BODY_BYTES,
                AppBodyPlaces(_app_key_records, per_app=2),
                _RUN_BODY_UNGATED_BYTES,
            ),
            (r"/api/git/(commit|commit_all)", _GIT_COMMIT_BODY_MAX_BYTES),
        ],
        read_deadline_sec=_BODY_READ_DEADLINE_SEC,
        # These routes used to consume the body before answering.
        drain=[r"/api/sessions/[^/]+/(keep|effort|upload)"],
    )


# [A72 review] Smaller semantic fields on the case write surface. The MCP client
# already bounds spec body ≤ 8k / title ≤ 512 / uri ≤ 1000 / reviewer ≤ 64, so the
# server bounds below sit at-or-above every legit caller and only reject bulk that
# no legit path can produce.
_REASON_MAX = 8000
_TITLE_MAX = 1024
_URI_MAX = 2000
_ID_STR_MAX = 128
_KEEP_NOTE_MAX = 4000
_KEEP_BODY_MAX_BYTES = 4096
_EFFORT_BODY_MAX_BYTES = 256
# Approval bodies are short identifiers: an action, two ids, a risk and a name.
# The web client sends only {"decision": ...} to resolve.
_APPROVAL_REQUEST_BODY_MAX_BYTES = 16 * 1024
_APPROVAL_RESOLVE_BODY_MAX_BYTES = 4 * 1024
# A few short values: a flag, a model name, a chat id, a push endpoint (which
# subscribe limits to 4096 bytes) or a 500-character reason.
_SMALL_BODY_MAX_BYTES = 16 * 1024
# One filesystem path (at most 4096 bytes on Linux) plus short identifiers.
_PATH_BODY_MAX_BYTES = 64 * 1024
# The task description at its character limit in the longest JSON encoding.
_GIT_COMMIT_BODY_MAX_BYTES = _JSON_MAX_BYTES_PER_CHAR * _REASON_MAX + 16 * 1024
# Staged names are picked and reserved under this lock: uploads write in threads.
_STAGE_NAME_LOCK = threading.Lock()


class UploadedFileAttachment(BaseModel):
    path: str
    staged_file: dict[str, str] | None = None


class InstructionBody(BaseModel):
    description: str = Field(max_length=_MAX_INSTRUCTION_CHARS)
    session_id: str | None = None
    cwd: str | None = None
    target_files: list[str] | None = None
    upload_attachment: UploadedFileAttachment | None = None
    upload_attachments: list[UploadedFileAttachment] | None = Field(
        default=None, max_length=MAX_TURN_ATTACHMENTS
    )
    # [A32] Optional Manager→worker lineage. When a Manager session dispatches a
    # worker via mcp_manager, it passes its own flow_run id (the case). Stamped
    # onto the child's flow_runs row. Absent/None on every normal Telegram/Web request.
    parent_flow_run_id: str | None = None
    # [A38] Manager→worker MEMBERSHIP. When set, the worker task JOINS this existing
    # Case (a `task` link on it) instead of birthing a child Case — the M3.1 default
    # for a Manager dispatching into its own Case. Absent/None on every normal request.
    case_id: str | None = None
    # [A104 I2] The ai-team session that REQUESTED this work (mcp_manager
    # dispatch_worker sends its own SESSION_ID). Only honoured on an automation
    # dispatch; a completion is then addressed to that session's inbox. Absent on
    # every operator request and on an un-redeployed mcp_manager (the gateway then
    # resolves the requester server-side, role-free).
    requester_session_id: str | None = Field(default=None, max_length=128)
    expected_deliverable: str | None = Field(default=None, min_length=1, max_length=2000)
    # [Session-fork] Verbatim digest of the marked messages carried over from a
    # forked session. When present it is injected ONCE, fence-defused and re-clamped
    # (keeping the most recent tail) as a reference-only `<prior_context>` block on
    # THIS turn's prompt (see orchestrator._maybe_inject_compact_context). Bounded
    # here (§7) so an oversized payload cannot be a DoS vector — but generously, so a
    # real fork carries in full. Absent on every normal turn ⇒ byte-identical.
    continue_inline: str | None = Field(default=None, max_length=_CONTINUE_INLINE_MAX)


class TurnRequestCreateBody(BaseModel):
    """Small human instruction accepted by the managed queue resource."""

    model_config = {"extra": "forbid"}

    body: str = Field(min_length=1)
    operation_id: str = Field(min_length=1, max_length=256)

    @field_validator("body")
    @classmethod
    def _body_byte_limit(cls, value: str) -> str:
        try:
            byte_count = len(value.encode("utf-8"))
        except UnicodeError as exc:
            raise ValueError("body is not valid UTF-8") from exc
        if byte_count > 16 * 1024:
            raise ValueError("body exceeds 16 KiB UTF-8")
        return value


class TurnRequestEditBody(BaseModel):
    model_config = {"extra": "forbid"}

    body: str = Field(min_length=1)

    @field_validator("body")
    @classmethod
    def _body_byte_limit(cls, value: str) -> str:
        return TurnRequestCreateBody._body_byte_limit(value)


class TurnRequestSummaryOut(BaseModel):
    """[A82 Stage 6] One queue card (design §9). A read model of the managed
    ledger — NOT the telemetry turn DTO of ``/api/turns``. Never carries the
    full prompt, payload, claim token or sender capability."""

    model_config = {"extra": "ignore"}

    id: str
    turn_id: str
    session_id: str
    status: str
    revision: int
    queue_sequence: int
    queue_position: int | None = None
    turn_source: str | None = None
    turn_kind: str | None = None
    sender_session_id: str | None = None
    blocked_reason: str | None = None
    created_at: str | None = None
    activated_at: str | None = None
    started_at: str | None = None
    preview: str = ""

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> TurnRequestSummaryOut:
        return cls.model_validate({**row, "turn_id": row["id"]})


class TurnRequestPageOut(BaseModel):
    """[A82 Stage 6] Cursor page of one session's open managed turns, in run
    order, plus the queue-level state (counts, active slot, operator pause)."""

    turns: list[TurnRequestSummaryOut]
    count: int
    queued: int
    active_turn_id: str | None = None
    active_status: str | None = None
    next_cursor: int | None = None
    enrolled: bool
    paused: bool
    hold: str | None = None
    # [A82 Stage 8a] Finished turns of this session whose post-commit effects
    # (notification / history / telemetry) ended ``failed`` + the latest one.
    effects_failed: int = 0
    effects_failed_turn_id: str | None = None
    # [A101] Read-only projection of why the head managed turn is held, and the
    # Case a quota pause can be resumed on. Pure mirror of the scheduler gates —
    # it carries NO new behaviour; it only lets the session window surface the
    # hold reason + the (unchanged) resume decision co-located with the composer.
    # ``pause_reason`` ∈ {operator_hold, operator_pause, quota, transient, retry,
    # manager_rebound, carrier_offline, agent_busy, manager_tools, backoff,
    # legacy_draining, lineage}.
    blocked: bool = False
    pause_reason: str | None = None
    resume_case_id: str | None = None


class TurnRequestDetailOut(TurnRequestSummaryOut):
    """[A82 Stage 6] The one-item read: the full editable intent (body)."""

    body: str = ""
    # The files named in ``body`` that the gateway stored (``GET /api/uploads/{file_id}``).
    attachments: list[StagedFileRef] = Field(default_factory=list)
    completed_at: str | None = None
    flow_run_id: str | None = None
    # [A82 Stage 8a] A84 post-commit effects outcome of a finished turn
    # (``failed`` = the reply/notification may never have reached the user).
    effects_state: str | None = None
    effects_error: str | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> TurnRequestDetailOut:
        body: str = str(row.get("body") or "")
        preview: str = body.encode("utf-8")[:2048].decode("utf-8", errors="ignore")
        return cls.model_validate(
            {
                **row,
                "turn_id": row["id"],
                "preview": preview,
                "attachments": staged_file_refs(row.get("staged_files")),
            }
        )


class TurnRequestReceiptOut(BaseModel):
    """[A82 Stage 6] 202 acknowledgement of a durable admission: stable id,
    current status/revision, acceptance time and a queue-position SNAPSHOT
    (not a start-time promise)."""

    turn_id: str
    task_id: str
    status: str
    revision: int
    queue_sequence: int | None = None
    queue_position: int | None = None
    accepted_at: str | None = None
    idempotent_replay: bool = False
    source: str | None = None
    sender_session_id: str | None = None


class TurnQueueControlOut(BaseModel):
    """[A82 Stage 6] Operator queue pause/resume outcome."""

    session_id: str
    paused: bool
    hold: str | None = None


class CreateSessionBody(BaseModel):
    backend: str
    repo_path: str
    model: str | None = None
    node_id: str | None = None
    case_id: str | None = None
    # [Worker role] Explicit opt-in role-boot signal ('worker'). Absent ⇒ tier-0
    # (byte-identical). dispatch_worker(role='worker') threads it to here so the
    # created worker session boots role-ful; nothing else sets it.
    role_boot: str | None = None
    # [Session-fork] Session→session lineage. When this create is a FORK (continue a
    # stalled session as a fresh one), the source session id is passed here and
    # stamped on the new session for a navigable thread. Purely session-axis — it
    # does NOT touch Case membership or role. Absent on a normal create.
    continued_from: str | None = None


class KeepSessionBody(BaseModel):
    keep_pinned: bool
    keep_note: str | None = Field(default="", max_length=_KEEP_NOTE_MAX)


class ManagerInvokeBody(BaseModel):
    """[A38] Boot a Manager session bound to one new Case (M3 Phase 3.1)."""

    objective: str = Field(max_length=_MAX_INSTRUCTION_CHARS)
    repo_path: str
    backend: str = "claude"
    model: str | None = None
    node_id: str | None = None
    completion_criteria: str | None = Field(default=None, max_length=_MAX_INSTRUCTION_CHARS)
    context_refs: list[str] | None = None
    branch: str | None = None
    # [Manager-fork] Seed the Manager boot turn with a prior conversation. All three
    # default None ⇒ byte-identical legacy boot (no lineage, no prior-context block).
    #   continued_from — session→session lineage pointer (navigable thread; no context carry).
    #   continue_inline — a client-held, marked-message digest injected once as a fenced,
    #     reference-only <prior_context> block on the Manager's first assignment turn.
    #   continues — a prior task_id; the gateway builds the bounded prior-context server-side.
    # continue_inline / continues reuse the proven compact-context injector verbatim.
    continued_from: str | None = None
    continue_inline: str | None = Field(default=None, max_length=_CONTINUE_INLINE_MAX)
    continues: str | None = None


class CaseCloseBody(BaseModel):
    """[A38] Authoritatively close a Case (A37 close_case). ``outcome`` must be a
    terminal status; ``criteria_reconciliation`` records each completion_criterion
    as met or waived-with-reason so an honest close can proceed.
    ``continuation_plan`` records the Manager's next-priority handoff."""

    outcome: str = "closed"
    criteria_reconciliation: list[dict[str, Any]] | None = None
    continuation_plan: str | None = Field(default=None, max_length=8000)
    # Operator escape hatch: cancel the Case's dangling pending approvals (an
    # ignored respawn/resume proposal) so an explicit close is not wedged by
    # "unresolved required approval". Default False ⇒ Manager/auto close unchanged.
    resolve_pending_approvals: bool = False


class CaseReviewBody(BaseModel):
    """[M3.2] Record a Manager review verdict on a Case. ``verdict`` must be one of
    accepted|rework_requested|waived; ``reason`` is an optional short note.
    ``task_id`` optionally TAGS the verdict to a specific worker task — richer audit,
    and the Wake-Dispatcher reads it as a consumption signal so an out-of-band review
    is not re-surfaced as a redundant continuation wake."""

    verdict: str
    reason: str | None = Field(default=None, max_length=_REASON_MAX)
    task_id: str | None = Field(default=None, max_length=_ID_STR_MAX)


class CaseWaitGroupBody(BaseModel):
    """[M3.4] Arm a Manager wait-GROUP over a dispatch set so the Wake-Dispatcher
    re-enters the Case when it is satisfied. ``wait_group_id`` names the group;
    ``condition`` ∈ ANY|ALL|NAMED; ``member_task_ids`` are the group's dispatched
    worker tasks. A single-worker default is ANY over one member."""

    wait_group_id: str
    condition: str = "ANY"
    member_task_ids: list[str]


class CasePublishArtifactBody(BaseModel):
    """[A56/M4] Publish a durable artifact onto a Case. ``artifact_id`` names the
    artifact; ``kind`` is a free label (defaults to 'artifact'); ``title``/``uri`` are
    optional; ``metadata`` is verbatim JSON evidence."""

    artifact_id: str = Field(max_length=_ID_STR_MAX)
    kind: str = Field(default="artifact", max_length=_ID_STR_MAX)
    title: str | None = Field(default=None, max_length=_TITLE_MAX)
    uri: str | None = Field(default=None, max_length=_URI_MAX)
    metadata: dict[str, Any] | None = None


class CaseSpecBody(BaseModel):
    """[A56/M4] Author a spec onto a Case (durable evidence). ``spec_id`` names it;
    ``body`` is the authored spec text; ``title`` is an optional short label."""

    spec_id: str = Field(max_length=_ID_STR_MAX)
    body: str = Field(max_length=_MAX_INSTRUCTION_CHARS)
    title: str | None = Field(default=None, max_length=_TITLE_MAX)


class CaseSpecReviewBody(BaseModel):
    """[A56/M4] Score a spec against R1 by a SEPARATE plan-reviewer seat. ``spec_id``
    is the spec being scored; ``scores`` maps each rubric dimension to 0–2; ``reason``
    is an optional note; ``reviewer`` names the (separate) reviewing seat."""

    spec_id: str = Field(max_length=_ID_STR_MAX)
    scores: dict[str, Any]
    reason: str | None = Field(default=None, max_length=_REASON_MAX)
    reviewer: str = Field(default="reviewer", max_length=_ID_STR_MAX)


class CaseDecomposeBody(BaseModel):
    """[A56/M4] Decompose an APPROVED objective into a task-DAG on ONE Case.
    ``spec_id`` is the approved spec; ``tasks`` is the list of task nodes, each
    ``{task_key, objective, depends_on: [...], ...hints}``."""

    spec_id: str
    tasks: list[dict[str, Any]]


class CaseInterruptBody(BaseModel):
    """[A53] Kill a Case: cancel its in-flight worker task(s), mark it blocked
    (resumable), record flow.interrupted, escalate once. ``reason`` is an optional
    short label for the interruption (defaults to 'operator_kill')."""

    reason: str | None = Field(default=None, max_length=_REASON_MAX)


class CaseOrphanSweepBody(BaseModel):
    """Operator cleanup for open Cases whose Manager session is gone or inactive.

    ``dry_run`` reports candidates without changing state. A real sweep
    force-closes TERMINAL orphans (Manager CLOSED/CANCELLED/gone) as 'cancelled'
    when ``close_terminal_orphans`` (default True), and marks resumable ones
    (pinned-node-offline) blocked through the interrupt path.
    """

    dry_run: bool = False
    limit: int = Field(default=200, ge=1, le=500)
    reason: str | None = Field(default="manager_session_unavailable", max_length=64)
    close_terminal_orphans: bool = True


class CaseStateBody(BaseModel):
    """Operator Case state control. Non-terminal Cases can be moved between
    ``open`` and ``blocked``. Terminal close/cancel semantics stay on their
    dedicated paths."""

    state: str = Field(max_length=32)
    reason: str | None = Field(default="operator_state_change", max_length=256)


class CaseResumeBody(BaseModel):
    """[quota-resume] Operator-triggered Case resume.

    ``mode`` is optional: omitted (or unknown) means "let the harness pick"
    (``_recommended_resume_mode``). Bounded tiny body — the resume itself is
    single-flight leased server-side, so a double-click cannot start two
    Managers."""

    mode: str | None = Field(default=None, max_length=32)


class CaseOperatorCloseBody(BaseModel):
    """Operator cancellation/abandonment of a stale Case.

    ``reason`` is written into the audit trail. Stored completion criteria are
    waived by default so cleanup can terminate stale work without marking it as
    objective success or weakening the Manager close contract.
    """

    reason: str | None = Field(default="operator_manual_cancel", max_length=256)
    waive_completion_criteria: bool = True


class CaseOpenBody(BaseModel):
    """[M3.3] Open a NEW Case on an EXISTING Manager session — so one long-lived
    Manager session can own many Cases sequentially instead of spawning a fresh
    session per Case (the token-inflation the operator flagged). ``session_id`` is
    the Manager's own session; ``completion_criteria`` is the checkable done-gate
    that ``close_case`` later demands."""

    objective: str = Field(max_length=_MAX_INSTRUCTION_CHARS)
    session_id: str
    completion_criteria: str | None = Field(default=None, max_length=_MAX_INSTRUCTION_CHARS)
    role: str = "manager"
    # [M3.4/A52] Optional autonomous-continuation round cap; folded into
    # completion_criteria as {"round_cap": N} by db.open_case (no new column).
    # Must be positive — a non-positive cap is rejected (422) rather than silently
    # widened to the engine default, mirroring the MCP tool's own validation.
    round_cap: int | None = Field(default=None, gt=0)


class BindBody(BaseModel):
    chat_id: int | None = None


class TurnRecoveryResolveBody(BaseModel):
    """[A82 Stage 3 rework] Operator unwedge for a held managed turn. Minimal
    (full UI is Stage 6): the decision + note are recorded on the row."""

    model_config = {"extra": "forbid"}

    decision: str = Field(pattern="^(failed|cancelled|requeue)$")
    note: str = Field(default="", max_length=500)
    # The operator explicitly accepts that the backend outcome is unproven
    # (required for a started/held turn; not needed to requeue an unstarted one).
    acknowledge_uncertain: bool = False
    native_revision: int | None = Field(default=None, ge=0, strict=True)


class RuntimeFlagBody(BaseModel):
    # [A62] Required (null only for a nullable flag). Strict members keep the JSON
    # type intact; the route validates it against the flag's declared value_type
    # (db.coerce_runtime_flag_value) and answers a mismatch with 422.
    value: StrictBool | StrictInt | StrictFloat | StrictStr | None
    set_by: str | None = Field(default=None, max_length=128)


class CacheHeartbeatBody(BaseModel):
    reason: str = Field(max_length=500)
    duration_sec: int | None = Field(default=None, gt=0, le=86400)
    max_beats: int = Field(default=6, gt=0, le=15)


class ModelBody(BaseModel):
    model: str | None = None


class EffortBody(BaseModel):
    effort: str | None = Field(default=None, max_length=16)


class ApprovalRequestBody(BaseModel):
    action: str
    session_id: str | None = None
    task_id: str | None = None
    risk: str = "medium"
    reversible: bool = True
    requested_by: str = ""


class ApprovalResolveBody(BaseModel):
    decision: str  # "approved" | "rejected"
    resolved_by: str = ""


class PushKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscribeBody(BaseModel):
    endpoint: str
    keys: PushKeys
    label: str | None = None


class PushUnsubscribeBody(BaseModel):
    endpoint: str


class InspectBody(BaseModel):
    op: str
    path: str | None = None
    limit: int | None = None
    sort_by_recent: bool | None = None


class GitCommitBody(BaseModel):
    task_id: str
    task_description: str | None = Field(default=None, max_length=_REASON_MAX)
    create_branch: bool = True
    push_branch: bool = False


class UploadResult(BaseModel):
    ok: bool
    filename: str
    size: int
    path: str


def _session_payload(session, *, with_queue: bool = False) -> dict[str, Any] | None:
    """Render a Session as the canonical SessionView dict (or None).
    [A82 Stage 6] ``with_queue`` adds the ledger-derived turn-queue overlay
    (enrolled admission responses: the truthful session state)."""
    if session is None:
        return None
    from src.core.view_models import SessionView

    view = SessionView.from_session(session)
    if with_queue:
        from src.services.session_service import session_turn_queue_overlay

        view = view.with_turn_queue(
            session_turn_queue_overlay(_db(), [session.session_id]).get(session.session_id),
        )
    from src.services.native_session_status import native_session_views

    return view.with_native_status(
        native_session_views(_db(), [session]).get(session.session_id)
    ).to_dict()


def _fork_carry_meta(continue_inline: str | None) -> dict[str, str] | None:
    """[Session-fork] Wrap a fork carry-over digest as task extra_metadata, or None.

    Returns ``{"continue_inline": <digest>}`` only when a non-blank string is present
    (so the orchestrator injects it once as a reference-only prior-context block);
    None otherwise, keeping every normal turn byte-identical (no metadata added)."""
    if isinstance(continue_inline, str) and continue_inline.strip():
        return {"continue_inline": continue_inline}
    return None


def _command_envelope(result) -> dict[str, Any]:
    """Uniform JSON for a CommandResult: {ok, reason, session}."""
    env = {
        "ok": result.ok,
        "reason": result.reason,
        "session": _session_payload(result.session),
    }
    detail = getattr(result, "detail", "")
    if detail:
        env["detail"] = detail
    return env


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Auth — reuse the mesh secret; dashboard-specific override allowed
# ---------------------------------------------------------------------------


def _dashboard_token() -> str:
    """The owner's secret: it signs devices in and its hash keys their credentials. This
    is the dashboard token when set, else the mesh secret."""
    try:
        from config import config as _cfg

        return _cfg.mesh.dashboard_token or _cfg.mesh.worker_token
    except Exception:
        import os

        return os.getenv("DASHBOARD_TOKEN", "") or os.getenv("WORKER_TOKEN", "")


def _worker_token() -> str:
    """The shared mesh secret (WORKER_TOKEN), accepted as an ALTERNATE control-API
    credential alongside the dashboard token.

    The mesh WORKER_TOKEN is already provisioned on EVERY mesh node at setup (it is
    how a node's worker authenticates to the task server on :9002). Honoring it here
    lets a Manager/worker session running on ANY mesh node (e.g. Horse) reach the
    control API with a credential it already holds — the operator never has to copy
    the gateway-local dashboard token to each node, nor expose it anywhere. Both are
    trusted mesh-internal secrets and the control API binds loopback + tailnet only
    (never the public/LAN interface), so the trust boundary is unchanged. Empty when
    unconfigured, in which case only the dashboard token is accepted."""
    try:
        from config import config as _cfg

        return _cfg.mesh.worker_token or ""
    except Exception:
        import os

        return os.getenv("WORKER_TOKEN", "")


def _explicit_dashboard_token() -> str:
    """Return the separately configured operator token, without mesh fallback."""
    try:
        from config import config as _cfg

        return _cfg.mesh.dashboard_token or ""
    except Exception:
        import os

        return os.getenv("DASHBOARD_TOKEN", "")


def _has_owner_token() -> bool:
    """Whether the owner has a token of their own. Without one, the shared worker token is
    all there is: it signs devices in, and there is nothing to tell apart or to retire."""
    explicit = _explicit_dashboard_token()
    return bool(explicit) and explicit != _worker_token()


def _is_explicit_dashboard_credential(authorization: str | None) -> bool:
    """Whether this request proves the owner: a signed-in device, or the explicit,
    non-mesh dashboard token while it is still accepted."""
    explicit: str = _explicit_dashboard_token()
    scheme, _, supplied = str(authorization or "").partition(" ")
    if scheme.casefold() != "bearer" or not _has_owner_token() or not supplied:
        return False
    if caller_identity.read_owner_device(explicit, supplied) is not None:
        return True
    return hmac.compare_digest(supplied.encode(), explicit.encode()) and not _owner_token_retired()


def _owner_token_retired() -> bool:
    from src.control.db import runtime_flag_enabled

    return runtime_flag_enabled(caller_identity.OWNER_TOKEN_RETIRED_FLAG)


def _owner_actor_identity(authorization: str) -> str | None:
    """The stored identity of the owner on the Web, or None for anyone else. It is the
    same for every signed-in device and equals the value stored before devices existed,
    so open Cases keep their owner."""
    if not _is_explicit_dashboard_credential(authorization):
        return None
    canonical: str = f"Bearer {_explicit_dashboard_token()}"
    return "operator:web:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _web_owner_actor_identity(authorization: str) -> str | None:
    """Attribute a Web owner turn only to the explicit dashboard credential."""
    from config import config as app_config

    if not app_config.mesh.protected_cases_enabled:
        return None
    return _owner_actor_identity(authorization)


def _protected_case_request_scope(request: Request) -> tuple[str, str, str] | None:
    """Map protected Case request paths to the smallest capability action."""
    if request.url.path in {"/api/instructions", "/api/sessions"} and request.method == "POST":
        case_id: str = request.headers.get("X-AI-Team-Case-ID", "").strip()
        return (case_id, "dispatch", "manager") if case_id else None
    case_id: str = str(request.path_params.get("case_id") or "")
    if not case_id or not request.url.path.startswith(f"/api/cases/{case_id}"):
        return None
    path: str = request.url.path
    if "/submissions/" in path and "/evidence/" in path and request.method == "GET":
        return case_id, "read_evidence", "reviewer"
    if request.method == "GET":
        return case_id, "read", ""
    suffix: str = path.removeprefix(f"/api/cases/{case_id}").strip("/")
    if request.method == "POST" and suffix == "close":
        return case_id, "close", "manager"
    if request.method == "POST" and suffix == "review":
        return case_id, "record_review", "manager"
    if request.method == "POST" and suffix.endswith("/review") and "/submissions/" in suffix:
        return case_id, "review", "reviewer"
    if request.method == "POST" and suffix == "contract":
        return case_id, "revise", ""
    if request.method == "POST" and suffix == "submissions":
        return case_id, "submit", "worker"
    if request.method == "POST" and suffix == "closure-review":
        return case_id, "review_closure", "reviewer"
    if request.method == "POST" and suffix == "operator-close":
        return case_id, "cancel", "operator"
    if request.method == "POST" and suffix in {"waits/reconcile", "wait-group"}:
        return case_id, "wait", "manager"
    if request.method == "POST" and suffix.startswith("job-watches/"):
        return case_id, "watch", "manager"
    if (
        request.method == "POST"
        and suffix.startswith("assignments/")
        and suffix.endswith("/resume")
    ):
        return case_id, "resume_assignment", "manager"
    if request.method == "POST" and suffix == "artifacts":
        return case_id, "publish_artifact", "manager"
    if request.method == "POST" and suffix in {"spec", "decompose"}:
        return case_id, "plan", "manager"
    return None


def _control_api_bind_host() -> str:
    """The configured tailnet bind host (CONTROL_API_HOST), empty when unset."""
    try:
        from config import config as _cfg

        return _cfg.mesh.control_api_host or ""
    except Exception:
        import os

        return os.getenv("CONTROL_API_HOST", "")


_TAILNET_NETS = (
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale CGNAT range
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),  # Tailscale IPv6 ULA range
)


def _ui_request_trusted(host_header: str, client_ip: str) -> bool:
    """Whether the served UI may carry the DASHBOARD_TOKEN for this request.

    Both must hold:
    - Host is a name an attacker cannot point at us: the configured bind host, a
      Tailscale MagicDNS ``*.ts.net`` name (not publicly resolvable), or a tailnet
      IP literal. This defeats DNS rebinding, where a malicious site re-resolves ITS
      OWN name to our tailnet IP and then reads ``/`` as same-origin.
    - The peer is a REMOTE tailnet device. ``tailscale serve`` proxies from
      127.0.0.1 and uvicorn's proxy-headers middleware (trusts X-Forwarded-For from
      127.0.0.1 only) swaps in the real remote IP, so a peer that is loopback or
      any of THIS host's addresses (v4/v6, incl. our own tailnet IP when a local
      process goes through serve) is a process on this host — a host-networked
      container, an SSRF through a local service — never trusted.
    Residual (accepted): a local process that forges X-Forwarded-For over loopback.
    """
    host = host_header.strip().lower()
    if host.startswith("["):  # [fd7a::1]:9003
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    bind = _control_api_bind_host().strip().lower()
    host_ok = (
        (bool(bind) and host == bind)
        or host.endswith(".ts.net")
        # An IP-literal Host is never a rebinding vector (that needs the attacker's
        # own domain in Host), so any tailnet IP literal is trusted.
        or _is_tailnet(host)
    )
    return host_ok and _is_tailnet(client_ip) and not _is_local_address(client_ip)


def _is_local_address(addr: str) -> bool:
    """True iff ``addr`` is assigned to this host: the kernel only lets us bind a
    local address. Covers every interface and IPv6 with no config to drift. A probe
    that cannot run (no free descriptor) counts as local: the dashboard token goes
    only to an address known to be remote."""
    try:
        return _can_bind(addr)
    # guard-unknown-ok: text that is no address belongs to no interface
    except ValueError:
        return False
    except OSError:
        logger.warning("event=local_address_probe_failed", exc_info=True)
        return True


@functools.lru_cache(maxsize=256)
def _can_bind(addr: str) -> bool:
    ip = ipaddress.ip_address(addr)
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.bind((str(ip), 0))
        return True
    # guard-unknown-ok: these two errors prove that the address is not here
    except OSError as e:
        if e.errno in (errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT):
            return False
        raise


def _is_tailnet(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in net for net in _TAILNET_NETS)


def _token_accepted(supplied: str | None) -> bool:
    """True iff ``supplied`` is a signed-in owner device, the dashboard token or the
    shared mesh WORKER_TOKEN. ``_bearer_caller`` decides whether a retired token counts.
    Callers must first confirm a token is configured (``_dashboard_token()``);
    an empty ``supplied`` never matches an empty accepted value."""
    if not supplied:
        return False
    if hmac.compare_digest(supplied.encode(), _dashboard_token().encode()):
        return True
    if caller_identity.read_owner_device(_dashboard_token(), supplied) is not None:
        return True
    worker = _worker_token()
    return bool(worker) and hmac.compare_digest(supplied.encode(), worker.encode())


def _stored_owner_name() -> str:
    """The owner's chosen name. A failed read must not fail the request it labels."""
    db = _db()
    if db is None:
        return caller_identity.DEFAULT_OWNER_NAME
    try:
        return db.owner_display_name()
    except sqlite3.Error:
        logger.warning("event=owner_name_unavailable", exc_info=True)
        return caller_identity.DEFAULT_OWNER_NAME


def _bearer_caller(request: Request, supplied: str) -> caller_identity.Caller:
    """Who a valid bearer credential stands for. Call it after ``_token_accepted``.

    The raw owner token proves nothing about who holds it, so each use is counted and,
    once retired, refused everywhere except at sign-in."""
    device = caller_identity.read_owner_device(_dashboard_token(), supplied)
    if device is not None:
        return caller_identity.Caller(
            kind="owner", id="owner", name=_stored_owner_name(), device=device
        )
    if not _has_owner_token() or not hmac.compare_digest(
        supplied.encode(), _explicit_dashboard_token().encode()
    ):
        return caller_identity.Caller(kind="node", id="shared-worker-token", name="shared token")
    path: str = request.url.path
    refused: bool = path != SIGN_IN_ROUTE and _owner_token_retired()
    route = getattr(request.scope.get("route"), "path", None) or path
    caller_identity.record_owner_token_use(
        peer=request.client.host if request.client else "",
        client=_client_label(request),
        session_claim=request.headers.get("X-AI-Team-Session-ID", ""),
        route=route,
        refused=refused,
    )
    if refused:
        raise HTTPException(
            status_code=401,
            detail={
                "ok": False,
                "reason": "owner_token_retired",
                "message": "The owner token only signs devices in. Agents use their own "
                "credential: see docs/RUNBOOKS/CALLER_IDENTITY.md.",
            },
        )
    return caller_identity.Caller(kind="owner_token", id="owner-token", name="owner token")


async def _agent_caller(raw: str) -> caller_identity.Caller:
    """The agent behind a session credential: 401 unknown or revoked, 503 no database."""
    from src.control.turn_queue import TurnQueueError

    db = _db()
    if db is None:
        raise HTTPException(status_code=503, detail={"ok": False, "reason": "mesh_db_unavailable"})
    try:
        # One indexed read, like the bearer check. The few queue-mutation permits are not
        # for this: every agent request passes here.
        return await asyncio.to_thread(db.agent_caller, raw)
    except TurnQueueError as err:
        raise _turn_queue_http(err) from err


_CLIENT_SYSTEM_RE = re.compile(r"iPhone|iPad|Android|Windows|Macintosh|CrOS|Linux")
_CLIENT_APP_RE = re.compile(r"Edg|OPR|Firefox|Chrome|CriOS|FxiOS|Safari")


def _client_label(request: Request) -> str:
    """Short name of the calling program, e.g. ``Chrome, Windows`` or ``curl/8.5.0``."""
    agent = request.headers.get("user-agent", "")
    app, system = _CLIENT_APP_RE.search(agent), _CLIENT_SYSTEM_RE.search(agent)
    if app and system:
        return f"{app.group(0)}, {system.group(0)}"
    first = agent.split(" ", 1)[0]
    return "".join(c for c in first if c.isprintable())[:60]


def _caller(request: Request) -> caller_identity.Caller | None:
    """The caller that authentication established for this request."""
    return getattr(request.state, "caller", None)


def _attributed(request: Request, claimed: str | None) -> str:
    """Who to record for this request. An identified caller is recorded as itself,
    whatever name it sent; a shared secret keeps its claim, marked as one."""
    caller = _caller(request)
    if caller is None:
        return claimed or ""
    if caller.kind in ("owner", "agent"):
        return caller.label[:128]
    return f"{claimed} (unverified)"[:128] if claimed else caller.label


def _speaks_for_owner(request: Request) -> bool:
    """Whether this request may be recorded as the owner's. The shared worker token may
    not once the owner has a token of their own: any agent can fall back to it."""
    caller = _caller(request)
    if caller is None or caller.kind in ("owner", "owner_token"):
        return True
    return caller.kind == "node" and not _has_owner_token()


def _operator_or_agent(request: Request) -> str:
    """``operator`` for the owner, else who the caller is as far as it is known."""
    caller = _caller(request)
    return "operator" if caller is None or _speaks_for_owner(request) else caller.label[:128]


def _manager_actor(request: Request) -> str:
    """Actor of an ordinary Case operation: the session that asked, when it is known."""
    caller = _caller(request)
    return f"manager:{caller.id}" if caller is not None and caller.kind == "agent" else "manager"


def _owner_or_agent_itself(request: Request) -> bool:
    """A caller that proved who it is, which a shared secret does not."""
    caller = _caller(request)
    return (caller is not None and caller.kind == "agent") or _is_explicit_dashboard_credential(
        request.headers.get("authorization")
    )


def _named_agent(session_id: str) -> caller_identity.Caller:
    """A session that authentication already identified, with its name."""
    db = _db()
    try:
        name = db.agent_display_name(session_id) if db is not None else None
    except sqlite3.Error:
        logger.warning("event=agent_name_unavailable", exc_info=True)
        name = None
    return caller_identity.Caller(kind="agent", id=session_id, name=name or session_id)


def _capability_caller(capability: Any) -> caller_identity.Caller:
    """The agent that presented a Case capability bound to its session."""
    session_id = str(getattr(capability, "session_id", "") or "")
    if session_id:
        return _named_agent(session_id)
    return caller_identity.Caller(
        kind="node", id=str(getattr(capability, "principal_id", "")), name="Case capability"
    )


def _hosts_agents(peer: str) -> bool:
    """Whether agents run on this device, so that a page it loads is not proof of the
    owner. Unknown counts as yes: the browser there signs in once instead."""
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return True
    if address.version == 6 and address.ipv4_mapped is None:
        return True  # nodes register one address, normally IPv4, so this one is unknown
    db = _db()
    if db is None:
        return False
    try:
        return bool(db.nodes_at(peer))
    except sqlite3.Error:
        logger.warning("event=agent_host_check_failed", exc_info=True)
        return True


def _control_api_docs_enabled() -> bool:
    """Whether to expose the interactive Swagger/ReDoc/OpenAPI endpoints.

    Off by default — those endpoints are unauthenticated and leak the full API
    shape. Set CONTROL_API_DOCS=true to re-enable them for local development.
    """
    from src.control.db import control_api_docs_enabled

    return control_api_docs_enabled()


async def event_stream_frames(
    *,
    since: int = 0,
    is_disconnected=None,
    sleep=None,
    max_iterations: int | None = None,
    keepalive_every: int = 20,
):
    """Async generator of SSE frame strings tailing events.ndjson (U4).

    Extracted from the route so it is testable without the HTTP transport
    (Starlette's TestClient buffers streaming responses and can't drive an endless
    stream). ``is_disconnected`` is an async predicate to stop on client hangup;
    ``sleep`` is the inter-poll await (injectable); ``max_iterations`` bounds the
    loop in tests. Each frame is ``data: {...}\\n\\n`` or an SSE comment keep-alive.
    """
    import asyncio as _asyncio

    if is_disconnected is None:

        async def is_disconnected():  # pragma: no cover - default never disconnects
            return False

    if sleep is None:
        sleep = lambda: _asyncio.sleep(1.0)  # noqa: E731

    offset = since
    data = observability.read_recent_events(since_offset=offset)
    offset = data.get("offset", offset)
    if data.get("events"):
        yield f"data: {json.dumps(data)}\n\n"
    else:
        yield ": connected\n\n"

    # Idle keep-alive cadence is decoupled from the event-poll cadence. We still
    # read the log AND check for client hangup every cycle (~1s), so event-delivery
    # latency and disconnect detection are UNCHANGED; we only withhold the idle
    # ": keep-alive" filler until `keepalive_every` consecutive idle cycles pass
    # (~20s at the 1s default). An every-second keep-alive frame keeps each client's
    # mobile radio awake for nothing. A longer idle gap is safe: EventSource has no
    # client idle timeout, X-Accel-Buffering:no already defeats proxy buffering, and
    # any intermediary that idle-closes just triggers the client's existing
    # reconnect + tail-replay (no lost events).
    idle_cycles = 0
    iterations = 0
    while True:
        if max_iterations is not None and iterations >= max_iterations:
            break
        iterations += 1
        if await is_disconnected():
            break
        data = observability.read_recent_events(since_offset=offset)
        if data.get("events"):
            yield f"data: {json.dumps(data)}\n\n"
            offset = data.get("offset", offset)
            idle_cycles = 0
        else:
            idle_cycles += 1
            if idle_cycles >= keepalive_every:
                yield ": keep-alive\n\n"
                idle_cycles = 0
        await sleep()


def _bearer_from_header(request) -> str | None:
    """Extract a Bearer token from the Authorization header, if present."""
    auth = request.headers.get("Authorization") or ""
    if auth.startswith("Bearer "):
        return auth[len("Bearer ") :].strip()
    return None


def _heartbeat_timeout_sec() -> int:
    try:
        from config import config as _cfg

        return int(_cfg.mesh.node_heartbeat_timeout_sec)
    except Exception:
        return 90


def _annotate_node_liveness(node: dict[str, Any]) -> None:
    """Derive ``live`` + ``heartbeat_age_sec`` from ``last_heartbeat`` (DB fallback).

    Only used when the in-process registry is empty (standalone-mesh / fallback
    mode), i.e. when we *must* read the shared DB and cannot trust an in-process
    ``status``. When the registry is populated we use its live nodes directly and
    this is never called — the whole reason it existed (separate-process staleness)
    is gone in the embedded path.
    """
    from datetime import datetime

    node["live"] = False
    node["heartbeat_age_sec"] = None
    raw = node.get("last_heartbeat")
    if not raw:
        return
    try:
        hb = datetime.fromisoformat(str(raw))
        if hb.tzinfo is None:
            hb = hb.replace(tzinfo=UTC)
        now = datetime.now(tz=UTC)
        age = (now - hb).total_seconds()
        node["heartbeat_age_sec"] = round(age, 1)
        node["live"] = age <= _heartbeat_timeout_sec()
    except Exception:
        return


def _db():
    try:
        from src.control.db import get_db

        return get_db()
    except Exception:
        return None


def _telemetry_store():
    db = _db()
    if db is None:
        return None
    from src.control.telemetry_store import TelemetryStore

    return TelemetryStore(db)


def _results_dir() -> Path:
    """The artifact directory (config.system.results_dir), as a Path."""
    from pathlib import Path

    try:
        from config import config as _cfg

        return Path(_cfg.system.results_dir)
    except Exception:
        return Path("results")


def _upload_staging_root() -> Path:
    """Gateway staging directory for files that must be pulled by remote workers."""
    from pathlib import Path

    return Path(__file__).resolve().parents[2] / "state" / "uploads"


def _instruction_extra_metadata(body: InstructionBody) -> dict[str, Any] | None:
    metadata: dict[str, Any] = dict(_fork_carry_meta(body.continue_inline) or {})
    if body.expected_deliverable:
        metadata["__expected_deliverable"] = body.expected_deliverable
    attachments: list[UploadedFileAttachment] = [
        *([body.upload_attachment] if body.upload_attachment else []),
        *(body.upload_attachments or []),
    ]
    staged: list[dict[str, str]] = [dict(a.staged_file) for a in attachments if a.staged_file]
    # One file keeps the original key, which every deployed worker understands.
    if len(staged) == 1:
        metadata["staged_file"] = staged[0]
    elif staged:
        metadata["staged_files"] = staged
    # None (not {}) for an empty carry-over: submit_instruction treats
    # extra_metadata=None as a byte-identical legacy boot turn, and callers
    # (e.g. tests / fork-continuity) rely on that exact distinction.
    return metadata or None


def _upload_attached_instruction(instruction: str, file_path: str) -> str:
    clean_instruction: str = instruction.strip()
    return f"{clean_instruction}\n\n📎 File: `{file_path}`" if clean_instruction else ""


def _unique_staged_name(staging_root: Path, name: str) -> str:
    """``name``, suffixed if another staged file already holds it.

    Staged files land in one ``uploads/`` directory on the worker, so two photos
    both called ``image.jpg`` would overwrite each other. Compared case-insensitively
    because workers also run on Windows."""
    taken: set[str] = {p.name.casefold() for p in staging_root.glob("*/*")}
    stem, suffix = Path(name).stem, Path(name).suffix
    candidate: str = name
    counter: int = 1
    while candidate.casefold() in taken:
        candidate = f"{stem}_{counter}{suffix}"
        counter += 1
    return candidate


def _upload_error(status_code: int, reason: str, detail: str = "") -> HTTPException:
    """Structured upload failure: the repo-wide ``{"ok": False, "reason": ...}`` envelope
    (stable machine ``reason`` + optional human ``detail``) instead of a bare 500."""
    body: dict[str, Any] = {"ok": False, "reason": reason}
    if detail:
        body["detail"] = detail
    return HTTPException(status_code=status_code, detail=body)


def _stage_upload(staging_root: Path, stage_id: str, name: str, content: BinaryIO) -> str:
    """Copy ``content`` into its own staging directory and return the name used.
    A failed write leaves nothing behind."""
    import shutil

    stage_dir = staging_root / stage_id
    try:
        with _STAGE_NAME_LOCK:
            name = _unique_staged_name(staging_root, name)
            dest = (stage_dir / name).resolve()
            try:
                dest.relative_to(stage_dir.resolve())
            except ValueError:
                raise _upload_error(400, "dangerous_extension")
            stage_dir.mkdir(parents=True, exist_ok=True)
            dest.touch()
        with dest.open("wb") as handle:
            shutil.copyfileobj(content, handle)
    except BaseException:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    return name


def _write_local_upload(upload_dir: Path, name: str, content: BinaryIO) -> str:
    """Write ``content`` under a name not yet taken in ``upload_dir`` and return it."""
    import shutil

    upload_dir.mkdir(parents=True, exist_ok=True)
    root = upload_dir.resolve()
    dest = (root / name).resolve()
    try:
        dest.relative_to(root)
    except ValueError:
        raise _upload_error(400, "dangerous_extension")
    stem, suffix = os.path.splitext(name)
    counter: int = 1
    while True:
        try:
            handle = dest.open("xb")
            break
        except FileExistsError:
            dest = root / f"{stem}_{counter}{suffix}"
            counter += 1
    try:
        with handle:
            shutil.copyfileobj(content, handle)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return dest.name


def _session_for_turn(orchestrator: Any, session_id: str) -> Any:
    """The session a turn is addressed to, or None when it does not exist. A failed read
    is a 503: a client treats "not found" as final and drops the instruction."""
    from src.control.turn_queue import BackingStoreError

    try:
        return orchestrator.session_service.store.get(session_id, strict=True)
    except BackingStoreError as err:
        raise _turn_queue_http(err) from err


async def _submit_unenrolled_upload(
    orchestrator: Any, session: Any, instruction: str, source: str, **submit: Any
) -> str:
    """Submit an upload's instruction for a session outside the managed queue.

    Every session save runs off the event loop. A session that cannot be marked busy
    submits nothing. Once the task is accepted, a failed save of ``last_task_id`` is
    kept as a pending change and does not turn the accepted task into an error."""
    service = orchestrator.session_service
    marked = await asyncio.to_thread(
        service.mark_busy, session.session_id, last_user_message=instruction
    )
    if not marked.ok:
        raise _upload_error(_REASON_STATUS.get(marked.reason, 409), marked.reason)
    session = marked.session
    try:
        task_id: str = await orchestrator.submit_instruction(
            description=instruction,
            session_id=session.session_id,
            cwd=session.repo_path,
            source=source,
            **submit,
        )
    except Exception as exc:
        await asyncio.to_thread(service.mark_idle, session.session_id)
        logger.error(
            "event=web_upload_attached_enqueue_failed session=%s error=%s",
            session.session_id,
            exc,
        )
        raise _upload_error(500, "delivery_enqueue_failed") from exc
    session.last_task_id = task_id
    await asyncio.to_thread(service.store.save, session)
    return task_id


async def _store_session_upload(
    orchestrator: Any,
    session: Any,
    raw_name: str,
    content: BinaryIO,
    instruction: str | None = None,
    source: str = "web_session",
) -> dict[str, Any]:
    import os as _os
    import re as _re
    import shutil as _shutil
    import uuid as _uuid
    from pathlib import Path as _Path

    from src.control.node_inspector import session_node

    # [A82 pre-cutover P2] Producer 8: an ENROLLED session's file is always
    # staged for its managed carrier (which fetches it before invoking — the
    # gateway never writes the repo), and an attached instruction is a managed
    # turn: durable before ack, never BUSY / last_task_id.
    enrolled: bool = await _session_turn_queue_enrolled(session.session_id)

    ext = _os.path.splitext(raw_name)[1].lower()
    blocked_exts: set[str] = {
        ".exe",
        ".bat",
        ".cmd",
        ".com",
        ".msi",
        ".msp",
        ".scr",
        ".pif",
        ".vbs",
        ".vbe",
        ".ps1",
        ".psm1",
        ".psd1",
        ".wsf",
        ".wsh",
        ".hta",
        ".jar",
        ".dll",
        ".reg",
        ".lnk",
    }
    if ext in blocked_exts:
        raise _upload_error(400, "dangerous_extension", f"{ext} files are not allowed")

    try:
        from config import config as _cfg

        max_mb: int = getattr(_cfg.telegram, "upload_max_mb", 0)
    except Exception:
        max_mb = 0
    size: int = content.seek(0, _os.SEEK_END)
    content.seek(0)
    if max_mb > 0 and size > max_mb * 1024 * 1024:
        raise _upload_error(413, "file_too_large", f"Over the {max_mb} MB limit")

    safe_name: str = _re.sub(r"[^\w.\-]", "_", raw_name)[:200] or "upload"
    if not safe_name.strip("._"):
        safe_name = "upload"
    file_path: str = f"uploads/{safe_name}"
    attached_instruction: str = _upload_attached_instruction(instruction or "", file_path)

    remote_node = await asyncio.to_thread(session_node, session)
    if remote_node is not None or enrolled:
        stage_id: str = _uuid.uuid4().hex[:16]
        staging_root = _upload_staging_root()
        stage_dir = staging_root / stage_id
        try:
            safe_name = await asyncio.to_thread(
                _stage_upload, staging_root, stage_id, safe_name, content
            )
        except OSError as exc:
            logger.error(
                "event=web_upload_stage_failed session=%s file=%s node=%s error=%s",
                session.session_id,
                safe_name,
                remote_node,
                exc,
            )
            raise _upload_error(
                503,
                "upload_staging_unavailable",
                "Gateway could not stage the file for the remote worker.",
            ) from exc
        file_path = f"uploads/{safe_name}"
        attached_instruction = _upload_attached_instruction(instruction or "", file_path)
        staged_file_meta: dict[str, str] = {"file_id": stage_id, "filename": safe_name}
        if not attached_instruction:
            logger.info(
                "event=web_upload_staged_pending session=%s file=%s size=%d node=%s",
                session.session_id,
                safe_name,
                size,
                remote_node,
            )
            return {
                "ok": True,
                "filename": safe_name,
                "size": size,
                "path": file_path,
                "delivery": "pending_instruction",
                "staged_file": staged_file_meta,
            }

        if enrolled:
            from src.control.turn_queue import TurnQueueError
            from src.orchestrator import HarnessAdmissionBlocked

            try:
                admitted = await orchestrator.submit_instruction(
                    description=attached_instruction,
                    session_id=session.session_id,
                    cwd=session.repo_path,
                    source=source,
                    extra_metadata={"staged_file": staged_file_meta},
                    turn_queue_enrolled=True,
                )
            except Exception as exc:
                _shutil.rmtree(stage_dir, ignore_errors=True)
                if isinstance(exc, TurnQueueError):
                    raise _turn_queue_http(exc) from exc
                if isinstance(exc, HarnessAdmissionBlocked):
                    raise _harness_blocked_http(exc) from exc
                logger.error(
                    "event=web_upload_attached_enqueue_failed session=%s file=%s error=%s",
                    session.session_id,
                    safe_name,
                    exc,
                )
                raise _upload_error(500, "delivery_enqueue_failed") from exc
            return {
                "ok": True,
                "filename": safe_name,
                "size": size,
                "path": file_path,
                "delivery": "attached",
                "task_id": str(admitted),
                "instruction": attached_instruction,
                "staged_file": staged_file_meta,
            }

        try:
            task_id: str = await _submit_unenrolled_upload(
                orchestrator,
                session,
                attached_instruction,
                source,
                extra_metadata={"staged_file": staged_file_meta},
            )
        except HTTPException:
            await asyncio.to_thread(_shutil.rmtree, stage_dir, ignore_errors=True)
            raise
        logger.info(
            "event=web_upload_attached session=%s file=%s size=%d node=%s task=%s",
            session.session_id,
            safe_name,
            size,
            remote_node,
            task_id,
        )
        return {
            "ok": True,
            "filename": safe_name,
            "size": size,
            "path": file_path,
            "delivery": "attached",
            "task_id": task_id,
            "instruction": attached_instruction,
        }

    upload_dir = _Path(session.repo_path) / "uploads"
    try:
        written: str = await asyncio.to_thread(_write_local_upload, upload_dir, safe_name, content)
        if written != safe_name:
            safe_name = written
            file_path = f"uploads/{safe_name}"
            attached_instruction = _upload_attached_instruction(instruction or "", file_path)
    except OSError as exc:
        # The session's repo is not writable from the gateway. For a session pinned
        # to a worker node this means the node is unknown to the gateway, so the
        # remote (staged) path was not taken — never surface it as an unhandled 500.
        pinned: bool = bool(getattr(session, "machine_id", ""))
        logger.error(
            "event=web_upload_local_write_failed session=%s machine_id=%s repo=%s error=%s",
            session.session_id,
            getattr(session, "machine_id", ""),
            session.repo_path,
            exc,
        )
        raise _upload_error(
            409 if pinned else 500,
            "session_repo_unreachable" if pinned else "upload_write_failed",
            f"Gateway cannot write to the session repo path: {exc.strerror or exc}."
            + (" The session's node is not registered with this gateway." if pinned else ""),
        ) from exc
    logger.info("event=web_upload session=%s file=%s size=%d", session.session_id, safe_name, size)
    if attached_instruction:
        task_id = await _submit_unenrolled_upload(
            orchestrator,
            session,
            attached_instruction,
            source,
            target_files=[str((upload_dir / safe_name).resolve())],
        )
        return {
            "ok": True,
            "filename": safe_name,
            "size": size,
            "path": file_path,
            "delivery": "attached",
            "task_id": task_id,
            "instruction": attached_instruction,
        }

    return {
        "ok": True,
        "filename": safe_name,
        "size": size,
        "path": file_path,
        "delivery": "local",
    }


def _sessions_dir() -> Path:
    """The per-session record directory (``state/sessions/<id>.json``).

    Anchored the same way SessionStore does (``<project_root>/state/sessions``).
    This is the conversation source of truth — each record's ``task_history`` holds
    the full per-turn user_message + result_summary the transcript reader serves.
    """
    from pathlib import Path

    project_root = Path(__file__).resolve().parent.parent.parent
    return project_root / "state" / "sessions"


def _list_projects_for_node(node_id: str, limit: int = 20) -> list:
    """List discoverable repos for a node. Mirrors TelegramInterface._repo_choices_for_node.

    Local (__local__): scans PathResolver root for git dirs (same logic as the Telegram
    wizard). Remote: reads the DB node row's `repos` JSON (populated by the worker's
    heartbeat). Returns [{name, path}].
    """
    if node_id == "__local__":
        try:
            from pathlib import Path as _Path

            from src.services.path_resolver import PathResolver

            resolver = PathResolver.from_config()
            root = resolver.base_cwd or resolver.allowed_root
            if not root:
                return []
            root_path = _Path(root).resolve()
            children = [c for c in root_path.iterdir() if c.is_dir() and not c.name.startswith(".")]
            children.sort(key=lambda c: c.stat().st_mtime, reverse=True)
            repos = [c for c in children if (c / ".git").exists()]
            if len(repos) < limit:
                seen = {c.resolve() for c in repos}
                for c in children:
                    if c.resolve() not in seen:
                        repos.append(c)
                        seen.add(c.resolve())
                        if len(repos) >= limit:
                            break
            return [{"name": c.name, "path": str(c.resolve())} for c in repos[:limit]]
        except Exception as e:
            logger.warning("_list_projects_for_node local err=%s", e)
            return []
    else:
        try:
            import json as _json

            db = _db()
            if db is None:
                return []
            row = db.get_node(node_id)
            if row:
                repos = _json.loads(row.get("repos") or "[]")
                return [{"name": r["name"], "path": r["path"]} for r in repos[:limit]]
        except Exception as e:
            logger.warning("_list_projects_for_node remote node=%s err=%s", node_id, e)
        return []


def build_control_api(orchestrator) -> FastAPI:
    """Build the gateway's read API bound to the live orchestrator.

    ``orchestrator`` must expose ``session_service`` (M1 SessionService). Node and
    task reads use the in-process registry / DB. No state is constructed here.
    """
    # Disable FastAPI's built-in (unauthenticated) docs endpoints. /docs, /redoc and
    # /openapi.json leak the full API shape to anyone who can reach the port and have
    # no reason to be open even on the tailnet (defense in depth). The human-facing
    # map lives in docs/backend/ARCHITECTURE.md; a developer who wants live Swagger can flip
    # CONTROL_API_DOCS=true to re-enable them locally.
    _docs_on = _control_api_docs_enabled()
    app = FastAPI(
        title="AI-Team Control API",
        version="1.0",
        docs_url="/docs" if _docs_on else None,
        redoc_url="/redoc" if _docs_on else None,
        openapi_url="/openapi.json" if _docs_on else None,
    )
    app.add_middleware(CallerAuditMiddleware, component="gateway", get_db=_db)
    app.add_middleware(RequestTimingMiddleware, component="gateway")
    # [A82 Stage 3 rework 4, m2 / Stage 4a] Streamed pre-parse byte caps.
    _preparse_byte_guard(app)
    # [#475] Added last, so it runs first: an app key is refused outside its three
    # routes before routing, body reading or any other login.
    app.add_middleware(AppKeyScopeMiddleware)

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Render 422s safely even when the offending body carries un-encodable text.

        A field name can reach ``loc``; starlette renders the response with
        ``ensure_ascii=False`` and then ``.encode("utf-8")``. A request body containing a lone UTF-16 surrogate (e.g.
        mojibake in a Manager review ``reason``) is itself what pydantic rejects — but
        an echoed surrogate then makes the encode step raise ``UnicodeEncodeError``,
        turning a would-be 422 into a 500 across the whole write surface. Scrub
        surrogates from the error payload so malformed input returns a structured 422
        (§7 service boundary), never a panic."""
        return JSONResponse(status_code=422, content={"detail": _bounded_errors(exc.errors())})

    # auto_error=False: we own the missing-credential status (always 401) instead of
    # inheriting it from FastAPI, which changed it from 403 to 401 across versions.
    _bearer = HTTPBearer(auto_error=False)

    async def _refuse_protected_case(request: Request) -> None:
        """A protected Case is open to the owner and to its own capabilities only."""
        case_id = str(request.path_params.get("case_id") or "")
        if not case_id or not request.url.path.startswith(f"/api/cases/{case_id}"):
            return
        from src.control.db import get_db

        db = get_db()
        try:
            case = await asyncio.to_thread(db.get_flow_run, case_id) if db is not None else None
        except sqlite3.Error as exc:
            # Whether the Case is protected is unknown, so nothing is let through.
            raise HTTPException(
                status_code=503, detail={"ok": False, "reason": "db_unavailable"}
            ) from exc
        if (
            case is not None
            and case.get("protected_case")
            and not _is_explicit_dashboard_credential(request.headers.get("authorization"))
        ):
            raise HTTPException(
                status_code=403,
                detail="Protected Case requires a scoped Case capability or explicit dashboard credential",
            )

    async def _require_auth(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Security(_bearer),
    ) -> None:
        # HTTPBearer rejects custom schemes before the dependency runs. Protected
        # Case capabilities intentionally use their own scheme, so parse the raw
        # header here while keeping the same constant-time checks for Bearer.
        raw_authorization: str = request.headers.get("authorization", "")
        scheme, separator, supplied = raw_authorization.partition(" ")
        if separator and supplied.strip():
            creds = HTTPAuthorizationCredentials(
                scheme=scheme,
                credentials=supplied.strip(),
            )
        else:
            creds = None
        if creds is None:
            raise HTTPException(
                status_code=401,
                detail="Not authenticated",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if creds.scheme.casefold() == "bearer":
            if not _dashboard_token():
                raise HTTPException(status_code=500, detail="DASHBOARD_TOKEN not configured")
            if not await asyncio.to_thread(_token_accepted, creds.credentials):
                raise HTTPException(status_code=401, detail="Invalid token")
            request.state.caller = await asyncio.to_thread(
                _bearer_caller, request, creds.credentials
            )
            await _refuse_protected_case(request)
            return
        if creds.scheme.casefold() == _SENDER_AUTH_SCHEME.casefold():
            # An agent as itself. It may do what the shared worker token may; a protected
            # Case still asks for that Case's own capability.
            request.state.caller = await _agent_caller(creds.credentials)
            await _refuse_protected_case(request)
            return
        if creds.scheme.casefold() == "aiteamcasebirth":
            if request.url.path != "/api/cases" or request.method != "POST":
                raise HTTPException(
                    status_code=401, detail="Case birth capability is not valid for this endpoint"
                )
            from src.control.db import get_db

            db = get_db()
            if db is None:
                raise HTTPException(status_code=503, detail="Case authority store unavailable")
            session_id = request.headers.get("X-AI-Team-Session-ID", "").strip()
            try:
                request.state.case_birth_capability = await asyncio.to_thread(
                    db.validate_case_birth_capability,
                    creds.credentials,
                    session_id=session_id,
                )
            except Exception as exc:
                from src.control.turn_queue import ScopeForbiddenError

                if isinstance(exc, ScopeForbiddenError):
                    raise HTTPException(
                        status_code=403, detail="Case birth authority denied"
                    ) from exc
                raise HTTPException(
                    status_code=503, detail="Case authority store unavailable"
                ) from exc
            request.state.caller = await asyncio.to_thread(_named_agent, session_id)
            return
        if creds.scheme.casefold() != "aiteamcase":
            raise HTTPException(status_code=401, detail="Invalid authorization scheme")
        scope = _protected_case_request_scope(request)
        if scope is None:
            raise HTTPException(
                status_code=401, detail="Case capability is not valid for this endpoint"
            )
        case_id, action, required_role = scope
        from src.control.db import get_db

        db = get_db()
        if db is None:
            raise HTTPException(status_code=503, detail="Case authority store unavailable")
        session_id: str = request.headers.get("X-AI-Team-Session-ID", "").strip()
        try:
            case = await asyncio.to_thread(db.get_flow_run, case_id)
            if case is None or not case.get("protected_case"):
                raise HTTPException(
                    status_code=403, detail="Case capability is not valid for this Case"
                )
            capability = await asyncio.to_thread(
                db.validate_case_capability,
                creds.credentials,
                case_id=case_id,
                session_id=session_id or None,
                action=action,
                role=required_role or None,
            )
        except HTTPException:
            raise
        except Exception as exc:
            from src.control.turn_queue import ScopeForbiddenError

            if isinstance(exc, ScopeForbiddenError):
                raise HTTPException(status_code=403, detail="Case capability scope denied") from exc
            raise HTTPException(status_code=503, detail="Case authority store unavailable") from exc
        request.state.case_capability = capability
        request.state.caller = await asyncio.to_thread(_capability_caller, capability)

    # Bounded in-process idempotency cache {(<route>, <key>) -> response dict}.
    # In-process is sufficient: the gateway is a single process (the point of U1).
    #
    # CONC-1: the prior implementation was check-then-act (get → miss → execute →
    # put) with no locking, which assumed retries arrive sequentially. FastAPI runs
    # sync (and awaits async) endpoints concurrently, so two requests sharing a key
    # could both miss the cache and both execute the side effect. Fixing get/put
    # atomicity alone is NOT enough — the whole get→execute→put sequence must be
    # serialized PER KEY. We hand out a per-key lock (created under a small registry
    # lock); same-key requests serialize on it so the second caller blocks until the
    # first stores its response, then hits the cache. Different keys never contend.
    _idem: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
    _IDEM_MAX = 512
    _idem_registry_lock = threading.Lock()
    _idem_key_locks: OrderedDict[tuple, threading.Lock] = OrderedDict()

    def _idem_put(route: str, key: str | None, resp: dict[str, Any]) -> None:
        if not key:
            return
        with _idem_registry_lock:
            _idem[(route, key)] = resp
            while len(_idem) > _IDEM_MAX:
                _idem.popitem(last=False)

    def _lock_is_free(lock: Any) -> bool:
        """True if the lock is not currently held. Both threading.Lock and
        asyncio.Lock expose .locked(); default to 'held' if some exotic lock
        doesn't, so we never evict something we can't prove is free."""
        try:
            return not lock.locked()
        except Exception:
            return False

    def _idem_lock_for(route: str, key: str, factory) -> Any:
        """Fetch-or-create the per-key lock for (route, key) under the registry lock.

        ``factory`` builds the lock (threading.Lock for sync endpoints, asyncio.Lock
        for the async one) so the same registry serves both without holding the wrong
        lock type across an ``await``."""
        rk = (route, key)
        with _idem_registry_lock:
            lock = _idem_key_locks.get(rk)
            if lock is None:
                lock = factory()
                # Move-to-end so a freshly created/used lock is the youngest.
                _idem_key_locks[rk] = lock
                # Bound the registry, but NEVER evict a lock that is currently held
                # — evicting it would let a concurrent same-key request mint a fresh
                # lock and run in parallel, defeating the guard. We scan from oldest
                # and drop only free locks; a registry full of held locks is allowed
                # to exceed _IDEM_MAX transiently (it drains as work completes).
                if len(_idem_key_locks) > _IDEM_MAX:
                    for ek in list(_idem_key_locks.keys()):
                        if len(_idem_key_locks) <= _IDEM_MAX:
                            break
                        if ek == rk:
                            continue
                        el = _idem_key_locks[ek]
                        if _lock_is_free(el):
                            del _idem_key_locks[ek]
            else:
                _idem_key_locks.move_to_end(rk)
            return lock

    @contextmanager
    def _idem_guard(route: str, key: str | None):
        """Serialize the check-execute-store sequence for a single (route, key) in a
        SYNC endpoint (FastAPI runs these in a threadpool, so a blocking lock is safe).

        Yields the cached response if one already exists (caller returns it), else
        None (caller executes, then calls _idem_put). Holding the per-key lock across
        the caller's work is what makes idempotency concurrency-safe."""
        if not key:
            yield None
            return
        lock = _idem_lock_for(route, key, threading.Lock)
        with lock:
            with _idem_registry_lock:
                cached = _idem.get((route, key))
            yield cached

    @asynccontextmanager
    async def _idem_guard_async(route: str, key: str | None):
        """Async counterpart of _idem_guard for ``async def`` endpoints, which run ON
        the event loop. A threading.Lock held across ``await`` would block the loop
        thread and deadlock a second same-key request; an asyncio.Lock yields instead."""
        if not key:
            yield None
            return
        lock = _idem_lock_for(route, key, asyncio.Lock)
        async with lock:
            with _idem_registry_lock:
                cached = _idem.get((route, key))
            yield cached

    # --- route areas: one APIRouter per area (src/control/routes/) -----------
    from src.control.routes import (
        admin,
        cases,
        cost,
        identity,
        internal,
        monitoring,
        runs,
        sessions,
        turn_requests,
        work,
    )

    auth = {"require_auth": _require_auth}
    app.include_router(internal.build_router(**auth))
    idem = {"idem_put": _idem_put, "idem_guard": _idem_guard}
    app.include_router(monitoring.build_router(orchestrator, **auth))
    app.include_router(turn_requests.build_router(orchestrator, **auth, bearer=_bearer))
    app.include_router(admin.build_router(orchestrator, **auth))
    app.include_router(
        sessions.build_router(orchestrator, **auth, **idem, idem_guard_async=_idem_guard_async)
    )
    app.include_router(work.build_router(orchestrator, **auth))
    app.include_router(
        cases.build_router(orchestrator, **auth, **idem, idem_guard_async=_idem_guard_async)
    )
    app.include_router(cost.build_router(orchestrator, **auth))
    app.include_router(identity.build_router(**auth))
    app.include_router(runs.build_router(orchestrator, **auth))

    # --- serve the built Web UI from the gateway (U5) ---------------------
    _mount_web_ui(app)

    return app


def _web_dist_dir() -> Path:
    """Path to the built Web UI (web/dist), relative to the repo root."""
    from pathlib import Path

    # control_api.py is src/control/control_api.py → repo root is parents[2].
    return Path(__file__).resolve().parents[2] / "web" / "dist"


def _mount_web_ui(app: FastAPI) -> None:
    """Serve web/dist at / (U5), signing trusted devices in as the owner.

    The tailnet is the trust boundary, so the operator's devices get their own owner
    credential baked in as ``window.__DASHBOARD_TOKEN__`` (no pairing), never the token
    itself. A device that runs agents gets none: its browser signs in once. Injection happens ONLY when
    ``_ui_request_trusted`` holds (Host allowlist + loopback/tailnet peer), which
    defeats DNS rebinding from a malicious site; the injected page is ``no-store``.
    Any other request gets the plain page and pairs via ``/#token=...`` or the
    TokenGate. /api/* enforces the token regardless.
    A built UI is optional: if web/dist is absent (dev — vite serves the UI and
    proxies /api here), the mount is skipped silently.
    """
    from fastapi.responses import FileResponse, HTMLResponse
    from fastapi.staticfiles import StaticFiles

    dist = _web_dist_dir()
    index_file = dist / "index.html"
    if not index_file.exists():
        logger.info("event=web_ui_not_mounted reason=no_dist dir=%s", dist)
        return

    # The dashboard is auto-authenticated on trusted devices: never frameable
    # (clickjacking from a malicious page the operator visits).
    _NO_FRAME = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"}

    def _index_response(request: Request) -> HTMLResponse:
        html = index_file.read_text(encoding="utf-8")
        client_ip = request.client.host if request.client else ""
        token = _dashboard_token()
        if not token or not _ui_request_trusted(request.headers.get("host", ""), client_ip):
            return HTMLResponse(html, headers=_NO_FRAME)
        if _hosts_agents(client_ip):
            return HTMLResponse(html, headers=_NO_FRAME)
        credential = caller_identity.issue_owner_device(
            token, f"{_client_label(request)} at {client_ip}"
        )
        # Inject BEFORE the first <script> so the global exists before the app boots.
        inject = f"<script>window.__DASHBOARD_TOKEN__ = {json.dumps(credential)};</script>"
        html = html.replace("<head>", "<head>" + inject, 1) if "<head>" in html else inject + html
        return HTMLResponse(html, headers={**_NO_FRAME, "Cache-Control": "no-store"})

    # Static assets (JS/CSS/img) served directly from web/dist/assets.
    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    # include_in_schema=False: these serve HTML, not JSON, and their HTMLResponse
    # return annotation breaks OpenAPI schema generation (the /openapi.json 500 seen
    # when CONTROL_API_DOCS=true). Excluding them keeps the schema buildable.
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def _web_index(request: Request) -> HTMLResponse:
        return _index_response(request)

    # SPA fallback: any non-/api, non-asset path returns index (client-side routing).
    dist_resolved = dist.resolve()

    @app.get("/{full_path:path}", response_class=HTMLResponse, include_in_schema=False)
    def _web_spa(full_path: str, request: Request) -> HTMLResponse:
        # DX-1: an unmatched GET under /api/ is a missing endpoint, not a client
        # route — return a real 404 JSON error instead of letting it fall through
        # to the SPA index (which would 200 with HTML and mask the bug). The named
        # /api/* routes above are registered first and still win; only genuinely
        # unknown /api paths reach here.
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        # Let real files (favicon, manifest, …) resolve if present; else SPA index.
        # SECURITY: confine the resolved path to web/dist. ``full_path`` is
        # attacker-controlled and may contain ``..`` / percent-encoded ``..`` that
        # the router does not normalize; without this check, a request like
        # ``/%2e%2e/%2e%2e/.env`` would escape web/dist and serve arbitrary files
        # (unauthenticated — this route has no token). On any escape, fall through
        # to the SPA index rather than serving the file.
        if full_path:
            candidate = (dist / full_path).resolve()
            if (
                candidate == dist_resolved or dist_resolved in candidate.parents
            ) and candidate.is_file():
                return FileResponse(str(candidate))  # type: ignore[return-value]
        return _index_response(request)

    logger.info("event=web_ui_mounted dir=%s", dist)


def _live_nodes() -> list[dict[str, Any]]:
    """Prefer the in-process registry; fall back to the DB read with liveness.

    Registry-populated (embedded task server running): every node is live with a
    fresh heartbeat the expiry loop maintains *in this process* — no annotation
    needed. Registry empty (standalone-mesh / fallback): read the shared DB and
    annotate, exactly as the old dashboard did, so behavior is preserved.
    """
    # The gateway's own hostname self-node (empty backends, no tailscale IP) is a
    # liveness-only stub for local self-claims — not a selectable worker. Hide it
    # from operator-facing listings (System tab cards + New Session machine
    # picker, which both consume this). Presentation-only: task_server still
    # registers/heartbeats/reaps it via the registry and DB.
    from src.control.db import _is_gateway_self_node

    try:
        from src.control.node_registry import get_registry

        reg = get_registry()
        if not reg.is_empty():
            out: list[dict[str, Any]] = []
            for info in reg.list_all():
                d = info.to_dict()
                if _is_gateway_self_node(d):
                    continue
                d["live"] = d.get("status") == "online"
                age = get_registry()._live_state_age_sec(info)
                d["heartbeat_age_sec"] = round(age, 1) if age is not None else None
                out.append(d)
            return out
    except Exception as e:
        logger.warning("control_api_registry_read_failed err=%s", e)

    db = _db()
    nodes = db.list_nodes() if db is not None else []
    nodes = [n for n in nodes if not _is_gateway_self_node(n)]
    for n in nodes:
        _annotate_node_liveness(n)
    return nodes
