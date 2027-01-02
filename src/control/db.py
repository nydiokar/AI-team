"""
Mesh database — SQLite with WAL mode.

This is the canonical database layer for the agent mesh.  It is the single
place where SQL is written; everything else imports from here.

Design principles
-----------------
- stdlib only (sqlite3).  No ORM.  Schema is simple and stable; an ORM adds
  indirection without benefit and complicates the eventual Postgres migration.
  When Postgres is needed, swap the connection factory and the RETURNING clause
  syntax — everything else is standard SQL.
- WAL mode mandatory.  Multiple workers will poll and claim simultaneously.
- Thread-safe.  `check_same_thread=False` + a module-level threading.Lock for
  writes.  Reads are concurrent; writes are serialised.
- Dual-write safe.  JSON files remain authoritative.  The DB is a mirror that
  shadows every SessionStore.save() and every task dispatch/completion.  The
  `shadow_write` flag in MeshConfig controls whether writes happen at all —
  default True so the DB is always warm when we flip the read source.
- Schema versioned.  A `schema_version` table tracks applied migrations.  New
  columns are added via ALTER TABLE in numbered migration functions so the DB
  upgrades in place without a full rebuild.

Tables
------
sessions        — mirrors state/sessions/*.json exactly; one row per gateway session
mesh_tasks      — dispatch queue; one row per task turn dispatched to a worker
task_events     — append-only event log per session (mirrors logs/session_events/)
nodes           — registered worker nodes (ephemeral; rebuilt from heartbeats)

Future tables (noted, not built yet)
--------------------------------------
task_dependencies  — DAG edges for agent-to-agent autonomous flows
agent_runs         — fine-grained per-tool-call log (dashboard/audit)
"""

import hashlib
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from src.core.access import (
    REVOKED_PREFIX,
    VIOLATED_ACCESS,
    AccessError,
    AccessLevel,
    parse_access,
)
from src.core.app_run import APP_RUN_PROTOCOL, AppRunResult

# A104 — the agent inbox (pure SQL helpers over an open connection; no cycle:
# agent_inbox imports only pydantic/stdlib).
from . import agent_capacity as _agent_capacity
from . import agent_inbox as _agent_inbox
from . import app_runs as app_limits
from . import caller_identity as _caller_identity
from . import delegated_assignment as _assignment
from . import owner_token_watch as _owner_token_watch
from .app_keys import AppKey, AppKeyScope
from .app_runs import (
    TERMINAL_STATUSES,
    AppRunAttempt,
    AppRunCancel,
    AppRunCandidate,
    AppRunCounts,
    AppRunRecord,
    AppRunUsage,
    NewAppRun,
    RunRefused,
)

# A82 Stage 2 — managed turn-queue typed outcomes. Import at module load (no
# cycle: turn_queue.py imports only pydantic/stdlib). The Pydantic result MODELS
# are imported lazily inside the strict helpers to keep them out of the hot
# legacy import path, but the exception TYPES are needed for `except` clauses.
from .job_completion import JOB_TERMINAL_SQL, JOB_TERMINAL_STATUSES
from .request_keys import (
    MAX_ANSWER_BYTES,
    PRUNE_BATCH,
    RETENTION_DAYS,
    RequestKey,
    RequestKeyRecord,
    RequestKeyReused,
)
from .turn_queue import (
    AccessUnavailableError,
    BackingStoreError,
    ByteCapError,
    CapacityError,
    CarrierUpgradeRequiredError,
    InvalidCredentialError,
    MalformedTurnError,
    OutcomeUnknownError,
    OwnershipConflictError,
    ScopeForbiddenError,
    TurnNotFoundError,
    TurnQueueError,
    staged_file_refs,
)

if False:  # typing-only forward refs for the strict helper signatures
    from .turn_queue import (
        ClaimToken,
        CompletionResult,
        RecoveryResolution,
        SenderCapabilityGrant,
        SenderIdentity,
        SessionCloseTurns,
        StartAuthorization,
        TurnAdmission,
        TurnCancelOutcome,
    )

logger = logging.getLogger(__name__)

_mesh_health_sample_lock = threading.Lock()
_mesh_health_last_sample: dict[str, float] = {}
_CASE_EVIDENCE_MAX_BYTES = 256 * 1024
_PROTECTED_CASE_MAX_SUBMISSIONS = 128
_PROTECTED_CASE_MAX_REVISIONS = 32
_PROTECTED_CASE_MAX_CLOSURE_REVIEWS = 16
_PROTECTED_CASE_MAX_EVIDENCE_READERS = 18
_CASE_CAPABILITY_PRUNE_BATCH = 256


class CaseReasonEvidence(BaseModel):
    """Compact, read-only evidence for the session reason projection."""

    model_config = ConfigDict(frozen=True)

    status: str | None
    quota_paused: bool
    retry_paused: bool


class CaseEvidenceReference(BaseModel):
    """One controller-resolved, Case-scoped evidence source."""

    model_config = ConfigDict(frozen=True)

    case_id: str
    reference_id: str
    kind: str
    source_id: str
    content: str
    digest: str


class CaseObligationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    obligation_id: str = Field(min_length=1, max_length=128)
    requirement: str = Field(min_length=1, max_length=4096)
    required: bool = True


class CaseClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    claim: str = Field(min_length=1, max_length=4096)
    evidence_refs: list[str] = Field(min_length=1, max_length=64)


class CaseIntakeRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    case_id: str
    source_kind: str
    source_ref: str
    owner_input: str
    owner_digest: str
    request_digest: str
    actor_identity: str
    invocation_id: str
    source_task_id: str | None = None


class CaseCapabilityRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    capability_id: str
    case_id: str | None
    session_id: str | None
    principal_id: str
    role: str
    actions: list[str]
    assignment_id: str | None
    submission_id: str | None
    revision: int | None
    expires_at: str


class CaseCapabilityGrant(BaseModel):
    model_config = ConfigDict(frozen=True)

    capability_id: str
    token: str | None = None
    birth: bool = False


# ---------------------------------------------------------------------------
# Schema version — DERIVED from the migration list (see _get_migrations()).
# Defined immediately after that function so it can never drift out of sync
# with the highest migration. Do NOT hand-maintain a literal here.
# ---------------------------------------------------------------------------


class CaseCloseBlocked(Exception):
    """[A37] Raised by ``close_case`` when a Case cannot honestly close yet:
    unresolved required approval, open child work, or unmet/unwaived
    completion_criteria. A structured refusal — NOT a crash. The ``reason`` string
    is safe to surface to the caller/operator."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# FlowRun stage vocabulary (v0.4 §11) — the canonical ordered stage names for a
# dispatch flow. This is a DESCRIPTIVE constant only: nothing reads current_stage
# to decide what runs next (see the flow_runs table note). A19's legacy free-text
# values (e.g. "dispatch_start", "queued") remain valid — current_stage is not
# constrained by a CHECK, so this constant does not reject older/other values.
# ---------------------------------------------------------------------------

FLOW_STAGES = (
    "intent",
    "objective_lock",
    "plan",
    "plan_review",
    "execution",
    "impl_review",
    "closure",
)


# ---------------------------------------------------------------------------
# Work Control Substrate vocabulary (A25, WORK_CONTROL_SUBSTRATE_MILESTONE.md).
# DESCRIPTIVE constants only — like FLOW_STAGES, they document the intended
# vocabulary for callers/tests and are NOT enforced by a CHECK constraint, so
# older/other values remain valid and a bad value can never break a best-effort
# write. flow_links relate a case (flow_run) to entities the gateway already
# owns; flow_events are the append-only case audit trail. Nothing here is read
# to DRIVE execution — this is a RECORD/relationship layer only.
# ---------------------------------------------------------------------------

FLOW_LINK_ENTITY_TYPES = (
    "task",
    "session",
    "approval",
    "artifact",
    "job",
    "flow",
)

FLOW_LINK_ROLES = (
    "root_task",
    "manager",
    "worker",
    "reviewer",
    "approval",
    "artifact",
    "job",
    "child_flow",
    "evidence",
)

FLOW_EVENT_ACTORS = (
    "operator",
    "manager",
    "worker",
    "reviewer",
    "system",
)

FLOW_EVENT_TYPES = (
    "flow.created",
    "flow.stage_changed",
    "flow.status_changed",
    "flow.linked",
    "flow.unlinked",
    "task.dispatched",
    "task.dispatch_voided",
    "worker.wait_pending",  # pre-A104 history (no longer written)
    "worker.wait_resolved",  # pre-A104 history (no longer written)
    "inbox.filter_armed",  # A104 D2 delivery filter (audit)
    "inbox.requester_unresolved",  # A104 R1: a dispatch whose requester was ambiguous (audit)
    "session.attached",
    "approval.requested",
    "approval.resolved",
    "review.requested",
    "review.accepted",
    "review.rework_requested",
    "review.waived",
    "artifact.published",
    "spec.authored",
    "spec.review_scored",
    "case.decomposed",
    "flow.blocked",
    "flow.unblocked",
    "flow.interrupted",
    "flow.superseded",
    "flow.closed",
)


# [M3.2] Manager review verdict → canonical review.* flow_event type. The three
# target types are ALREADY reserved in FLOW_EVENT_TYPES above (no new schema). This
# single map is the source of truth the orchestrator seam + control API route agree on.
REVIEW_VERDICT_EVENT_TYPES = {
    "accepted": "review.accepted",
    "rework_requested": "review.rework_requested",
    "waived": "review.waived",
}
# The set of review.* event types the close-gate scans for the LATEST verdict.
_REVIEW_EVENT_TYPES = frozenset(REVIEW_VERDICT_EVENT_TYPES.values())

# An 'unresolved' delegated assignment (alias ``a``) that no longer blocks a Case
# close: its worker is closed, so it cannot be resumed, and the Manager's latest
# verdict on it is a waiver. 'accepted' does not count: nothing was delivered.
_ABANDONED_ASSIGNMENT_SQL = (
    "a.state='unresolved' "
    "AND EXISTS (SELECT 1 FROM sessions s WHERE s.session_id=a.worker_session_id "
    "AND s.status IN ('closed','cancelled')) "
    "AND COALESCE((SELECT event_type FROM flow_events e WHERE e.flow_run_id=a.case_id "
    "AND e.entity_type='task' AND e.entity_id=a.assignment_id "
    "AND e.event_type IN ('review.accepted','review.waived','review.rework_requested') "
    "ORDER BY e.id DESC LIMIT 1),'')='review.waived'"
)


def _assignment_refusal(assignment_id: str, state: str, verdict: str) -> str:
    """Why an unfinished assignment blocks a close, and what the Manager can do."""
    if state != "unresolved":
        return f"assignment {assignment_id} {verdict}"
    return (
        f"assignment {assignment_id} is unresolved: resume_assignment while its worker is open; "
        "if nothing more will be delivered, release_worker it and record_review "
        f"task_id={assignment_id} verdict=waived"
    )


_TRUTHY_FLAG_VALUES = ("1", "true", "yes", "on")

# Write-transaction acquisition resilience. The worker daemon shares this SQLite
# file cross-process, so BEGIN IMMEDIATE can raise "database is locked" once the
# per-statement busy_timeout is exhausted. A dropped control-plane write shows up
# as lost/dishonest state (a result never recorded), so the transaction START is
# retried with bounded backoff before giving up. Only acquisition is retried —
# nothing has been written yet, so it is idempotent.
# [A82 Stage 4a] The managed open-row predicate, spelled EXACTLY like the
# `idx_mesh_turns_session_open` partial-index WHERE clause so SQLite can prove
# the index usable (partial-index use requires the index terms verbatim).
# The non-terminal mesh_task statuses = "work still in flight". Single source of
# truth so the managed-open predicate and the session-liveness read
# (``live_task_sessions``) can never drift apart.
_MANAGED_OPEN_STATUSES = ("queued", "pending", "claimed", "running", "recovery_required")
_MANAGED_OPEN_PREDICATE = (
    "queue_protocol = 1 "
    "AND status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required')"
)

_WRITE_BEGIN_MAX_ATTEMPTS = 4
_WRITE_BEGIN_BACKOFF_SEC = 0.1
_BUSY_TIMEOUT_MS = 15000

# Reaper reads (``MeshDB._stale_claim_page``). One pass examines at most
# ``_REAPER_SCAN_BATCH`` claims and loads at most one node report per claim, each
# no larger than ``_REAPER_LIVE_STATE_MAX_BYTES``.
_REAPER_SCAN_BATCH = 25
_REAPER_LIVE_STATE_MAX_BYTES = 256 * 1024
# Scan order. New claims are stamped with the current time, so they always sort
# last. Rows from the old writer that did not pad its timestamps would sort after
# every new claim; they go first instead.
_REAPER_CLAIM_ORDER = (
    "CASE WHEN t.claimed_at GLOB "
    "'[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]?[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*' "
    "THEN t.claimed_at ELSE '' END"
)
_REAPER_LAP_START = ("", "")

# A65 cost read-model. Usage sources that record ``input_token_semantics =
# 'includes_cache'`` — ``input_tokens`` ALREADY CONTAINS the cached-input portion
# (codex ``last_token_usage`` / codex ``turn.completed`` aggregates), so the cost
# read-model must subtract ``cache_read_tokens`` from ``input`` or it double-counts
# the cached tokens. Claude (``claude.result.usage``) is recorded exclusive-cache
# (input excludes the cache) and is left untouched. Proven against the live DB:
# every row from the inclusive sources satisfies input >= cache_read.
_INCLUSIVE_CACHE_SOURCES: tuple[str, ...] = (
    "codex.rollout.token_count.last_token_usage",
    "turn.completed.usage",
)

# SQL expression that yields the NON-double-counted uncached input for one
# llm_model_requests row (used by every cost aggregation).
_COST_INPUT_EXPR = (
    "CASE WHEN r.input_token_semantics = 'includes_cache'"
    " AND r.usage_source IN ('codex.rollout.token_count.last_token_usage',"
    " 'turn.completed.usage')"
    " THEN MAX(COALESCE(r.input_tokens, 0) - COALESCE(r.cache_read_tokens, 0), 0)"
    " ELSE COALESCE(r.input_tokens, 0) END"
)

# Cost-explorer GROUP BY targets. Values are evaluated against the cost query's
# aliases (s=session row, t=turn row, r=request row). ``model`` keeps the raw
# (possibly empty) model so the assembler can price and label honestly.
_COST_DIMENSIONS: dict[str, str] = {
    "project": "COALESCE(NULLIF(s.repo_path, ''), '<no repo path>')",
    "backend": "COALESCE(NULLIF(t.backend, ''), s.backend, 'unknown')",
    "model": "COALESCE(NULLIF(r.model, ''), '')",
    "role": "COALESCE(NULLIF(s.case_role, ''), 'standalone')",
    "case": "COALESCE(NULLIF(s.current_case_id, ''), 'standalone')",
    "session": "t.session_id",
}

# [A62] Each entry may declare ``value_type`` (``bool`` | ``int`` | ``float`` |
# ``str``); an entry without one is ``bool`` and keeps the original "1"/"0"
# semantics byte-identically. Values are stored as TEXT in ``runtime_flags.value``
# (no schema change) and validated against ``value_type`` on write.
# Null convention (R2): a ``"nullable": "1"`` numeric entry stores an EMPTY string
# for an explicit "unset" (JSON ``null`` on PUT); it renders as ``value: null``
# and, for the SDK governor knobs, means "no cap" — it WINS over env, unlike
# DELETE, which removes the row and falls back to env → default. A ``"positive":
# "1"`` numeric entry rejects values <= 0 on write, so null is the ONLY way to
# store "no cap" (a 0 must never silently mean "unlimited" on a money knob).
RUNTIME_FLAG_DEFINITIONS: dict[str, dict[str, str]] = {
    "CASE_RESPAWN_REQUIRES_APPROVAL": {
        "default": "1",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": "Gate M3.4 crash-respawn (a dead Manager session on a satisfied Case) behind an operator approval instead of auto-spawning. Quota-caused deaths wait for confirmed-restored telemetry before even requesting approval.",
    },
    "CASE_QUOTA_RESUME_AUTO": {
        "default": "0",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": "On quota restore, resume the paused Case immediately instead of asking the operator. Default OFF: the operator approves the resume via the session UI. When ON, the env knob CASE_QUOTA_RESUME_AUTO_MAX_USD (0 = no ceiling) still holds back any resume whose estimated cost exceeds it.",
    },
    "AGENT_CAPACITY_AUTO_APPROVE": {
        "default": "0",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": "Approve an agent's request for a new session without asking the operator, only for models in AGENT_CAPACITY_AUTO_MODELS and only while the last 24 hours of agent-requested spend is known and below AGENT_CAPACITY_AUTO_MAX_USD. Default OFF: every request waits for the operator.",
    },
    "OWNER_TOKEN_RETIRED": {
        "default": "0",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": "Accept the raw DASHBOARD_TOKEN only for signing a device in, and refuse it everywhere else. The gateway turns this on by itself after the token has not been used for 7 days. Clear it to accept the token again.",
    },
    "DELEGATED_ASSIGNMENTS_ENABLED": {
        "default": "1",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": "Admit new durable assignments. Turning this off lets existing assignments finish through the inbox.",
    },
    "CACHE_HEARTBEAT_ACTIVE": {
        "default": "0",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": "Send paid session-cache heartbeat turns for eligible observed controllers. Default OFF; switch ON to move from observe-only to acting.",
    },
    "CONTROL_API_DOCS": {
        "default": "0",
        "effect_scope": "startup",
        "registry_writable": "1",
        "description": "Expose FastAPI docs/openapi routes when the control API is built.",
    },
    "QUOTA_COORDINATOR_ENABLED": {
        "default": "0",
        "effect_scope": "startup",
        "registry_writable": "1",
        "description": "Observe-only quota coordinator construction at gateway startup.",
    },
    "QUOTA_PREWARM_ENABLED": {
        "default": "0",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": "Keep the Claude 5-hour window ticking: when telemetry shows NO open window, spend one minimal haiku turn to start one, then verify against the provider that a window actually opened. Runs around the clock on purpose — an already-running window is only worth anything before work starts. Warming runs where Claude executes: a claude-capable WORKER re-reads this registry row every cycle and starts/stops warming LIVE — flip it on/off with no restart. The ingest-only Docker controller has no local Claude and does not warm (a single-process local-execution gateway still warms in-process, at startup). The worker reads this row from the controller's registry over the task-server API (refreshed ~every 30 s), so the normal /api/flags or scripts/ops_flag.sh toggle reaches it. Bounded by QUOTA_PREWARM_MAX_PER_DAY / QUOTA_PREWARM_MIN_INTERVAL_SEC and a consecutive-failure circuit breaker.",
    },
    "CLAUDE_SKIP_PERMISSIONS": {
        "default": "0",
        "effect_scope": "startup",
        "registry_writable": "0",
        "description": "Permission bypass for the legacy Claude CLI command only. No effect under the SDK driver, which always bypasses permission prompts.",
    },
    "CONTROL_API_ENABLED": {
        "default": "1",
        "effect_scope": "bootstrap",
        "registry_writable": "0",
        "description": "Start the gateway Control API. Bootstrap/env-only because disabling it removes this API.",
    },
    "GUARDED_WRITE": {
        "default": "0",
        "effect_scope": "startup",
        "registry_writable": "0",
        "description": "System guarded-write mode from process environment.",
    },
    "MESH_ENABLED": {
        "default": "0",
        "effect_scope": "startup",
        "registry_writable": "0",
        "description": "Enable mesh routing through worker nodes.",
    },
    "MESH_EMBEDDED_SERVER": {
        "default": "0",
        "effect_scope": "startup",
        "registry_writable": "0",
        "description": "Run the mesh task server embedded in the gateway process.",
    },
    "MESH_SHADOW_WRITE": {
        "default": "1",
        "effect_scope": "bootstrap",
        "registry_writable": "0",
        "description": "Mirror sessions/tasks into the mesh DB; disabling can make the registry unavailable.",
    },
    "TELEMETRY_ENABLED": {
        "default": "1",
        "effect_scope": "startup",
        "registry_writable": "0",
        "description": "Enable durable LLM telemetry collection.",
    },
    "TELEMETRY_DETAILED_EVENTS": {
        "default": "1",
        "effect_scope": "startup",
        "registry_writable": "0",
        "description": "Enable detailed telemetry event capture.",
    },
    "WORKER_ACCEPT_UNPINNED": {
        "default": "1",
        "effect_scope": "worker_startup",
        "registry_writable": "0",
        "description": "Worker daemon accepts tasks not pinned to a specific node.",
    },
    "WORKER_CANARY": {
        "default": "0",
        "effect_scope": "worker_startup",
        "registry_writable": "0",
        "description": "Mark a worker process as canary in its advertised live state.",
    },
    "WORKER_REAP_STALE_SESSIONS": {
        "default": "1",
        "effect_scope": "worker_startup",
        "registry_writable": "0",
        "description": "Worker boot reaps stale backend child processes from a previous incarnation.",
    },
    "TOOL_PROFILES_DYNAMIC": {
        "default": "0",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": (
            "Resolve agent tool profiles from the controller-authoritative "
            "TOOL_PROFILES_OVERLAY instead of the static in-code map. OFF ⇒ the "
            "static map is used (byte-identical). ON ⇒ a valid overlay is applied, "
            "else fail-closed to the static map. Read at session boot; a new value "
            "reaches the next session with no worker restart."
        ),
    },
    "TOOL_PROFILES_OVERLAY": {
        "default": "",
        "value_type": "str",
        "effect_scope": "live",
        "registry_writable": "1",
        "description": (
            "JSON overlay of agent tool profiles honored only when "
            'TOOL_PROFILES_DYNAMIC is ON. Shape: {"profiles": {"<profile>": '
            '["mcp__srv__tool", ...]}, "role_profiles": {"<role>": '
            '"<profile>"}}. Validated on read; any malformation falls back to the '
            "static map (fail-closed, least-privilege)."
        ),
    },
    # [A62] SDK-driver governor ceilings (M3.3/A53). R1: read where the SDK driver
    # creates an SDK session process (``ClaudeSDKClientDriver._get_or_create``) — on the
    # worker via the A88 controller snapshot — so a write reaches the next session
    # process with no restart; a running process keeps the ceilings it booted with.
    "CLAUDE_SDK_MAX_TURNS": {
        "default": "",
        "value_type": "int",
        "nullable": "1",
        "positive": "1",
        "effect_scope": "session_boot",
        "registry_writable": "1",
        "description": "SDK-driver turn ceiling (max_turns) for new Claude SDK session processes. Registry → env CLAUDE_SDK_MAX_TURNS → no cap. Value must be > 0; null (empty row) = no cap, overriding env; DELETE falls back to env. Read when a session process is created (on the worker, from the controller snapshot, refreshed ~every 30 s); a live process keeps its booted ceiling.",
    },
    "CLAUDE_SDK_MAX_BUDGET_USD": {
        "default": "",
        "value_type": "float",
        "nullable": "1",
        "positive": "1",
        "effect_scope": "session_boot",
        "registry_writable": "1",
        "description": "SDK-driver USD budget ceiling (max_budget_usd) for new Claude SDK session processes. Registry → env CLAUDE_SDK_MAX_BUDGET_USD → no cap. Value must be > 0; null (empty row) = no cap, overriding env; DELETE falls back to env. Read when a session process is created (on the worker, from the controller snapshot, refreshed ~every 30 s); a live process keeps its booted ceiling.",
    },
}

RUNTIME_FLAG_VALUE_TYPES = ("bool", "int", "float", "str")
# Upper bound for a stored ``str`` value; the worker snapshot client
# (src/worker/controller_state_client.py) accepts rows up to the same size.
RUNTIME_FLAG_MAX_VALUE_CHARS = 32_768


def _truthy_flag(value: str | None) -> bool:
    return str(value or "").strip().lower() in _TRUTHY_FLAG_VALUES


def runtime_flag_value_type(flag_name: str) -> str:
    """[A62] The declared ``value_type`` of a known flag (absent ⇒ ``bool``)."""
    definition = RUNTIME_FLAG_DEFINITIONS.get(flag_name)
    if definition is None:
        raise ValueError(f"unknown runtime flag: {flag_name}")
    return definition.get("value_type", "bool")


def _parse_runtime_flag_raw(value_type: str, raw: str) -> Any:
    """Typed value of a stored/env raw string. Raises ValueError when ``raw`` is
    not a valid ``value_type``; an empty numeric raw is ``None`` (unset)."""
    if value_type == "bool":
        return _truthy_flag(raw)
    if value_type == "str":
        return raw
    text = raw.strip()
    if text == "":
        return None
    if value_type == "int":
        return int(text)
    return float(text)


def coerce_runtime_flag_value(flag_name: str, value: Any) -> str:
    """[A62] Validate ``value`` against the flag's ``value_type`` and return the
    TEXT stored in ``runtime_flags.value``. Raises ValueError on a mismatch.

    ``bool`` keeps the original API contract exactly (Pydantic lax ``bool``:
    true/false, 0/1, "true"/"yes"/"on"/…) and stores "1"/"0". Numeric types are
    strict — a string or a bool is rejected, never coerced."""
    import math

    value_type = runtime_flag_value_type(flag_name)
    nullable = _truthy_flag(RUNTIME_FLAG_DEFINITIONS[flag_name].get("nullable"))
    if value is None:
        if nullable:
            return ""
        raise ValueError(f"{flag_name} is not nullable; expected a {value_type} value")
    if value_type == "bool":
        from pydantic import TypeAdapter, ValidationError

        try:
            return "1" if TypeAdapter(bool).validate_python(value) else "0"
        except ValidationError:
            raise ValueError(f"{flag_name} expects a bool value, got {value!r}") from None
    positive = _truthy_flag(RUNTIME_FLAG_DEFINITIONS[flag_name].get("positive"))
    if value_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{flag_name} expects an int value, got {type(value).__name__}")
        if positive and value <= 0:
            raise ValueError(f"{flag_name} must be > 0; use null for no cap")
        return str(value)
    if value_type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{flag_name} expects a float value, got {type(value).__name__}")
        if not math.isfinite(float(value)):
            raise ValueError(f"{flag_name} expects a finite float value")
        if positive and value <= 0:
            raise ValueError(f"{flag_name} must be > 0; use null for no cap")
        return repr(float(value))
    if not isinstance(value, str):
        raise ValueError(f"{flag_name} expects a str value, got {type(value).__name__}")
    if len(value) > RUNTIME_FLAG_MAX_VALUE_CHARS:
        raise ValueError(f"{flag_name} value exceeds {RUNTIME_FLAG_MAX_VALUE_CHARS} characters")
    return value


def runtime_flag_registry_writable(flag_name: str) -> bool:
    definition = RUNTIME_FLAG_DEFINITIONS.get(flag_name)
    return bool(definition) and _truthy_flag(definition.get("registry_writable"))


def _runtime_flag_row(flag_name: str, db: Any | None = None) -> dict[str, Any] | None:
    if not runtime_flag_registry_writable(flag_name):
        return None
    try:
        if db is None:
            # [A88] A non-controller process resolves rows from the controller.
            from src.control import controller_state

            remote = controller_state.active()
            if remote is not None:
                return remote.runtime_flag_row(flag_name)
        flag_db = db if db is not None else get_db()
        if flag_db is None:
            return None
        return flag_db.get_runtime_flag(flag_name)
    except Exception as e:
        logger.warning("event=runtime_flag_read_failed flag=%s err=%s", flag_name, e)
        return None


def runtime_flag_enabled(flag_name: str) -> bool:
    """Return a registry-over-env boolean for a known runtime flag.

    DB rows are operator/agent overrides and win immediately at call sites that
    consult this function per request/tick. Missing rows fall back to the current
    process environment, preserving existing defaults and `.env` deployments.
    """
    definition = RUNTIME_FLAG_DEFINITIONS.get(flag_name)
    if definition is None:
        raise ValueError(f"unknown runtime flag: {flag_name}")
    row = _runtime_flag_row(flag_name) if runtime_flag_registry_writable(flag_name) else None
    if row is not None:
        return _truthy_flag(str(row.get("value") or ""))
    return _truthy_flag(os.environ.get(flag_name, definition["default"]))


def runtime_flag_value(flag_name: str) -> str | None:
    """The effective RAW string value of a known runtime flag (registry → env →
    default), routed through the same worker-safe seam as ``runtime_flag_enabled``.

    For non-boolean config carried on the registry (e.g. a JSON overlay). Returns
    the registry override when present, else the process env, else the definition
    default; ``None`` only for an unknown flag's absent env with no default. On a
    non-controller process the registry row comes from the A88 controller snapshot
    (memory-only, no I/O on the hot path)."""
    definition = RUNTIME_FLAG_DEFINITIONS.get(flag_name)
    if definition is None:
        raise ValueError(f"unknown runtime flag: {flag_name}")
    row = _runtime_flag_row(flag_name) if runtime_flag_registry_writable(flag_name) else None
    if row is not None and row.get("value") is not None:
        return str(row.get("value"))
    env_raw = os.environ.get(flag_name)
    if env_raw is not None:
        return env_raw
    return definition.get("default")


def render_runtime_flag(flag_name: str, db: Any | None = None) -> dict[str, Any]:
    definition = RUNTIME_FLAG_DEFINITIONS[flag_name]
    writable = runtime_flag_registry_writable(flag_name)
    row = _runtime_flag_row(flag_name, db=db) if writable else None
    env_raw = os.environ.get(flag_name)
    if row is not None:
        source = "registry"
        raw_value = str(row.get("value") or "")
    elif env_raw is not None:
        source = "env"
        raw_value = env_raw
    else:
        source = "default"
        raw_value = definition["default"]
    value_type = runtime_flag_value_type(flag_name)
    if value_type == "bool":
        value: Any = _truthy_flag(raw_value)
        raw_value = "1" if value else "0"
    else:
        try:
            value = _parse_runtime_flag_raw(value_type, raw_value)
        except ValueError:
            value = None  # unparseable env value — the consumer ignores it too
    return {
        "flag_name": flag_name,
        "value": value,
        "raw_value": raw_value,
        "value_type": value_type,
        "source": source,
        "effect_scope": definition["effect_scope"],
        "registry_writable": writable,
        "description": definition["description"],
        "registry": row,
        "env_value": env_raw,
    }


_SDK_GOVERNOR_FLAGS = (
    ("CLAUDE_SDK_MAX_TURNS", "sdk_max_turns"),
    ("CLAUDE_SDK_MAX_BUDGET_USD", "sdk_max_budget_usd"),
)


def sdk_governor_ceilings() -> dict[str, Any]:
    """[A62] Effective SDK-driver governor ceilings: registry → env → no cap.

    The env/default layer is the existing ``config.claude`` parse (A53), so with
    no registry row the result is byte-identical to the pre-A62 config read. A
    registry row wins: empty (null) ⇒ ``None`` (no cap). Writes reject <= 0 and
    non-finite values, so a non-positive, non-finite or unparseable row (only
    reachable by a direct DB write) is ignored with a warning and env applies —
    never read as "unlimited". Rows
    resolve through ``_runtime_flag_row`` — the local DB on a controller, the A88
    controller snapshot on a worker (memory-only); a worker without a snapshot
    (old controller, unreachable) falls back to env.
    Never raises: a glitch here must not block a session boot."""
    import math

    out: dict[str, Any] = {attr: None for _flag, attr in _SDK_GOVERNOR_FLAGS}
    try:
        from config import config as _cfg

        for _flag, attr in _SDK_GOVERNOR_FLAGS:
            out[attr] = getattr(_cfg.claude, attr, None)
    except Exception:
        pass
    for flag, attr in _SDK_GOVERNOR_FLAGS:
        row = _runtime_flag_row(flag)
        if row is None:
            continue
        try:
            parsed = _parse_runtime_flag_raw(
                runtime_flag_value_type(flag), str(row.get("value") or "")
            )
            valid = parsed is None or (math.isfinite(parsed) and parsed > 0)
        except ValueError:
            valid = False
        if not valid:
            logger.warning("event=sdk_governor_registry_value_invalid flag=%s", flag)
            continue
        out[attr] = parsed
    return out


def case_respawn_requires_approval() -> bool:
    """[Case-respawn approval gate] Whether M3.4 crash-respawn requires an
    operator-resolved approval before spawning a fresh Manager session.

    Canonical read of ``CASE_RESPAWN_REQUIRES_APPROVAL`` (truthy: 1/true/yes/on);
    default ON (unlike most flags here — silent/inconsistent auto-respawn was the
    reported problem this gate exists to fix). When OFF, the dead-session branch
    of the Wake-Dispatcher tick spawns immediately, byte-identical to pre-gate
    M3.4 Job 3 behavior.
    """
    return runtime_flag_enabled("CASE_RESPAWN_REQUIRES_APPROVAL")


def case_quota_resume_auto() -> bool:
    """[quota-resume] Whether a restored quota resumes the paused Case WITHOUT an
    operator approval.

    Canonical read of ``CASE_QUOTA_RESUME_AUTO``; default OFF — the operator
    approves via the session UI. Set to ON (via ``/api/flags``) to skip the ask.
    """
    return runtime_flag_enabled("CASE_QUOTA_RESUME_AUTO")


def case_quota_resume_auto_max_usd() -> float:
    """[quota-resume] Ceiling (USD) under which an auto-resume may fire without
    asking. ``0`` (the default) means "no ceiling" — every restore auto-resumes
    when ``CASE_QUOTA_RESUME_AUTO`` is ON.

    An env knob rather than a registry flag because the registry is boolean-only
    (numeric knobs are A62's scope); a malformed value degrades to 0.0 rather
    than raising into a tick.
    """
    try:
        return max(0.0, float(os.environ.get("CASE_QUOTA_RESUME_AUTO_MAX_USD", "0") or 0))
    except (TypeError, ValueError):
        return 0.0


def cache_heartbeat_active_enabled() -> bool:
    """Whether due eligible heartbeat controllers may send paid keepalive turns."""
    return runtime_flag_enabled("CACHE_HEARTBEAT_ACTIVE")


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default)) or default))
    except (TypeError, ValueError):
        return max(minimum, int(default))


def _parse_datetime_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def cache_heartbeat_ttl_sec() -> int:
    return _env_int("CACHE_HEARTBEAT_TTL_SEC", 3600, 60)


def cache_heartbeat_interval_sec() -> int:
    ttl = cache_heartbeat_ttl_sec()
    configured = _env_int("CACHE_HEARTBEAT_INTERVAL_SEC", 2700, 60)
    return min(configured, max(60, int(ttl * 0.75)))


def cache_heartbeat_max_beats_default() -> int:
    """Beat budget for ONE backend turn-timeout window.

    Semantically anchored to the guaranteed wake: the worker/turn timeout
    (``SDK_TURN_TIMEOUT_SEC``, default 36000s = 10h) is the moment the Manager
    is woken regardless, so the cache must stay warm right up to it — and never
    past it. The budget is therefore ``ceil(timeout / interval)`` (≈14 at the
    defaults), floored at 6 so a misconfigured tiny timeout can't drop below the
    historical budget. An explicit ``CACHE_HEARTBEAT_MAX_BEATS_DEFAULT`` still
    wins for operators who want a flat number.
    """
    explicit = os.environ.get("CACHE_HEARTBEAT_MAX_BEATS_DEFAULT")
    if explicit:
        try:
            return max(1, int(explicit))
        except (TypeError, ValueError):
            pass
    interval = cache_heartbeat_interval_sec()
    timeout = _env_int("SDK_TURN_TIMEOUT_SEC", 36000, 60)
    derived = -(-timeout // max(1, interval))  # ceil(timeout / interval)
    return max(6, derived)


def cache_heartbeat_hard_max_beats() -> int:
    return _env_int("CACHE_HEARTBEAT_MAX_BEATS_HARD", 15, 1)


def cache_heartbeat_awareness_beat() -> int:
    """Which beat (since the controller was armed) is the early awareness
    checkpoint. Default 6 ≈ 4.5h of unbroken silence at the 45-min interval."""
    return _env_int("CACHE_HEARTBEAT_AWARENESS_BEAT", 6, 1)


def cache_heartbeat_min_cache_tokens() -> int:
    return _env_int("CACHE_HEARTBEAT_MIN_CACHE_TOKENS", 100_000, 0)


# [A56/M4] R1 — the scored spec-review rubric. Six dimensions, each scored 0–2 by a
# SEPARATE plan-reviewer seat (never the authoring Manager grading its own spec). A
# spec PASSES (⇒ decomposition is allowed) only when BOTH hold:
#   * the total score meets SPEC_REVIEW_PASS_THRESHOLD (≥8/12), AND
#   * neither of the two CRITICAL dimensions scored a hard zero (a spec with an
#     unclear objective or one that cannot be decomposed is unusable regardless of a
#     high total — a critical-zero BLOCKS even above threshold).
# These are tunable config constants, not magic numbers scattered at call sites.
SPEC_REVIEW_DIMENSIONS: tuple = (
    "objective_clarity",
    "scope_boundaries",
    "decomposability",
    "acceptance_testability",
    "dependency_correctness",
    "risks_and_assumptions",
)
SPEC_REVIEW_MAX_PER_DIM = 2
SPEC_REVIEW_MAX_SCORE = SPEC_REVIEW_MAX_PER_DIM * len(SPEC_REVIEW_DIMENSIONS)  # 12
SPEC_REVIEW_PASS_THRESHOLD = 8
# A hard zero on either of these BLOCKS decomposition even if the total clears the
# threshold — they are load-bearing for a decomposable, actionable spec.
SPEC_REVIEW_CRITICAL_DIMENSIONS: tuple = ("objective_clarity", "decomposability")


def _score_spec_review(scores: dict[str, Any]) -> dict[str, Any]:
    """[A56/M4] Grade a spec-review score-card against R1. Pure/no I/O.

    ``scores`` maps each of ``SPEC_REVIEW_DIMENSIONS`` to an int in
    [0, SPEC_REVIEW_MAX_PER_DIM]. Returns a structured verdict:
    ``{"total", "max", "threshold", "passed", "verdict", "critical_zero": [...],
    "missing": [...], "out_of_range": [...]}``. ``passed`` is True iff the total
    meets the threshold AND no critical dimension scored zero. A malformed
    score-card (missing/out-of-range dims) never passes and is reported explicitly.
    """
    missing: list[str] = []
    out_of_range: list[str] = []
    total = 0
    critical_zero: list[str] = []
    for dim in SPEC_REVIEW_DIMENSIONS:
        raw = scores.get(dim)
        if raw is None:
            missing.append(dim)
            continue
        try:
            val = int(raw)
        except (TypeError, ValueError):
            out_of_range.append(dim)
            continue
        if val < 0 or val > SPEC_REVIEW_MAX_PER_DIM:
            out_of_range.append(dim)
            continue
        total += val
        if val == 0 and dim in SPEC_REVIEW_CRITICAL_DIMENSIONS:
            critical_zero.append(dim)
    well_formed = not missing and not out_of_range
    passed = bool(well_formed and total >= SPEC_REVIEW_PASS_THRESHOLD and not critical_zero)
    return {
        "total": total,
        "max": SPEC_REVIEW_MAX_SCORE,
        "threshold": SPEC_REVIEW_PASS_THRESHOLD,
        "passed": passed,
        "verdict": "accepted" if passed else "rework_requested",
        "critical_zero": critical_zero,
        "missing": missing,
        "out_of_range": out_of_range,
    }


def _topological_order(
    keys: list[str],
    deps: dict[str, list[str]],
) -> list[str] | None:
    """[A56/M4] Kahn's topological sort of a task-DAG. Pure/no I/O.

    ``deps[key]`` are the task_keys ``key`` DEPENDS ON (its prerequisites, which
    must run first). Returns one valid schedule (prerequisites before dependents),
    or ``None`` if the graph contains a cycle (⇒ unschedulable). Deterministic:
    ties are broken by the original ``keys`` order so two runs agree.
    """
    indegree: dict[str, int] = {k: 0 for k in keys}
    dependents: dict[str, list[str]] = {k: [] for k in keys}
    for k in keys:
        for prereq in deps.get(k, []):
            indegree[k] += 1
            dependents[prereq].append(k)
    ready = [k for k in keys if indegree[k] == 0]
    order: list[str] = []
    while ready:
        node = ready.pop(0)
        order.append(node)
        for child in dependents[node]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    return order if len(order) == len(keys) else None


# [M3.4] The reserved ``machine_id`` sentinel that keeps a continuation row
# STRUCTURALLY invisible to every worker/embedded claim scan. The worker scan
# filters ``WHERE status='pending' AND (machine_id IS NULL OR machine_id = ?)``;
# this sentinel is neither NULL nor any real ``node_id``, so no worker can ever
# claim it. ``action`` is the Wake-Dispatcher's discriminator for the row.
CONTINUATION_MACHINE_SENTINEL = "__manager_continuation__"
CONTINUATION_ACTION = "manager_continuation"
# [A55 / M3.4 Job 3] The crash-respawn single-flight action. A respawn row rides
# the SAME reserved ``CONTINUATION_MACHINE_SENTINEL`` (so it stays invisible to
# every worker/embedded claim scan) and the SAME ``claim_task``/reaper mechanism
# as the continuation lease — NO second lock model. Only the ``action`` and the
# id namespace differ so a respawn token never collides with a ``cont:`` wake row.
RESPAWN_ACTION = "manager_respawn"
# [quota-resume] The quota-restore resume single-flight action. Same reserved
# sentinel + same ``claim_task`` lease as the two above (no third lock model);
# only the action and id namespace differ. The lease is what makes the AUTOMATIC
# resume and the operator's manual "Resume now" button structurally unable to
# start two Managers on one Case — they both claim this one row.
QUOTA_RESUME_ACTION = "manager_quota_resume"
# [transient-resume] The transient-5xx self-heal retry single-flight action. Same
# reserved sentinel + same ``claim_task`` lease as the three above (no new lock
# model); only the action and id namespace differ. The lease keeps two overlapping
# Wake-Dispatcher passes from delivering the same retry turn twice.
TRANSIENT_RESUME_ACTION = "manager_transient_resume"

# A completed provider-refused Manager turn frees its slot before the gateway
# records the Case pause. Both head selection and the activation transaction
# use this predicate, so that gap cannot launch B. Once recorded, the indexed
# latest pause event keeps B held; only R linked to that exact pause can pass.
# The correlated lookups are bounded by the waiting subset and the
# (flow_run_id, id) event index; no Case event log is materialized per tick.
# [A82 Stage 8a] The activation drain predicate's read: one protocol-0
# session EXECUTION row of a session still claimed/running. Its terms match the
# partial index ``idx_mesh_tasks_legacy_exec_live`` (migration 43) exactly, so
# it is index-served; INDEXED BY makes a lost index a loud error, not a scan.
_LEGACY_EXEC_LIVE_SQL = (
    "SELECT id FROM mesh_tasks INDEXED BY idx_mesh_tasks_legacy_exec_live "
    "WHERE session_id = ? AND queue_protocol = 0 AND status IN ('claimed', 'running') "
    "AND action IN ('create_session', 'resume_session', 'compact_session') LIMIT 1"
)

# [review F3] A draining head re-checks at most every 15 s, so it starts
# within ~15 s of the legacy row finishing (not after the generic 300 s cap).
_LEGACY_DRAIN_BACKOFF_CAP_SEC = 15.0

# [A101] The three hold predicates of the managed retry gate, factored out as
# reusable ``EXISTS (...)`` fragments so a read-only projection
# (``session_block_state``) can report WHICH one holds a queued turn using the
# EXACT same SQL the scheduler evaluates — single source of truth, no drift.
# ``_MANAGED_RETRY_GATE_SQL`` below is recomposed from them and is semantically
# identical to the prior inline gate (behaviour proven by the turn-queue gate
# tests). The fragments reference the caller's ``t`` (mesh_tasks) / ``s``
# (sessions) aliases, exactly as before.
_RETRY_PAUSE_PENDING_SQL = """EXISTS (
        SELECT 1 FROM mesh_tasks pm INDEXED BY idx_mesh_tasks_retry_pause
        WHERE pm.retry_pause_state = 'pending' AND pm.session_id = t.session_id
    )"""

_QUOTA_PAUSE_ACTIVE_SQL = """EXISTS (
        SELECT 1 FROM flow_events pe
        WHERE t.session_id = (
            SELECT entity_id FROM flow_links
            WHERE flow_run_id = COALESCE(t.flow_run_id, s.current_case_id)
              AND entity_type = 'session' AND role = 'manager'
            ORDER BY id DESC LIMIT 1
        ) AND pe.id = (
            SELECT id FROM flow_events
            WHERE flow_run_id = COALESCE(t.flow_run_id, s.current_case_id)
              AND event_type IN ('flow.quota_paused', 'flow.quota_resumed',
                                 'flow.quota_pause_declined', 'case.manager_respawned')
            ORDER BY id DESC LIMIT 1
        )
          AND pe.event_type = 'flow.quota_paused'
          AND NOT (t.turn_kind = 'retry' AND EXISTS (
              SELECT 1 FROM mesh_tasks tok
              WHERE tok.producer_turn_id = t.id AND tok.status = 'claimed'
                AND tok.action = 'manager_quota_resume'
                AND json_valid(tok.payload)
                AND json_extract(tok.payload, '$.pause_event_id') = pe.id
                AND json_valid(pe.payload_json)
                AND t.parent_task_id = json_extract(pe.payload_json, '$.paused_task_id')
          ))
    )"""

_TRANSIENT_PAUSE_ACTIVE_SQL = """EXISTS (
        SELECT 1 FROM flow_events pe
        WHERE t.session_id = (
            SELECT entity_id FROM flow_links
            WHERE flow_run_id = COALESCE(t.flow_run_id, s.current_case_id)
              AND entity_type = 'session' AND role = 'manager'
            ORDER BY id DESC LIMIT 1
        ) AND pe.id = (
            SELECT id FROM flow_events
            WHERE flow_run_id = COALESCE(t.flow_run_id, s.current_case_id)
              AND event_type IN ('flow.transient_paused', 'flow.transient_resumed',
                                 'flow.transient_pause_exhausted', 'case.manager_respawned')
            ORDER BY id DESC LIMIT 1
        )
          AND pe.event_type = 'flow.transient_paused'
          AND NOT (t.turn_kind = 'retry' AND EXISTS (
              SELECT 1 FROM mesh_tasks tok
              WHERE tok.producer_turn_id = t.id AND tok.status = 'claimed'
                AND tok.action = 'manager_transient_resume'
                AND json_valid(tok.payload)
                AND json_extract(tok.payload, '$.pause_event_id') = pe.id
                AND json_valid(pe.payload_json)
                AND t.parent_task_id = json_extract(pe.payload_json, '$.paused_task_id')
          ))
    )"""

_MANAGED_RETRY_GATE_SQL = f"""
    NOT {_RETRY_PAUSE_PENDING_SQL}
    AND NOT {_QUOTA_PAUSE_ACTIVE_SQL}
    AND NOT {_TRANSIENT_PAUSE_ACTIVE_SQL}
"""

# The uploads a turn carries, as stored in its payload (``staged_file_refs`` reads it).
_STAGED_FILES_SQL = """
    CASE WHEN json_valid(t.payload) THEN COALESCE(
        json_extract(t.payload, '$.metadata.staged_files'),
        json_extract(t.payload, '$.metadata.staged_file')
    ) END
"""

# A queued human instruction remains visible on its original Manager session
# when a Case is rebound (quota fresh-manager / crash respawn). It must never
# execute as stale Case work on the former Manager. Worker sessions have no
# manager-role link and are unaffected.
_MANAGED_CASE_BINDING_GATE_SQL = """
    NOT EXISTS (
        SELECT 1 FROM flow_links old
        WHERE old.flow_run_id = t.flow_run_id AND old.entity_type = 'session'
          AND old.role = 'manager' AND old.entity_id = t.session_id
          AND EXISTS (
              SELECT 1 FROM flow_links newer
              WHERE newer.flow_run_id = old.flow_run_id
                AND newer.entity_type = 'session' AND newer.role = 'manager'
                AND newer.id > old.id
          )
    )
"""
# Head selection exempts AUTOMATION rows from the binding gate so the
# scheduler's prepare step can see a stale-Case wake and WITHDRAW it with a
# reason (design §3.10, 4c Q08) instead of leaving it queued forever on the
# former Manager. Activation keeps the full gate for every row (defense in
# depth: automation that prepare did not withdraw still never starts there).
_MANAGED_AUTOMATION_ROW_SQL = (
    "(t.turn_source = 'system' AND t.idempotency_scope LIKE 'automation:%')"
)
# [session-cache-heartbeat] The heartbeat single-flight action. It uses a
# distinct sentinel so worker scans never claim heartbeat lease rows as normal
# work; the gateway claims the row before sending a paid heartbeat turn.
CACHE_HEARTBEAT_MACHINE_SENTINEL = "__cache_heartbeat__"
CACHE_HEARTBEAT_ACTION = "cache_heartbeat"
# [A82 Stage 4d] Producer-token rows that may be linked to a managed turn in the
# admission txn, and the sentinel owner the link stamps (claimed_at NULL ⇒ the
# legacy lease reaper never re-offers a linked token).
PRODUCER_TOKEN_SENTINELS = {
    "manager_continuation": "__manager_continuation__",
    "cache_heartbeat": "__cache_heartbeat__",
    # [A82 Stage 4e] producer 5 (quota / transient retry) and producer 7
    # (Manager respawn): their existing single-flight rows become the durable
    # trigger tokens of the managed turn they admit (same sentinel owner).
    "manager_quota_resume": "__manager_continuation__",
    "manager_transient_resume": "__manager_continuation__",
    "manager_respawn": "__manager_continuation__",
}
# [A82 Stage 4e] Retry-trigger token actions (producer 5) and the error classes
# whose FAILED managed Case turn is marked for durable pause recording (the
# union of the orchestrator's QUOTA_PAUSE_ERROR_CLASSES and
# TRANSIENT_PAUSE_ERROR_CLASSES — pinned equal by a test).
RETRY_TOKEN_ACTIONS = ("manager_quota_resume", "manager_transient_resume")
RETRY_PAUSE_ERROR_CLASSES = ("usage_limit", "rate_limit", "upstream_error")
# [A82 Stage 4e] Case pause families (append-only flow events): the event that
# closes a pause and the event types that decide which pause is current (the
# same sets `case_quota_pause` / `transient_pause` read).
RETRY_PAUSE_EVENTS = {
    "quota": (
        "flow.quota_resumed",
        (
            "flow.quota_paused",
            "flow.quota_resumed",
            "flow.quota_pause_declined",
            "case.manager_respawned",
        ),
    ),
    "transient": (
        "flow.transient_resumed",
        (
            "flow.transient_paused",
            "flow.transient_resumed",
            "flow.transient_pause_exhausted",
            "case.manager_respawned",
        ),
    ),
}
# [#177] Every ``machine_id`` value that is a reserved internal sentinel rather
# than a real ``node_id``. A pending row pinned to one of these is NOT orphaned
# merely because no node by that name exists — it is a gateway-claimed
# single-flight lease. The pending reaper therefore never flags a sentinel row
# under the node-liveness reasons; only the absolute age ceiling (and an explicit
# close_case cancellation) may retire one.
_RESERVED_MACHINE_SENTINELS = frozenset(
    {CONTINUATION_MACHINE_SENTINEL, CACHE_HEARTBEAT_MACHINE_SENTINEL}
)
# [#177] Pending-task reaper defaults (also the fallbacks used by ``stats()`` for
# the ``tasks_stale_pending`` figure). Overridable per-deploy via MeshConfig env
# (MESH_PENDING_REAPER_GRACE_SEC / MESH_PENDING_MAX_AGE_SEC).
_DEFAULT_PENDING_GRACE_SEC = 1800  # unknown/offline pinned node must persist this long
_DEFAULT_PENDING_MAX_AGE_SEC = 604800  # 7d absolute ceiling for ANY pending row
# Out-of-slot CONTROL/teardown actions (worker/agent.py handles these outside the
# turn slot). They are dispatched *precisely because* a session is being stopped or
# torn down, so their target session is legitimately ``cancelled``/``closed`` the
# instant they are enqueued. They MUST be exempt from the no-grace ``session_closed``
# reaper reason — otherwise the janitor reaps the operator's own interrupt (pinned to
# an online carrier) in the ~1s before that carrier's poll can claim it, and Stop
# silently never lands. Node-offline / age_exceeded still apply (a genuinely orphaned
# control row pinned to a dead node is still reaped), so this is not a leak.
_CONTROL_TEARDOWN_ACTIONS = frozenset(
    {"close_session", "cancel_codex", "cancel_turn", "cancel_managed"}
)
# Default round cap when a Case's completion_criteria does not carry an explicit
# ``round_cap`` — a backstop against a runaway continuation loop, not a tuning knob.
DEFAULT_CONTINUATION_ROUND_CAP = 50


def continuation_task_id(case_id: str, generation: int) -> str:
    """[M3.4] Deterministic id for a Case's generation-N continuation row.

    Deterministic ⇒ two racing Wake-Dispatcher ticks that both see the SAME
    satisfaction compute the SAME id, so the ``UNIQUE constraint`` on
    ``mesh_tasks.id`` collapses them to one row and the atomic ``claim_task``
    elects a single winner. The generation is parsed back off the id suffix.
    """
    return f"cont:{case_id}:{int(generation)}"


def respawn_task_id(case_id: str, generation: int) -> str:
    """[A55 / M3.4 Job 3] Deterministic id for a Case's generation-N crash-respawn
    single-flight token.

    Deterministic ⇒ two racing Wake-Dispatcher ticks that both find the SAME
    dead-session Case at the SAME satisfaction generation compute the SAME id, so
    the ``UNIQUE constraint`` on ``mesh_tasks.id`` collapses them to one row and
    the atomic ``claim_task`` elects a single respawn winner. Distinct namespace
    from :func:`continuation_task_id` so a respawn token never collides with the
    ``cont:`` wake-delivery row for the same (case, generation).
    """
    return f"respawn:{case_id}:{int(generation)}"


def producer_turn_id(
    trigger_key: str,
    session_id: str,
    attempt: int = 1,
    *,
    prefix: str = "cturn",
) -> str:
    """[A82 Stage 4c] Deterministic managed-turn id for a producer trigger.

    ``trigger_key`` is the producer's durable trigger identity (a Case
    continuation token id ``cont:{case}:{generation}``), ``session_id`` the
    recipient and ``attempt`` the token's durable attempt counter (bumped only
    when a linked turn ended WITHOUT consuming the trigger — withdrawn or
    cancelled). A crash retry after the token claim therefore rediscovers the
    SAME id instead of minting a random one (design §7). Pure.

    [A82 Stage 4d] ``prefix`` names the producer family (``jturn`` watched-job
    notification, ``hturn`` cache heartbeat); the digest is the same function."""
    digest = hashlib.sha256(f"{session_id}\0{trigger_key}\0{int(attempt)}".encode()).hexdigest()[
        :24
    ]
    return f"{prefix}_{digest}"


# [A82 Stage 4e review F4] Protocol-0 actions that EXECUTE a turn in a session
# (worker `_execute_task`). Refused at insert / claim for an ENROLLED session
# (design §3 item 2); control rows (close_session, cancel_turn, ...) are not.
LEGACY_EXECUTION_ACTIONS = ("create_session", "resume_session", "compact_session")


def quota_resume_task_id(case_id: str, paused_task_id: str) -> str:
    """[quota-resume] Deterministic single-flight token for resuming ONE quota
    pause of a Case.

    Keyed on the PAUSED TASK, not on a generation: a quota pause is not a
    continuation round (no wait-group satisfaction happened), and the round
    generation does not advance while the Case sits paused — keying on it would
    let the same pause be resumed again and again. One pause ⇒ one resume, for
    every entry point (auto-restore, approval, operator button), because all of
    them claim this row.
    """
    return f"qresume:{case_id}:{paused_task_id}"


def transient_resume_task_id(case_id: str, paused_task_id: str, attempt: int) -> str:
    """[transient-resume] Deterministic single-flight token for auto-retrying ONE
    transient-5xx pause of a Case.

    Keyed on the paused task AND the attempt number: unlike a quota pause (one
    pause ⇒ one resume), a transient pause can legitimately retry several times in
    a row (each failed retry opens a fresh pause at the next attempt), so the
    token must be distinct per attempt or the second retry would collide with the
    first's completed row and never claim. Two overlapping ticks at the SAME
    attempt compute the SAME id ⇒ the UNIQUE constraint + atomic claim elect one
    winner.
    """
    return f"tresume:{case_id}:{paused_task_id}:{int(attempt)}"


def cache_heartbeat_task_id(session_id: str, slot_epoch: int) -> str:
    """Deterministic lease id for one session-cache heartbeat due slot."""
    return f"cachehb:{session_id}:{int(slot_epoch)}"


def control_api_docs_enabled() -> bool:
    """Registry-over-env read of ``CONTROL_API_DOCS`` at API construction time."""
    return runtime_flag_enabled("CONTROL_API_DOCS")


# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

_DDL = """
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL
);

-- Gateway sessions — mirrors state/sessions/*.json
-- Kept in sync by SessionStore via shadow-write.
-- DO NOT add columns that are not also in the Session dataclass unless they
-- are mesh-layer concerns (e.g. node routing).
CREATE TABLE IF NOT EXISTS sessions (
    session_id          TEXT PRIMARY KEY,
    backend             TEXT NOT NULL,
    repo_path           TEXT NOT NULL,
    status              TEXT NOT NULL,       -- idle|busy|awaiting_input|error|cancelled|closed
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    machine_id          TEXT NOT NULL DEFAULT '',
    backend_session_id  TEXT NOT NULL DEFAULT '',
    -- NOTE: `model` column is added by migration 11 (not here) so fresh and
    -- existing DBs converge through the same ALTER. See _get_migrations().
    last_task_id        TEXT NOT NULL DEFAULT '',
    last_artifact_path  TEXT NOT NULL DEFAULT '',
    last_summary        TEXT NOT NULL DEFAULT '',
    last_user_message   TEXT NOT NULL DEFAULT '',
    last_result_summary TEXT NOT NULL DEFAULT '',
    last_files_modified TEXT NOT NULL DEFAULT '[]',  -- JSON array
    telegram_chat_id    INTEGER,
    telegram_thread_id  INTEGER,
    owner_user_id       INTEGER,
    task_history        TEXT NOT NULL DEFAULT '[]'   -- JSON array of task history dicts
    -- NOTE: `model` (migration 11) and `origin` (migration 12, {"channel","kind"}
    -- JSON) are added by ALTER, not here, so fresh and existing DBs converge
    -- through the same migration path. See _get_migrations().
);

-- Mesh task queue — one row per task dispatch turn.
-- status lifecycle: pending → claimed → completed | failed | failed_node_offline
-- The `payload` column holds the full dispatch context as JSON:
--   {session: <Session dict>, prompt: str, task_id: str, action: str}
-- The `result` column holds ExecutionResult as JSON on completion.
-- `parent_task_id` enables dependency chains (agent-to-agent flows).
CREATE TABLE IF NOT EXISTS mesh_tasks (
    id                  TEXT PRIMARY KEY,
    session_id          TEXT,               -- NULL for run_oneoff tasks
    machine_id          TEXT,               -- NULL = any capable node; set on dispatch
    backend             TEXT NOT NULL,
    action              TEXT NOT NULL,      -- create_session|resume_session|run_oneoff|cancel|compact_session
    payload             TEXT NOT NULL,      -- JSON: {session?, prompt, task_id, action, metadata?}
    status              TEXT NOT NULL DEFAULT 'pending',
    claimed_by          TEXT,               -- node_id
    claimed_at          TEXT,
    completed_at        TEXT,
    result              TEXT,               -- JSON: ExecutionResult on completion
    error               TEXT,               -- error message on failure (non-JSON for readability)
    artifact_path       TEXT,               -- pointer to results/{task_id}.json
    parent_task_id      TEXT,               -- for dependency chains (future: task_dependencies table)
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_mesh_tasks_status_machine
    ON mesh_tasks(status, machine_id);

CREATE INDEX IF NOT EXISTS idx_mesh_tasks_session
    ON mesh_tasks(session_id);

CREATE INDEX IF NOT EXISTS idx_mesh_tasks_created
    ON mesh_tasks(created_at);

-- A81: composite for the transcript read (WHERE session_id=? ORDER BY created_at
-- ASC) — a covered range scan instead of filter-on-session then sort.
CREATE INDEX IF NOT EXISTS idx_mesh_tasks_session_created
    ON mesh_tasks(session_id, created_at);

-- Append-only event log per session — mirrors logs/session_events/{session_id}.log
-- Kept as a table so the dashboard can query "all events for session X" without
-- parsing NDJSON files.
CREATE TABLE IF NOT EXISTS task_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    timestamp   TEXT NOT NULL,
    success     INTEGER NOT NULL,           -- 0 | 1
    execution_time REAL,
    error       TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_task_events_session
    ON task_events(session_id);

-- Registered worker nodes — ephemeral; rebuilt from heartbeats on restart.
-- The VPS node_registry keeps an in-memory copy; this table is the persistent
-- backing store so /nodes Telegram command works after a VPS restart.
CREATE TABLE IF NOT EXISTS nodes (
    node_id             TEXT PRIMARY KEY,
    tailscale_ip        TEXT NOT NULL DEFAULT '',
    api_port            INTEGER NOT NULL DEFAULT 9001,
    backends            TEXT NOT NULL DEFAULT '[]',  -- JSON array of backend names
    max_concurrent      INTEGER NOT NULL DEFAULT 2,
    status              TEXT NOT NULL DEFAULT 'online',  -- online|offline
    last_heartbeat      TEXT NOT NULL,
    registered_at       TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- Agent-operable feature flags. A row is an override; absence falls back to the
-- process environment and then each flag's compiled default.
CREATE TABLE IF NOT EXISTS runtime_flags (
    flag_name TEXT PRIMARY KEY,
    value     TEXT NOT NULL,
    source    TEXT NOT NULL DEFAULT 'api',
    set_at    TEXT NOT NULL,
    set_by    TEXT NOT NULL DEFAULT ''
);

-- Watched jobs — orthogonal to mesh_tasks/session lifecycle.
-- A job is a long-lived external process monitored by the worker's
-- _job_watcher_loop.  It does NOT hold a task semaphore slot, does NOT
-- keep a session BUSY, and does NOT enter the stale-busy reattach loop.
-- Operational mesh health history. Aggregate telemetry, not task lifecycle.
CREATE TABLE IF NOT EXISTS mesh_health_samples (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    sampled_at                  TEXT NOT NULL,
    source                      TEXT NOT NULL,
    sessions_busy               INTEGER NOT NULL DEFAULT 0,
    tasks_pending               INTEGER NOT NULL DEFAULT 0,
    tasks_claimed               INTEGER NOT NULL DEFAULT 0,
    nodes_online                INTEGER NOT NULL DEFAULT 0,
    nodes_total                 INTEGER NOT NULL DEFAULT 0,
    slots_used                  INTEGER NOT NULL DEFAULT 0,
    slots_total                 INTEGER NOT NULL DEFAULT 0,
    slots_available             INTEGER NOT NULL DEFAULT 0,
    active_tasks                INTEGER NOT NULL DEFAULT 0,
    stale_busy_sessions         INTEGER NOT NULL DEFAULT 0,
    nodes_with_live_state       INTEGER NOT NULL DEFAULT 0,
    nodes_without_live_state    INTEGER NOT NULL DEFAULT 0,
    stale_live_state_nodes_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_mesh_health_samples_sampled_at
    ON mesh_health_samples(sampled_at);

CREATE TABLE IF NOT EXISTS jobs (
    id              TEXT PRIMARY KEY,
    session_id      TEXT,
    node_id         TEXT NOT NULL,
    label           TEXT NOT NULL,
    command         TEXT,
    pid             INTEGER,
    pgid            INTEGER,
    started_at      TEXT NOT NULL,
    started_epoch   REAL,
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'running',  -- running | done | failed | lost
    exit_code       INTEGER,
    log_path        TEXT,
    tail            TEXT,
    notify          INTEGER NOT NULL DEFAULT 1,
    notify_agent    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_node_status
    ON jobs(node_id, status);

CREATE INDEX IF NOT EXISTS idx_jobs_session
    ON jobs(session_id);

CREATE TABLE IF NOT EXISTS session_cache_heartbeats (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    status TEXT NOT NULL,
    ttl_sec INTEGER NOT NULL,
    interval_sec INTEGER NOT NULL,
    next_due_at TEXT,
    expires_at TEXT,
    beat_count INTEGER NOT NULL DEFAULT 0,
    max_beats INTEGER NOT NULL,
    hard_max_beats INTEGER NOT NULL,
    last_beat_task_id TEXT,
    last_cache_touch_at TEXT,
    last_cache_read_tokens INTEGER,
    last_cache_creation_tokens INTEGER,
    circuit_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_session_cache_heartbeats_active
    ON session_cache_heartbeats(session_id)
    WHERE status IN ('observe_only', 'active');
CREATE INDEX IF NOT EXISTS idx_session_cache_heartbeats_due
    ON session_cache_heartbeats(status, next_due_at);

CREATE TABLE IF NOT EXISTS session_cache_heartbeat_owners (
    id TEXT PRIMARY KEY,
    heartbeat_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    owner_type TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    status TEXT NOT NULL,
    expected_runtime_sec INTEGER,
    started_at TEXT NOT NULL,
    expires_at TEXT,
    stop_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_session_cache_heartbeat_owners_active
    ON session_cache_heartbeat_owners(session_id, reason, owner_type, owner_id)
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_session_cache_heartbeat_owners_hb
    ON session_cache_heartbeat_owners(heartbeat_id, status);

-- FlowRun record (v0.4 §13 item 1) — one row per dispatch flow.
-- This is a RECORD, not a stage machine: nothing reads current_stage to decide
-- what runs next. Written best-effort by the orchestrator at dispatch-start and
-- updated at a stage transition; a write failure never affects task execution.
CREATE TABLE IF NOT EXISTS flow_runs (
    flow_run_id     TEXT PRIMARY KEY,
    task_id         TEXT,
    current_stage   TEXT,
    objective_lock  TEXT,
    created_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_flow_runs_task
    ON flow_runs(task_id);
"""

_APPROVALS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS approvals (
    id           TEXT PRIMARY KEY,
    session_id   TEXT,
    task_id      TEXT,
    action       TEXT NOT NULL,
    risk         TEXT NOT NULL DEFAULT 'medium',
    reversible   INTEGER NOT NULL DEFAULT 1,
    status       TEXT NOT NULL DEFAULT 'pending',
    requested_by TEXT NOT NULL DEFAULT '',
    resolved_by  TEXT,
    payload      TEXT,
    created_at   TEXT NOT NULL,
    resolved_at  TEXT,
    expires_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);
CREATE INDEX IF NOT EXISTS idx_approvals_session ON approvals(session_id)
"""

_LLM_TELEMETRY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS llm_turns (
    turn_id TEXT PRIMARY KEY,
    session_id TEXT,
    task_id TEXT NOT NULL,
    gateway_node_id TEXT,
    execution_node_id TEXT,
    backend TEXT,
    backend_session_id_start TEXT,
    backend_session_id_end TEXT,
    requested_model TEXT,
    observed_models TEXT NOT NULL DEFAULT '[]',
    started_at TEXT,
    ended_at TEXT,
    final_status TEXT NOT NULL DEFAULT 'running',
    timeout_status TEXT NOT NULL DEFAULT 'none',
    final_exit_code INTEGER,
    final_invocation_id TEXT,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    coverage_json TEXT NOT NULL DEFAULT '{}',
    data_quality_json TEXT NOT NULL DEFAULT '[]',
    projection_version INTEGER NOT NULL DEFAULT 1,
    events_pruned_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_invocations (
    invocation_id TEXT PRIMARY KEY,
    turn_id TEXT NOT NULL,
    parent_invocation_id TEXT,
    retry_of_invocation_id TEXT,
    duplicate_of_invocation_id TEXT,
    attempt INTEGER NOT NULL,
    spawn_reason TEXT NOT NULL,
    action TEXT NOT NULL,
    node_id TEXT NOT NULL,
    backend TEXT NOT NULL,
    requested_model TEXT,
    observed_model TEXT,
    process_instance_id TEXT,
    pid INTEGER,
    process_started_at TEXT,
    started_at TEXT,
    ended_at TEXT,
    status TEXT NOT NULL,
    timeout_kind TEXT,
    exit_code INTEGER,
    signal INTEGER,
    retry_reason TEXT,
    model_request_count INTEGER,
    tool_call_count INTEGER,
    subagent_count INTEGER,
    usage_json TEXT NOT NULL DEFAULT '{}',
    coverage_json TEXT NOT NULL DEFAULT '{}',
    data_quality_json TEXT NOT NULL DEFAULT '[]',
    FOREIGN KEY(turn_id) REFERENCES llm_turns(turn_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS llm_processes (
    process_instance_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    pid INTEGER,
    parent_process_instance_id TEXT,
    process_role TEXT NOT NULL,
    backend TEXT,
    executable_name TEXT,
    started_at TEXT,
    ended_at TEXT,
    exit_code INTEGER,
    signal INTEGER,
    status TEXT NOT NULL,
    data_quality_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS llm_invocation_processes (
    invocation_id TEXT NOT NULL,
    process_instance_id TEXT NOT NULL,
    relationship TEXT NOT NULL,
    PRIMARY KEY(invocation_id, process_instance_id),
    FOREIGN KEY(invocation_id) REFERENCES llm_invocations(invocation_id) ON DELETE CASCADE,
    FOREIGN KEY(process_instance_id) REFERENCES llm_processes(process_instance_id)
);
CREATE TABLE IF NOT EXISTS llm_model_requests (
    model_request_id TEXT PRIMARY KEY,
    invocation_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    provider_request_id TEXT,
    model TEXT,
    work_category TEXT NOT NULL DEFAULT 'unknown',
    started_at TEXT,
    ended_at TEXT,
    status TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_creation_tokens INTEGER,
    reasoning_tokens INTEGER,
    context_tokens INTEGER,
    input_token_semantics TEXT NOT NULL DEFAULT 'unknown',
    usage_granularity TEXT NOT NULL,
    usage_source TEXT,
    usage_coverage TEXT NOT NULL,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    data_quality_json TEXT NOT NULL DEFAULT '[]',
    FOREIGN KEY(invocation_id) REFERENCES llm_invocations(invocation_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS llm_events (
    event_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    event_name TEXT NOT NULL,
    event_time TEXT NOT NULL,
    observed_time TEXT NOT NULL,
    node_id TEXT NOT NULL,
    emitter_process_instance_id TEXT NOT NULL,
    source TEXT NOT NULL,
    source_sequence INTEGER,
    clock_quality TEXT NOT NULL DEFAULT 'unknown',
    session_id TEXT,
    turn_id TEXT NOT NULL,
    invocation_id TEXT,
    model_request_id TEXT,
    tool_call_id TEXT,
    subagent_id TEXT,
    backend TEXT,
    model TEXT,
    pid INTEGER,
    attributes TEXT NOT NULL DEFAULT '{}',
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_events_turn
    ON llm_events(turn_id, event_time, source_sequence);
CREATE INDEX IF NOT EXISTS idx_llm_events_invocation
    ON llm_events(invocation_id, event_time);
CREATE INDEX IF NOT EXISTS idx_llm_events_session
    ON llm_events(session_id, event_time);
CREATE INDEX IF NOT EXISTS idx_llm_events_name
    ON llm_events(event_name, event_time);
CREATE INDEX IF NOT EXISTS idx_llm_invocations_turn
    ON llm_invocations(turn_id, attempt);
CREATE INDEX IF NOT EXISTS idx_llm_model_requests_turn
    ON llm_model_requests(turn_id, invocation_id, sequence);
CREATE UNIQUE INDEX IF NOT EXISTS idx_llm_model_provider_request
    ON llm_model_requests(invocation_id, provider_request_id)
    WHERE provider_request_id IS NOT NULL;
-- Per-session turn lookup. Without this, any "this session's turns" read
-- (recent_cache_write on the UI-polled resume-state path, cost reads, timeline)
-- has no way into llm_turns by session_id and SQLite falls back to a full scan
-- of llm_model_requests. With it, the resume-cost estimate is an index-driven
-- read over just this session's turns, never the whole telemetry table.
CREATE INDEX IF NOT EXISTS idx_llm_turns_session
    ON llm_turns(session_id, ended_at)
"""


# ---------------------------------------------------------------------------
# MeshDB — the public interface
# ---------------------------------------------------------------------------


# Session columns no save may change: fixed when the row is inserted, or owned by
# ``MeshDB.set_session_case``.
SESSION_INSERT_ONLY = frozenset(
    {
        "session_id",
        "created_at",
        "current_case_id",
        "case_role",
        "role_boot",
        "continued_from",
        # [#475] The access level is fixed when the session is created.
        "access",
        "access_read_root",
    }
)


# [#475] An app run's session is left out of lists and counts unless a filter asks.
NOT_APP_RUN_SQL = "session_id NOT IN (SELECT session_id FROM inference_run_attempts)"


class MeshDB:
    """SQLite-backed mesh database.

    Thread safety: reads are fully concurrent; writes acquire `_write_lock`.
    All public methods are synchronous and safe to call from any thread
    (including asyncio.to_thread wrappers).

    Usage::

        db = MeshDB("state/mesh.db")
        db.upsert_session(session)
        db.enqueue_task(task_id, session_id, backend, action, payload_dict)
        rows = db.get_pending_tasks(node_id="main-pc", backends=["claude"])
    """

    def __init__(self, db_path: str) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._local = threading.local()  # per-thread connection cache
        # Reaper scan name → (last examined key, newest claim time of this lap).
        self._reaper_laps: dict[str, tuple[tuple[str, str], str]] = {}
        self._init_schema()
        # [A82 Stage 4a rework] Process-level "any session enrolled" presence so
        # the legacy path does no enrollment-marker read while none exists.
        self._any_enrolled: bool | None = None
        self._enroll_generation = 0
        self._enrolls_in_flight = 0
        self._presence_lock = threading.Lock()
        self.refresh_enrollment_presence()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def _conn(self) -> sqlite3.Connection:
        """Return a per-thread cached connection."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                str(self._path),
                check_same_thread=False,
                isolation_level=None,  # autocommit; we manage transactions explicitly
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
            conn.execute("PRAGMA foreign_keys=ON;")
            # I/O tuning: in WAL, synchronous=NORMAL is the recommended durable
            # setting (only a power/OS crash can lose the last txn, not an app
            # crash) and removes an fsync per commit — the main write-stall source.
            # A negative cache_size is KiB; mmap lets reads hit the OS page cache
            # without per-page syscalls, which is what cold reads on the large
            # file were paying for.
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA cache_size=-8000;")  # ~8 MB page cache / connection
            conn.execute("PRAGMA mmap_size=268435456;")  # 256 MB memory-mapped reads
            conn.execute("PRAGMA wal_autocheckpoint=400;")  # ~1.6 MB WAL before auto-checkpoint
            self._local.conn = conn
        return conn

    def _discard_broken_conn(self, reason: BaseException) -> None:
        """Drop a thread-local connection whose ROLLBACK failed.

        Such a connection may still hold an open transaction; reusing it makes
        the next `BEGIN IMMEDIATE` fail inside a transaction. Clearing the cache
        forces a fresh connection on the next operation. The primary error is
        re-raised by the caller; this only records why the connection was dropped.
        """
        stale = getattr(self._local, "conn", None)
        self._local.conn = None
        if stale is not None:
            try:
                stale.close()
            except sqlite3.Error as exc:
                logger.debug("event=db_discard_conn_close_failed err=%s", exc)

    @contextmanager
    def read_snapshot(self, budget_sec: float = 10.0) -> Generator[None, None, None]:
        """One thread-local read snapshot with a cooperative SQLite VM budget.

        Nested readers inherit the outer scope. Progress callbacks stop expensive
        SQL in its executing thread; busy timeout bounds each lock wait. This is
        not a hard wall-clock bound on native IO, Python conversion or socket drain.
        Always remove the handler before releasing the savepoint/returning a cached
        connection to subsequent reads or writes.
        """
        if getattr(self._local, "read_deadline", None) is not None:
            yield
            return
        conn = self._conn()
        deadline: float = time.monotonic() + max(0.0, budget_sec)
        if budget_sec <= 0:
            raise sqlite3.OperationalError("read execution budget exceeded")
        previous_busy: int = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute(f"PRAGMA busy_timeout={max(1, min(previous_busy, int(budget_sec * 1000)))}")
        started: bool = False
        try:
            conn.execute("SAVEPOINT read_path_snapshot")
            started = True
            self._local.read_deadline = deadline
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            yield
            if time.monotonic() >= deadline:
                raise sqlite3.OperationalError("read execution budget exceeded")
        finally:
            conn.set_progress_handler(None, 0)
            self._local.read_deadline = None
            try:
                if started:
                    conn.execute("RELEASE SAVEPOINT read_path_snapshot")
            finally:
                conn.execute(f"PRAGMA busy_timeout={previous_busy}")

    def _begin_immediate(self, conn: sqlite3.Connection) -> None:
        """Acquire a write transaction, retrying transient cross-process locks.

        Retries only the BEGIN (nothing is written yet, so it is idempotent) on
        "database is locked"/"busy" with escalating backoff, then re-raises so a
        genuine, sustained lock still surfaces instead of hanging forever.
        """
        last_exc: sqlite3.OperationalError | None = None
        for attempt in range(1, _WRITE_BEGIN_MAX_ATTEMPTS + 1):
            try:
                conn.execute("BEGIN IMMEDIATE;")
                return
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if "locked" not in msg and "busy" not in msg:
                    raise
                last_exc = exc
                if attempt < _WRITE_BEGIN_MAX_ATTEMPTS:
                    logger.warning(
                        "event=db_write_begin_retry attempt=%d/%d err=%s",
                        attempt,
                        _WRITE_BEGIN_MAX_ATTEMPTS,
                        exc,
                    )
                    time.sleep(_WRITE_BEGIN_BACKOFF_SEC * attempt)
        logger.error(
            "event=db_write_begin_exhausted attempts=%d err=%s",
            _WRITE_BEGIN_MAX_ATTEMPTS,
            last_exc,
        )
        assert last_exc is not None
        raise last_exc

    @contextmanager
    def _write(self) -> Generator[sqlite3.Connection, None, None]:
        """Serialised write context. Yields a connection inside a transaction."""
        conn = self._conn()
        with self._write_lock:
            self._begin_immediate(conn)
            try:
                yield conn
                _commit(conn)
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error as rollback_exc:
                    # Never let cleanup failure replace the primary error.
                    self._discard_broken_conn(rollback_exc)
                raise

    @contextmanager
    def _managed_write(
        self,
        op: str,
        deadline_sec: float = 5.0,
    ) -> Generator[sqlite3.Connection, None, None]:
        """[A82 Stage 4a] Bounded write transaction for queue mutations (design §8
        "Time"): ONE monotonic deadline covers the in-process write lock AND the
        SQLite lock (busy_timeout = remaining time, single BEGIN, none of the
        legacy 4x15 s retry path). Exhausting it raises a typed 503
        ``BackingStoreError`` — nothing was written, so a caller can never be
        told "accepted". The thread-local busy_timeout is restored afterwards.
        COMMIT runs before control returns to the caller, so an acknowledgement
        built after this block always refers to a committed row."""
        end = time.monotonic() + max(0.0, deadline_sec)
        if not self._write_lock.acquire(timeout=max(0.0, deadline_sec)):
            raise BackingStoreError(
                f"managed {op} deadline exceeded waiting for the write lock",
                op=op,
            )
        try:
            conn = self._conn()
            remaining_ms = max(1, int((end - time.monotonic()) * 1000))
            conn.execute(f"PRAGMA busy_timeout={remaining_ms};")
            try:
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                except sqlite3.OperationalError as exc:
                    raise BackingStoreError(
                        f"managed {op} deadline exceeded acquiring the database lock: {exc}",
                        op=op,
                    )
                try:
                    yield conn
                    _commit(conn)
                except BaseException as primary:
                    try:
                        conn.execute("ROLLBACK;")
                    except sqlite3.Error as rollback_exc:
                        self._discard_broken_conn(rollback_exc)
                        primary.add_note(f"managed {op}: ROLLBACK also failed: {rollback_exc}")
                    raise
            finally:
                try:
                    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
                except sqlite3.Error as exc:
                    logger.debug("event=managed_write_timeout_restore_failed op=%s err=%s", op, exc)
        finally:
            self._write_lock.release()

    def _joined(
        self,
        connection: sqlite3.Connection | None,
        op: str,
        deadline_sec: float = 5.0,
    ) -> AbstractContextManager[sqlite3.Connection]:
        """The caller's open managed write transaction, else a new one. In the first
        case nothing is committed until the caller's block ends, and an error raised
        here rolls the whole of it back."""
        if connection is not None:
            return nullcontext(connection)
        return self._managed_write(op, deadline_sec)

    def checkpoint_wal(self, mode: str = "PASSIVE") -> tuple | None:
        """Checkpoint the WAL to bound its on-disk growth. Best-effort.

        PASSIVE never blocks readers/writers — it checkpoints what it can and
        returns immediately, so a maintenance tick can't stall the hot path
        (TRUNCATE, by contrast, waits for readers and can add periodic stalls).
        autocheckpoint keeps the WAL bounded between ticks.
        """
        try:
            row = self._conn().execute(f"PRAGMA wal_checkpoint({mode});").fetchone()
            return tuple(row) if row is not None else None
        except Exception:
            logger.debug("event=wal_checkpoint_failed mode=%s", mode, exc_info=True)
            return None

    # ------------------------------------------------------------------
    # Schema init + migrations
    # ------------------------------------------------------------------

    def _init_schema(self) -> None:
        # executescript() issues a COMMIT before running, so we cannot wrap
        # it in our BEGIN IMMEDIATE context manager.  Run DDL directly then
        # handle migrations (which use plain execute) under the write lock.
        conn = self._conn()
        conn.executescript(_DDL)
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._run_migrations(conn)
                self._ensure_merged_schema(conn)
                self._ensure_substrate_columns(conn)
                # Legacy divergent schemas gain telemetry tables in the repair
                # above, after numbered migrations. Create their index here.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_llm_turns_lifecycle_repair "
                    "ON llm_turns(updated_at,turn_id) WHERE projection_version<2 "
                    "AND events_pruned_at IS NULL"
                )
                # Keep the v2 index for safe image rollback. v3 also repairs
                # historical withdrawals whose raw events still say cancelled.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_llm_turns_lifecycle_repair_v3 "
                    "ON llm_turns(updated_at,turn_id) WHERE projection_version<3 "
                    "AND events_pruned_at IS NULL"
                )
                # ``mesh_tasks.flow_run_id`` is deliberately added by the
                # optional substrate-column repair after numbered migrations.
                # Keep this index at that seam so fresh databases do not try
                # to index the column before it exists.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_mesh_turns_sender_rate "
                    "ON mesh_tasks(sender_session_id, flow_run_id, created_at) "
                    "WHERE queue_protocol = 1 AND sender_session_id IS NOT NULL"
                )
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise

    def _ensure_substrate_columns(self, conn: sqlite3.Connection) -> None:
        """Add the A25 optional convenience `flow_run_id` columns idempotently.

        These are pure conveniences (they remove repeated joins on hot paths);
        they are NOT replacements for flow_links/flow_events. Done here rather
        than in the raw migration so a DB that legitimately lacks an optional
        table (or a partial/hand-built one) can never abort the migration — the
        add is skipped if the table is absent or the column already exists.
        Additive + NULLable; existing writers are unaffected.
        """
        for table in ("mesh_tasks", "approvals"):
            try:
                exists = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if not exists:
                    continue
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if "flow_run_id" not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN flow_run_id TEXT")
            except Exception as e:
                logger.warning("event=substrate_column_add_failed table=%s err=%s", table, e)

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        """Apply any pending numbered migrations in order."""
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        current = row[0] or 0

        migrations = _get_migrations()
        for version, sql in migrations:
            if version > current:
                # executescript() issues an implicit COMMIT before running —
                # even for an empty/no-op script — which would terminate the
                # BEGIN IMMEDIATE transaction this method runs inside. Use
                # execute() and let SQLite handle semicolons inside triggers.
                statement = ""
                for part in sql.split(";"):
                    statement += part + ";"
                    if sqlite3.complete_statement(statement):
                        if statement.strip() != ";":
                            conn.execute(statement)
                        statement = ""
                if statement.strip():
                    conn.execute(statement)  # surface malformed trailing SQL
                conn.execute(
                    "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                    (version, _now()),
                )
                logger.info("event=db_migration_applied version=%d", version)

    def _ensure_merged_schema(self, conn: sqlite3.Connection) -> None:
        """Repair the merged Web UI/main schema across divergent migration 13s.

        Web UI used migration 13 for approvals; main used migration 13 for LLM
        telemetry and then 14/15 for telemetry columns. This idempotent pass
        preserves both lineages without relying on a DB having taken only one
        exact branch path.
        """
        for sql in (_APPROVALS_SCHEMA_SQL, _LLM_TELEMETRY_SCHEMA_SQL):
            for statement in filter(None, (s.strip() for s in sql.split(";"))):
                conn.execute(statement)
        self._add_column_if_missing(
            conn,
            "llm_events",
            "clock_quality",
            "TEXT NOT NULL DEFAULT 'unknown'",
        )
        self._add_column_if_missing(conn, "llm_turns", "events_pruned_at", "TEXT")

    def _add_column_if_missing(
        self,
        conn: sqlite3.Connection,
        table: str,
        column: str,
        declaration: str,
    ) -> None:
        columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    # ------------------------------------------------------------------
    # Runtime flags
    # ------------------------------------------------------------------

    def get_runtime_flag(self, flag_name: str) -> dict[str, Any] | None:
        name = (flag_name or "").strip().upper()
        if name not in RUNTIME_FLAG_DEFINITIONS:
            return None
        row = (
            self._conn()
            .execute(
                """
            SELECT flag_name, value, source, set_at, set_by
            FROM runtime_flags
            WHERE flag_name = ?
            """,
                (name,),
            )
            .fetchone()
        )
        return dict(row) if row is not None else None

    def list_runtime_flags(self) -> list[dict[str, Any]]:
        rows = (
            self._conn()
            .execute(
                """
            SELECT flag_name, value, source, set_at, set_by
            FROM runtime_flags
            ORDER BY flag_name
            """
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def set_runtime_flag(
        self,
        flag_name: str,
        value: Any,
        *,
        source: str = "api",
        set_by: str = "",
    ) -> dict[str, Any]:
        name = (flag_name or "").strip().upper()
        if name not in RUNTIME_FLAG_DEFINITIONS:
            raise ValueError(f"unknown runtime flag: {flag_name}")
        if not runtime_flag_registry_writable(name):
            raise ValueError(f"runtime flag is not registry-writable: {flag_name}")
        val = coerce_runtime_flag_value(name, value)
        src = (source or "api").strip()[:32] or "api"
        actor = (set_by or "").strip()[:128]
        now = _now()
        with self._write() as conn:
            conn.execute(
                """
                INSERT INTO runtime_flags(flag_name, value, source, set_at, set_by)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(flag_name) DO UPDATE SET
                    value = excluded.value,
                    source = excluded.source,
                    set_at = excluded.set_at,
                    set_by = excluded.set_by
                """,
                (name, val, src, now, actor),
            )
        row = self.get_runtime_flag(name)
        if row is None:
            raise RuntimeError(f"runtime flag write did not persist: {name}")
        return row

    def delete_runtime_flag(self, flag_name: str) -> bool:
        name = (flag_name or "").strip().upper()
        if name not in RUNTIME_FLAG_DEFINITIONS:
            raise ValueError(f"unknown runtime flag: {flag_name}")
        if not runtime_flag_registry_writable(name):
            raise ValueError(f"runtime flag is not registry-writable: {flag_name}")
        with self._write() as conn:
            cur = conn.execute("DELETE FROM runtime_flags WHERE flag_name = ?", (name,))
            return int(cur.rowcount or 0) > 0

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def upsert_session(self, session: Any) -> None:
        """Write a whole Session record: a bulk import, not a session save.

        It overwrites every mutable column with the given values and only logs a
        failure. ``SessionStore`` saves through ``write_session`` instead."""
        # Read as plain attributes, before the logging guard below: an object
        # without them raises instead of becoming an ordinary session (#475).
        access, access_read_root = session.access, session.access_read_root
        try:
            with self._write() as conn:
                marker = conn.execute(
                    """
                    INSERT INTO sessions (
                        session_id, backend, repo_path, status,
                        created_at, updated_at, machine_id, backend_session_id, model,
                        effort,
                        last_task_id, last_artifact_path, last_summary,
                        last_user_message, last_result_summary, last_files_modified,
                        telegram_chat_id, telegram_thread_id, owner_user_id, task_history,
                        origin,
                        driver_type, driver_status, cache_health, cache_unhealthy_count,
                        previous_backend_session_ids,
                        current_case_id, case_role, role_boot, continued_from,
                        access, access_read_root,
                        keep_pinned, keep_note, turn_queue_enrolled
                    ) VALUES (
                        :session_id, :backend, :repo_path, :status,
                        :created_at, :updated_at, :machine_id, :backend_session_id, :model,
                        :effort,
                        :last_task_id, :last_artifact_path, :last_summary,
                        :last_user_message, :last_result_summary, :last_files_modified,
                        :telegram_chat_id, :telegram_thread_id, :owner_user_id, :task_history,
                        :origin,
                        :driver_type, :driver_status, :cache_health, :cache_unhealthy_count,
                        :previous_backend_session_ids,
                        :current_case_id, :case_role, :role_boot, :continued_from,
                        :access, :access_read_root,
                        :keep_pinned, :keep_note, 1
                    )
                    ON CONFLICT(session_id) DO UPDATE SET
                        backend             = excluded.backend,
                        repo_path           = excluded.repo_path,
                        status              = excluded.status,
                        updated_at          = excluded.updated_at,
                        machine_id          = excluded.machine_id,
                        backend_session_id  = excluded.backend_session_id,
                        model               = excluded.model,
                        effort              = excluded.effort,
                        last_task_id        = excluded.last_task_id,
                        last_artifact_path  = excluded.last_artifact_path,
                        last_summary        = excluded.last_summary,
                        last_user_message   = excluded.last_user_message,
                        last_result_summary = excluded.last_result_summary,
                        last_files_modified = excluded.last_files_modified,
                        telegram_chat_id    = excluded.telegram_chat_id,
                        telegram_thread_id  = excluded.telegram_thread_id,
                        owner_user_id       = excluded.owner_user_id,
                        task_history        = excluded.task_history,
                        origin              = excluded.origin,
                        driver_type                  = excluded.driver_type,
                        driver_status                = excluded.driver_status,
                        cache_health                 = excluded.cache_health,
                        cache_unhealthy_count        = excluded.cache_unhealthy_count,
                        previous_backend_session_ids = excluded.previous_backend_session_ids,
                        keep_pinned                 = excluded.keep_pinned,
                        keep_note                   = excluded.keep_note
                        -- NB: current_case_id / case_role are DELIBERATELY NOT updated
                        -- here. A generic full-session save (e.g. a Manager's own
                        -- turn-end persist of a stale in-memory object) must NEVER
                        -- clobber Case affiliation — that is a read-modify-write race
                        -- that silently re-attached a session to a closed Case. These
                        -- two columns are owned exclusively by the authoritative
                        -- affiliation seam `set_session_case` (open_case sets, close_case
                        -- clears). The INSERT above still seeds them for a brand-new row.
                        -- role_boot is likewise INSERT-seeded ONLY: it is a fixed boot
                        -- decision stamped at session-create time and read-only after, so
                        -- a later full-upsert of a stale object cannot flip a session's
                        -- tier. Absent ⇒ NULL ⇒ tier-0 default (byte-identical).
                        -- continued_from is the same: session lineage is fixed at fork
                        -- time, so it is INSERT-seeded ONLY and never updated here.
                        -- [A82 Stage 8a] turn_queue_enrolled: every session is BORN
                        -- managed (INSERT writes 1); this UPDATE never touches it, so
                        -- a stale whole-row save cannot flip the marker either way.
                    RETURNING turn_queue_enrolled
                    """,
                    {
                        "session_id": session.session_id,
                        "backend": session.backend,
                        "repo_path": session.repo_path,
                        "status": session.status.value
                        if hasattr(session.status, "value")
                        else session.status,
                        "created_at": session.created_at,
                        "updated_at": session.updated_at,
                        "machine_id": session.machine_id or "",
                        "backend_session_id": session.backend_session_id or "",
                        "model": getattr(session, "model", None),
                        "effort": getattr(session, "effort", None),
                        "last_task_id": session.last_task_id or "",
                        "last_artifact_path": session.last_artifact_path or "",
                        "last_summary": session.last_summary or "",
                        "last_user_message": session.last_user_message or "",
                        "last_result_summary": session.last_result_summary or "",
                        "last_files_modified": json.dumps(session.last_files_modified or []),
                        "telegram_chat_id": session.telegram_chat_id,
                        "telegram_thread_id": session.telegram_thread_id,
                        "owner_user_id": session.owner_user_id,
                        "task_history": json.dumps(session.task_history or []),
                        "origin": _origin_json(getattr(session, "origin", None)),
                        "driver_type": getattr(session, "driver_type", "") or "",
                        "driver_status": getattr(session, "driver_status", "") or "",
                        "cache_health": getattr(session, "cache_health", "unknown") or "unknown",
                        "cache_unhealthy_count": int(
                            getattr(session, "cache_unhealthy_count", 0) or 0
                        ),
                        "previous_backend_session_ids": json.dumps(
                            getattr(session, "previous_backend_session_ids", None) or []
                        ),
                        "current_case_id": getattr(session, "current_case_id", None) or None,
                        "case_role": getattr(session, "case_role", None) or None,
                        "role_boot": getattr(session, "role_boot", None) or None,
                        "continued_from": getattr(session, "continued_from", None) or None,
                        "access": access,
                        "access_read_root": access_read_root,
                        "keep_pinned": 1 if bool(getattr(session, "keep_pinned", False)) else 0,
                        "keep_note": getattr(session, "keep_note", "") or "",
                    },
                ).fetchone()
                status_val = (
                    session.status.value if hasattr(session.status, "value") else session.status
                )
                if status_val in ("closed", "cancelled"):
                    # [A82 Stage 5] A closed session's sender capability is revoked.
                    _revoke_sender_caps(conn, _now(), session.session_id)
        except Exception as e:
            logger.warning(
                "event=db_upsert_session_failed session_id=%s err=%s", session.session_id, e
            )
            return
        if marker is not None and marker[0]:
            # [A82 Stage 8a] A born-managed row committed: raise the process
            # presence flag (only ever raised here, never lowered).
            with self._presence_lock:
                self._any_enrolled = True

    def write_session(
        self,
        session_id: str,
        change: Callable[[dict[str, Any] | None], dict[str, Any] | None],
        *,
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        """Change one session in one transaction (the caller's, with ``connection``).
        Returns whether anything was written.

        ``change`` gets the current row, read under the write lock (None when there is
        no row), and returns the columns to write: only the changed ones for an
        existing row, all of them for a new one, or None to write nothing. An exception
        from ``change`` rolls back and reaches the caller. A database failure raises
        ``BackingStoreError`` after at most the managed write deadline."""
        try:
            with self._joined(connection, "write_session") as conn:
                row = conn.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                columns = change(dict(row) if row is not None else None)
                if row is not None:
                    columns = {
                        name: value
                        for name, value in (columns or {}).items()
                        if name not in SESSION_INSERT_ONLY
                    }
                if not columns:
                    return False
                names = list(columns)
                if row is None:
                    # [A82 Stage 8a] every session is born managed.
                    conn.execute(
                        f"INSERT INTO sessions ({', '.join(names)}, turn_queue_enrolled) "
                        f"VALUES ({', '.join('?' for _ in names)}, 1)",
                        [columns[name] for name in names],
                    )
                else:
                    conn.execute(
                        f"UPDATE sessions SET {', '.join(f'{name} = ?' for name in names)} "
                        "WHERE session_id = ?",
                        [*(columns[name] for name in names), session_id],
                    )
                if columns.get("status") in ("closed", "cancelled"):
                    # [A82 Stage 5] A closed session's sender capability is revoked.
                    _revoke_sender_caps(conn, _now(), session_id)
        except sqlite3.Error as e:
            raise _turn_backing_error("write_session", e, session_id=session_id) from e
        if row is None:
            with self._presence_lock:
                self._any_enrolled = True
        return True

    def set_session_case(
        self,
        session_id: str,
        case_id: str | None,
        role: str | None = None,
    ) -> None:
        """Authoritative, targeted write of a session's Case affiliation.

        The ONLY sanctioned path that mutates ``sessions.current_case_id`` /
        ``case_role`` — a scoped UPDATE of exactly those two columns (plus
        ``updated_at``), so it cannot be undone by, and cannot disturb, a
        concurrent full-session ``upsert_session`` (which no longer touches these
        columns on conflict). ``case_id=None`` clears the affiliation (Case close);
        a non-empty ``case_id`` sets it (Case open / join). No-op for a blank
        session_id or an unknown row. Never raises."""
        sid = (session_id or "").strip()
        if not sid:
            return
        cid = (case_id or None) or None
        rol = (role or None) if cid else None  # role is meaningless without a Case
        try:
            with self._write() as conn:
                now = _now()
                conn.execute(
                    "UPDATE sessions SET current_case_id = ?, case_role = ?, "
                    "updated_at = ? WHERE session_id = ? "
                    # [#475] A restricted session joins no Case (clearing is allowed).
                    "AND (? IS NULL OR access IS NULL)",
                    (cid, rol, now, sid, cid),
                )
        except Exception as e:
            logger.warning(
                "event=set_session_case_failed session_id=%s case_id=%s err=%s",
                sid,
                cid,
                e,
            )

    def mark_driver_sessions_lost_for_node(self, node_id: str, *, backend: str = "claude") -> int:
        """Mark idle live SDK-backed sessions on a restarted worker as lost."""
        try:
            with self._write() as conn:
                cur = conn.execute(
                    """
                    UPDATE sessions
                    SET driver_status = 'lost', updated_at = ?
                    WHERE machine_id = ?
                      AND backend = ?
                      AND driver_type = 'sdk'
                      AND driver_status = 'live'
                      AND status IN ('idle', 'awaiting_input')
                    """,
                    (_now(), node_id, backend),
                )
                return int(cur.rowcount or 0)
        except sqlite3.Error as e:
            raise _turn_backing_error("mark_driver_sessions_lost", e, node_id=node_id) from e

    def count_sessions_lost_since(self, node_id: str, since: str) -> int:
        """[A98 O5] How many open idle sessions on ``node_id`` were marked lost at
        or after ``since`` — used to describe a detected restart to the operator.
        ``lost`` clears only on a session's next turn and survives close, so an
        unbounded count would accumulate every earlier restart. Same status filter
        as ``mark_driver_sessions_lost_for_node``. Read-only; never raises."""
        try:
            row = (
                self._conn()
                .execute(
                    "SELECT COUNT(*) FROM sessions WHERE machine_id = ? "
                    "AND driver_status = 'lost' AND status IN ('idle', 'awaiting_input') "
                    "AND updated_at >= ?",
                    (node_id, since),
                )
                .fetchone()
            )
            return int(row[0]) if row else 0
        except sqlite3.Error:
            return 0

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = (
            self._conn()
            .execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
            .fetchone()
        )
        return dict(row) if row else None

    def terminal_session_ids(self, session_ids: list[str]) -> list[str]:
        """The subset of ``session_ids`` whose session row is ``closed``/``cancelled``.

        One query for the whole batch (a worker's pooled-session reconcile). Ids
        with no row are NOT returned — an unknown id may be a transient one-off
        the worker is still running, so absence is never proof of closure.
        """
        ids: list[str] = [s for s in dict.fromkeys(session_ids) if s]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        rows = (
            self._conn()
            .execute(
                f"SELECT session_id FROM sessions WHERE session_id IN ({placeholders}) "
                "AND status IN ('closed', 'cancelled')",
                ids,
            )
            .fetchall()
        )
        return [str(r[0]) for r in rows]

    def list_sessions(
        self,
        status: str | None = None,
        backend: str | None = None,
        machine_id: str | None = None,
        keep_pinned: bool | None = None,
        limit: int = 100,
        app_runs: bool = True,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if not app_runs:
            clauses.append(NOT_APP_RUN_SQL)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if backend:
            clauses.append("backend = ?")
            params.append(backend)
        if machine_id:
            clauses.append("machine_id = ?")
            params.append(machine_id)
        if keep_pinned is not None:
            clauses.append("COALESCE(keep_pinned, 0) = ?")
            params.append(1 if keep_pinned else 0)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM sessions {where} ORDER BY updated_at DESC LIMIT ?",
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def list_session_summaries(
        self,
        limit: int = 200,
        *,
        keep_pinned: bool | None = None,
        session_ids: list[str] | None = None,
        app_runs: bool = False,
    ) -> list[dict[str, Any]]:
        """View/reason columns only; full lifecycle reads stay in list_sessions.

        cache_unhealthy_count preserves the legacy parser's invalid-row rejection;
        no task history, user-message or artifact blobs are materialized.
        App run sessions (#475) are left out unless ``app_runs`` or ``session_ids`` asks.
        """
        conditions: list[str] = []
        params: list[int | str] = []
        if keep_pinned is not None:
            conditions.append("COALESCE(keep_pinned, 0) = ?")
            params.append(int(keep_pinned))
        if session_ids is not None:
            conditions.append("session_id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(session_ids))
        elif not app_runs:
            conditions.append(NOT_APP_RUN_SQL)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)
        rows = (
            self._conn()
            .execute(
                "SELECT session_id, backend, repo_path, status, created_at, updated_at, "
                "machine_id, backend_session_id, model, effort, last_task_id, last_summary, "
                "last_result_summary, last_files_modified, origin, previous_backend_session_ids, "
                "current_case_id, case_role, continued_from, keep_pinned, keep_note, "
                f"cache_unhealthy_count FROM sessions {where} ORDER BY updated_at DESC LIMIT ?",
                params,
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    _EMPTY_CLOSED_SESSION_PREDICATE = """
        s.status = 'closed'
        AND COALESCE(s.backend_session_id, '') = ''
        AND COALESCE(s.last_task_id, '') = ''
        AND COALESCE(s.last_artifact_path, '') = ''
        AND COALESCE(s.last_summary, '') = ''
        AND COALESCE(s.last_user_message, '') = ''
        AND COALESCE(s.last_result_summary, '') = ''
        AND COALESCE(s.last_files_modified, '[]') IN ('', '[]')
        AND COALESCE(s.task_history, '[]') IN ('', '[]')
        AND COALESCE(s.current_case_id, '') = ''
        AND COALESCE(s.keep_pinned, 0) = 0
        AND NOT EXISTS (SELECT 1 FROM mesh_tasks t WHERE t.session_id = s.session_id)
        AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.session_id = s.session_id)
        AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.session_id = s.session_id)
        AND NOT EXISTS (SELECT 1 FROM approvals a WHERE a.session_id = s.session_id)
        AND NOT EXISTS (SELECT 1 FROM llm_turns lt WHERE lt.session_id = s.session_id)
        AND NOT EXISTS (SELECT 1 FROM llm_events le WHERE le.session_id = s.session_id)
        AND NOT EXISTS (
            SELECT 1 FROM flow_links fl
            WHERE fl.entity_type = 'session' AND fl.entity_id = s.session_id
        )
        AND NOT EXISTS (
            SELECT 1 FROM flow_events fe
            WHERE fe.entity_type = 'session' AND fe.entity_id = s.session_id
        )
    """

    def list_empty_closed_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        """Closed sessions that have no conversation/evidence rows anywhere.

        This is intentionally stricter than "closed with no task_id": any
        historical reference in the task/event/job/approval/telemetry/Case ledgers
        makes the session ineligible for pruning.
        """
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT s.*
            FROM sessions s
            WHERE {self._EMPTY_CLOSED_SESSION_PREDICATE}
            ORDER BY s.updated_at ASC
            LIMIT ?
            """,
                (max(1, int(limit)),),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def delete_empty_closed_sessions(
        self, session_ids: list[str], *, connection: sqlite3.Connection | None = None
    ) -> list[str]:
        """Delete still-empty closed session rows, rechecking eligibility. A closed
        session of an app run past retention counts as empty."""
        ids: list[str] = [sid.strip() for sid in session_ids if sid and sid.strip()]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        with self._joined(connection, "delete_empty_closed_sessions") as conn:
            rows = conn.execute(
                f"""
                SELECT s.session_id
                FROM sessions s
                WHERE s.session_id IN ({placeholders})
                  AND (({self._EMPTY_CLOSED_SESSION_PREDICATE}) OR (
                      s.status = 'closed' AND EXISTS (
                          SELECT 1 FROM inference_run_attempts a
                          JOIN inference_runs r ON r.run_id = a.run_id
                          WHERE a.session_id = s.session_id AND r.content_cleared_at IS NOT NULL
                      )
                  ))
                """,
                ids,
            ).fetchall()
            eligible: list[str] = [str(r["session_id"]) for r in rows]
            if not eligible:
                return []
            delete_placeholders = ", ".join("?" for _ in eligible)
            conn.execute(
                f"DELETE FROM sessions WHERE session_id IN ({delete_placeholders})",
                eligible,
            )
            return eligible

    def list_stale_busy_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return BUSY sessions with no active mesh task (legacy pending/claimed or
        a managed running/recovery_required slot holder — A82 Stage 6).

        This is the gateway-side M3 reconciliation query. A session is considered
        stale-busy when the gateway still marks it busy but the dispatch ledger has
        no active task for that session. Completed/failed historical rows do not
        count as active work.
        """
        rows = (
            self._conn()
            .execute(
                """
            SELECT s.*
            FROM sessions s
            WHERE s.status = 'busy'
              AND NOT EXISTS (
                SELECT 1
                FROM mesh_tasks t
                WHERE t.session_id = s.session_id
                  AND t.status IN ('pending', 'claimed', 'running', 'recovery_required')
              )
            ORDER BY s.updated_at ASC
            LIMIT ?
            """,
                (limit,),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def list_idle_warm_workers(
        self, idle_before_iso: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        """[A60] Return warm WORKER sessions eligible for the idle-reaper.

        A session qualifies when ALL hold: ``case_role = 'worker'`` · status is
        ``idle`` or ``awaiting_input`` (never ``busy`` — a mid-turn worker is
        never reaped) · ``updated_at`` is older than ``idle_before_iso`` · its
        Case is either unset (``current_case_id IS NULL``) or closed
        (``flow_runs.status`` in ``_CLOSED_STATUSES``). A worker still joined to
        an OPEN Case is excluded by the join predicate, not filtered after the
        fact — mirrors ``list_stale_busy_sessions``' shape.
        """
        placeholders = ",".join("?" for _ in self._CLOSED_STATUSES)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT s.*
            FROM sessions s
            LEFT JOIN flow_runs fr ON fr.flow_run_id = s.current_case_id
            WHERE s.case_role = 'worker'
              AND s.status IN ('idle', 'awaiting_input')
              AND s.updated_at < ?
              AND (s.current_case_id IS NULL OR fr.status IN ({placeholders}))
            ORDER BY s.updated_at ASC
            LIMIT ?
            """,
                (idle_before_iso, *self._CLOSED_STATUSES, limit),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Mesh tasks
    # ------------------------------------------------------------------

    def enqueue_task(
        self,
        task_id: str,
        session_id: str | None,
        machine_id: str | None,
        backend: str,
        action: str,
        payload: dict[str, Any],
        artifact_path: str | None = None,
        parent_task_id: str | None = None,
        status: str = "pending",
        *,
        self_claim_node: str | None = None,
    ) -> None:
        """Insert a new pending task into the dispatch queue.

        [A82 Stage 4e review F4] ``status`` other than ``pending`` inserts a
        NON-claimable record directly in that state (spool replay).
        [A82 Stage 8a] A claimable legacy session EXECUTION row
        (``LEGACY_EXECUTION_ACTIONS`` with a session) raises
        ``LegacyExecutionRefusedError`` UNCONDITIONALLY — no marker or presence
        read: session turns run only on the managed queue. Control rows and
        session-less one-offs are untouched. A gateway-owned one-off is
        inserted already claimed so a carrier cannot take it between writes."""
        from .turn_queue import LegacyExecutionRefusedError

        now = _now()
        prompt: str | None = (
            payload.get("prompt") if isinstance(payload.get("prompt"), str) else None
        )
        completed_at: str | None = (
            now if status in ("completed", "failed", "failed_node_offline", "cancelled") else None
        )
        if status == "pending" and bool(session_id) and action in LEGACY_EXECUTION_ACTIONS:
            raise LegacyExecutionRefusedError(
                "legacy session execution is retired: session turns run on the managed turn queue",
                task_id=task_id,
                session_id=session_id,
                action=action,
            )
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    INSERT INTO mesh_tasks (
                        id, session_id, machine_id, backend, action,
                        payload, prompt, status, artifact_path, parent_task_id,
                        created_at, updated_at, completed_at,
                        claimed_by, claimed_at, claimer_incarnation
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                              (SELECT incarnation_id FROM nodes WHERE node_id = ?))
                    """,
                    (
                        task_id,
                        session_id,
                        machine_id,
                        backend,
                        action,
                        json.dumps(payload),
                        prompt,
                        "claimed" if self_claim_node else status,
                        artifact_path,
                        parent_task_id,
                        now,
                        now,
                        completed_at,
                        self_claim_node,
                        now if self_claim_node else None,
                        self_claim_node,
                    ),
                )
        # guard-unknown-ok: a known id is this same task, queued already
        except sqlite3.Error as e:
            if "UNIQUE constraint failed: mesh_tasks.id" in str(e):
                # Idempotent — task already exists (e.g. duplicate dispatch on retry)
                logger.debug("event=db_enqueue_task_duplicate task_id=%s", task_id)
                return
            raise _turn_backing_error("enqueue_task", e, task_id=task_id) from e

    def record_proactive_turn(
        self,
        task_id: str,
        session_id: str,
        backend: str,
        machine_id: str | None,
        reply_text: str,
        usage: dict[str, Any] | None = None,
    ) -> bool:
        """Persist an autonomous (background-job continuation) turn as a first-
        class, already-completed conversation turn.

        Unlike a normal turn there is no user prompt — the agent produced this on
        its own after a run_in_background job finished. It is stored with
        ``action='proactive_turn'`` and an empty prompt so the transcript renders
        it as an assistant-only message. Everything lives in the DB (no artifact
        file), the same as an enriched normal turn. Returns True when this call
        stored it, False when ``task_id`` was stored already. Raises
        ``BackingStoreError`` when it was not stored: this row is the only record
        of the reply.
        """
        now = _now()
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    INSERT INTO mesh_tasks (
                        id, session_id, machine_id, backend, action,
                        payload, status, prompt, reply_text, usage_json,
                        files_modified_json, created_at, updated_at, completed_at
                    ) VALUES (?, ?, ?, ?, 'proactive_turn', '{}', 'completed',
                              '', ?, ?, '[]', ?, ?, ?)
                    """,
                    (
                        task_id,
                        session_id,
                        machine_id,
                        backend,
                        reply_text,
                        json.dumps(usage) if usage else None,
                        now,
                        now,
                        now,
                    ),
                )
        # guard-unknown-ok: a known id is this same turn, stored already
        except sqlite3.Error as e:
            if "UNIQUE constraint failed: mesh_tasks.id" in str(e):
                logger.debug("event=db_record_proactive_duplicate task_id=%s", task_id)
                return False
            raise _turn_backing_error("record_proactive_turn", e, task_id=task_id) from e
        return True

    def record_audit_turn(
        self,
        task_id: str,
        session_id: str,
        machine_id: str | None,
        backend: str,
        action: str,
        payload: dict[str, Any],
        prompt: str,
        result: dict[str, Any],
        *,
        success: bool,
        error: str = "",
        strict: bool = False,
    ) -> None:
        """[A82 Stage 4d] Persist an ALREADY-TERMINAL protocol-0 audit turn
        (e.g. a watched-job notification record into an enrolled session) in ONE
        insert — never a claimable ``pending`` row, so no legacy carrier can pick
        it up as execution. Idempotent on the id; best-effort like the legacy
        record it replaces (an audit write, not an execution)."""
        now = _now()
        try:
            with self._managed_write("record_job_audit") if strict else self._write() as conn:
                if strict:
                    existing = conn.execute(
                        "SELECT session_id, action FROM mesh_tasks WHERE id=?", (task_id,)
                    ).fetchone()
                    if existing is not None and (
                        existing["session_id"] != session_id or existing["action"] != action
                    ):
                        raise ValueError("job audit identity collision")
                conn.execute(
                    """
                    INSERT OR IGNORE INTO mesh_tasks (
                        id, session_id, machine_id, backend, action, payload,
                        prompt, status, result, error, created_at, updated_at,
                        completed_at, reply_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        session_id,
                        machine_id,
                        backend,
                        action,
                        json.dumps(payload),
                        prompt,
                        "completed" if success else "failed",
                        json.dumps(result),
                        None if success else error,
                        now,
                        now,
                        now,
                        str(result.get("output") or "") if strict else None,
                    ),
                )
        except Exception as e:
            if strict:
                raise
            logger.warning("event=db_record_audit_turn_failed task_id=%s err=%s", task_id, e)

    def claim_task(self, task_id: str, node_id: str, *, quota: bool = False) -> bool:
        """Atomically claim a pending task. Returns True if claim succeeded.

        [A82 Stage 4e review F4 / Stage 8a] A pending legacy session EXECUTION
        row is never claimed — unconditionally, whatever the session's marker
        or the presence cache says: it is failed (terminal, visible, never
        re-offered) in this txn and ``LegacyExecutionRefusedError`` is raised
        after commit. Control rows and session-less one-offs claim as before."""
        from .turn_queue import LegacyExecutionRefusedError

        refused = False
        claimed = False
        try:
            with self._write() as conn:
                now = _now()
                placeholders = ",".join("?" * len(LEGACY_EXECUTION_ACTIONS))
                conn.execute(
                    f"""
                    UPDATE mesh_tasks
                    SET status = 'failed', completed_at = ?, updated_at = ?,
                        error = 'legacy_execution_refused: legacy session execution is retired'
                    WHERE id = ? AND status = 'pending' AND COALESCE(queue_protocol, 0) = 0
                      AND action IN ({placeholders}) AND session_id IS NOT NULL
                      AND session_id != ''
                    """,
                    (now, now, task_id, *LEGACY_EXECUTION_ACTIONS),
                )
                refused = conn.execute("SELECT changes()").fetchone()[0] > 0
                if not refused:
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET status = 'claimed', claimed_by = ?, claimed_at = ?, updated_at = ?,
                            claimer_incarnation = (SELECT incarnation_id FROM nodes WHERE node_id = ?)
                        WHERE id = ? AND status = 'pending' AND COALESCE(queue_protocol, 0) = 0
                          AND (action = 'quota_operation') = ?
                          AND (NOT ? OR machine_id = ?)
                        """,
                        (node_id, now, now, node_id, task_id, quota, quota, node_id),
                    )
                    claimed = conn.execute("SELECT changes()").fetchone()[0] > 0
        # guard-unknown-ok: read back this attempt's exact claim after uncertain commit
        except sqlite3.Error as e:
            # Not a lost race: False would tell the caller that someone else has it.
            failure = _turn_backing_error("claim_task", e, task_id=task_id)
            if claimed and isinstance(failure, OutcomeUnknownError):
                try:
                    row = self.get_task(task_id)
                except sqlite3.Error:
                    raise failure from e
                if (
                    row is not None
                    and row["status"] == "claimed"
                    and row["claimed_by"] == node_id
                    and row["claimed_at"] == now
                ):
                    return True
            raise failure from e
        if refused:  # committed above (terminal); refused outside the txn
            raise LegacyExecutionRefusedError(
                "legacy session execution is retired: session turns run on the managed turn queue",
                task_id=task_id,
                node_id=node_id,
            )
        return claimed

    def release_task(
        self, task_id: str, node_id: str, *, quota_incarnation: str | None = None
    ) -> bool:
        """Release a claimed task back to pending. Only succeeds if claimed_by matches.

        Returns True if the task was released. Used by workers on graceful shutdown
        and by the stale-claim reaper to reclaim orphaned tasks.
        """
        now = _now()
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'pending', claimed_by = NULL, claimed_at = NULL,
                        claimer_incarnation = NULL, updated_at = ?
                    WHERE id = ? AND claimed_by = ? AND status = 'claimed'
                      AND COALESCE(queue_protocol, 0) = 0
                      AND ((? IS NULL AND action <> 'quota_operation')
                           OR (action = 'quota_operation' AND claimer_incarnation = ?))
                    """,
                    (now, task_id, node_id, quota_incarnation, quota_incarnation),
                )
                return conn.execute("SELECT changes()").fetchone()[0] > 0
        except Exception as e:
            logger.warning("event=db_release_task_failed task_id=%s err=%s", task_id, e)
            return False

    def release_node_claims(self, node_id: str) -> list[str]:
        """Release all claimed tasks for node_id back to pending. Returns released task ids.

        Called when a node re-registers (startup sweep). A re-registering node
        means a new process started — any claims from the previous process are
        orphaned and must be returned to the queue so another worker can pick
        them up. This is the fast-path complement to list_stale_claims: it fires
        immediately on restart rather than waiting for the reaper lease to expire.
        """
        now = _now()
        try:
            with self._write() as conn:
                rows = conn.execute(
                    "SELECT id FROM mesh_tasks WHERE claimed_by = ? AND status = 'claimed' AND COALESCE(queue_protocol, 0) = 0 AND action <> 'quota_operation'",
                    (node_id,),
                ).fetchall()
                task_ids = [r[0] for r in rows]
                if task_ids:
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET status = 'pending', claimed_by = NULL, claimed_at = NULL,
                            claimer_incarnation = NULL, updated_at = ?
                        WHERE claimed_by = ? AND status = 'claimed' AND COALESCE(queue_protocol, 0) = 0 AND action <> 'quota_operation'
                        """,
                        (now, node_id),
                    )
                return task_ids
        except Exception as e:
            logger.warning("event=db_release_node_claims_failed node_id=%s err=%s", node_id, e)
            return []

    def release_superseded_managed_grants(self, node_id: str, incarnation_id: str) -> list[str]:
        """[A82 Stage 4e, A83 "restart cannot reuse an old grant"] The node
        re-registered under ``incarnation_id``: every managed grant a PREVIOUS
        incarnation minted that never STARTED (``claimed``) is dead. Release each
        through the token-fenced ``release_turn`` (prompt preserved, token /
        carrier / incarnation cleared, an operator-cancelled attempt ends
        ``cancelled``), so a replayed old grant can start nothing. Nothing was
        invoked: the carrier invokes only after a committed start. Started rows
        stay with the Stage-3 recovery machinery. Bounded by the node's claims."""
        rows = (
            self._conn()
            .execute(
                "SELECT id, claim_token FROM mesh_tasks WHERE queue_protocol = 1 "
                "AND status = 'claimed' AND claimed_by = ? "
                "AND (claim_incarnation IS NULL OR claim_incarnation != ?) LIMIT 100",
                (node_id, incarnation_id),
            )
            .fetchall()
        )
        released: list[str] = []
        for r in rows:
            try:
                if self.release_turn(str(r["id"]), str(r["claim_token"])):
                    released.append(str(r["id"]))
            except Exception as e:  # noqa: BLE001 — raced; the new carrier's reconciler is the fallback
                logger.debug("event=superseded_grant_release_failed task_id=%s err=%s", r["id"], e)
        return released

    @staticmethod
    def _parse_dt(value: Any) -> datetime | None:
        """Normalize stored timestamps to the claim reaper's legacy naive UTC clock."""
        if not value:
            return None
        raw = str(value)
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            try:
                # The old writer allowed non-padded components; these values were UTC.
                dt = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=UTC)
            except ValueError:
                return None
        if dt.tzinfo is not None:
            return dt.astimezone(UTC).replace(tzinfo=None)
        return dt

    @classmethod
    def _stale_online_claim_reason(
        cls,
        row: sqlite3.Row | dict[str, Any],
        now: datetime,
        live_state_max_age_sec: int,
        active_task_max_runtime_sec: int,
    ) -> str | None:
        live_raw = row["live_state"] if "live_state" in row.keys() else None
        updated_raw = (
            row["live_state_updated_at"] if "live_state_updated_at" in row.keys() else None
        )
        if not live_raw or not updated_raw:
            # Compatibility for old workers: without live_state, online still
            # means unknown. Offline/incarnation checks remain active.
            return None

        updated = cls._parse_dt(updated_raw)
        if updated is None or (now - updated).total_seconds() > live_state_max_age_sec:
            return None

        try:
            live = json.loads(live_raw) if isinstance(live_raw, str) else (live_raw or {})
        except Exception:
            return None
        if not isinstance(live, dict):
            return None

        task_id = row["id"]
        active_ids = set(str(t) for t in (live.get("active_tasks") or []))
        details = live.get("active_task_details") or {}
        if isinstance(details, list):
            details = {
                str(item.get("task_id")): item
                for item in details
                if isinstance(item, dict) and item.get("task_id")
            }
        elif not isinstance(details, dict):
            details = {}

        if str(task_id) not in active_ids and str(task_id) not in details:
            return "missing_from_live_state"

        max_runtime = max(0, int(active_task_max_runtime_sec or 0))
        if max_runtime <= 0:
            return None

        detail = details.get(str(task_id)) if isinstance(details, dict) else None
        started_raw = detail.get("started_at") if isinstance(detail, dict) else None
        started = cls._parse_dt(started_raw) or cls._parse_dt(row["claimed_at"])
        if started is not None and (now - started).total_seconds() > max_runtime:
            return "active_task_over_max_runtime"
        return None

    @classmethod
    def _claim_staleness_reason(
        cls,
        r: sqlite3.Row | dict[str, Any],
        now: datetime,
        lease_sec: int,
        live_state_max_age_sec: int,
        active_task_max_runtime_sec: int,
    ) -> str | None:
        """The single node-truth predicate shared by the protocol-0 claim reaper
        (:func:`list_stale_claims`) and the protocol-1 managed-child reaper
        (:func:`list_stale_managed_children`). A claim is stale iff ``claimed_at``
        is older than ``lease_sec`` AND one of: the claiming node is missing /
        offline / restarted-in-place (incarnation mismatch) / reports fresh
        live_state that no longer lists the task / the task exceeded the active
        hard runtime cap. Row MUST carry ``claimed_at`` + the ``node_status`` /
        ``node_incarnation_id`` / ``claimer_incarnation`` / ``live_state`` columns.
        Keeping ONE predicate guarantees the two reapers never diverge."""
        claimed_dt = cls._parse_dt(r["claimed_at"])
        if claimed_dt is None:
            return None
        if (now - claimed_dt).total_seconds() <= lease_sec:
            return None
        node_status = r["node_status"]
        if node_status is None:
            return "node_missing"
        if node_status == "offline":
            return "node_offline"
        if node_status == "online":
            if (
                r["claimer_incarnation"] is not None
                and r["node_incarnation_id"] is not None
                and r["node_incarnation_id"] != r["claimer_incarnation"]
            ):
                return "incarnation_mismatch"
            return cls._stale_online_claim_reason(
                r,
                now,
                live_state_max_age_sec,
                active_task_max_runtime_sec,
            )
        return None

    def _stale_claim_page(
        self,
        scan: str,
        candidates_sql: str,
        params: tuple[Any, ...],
        *,
        lease_sec: int,
        live_state_max_age_sec: int,
        active_task_max_runtime_sec: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Examine the next ``limit`` candidates of ``scan`` and return the stale ones.

        The staleness predicate runs in Python, so ``LIMIT`` bounds the rows it
        examines, not the rows it accepts. Each pass therefore continues after the
        last examined claim, in ``(claimed_at, id)`` order, and wraps at the end.
        A lap ignores claims made after it began, so arrivals cannot prolong it.

        Bound: N candidates are all examined within ``ceil(N/limit)`` passes of a
        process start, and within ``2 * ceil(N/limit)`` passes of any other moment
        (finish the current lap, then one more), whatever arrives meanwhile.
        A pass runs at most four SELECTs and returns no payload or result column.
        SQLite still visits the index entries of all live claims to order them.

        The place is held in memory. A new process starts after a random candidate,
        so one that keeps restarting does not re-examine the same prefix each time.
        A failed pass raises and keeps its place.
        """
        size = max(1, int(limit))
        columns = (
            "t.id, t.session_id, t.flow_run_id, t.claimed_by, t.claimed_at, t.claimer_incarnation"
        )

        def page(after: tuple[str, str], ceiling: str, count: int, *bounds: str) -> list[Any]:
            through = f"AND ({_REAPER_CLAIM_ORDER}, t.id) <= (?, ?) " if bounds else ""
            return conn.execute(
                f"SELECT {columns}, {_REAPER_CLAIM_ORDER} AS claim_order {candidates_sql} "
                f"AND ({_REAPER_CLAIM_ORDER}, t.id) > (?, ?) AND {_REAPER_CLAIM_ORDER} <= ? "
                f"{through}ORDER BY claim_order, t.id LIMIT ?",
                (*params, *after, ceiling, *bounds, count),
            ).fetchall()

        with self.read_snapshot():
            conn = self._conn()
            now_text = _now()
            lap = self._reaper_laps.get(scan)
            if lap is None:
                start = conn.execute(
                    f"SELECT {_REAPER_CLAIM_ORDER}, t.id {candidates_sql} ORDER BY random() LIMIT 1",
                    params,
                ).fetchone()
                lap = ((start[0], start[1]) if start else _REAPER_LAP_START, now_text)
            after, ceiling = lap
            if after == _REAPER_LAP_START:
                ceiling = now_text
            rows = page(after, ceiling, size)
            if len(rows) < size and after != _REAPER_LAP_START:
                # End of the lap: fill the page from the start of the next one, up to
                # where this pass began.
                ceiling = now_text
                rows += page(_REAPER_LAP_START, ceiling, size - len(rows), *after)
            node_ids = sorted({str(r["claimed_by"]) for r in rows if r["claimed_by"] is not None})
            nodes = {
                n["node_id"]: n
                for n in conn.execute(
                    "SELECT node_id, status, incarnation_id, live_state_updated_at, "
                    "CASE WHEN length(CAST(live_state AS BLOB)) <= ? THEN live_state END AS live_state, "
                    "length(CAST(live_state AS BLOB)) AS live_state_bytes "
                    f"FROM nodes WHERE node_id IN ({','.join('?' * len(node_ids))})",
                    (_REAPER_LIVE_STATE_MAX_BYTES, *node_ids),
                ).fetchall()
            }
        position = (
            (rows[-1]["claim_order"], rows[-1]["id"]) if len(rows) == size else _REAPER_LAP_START
        )
        self._reaper_laps[scan] = (position, ceiling)

        for node in nodes.values():
            if (node["live_state_bytes"] or 0) > _REAPER_LIVE_STATE_MAX_BYTES:
                # Without its report an online node's claims count as live.
                logger.warning(
                    "event=reaper_live_state_oversized scan=%s node_id=%s bytes=%d",
                    scan,
                    node["node_id"],
                    node["live_state_bytes"],
                )
        # The legacy parser returns naive UTC for subtraction.
        now = datetime.now(UTC).replace(tzinfo=None)
        stale: list[dict[str, Any]] = []
        for row in rows:
            claim = dict(row)
            del claim["claim_order"]
            node = nodes.get(claim["claimed_by"])
            try:
                reason = self._claim_staleness_reason(
                    {
                        **claim,
                        "node_status": node["status"] if node else None,
                        "node_incarnation_id": node["incarnation_id"] if node else None,
                        "live_state": node["live_state"] if node else None,
                        "live_state_updated_at": node["live_state_updated_at"] if node else None,
                    },
                    now,
                    lease_sec,
                    live_state_max_age_sec,
                    active_task_max_runtime_sec,
                )
            except (TypeError, ValueError, OverflowError) as e:
                # One malformed node report must not block the other candidates.
                logger.warning(
                    "event=reaper_claim_unreadable scan=%s task_id=%s err=%s", scan, claim["id"], e
                )
                continue
            if reason:
                stale.append({**claim, "_stale_reason": reason})
        return stale

    def list_stale_claims(
        self,
        lease_sec: int = 300,
        *,
        live_state_max_age_sec: int = 90,
        active_task_max_runtime_sec: int = 1800,
        limit: int = _REAPER_SCAN_BATCH,
    ) -> list[dict[str, Any]]:
        """Return claimed tasks whose claim has expired, from the next bounded page
        of candidates (see :meth:`_stale_claim_page`). Raises ``BackingStoreError``
        when the scan fails; an empty list always means "nothing stale in this page".

        A claim is stale when:
        - `claimed_at` is older than `lease_sec` seconds ago, AND one of:
          - the claiming node no longer exists in the nodes table, OR
          - the claiming node is offline (missed heartbeats), OR
          - the claiming node is online but its current incarnation_id differs
            from claimer_incarnation (node restarted in-place — new process,
            same node_id, same online status — the dead process's claim is
            orphaned and will never complete).
          - the claiming node has fresh live_state and the task is not in that
            live_state's active task set.
          - the task is still active in fresh live_state but has exceeded the
            active-task hard runtime cap.

        The incarnation mismatch condition catches the PM2-restart gap that the
        offline-only check misses: the old process is SIGKILLed, the new process
        re-registers within seconds (online again), so the orphaned claim never
        becomes offline → was stuck forever before this fix.
        """
        try:
            return self._stale_claim_page(
                "claims",
                "FROM mesh_tasks t WHERE t.status = 'claimed' AND t.claimed_at IS NOT NULL "
                "AND COALESCE(t.queue_protocol, 0) = 0 AND t.action <> 'quota_operation'",
                (),
                lease_sec=lease_sec,
                live_state_max_age_sec=live_state_max_age_sec,
                active_task_max_runtime_sec=active_task_max_runtime_sec,
                limit=limit,
            )
        except sqlite3.Error as e:
            raise _turn_backing_error("list_stale_claims", e) from e

    def list_stale_managed_children(
        self,
        lease_sec: int = 300,
        *,
        live_state_max_age_sec: int = 90,
        active_task_max_runtime_sec: int = 1800,
        limit: int = _REAPER_SCAN_BATCH,
    ) -> list[dict[str, Any]]:
        """[A84 TASK 6 — lost-carrier reaper] The protocol-1 analog of
        :func:`list_stale_claims`: managed Case worker children of an **open,
        outbox-mode** Case that are still in a live state (``claimed`` / ``running``
        / ``recovery_required``) but whose carrier is provably gone/stale by the
        EXACT same node-truth predicate (``_claim_staleness_reason``). Such a child
        has lost its terminal report — without a backstop its Case Manager waits
        forever — so the reaper synthesizes its terminal through the atomic outbox
        seam (:func:`synthesize_managed_terminal`).

        Started OpenCode attempts enter recovery with their session slot held.
        Missing carrier telemetry is not a native stop observation.

        Bounded by ``limit`` candidates per pass, which continues where the last one
        stopped (see :meth:`_stale_claim_page`). A failed scan raises
        ``BackingStoreError``; it is never an empty result. Scopes to
        [A104] REQUESTED children (``sender_session_id`` set — someone's inbox is
        waiting on them) of a non-terminal Case; closed Cases are never touched. Returns ``{id, flow_run_id,
        _stale_reason}`` dicts (ids + reason only — no large result bodies loaded).
        """
        placeholders = ",".join("?" * len(self._CLOSED_STATUSES))
        try:
            stale = self._stale_claim_page(
                "managed_children",
                f"""
                FROM mesh_tasks t
                LEFT JOIN flow_runs f ON f.flow_run_id = t.flow_run_id
                WHERE t.queue_protocol = 1
                  AND t.status IN ('claimed', 'running', 'recovery_required')
                  AND t.claimed_at IS NOT NULL
                  AND (
                    (t.backend='opencode-server' AND t.status='running')
                    OR (
                      (t.backend!='opencode-server' OR t.status='claimed')
                      AND f.flow_run_id IS NOT NULL AND t.sender_session_id IS NOT NULL
                      AND COALESCE(f.status, '') NOT IN ({placeholders})
                    )
                  )
                """,
                tuple(self._CLOSED_STATUSES),
                lease_sec=lease_sec,
                live_state_max_age_sec=live_state_max_age_sec,
                active_task_max_runtime_sec=active_task_max_runtime_sec,
                limit=limit,
            )
        except sqlite3.Error as e:
            raise _turn_backing_error("list_stale_managed_children", e) from e
        return [
            {key: row[key] for key in ("id", "flow_run_id", "session_id", "_stale_reason")}
            for row in stale
        ]

    def synthesize_managed_terminal(
        self,
        task_id: str,
        *,
        reason: str = "carrier_lost",
        error_class: str = "carrier_lost",
    ) -> str:
        """[A84 TASK 6 — lost-carrier reaper] Synthesize a terminal (``failed``)
        outcome for a managed Case worker child whose carrier is provably gone, in
        the SAME atomic txn as the Case completion-outbox row — so the exactly-once
        outbox invariant fires identically to a real completion. Returns one of:
          * ``"synthesized"`` — this call flipped the live row terminal + wrote the
            outbox row;
          * ``"already_terminal"`` — a real result (or a prior synthesis) beat us;
            the row is already terminal (the FENCE: no second row, no double wake);
          * ``"skipped"`` — not a reapable managed row (missing / wrong protocol /
            not in a live state).

        FENCE against a late real result (ACCEPTANCE: synth → late result rejected):
        the row's ``claim_token`` is left UNTOUCHED, and the terminal flip is guarded
        to the live states. A late ``complete_turn`` with the carrier's own token
        therefore hits the idempotent-replay leg (OWN06: already terminal ⇒ equal
        result, no re-write, no second outbox row — ``INSERT OR IGNORE`` on the PK
        would no-op anyway); a foreign token is refused (OWN05). Idempotent re-scan:
        a second reaper pass sees the row terminal ⇒ ``already_terminal`` ⇒ no-op.
        ``effects_state='pending'`` mirrors ``complete_turn`` so the slice-1 effects
        consumer runs the same post-commit projection (task.finished / telemetry).
        """
        now = _now()
        synthetic = f"carrier_lost: {reason}"[:500]
        result_json = json.dumps(
            {
                "output": "",
                "errors": [synthetic],
                "synthesized_by": "lost_carrier_reaper",
            }
        )
        try:
            with self._write() as conn:
                row = conn.execute(
                    "SELECT id, status, queue_protocol, flow_run_id, session_id, backend "
                    "FROM mesh_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None or row["queue_protocol"] != 1:
                    return "skipped"
                cur_status = row["status"]
                from .turn_queue import TERMINAL_STATUSES

                if cur_status in TERMINAL_STATUSES:
                    # A real result (or a prior synthesis) already landed — fenced.
                    return "already_terminal"
                if cur_status not in ("claimed", "running", "recovery_required"):
                    return "skipped"
                if row["backend"] == "opencode-server" and cur_status != "claimed":
                    if cur_status == "recovery_required":
                        return "skipped"
                    conn.execute(
                        """UPDATE mesh_tasks SET status='recovery_required', blocked_reason=?, updated_at=?
                           WHERE id=? AND status='running'""",
                        (
                            "OpenCode carrier unavailable or overdue. Awaiting native observation.",
                            now,
                            task_id,
                        ),
                    )
                    return "held"
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'failed', error = ?, error_class = ?,
                        result = COALESCE(result, ?),
                        completed_at = ?, updated_at = ?, blocked_attempts = 0,
                        effects_state = 'pending'
                    WHERE id = ? AND queue_protocol = 1
                      AND status IN ('claimed', 'running', 'recovery_required')
                    """,
                    (synthetic, error_class, result_json, now, now, task_id),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    # Lost the state race to a concurrent real terminal — fenced.
                    return "already_terminal"
                # Session audit parity with complete_turn (append-only).
                if row["session_id"]:
                    conn.execute(
                        "INSERT INTO task_events (session_id, task_id, timestamp, "
                        "success, execution_time, error) VALUES (?, ?, ?, 0, NULL, ?)",
                        (row["session_id"], task_id, now, synthetic),
                    )
                # The load-bearing half: the durable Case completion-outbox row, in
                # THIS same txn, through the exact same seam as a real completion.
                self._record_case_child_outbox(
                    conn,
                    task_id,
                    row["flow_run_id"],
                    "failed",
                    now,
                )
                return "synthesized"
        except Exception as e:
            raise _turn_backing_error("synthesize_managed_terminal", task_id=task_id, err=e)

    def complete_task(
        self,
        task_id: str,
        result: dict[str, Any],
        artifact_path: str | None = None,
    ) -> bool:
        """Mark a claimed task as completed and store the ExecutionResult. True only
        when the write committed, as in :meth:`fail_task`."""
        now = _now()
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'completed', result = ?, artifact_path = COALESCE(?, artifact_path),
                        completed_at = ?, updated_at = ?
                    WHERE id = ? AND COALESCE(queue_protocol, 0) = 0
                    """,
                    (json.dumps(result), artifact_path, now, now, task_id),
                )
            return True
        except Exception as e:
            logger.warning("event=db_complete_task_failed task_id=%s err=%s", task_id, e)
        return False

    def fail_task(
        self,
        task_id: str,
        error: str,
        status: str = "failed",
        result: dict[str, Any] | None = None,
        artifact_path: str | None = None,
        only_if_claimed_by: str | None = None,
        only_if_open: bool = False,
    ) -> bool:
        """Mark a task as failed. status can be 'failed' or 'failed_node_offline'.
        With ``only_if_claimed_by`` nothing is written (False) unless that node
        still holds the claim; with ``only_if_open``, unless the row is still
        pending, claimed or running.

        Returns True only when the UPDATE committed. Callers that must not
        claim recovery before a commit (detached-turn reconciliation) check the
        return value; the legacy best-effort callers may ignore it.
        """
        now = _now()
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = ?, error = ?, result = COALESCE(?, result),
                        artifact_path = COALESCE(?, artifact_path),
                        completed_at = ?, updated_at = ?
                    WHERE id = ? AND COALESCE(queue_protocol, 0) = 0
                      AND (? IS NULL OR (status = 'claimed' AND claimed_by = ?))
                      AND (NOT ? OR status IN ('pending', 'claimed', 'running'))
                    """,
                    (
                        status,
                        error,
                        json.dumps(result) if result is not None else None,
                        artifact_path,
                        now,
                        now,
                        task_id,
                        only_if_claimed_by,
                        only_if_claimed_by,
                        only_if_open,
                    ),
                )
                guarded = only_if_claimed_by or only_if_open
                if guarded and not conn.execute("SELECT changes()").fetchone()[0]:
                    return False
            return True
        except sqlite3.Error as e:
            logger.warning("event=db_fail_task_failed task_id=%s err=%s", task_id, e)
            return False

    # ================================================================== #
    # A82 Stage 2 — STRICT managed (protocol-1) turn helpers.
    #
    # These are a DISTINCT path from the legacy protocol-0 helpers above
    # (A82 §15 decision 2). They:
    #   * operate ONLY on `queue_protocol = 1` rows;
    #   * carry ownership / claim-token / status COMPARE-AND-SWAP predicates;
    #   * RAISE typed `TurnQueueError`s (they do NOT swallow a losing write the
    #     way legacy complete_task/fail_task do);
    #   * commit terminal status + native-id + active-identity ATOMICALLY in one
    #     transaction (design §6).
    # Legacy `complete_task` / `fail_task` above are UNCHANGED — their callers
    # keep the existing swallowing behavior.
    # ================================================================== #

    def enqueue_turn(
        self,
        task_id: str | None = None,
        session_id: str = "",
        backend: str | None = None,
        action: str = "resume_session",
        payload: dict[str, Any] | None = None,
        *,
        body: str | None = None,
        operation_id: str | None = None,
        turn_source: str = "system",
        turn_kind: str = "instruction",
        sender_session_id: str | None = None,
        sender_capability_hash: str | None = None,
        requester_session_id: str | None = None,
        actor_identity: str | None = None,
        expected_deliverable: str | None = None,
        idempotency_scope: str | None = None,
        idempotency_key: str | None = None,
        admission_hash: str | None = None,
        coalesce_key: str | None = None,
        flow_run_id: str | None = None,
        machine_id: str | None = None,
        parent_task_id: str | None = None,
        not_before: str | None = None,
        expires_at: str | None = None,
        require_enrolled: bool = False,
        lineage_token: str | None = None,
        lineage_lease_sec: float = 30.0,
        producer_token: str | None = None,
        producer_meta: dict[str, Any] | None = None,
        inbox_message_ids: list[str] | None = None,
        idle_only: bool = False,
        external_waiting: int = 0,
        fleet_cap: int | None = None,
        per_session_cap: int | None = None,
        deadline_sec: float | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> "TurnAdmission":
        """Admit a MANAGED (protocol-1) turn in ONE bounded transaction
        (design §4 + §8; A82 Stage 4a).

        Order inside the transaction:
          1. Durable idempotency — a matching (scope, key) with the SAME
             admission hash returns the EXISTING row's id + current status/
             revision (replay, even after edit/withdraw/close or a full queue);
             the same key with a DIFFERENT hash raises `OwnershipConflictError`
             (409). An absent hash is derived from the canonical request.
          2. Active coalesce — an internal producer's `coalesce_key` that
             already names an open row returns that row (never for human turns).
          3. Recipient validation — with `require_enrolled` the session row must
             exist, carry the durable enrollment marker and not be closed.
          4. Capacity — fleet queued+pending managed rows + `external_waiting`
             (legacy occupancy of the SAME shared allowance) < `fleet_cap`
             (`config.system.max_queue_size`), per-session queued+pending <
             `per_session_cap` (20), stored intent bytes <= 2 MiB/row and the
             fleet persisted `intent_bytes` sum <= 100 MiB.
          5. Per-session monotonic sequence + insert (`queue_protocol=1`,
             `status='queued'`, explicit Case `flow_run_id`, `intent_bytes`).
        The acknowledgement (`TurnAdmission`, a str equal to the turn id) is
        built only after COMMIT; any failure raises a typed error (429/413/409/
        422/503) and nothing is acknowledged.

        [A82 Stage 4c] ``producer_token`` (a Case continuation token id) is
        linked to the admitted turn in the SAME transaction (every branch —
        fresh, replay, coalesce); a token that cannot link rolls the admission
        back (`_link_producer_token`).

        [A82 Stage 4d] ``idle_only`` (optional automation — cache heartbeat)
        refuses a fresh insert with 409 unless the session is idle by the
        ledger (`_session_idle_for_optional_turn`), inside the same txn.

        Convenience form (producers/tests): `body=` alone builds the payload,
        `operation_id=` is the idempotency key, `task_id`/`backend` default to a
        fresh id / the session's backend. `queue_protocol` is SERVER-OWNED.

        With ``connection`` the admission is part of the caller's open managed write:
        the acknowledgement stands only once that commits."""
        from .turn_queue import (
            ADMISSION_DEADLINE_SEC,
            MAX_INTENT_BYTES_FLEET,
            MAX_INTENT_BYTES_PER_ROW,
            PER_SESSION_WAITING_CAP,
            TurnAdmission,
        )

        sid = (session_id or "").strip()
        if not sid:
            raise MalformedTurnError("managed turn requires a session_id")
        if actor_identity is not None and (not actor_identity.strip() or len(actor_identity) > 256):
            raise MalformedTurnError("invalid human actor identity", session_id=sid)
        if payload is None:
            if body is None:
                raise MalformedTurnError("managed turn requires a body or payload", session_id=sid)
            payload = {"prompt": body}
        if not isinstance(payload, dict):
            raise MalformedTurnError("managed turn payload must be an object", session_id=sid)
        prompt: str | None = (
            body
            if body is not None
            else (payload.get("prompt") if isinstance(payload.get("prompt"), str) else None)
        )
        if coalesce_key is not None and turn_source == "human":
            # design §3: a coalesce key is never used to merge human instructions.
            raise MalformedTurnError("human turns cannot carry a coalesce_key", session_id=sid)
        if idempotency_key is None and operation_id is not None:
            idempotency_key = operation_id
        if idempotency_key is not None and idempotency_scope is None:
            idempotency_scope = f"{turn_source}:{sid}"
        if admission_hash is None:
            admission_hash = _canonical_admission_hash(
                {
                    "session_id": sid,
                    "action": action,
                    "turn_kind": turn_kind,
                    "prompt": prompt,
                    "flow_run_id": flow_run_id,
                    "coalesce_key": coalesce_key,
                }
            )
        try:
            payload_json = json.dumps(payload)
        except (TypeError, ValueError) as e:
            raise MalformedTurnError(f"managed turn payload is not JSON: {e}", session_id=sid)
        intent_bytes = len(payload_json.encode("utf-8")) + (
            len(prompt.encode("utf-8")) if prompt is not None else 0
        )
        if intent_bytes > MAX_INTENT_BYTES_PER_ROW:
            raise ByteCapError(
                "stored intent exceeds the per-row cap",
                session_id=sid,
                intent_bytes=intent_bytes,
                cap=MAX_INTENT_BYTES_PER_ROW,
            )
        if fleet_cap is None:
            from config import config as _cfg

            fleet_cap = int(_cfg.system.max_queue_size)
        per_cap = PER_SESSION_WAITING_CAP if per_session_cap is None else int(per_session_cap)
        deadline = ADMISSION_DEADLINE_SEC if deadline_sec is None else float(deadline_sec)
        new_id = task_id or f"turn_{uuid.uuid4().hex[:12]}"
        now = _now()
        admitted: dict[str, Any] | None = None
        try:
            with self._joined(connection, "enqueue_turn", deadline) as conn:
                # [#475] An app run's session runs the turn it was created with and no
                # other, whoever asks. The run's own admission records the session as
                # the run's only after this call.
                if conn.execute(
                    "SELECT 1 FROM inference_run_attempts WHERE session_id = ?", (sid,)
                ).fetchone():
                    raise ScopeForbiddenError(
                        "an app run's session takes no other turn", session_id=sid
                    )
                # Revalidate even on replay: the credential or recipient may
                # change while the request waits for the write reservation.
                if turn_source == "agent" or sender_session_id is not None:
                    if turn_source != "agent" or not sender_session_id or flow_run_id:
                        raise ScopeForbiddenError("agent instructions require standalone admission")
                    sender = _mesh_sender_principal(conn, sender_capability_hash or "")
                    if sender["sender_session_id"] != sender_session_id:
                        raise InvalidCredentialError("sender capability does not match sender")
                    target = conn.execute(
                        "SELECT owner_user_id, status FROM sessions WHERE session_id = ?", (sid,)
                    ).fetchone()
                    _require_mesh_peer(sender, sid, target)
                # 1. Idempotency resolution (design §4 step 1).
                if idempotency_key is not None:
                    existing = conn.execute(
                        """
                        SELECT id, status, revision, admission_hash, queue_sequence,
                               lineage_state
                        FROM mesh_tasks
                        WHERE queue_protocol = 1 AND idempotency_scope IS ?
                          AND idempotency_key = ?
                        """,
                        (idempotency_scope, idempotency_key),
                    ).fetchone()
                    if existing is not None:
                        if existing["admission_hash"] not in (None, admission_hash):
                            raise OwnershipConflictError(
                                "idempotency key reused with a different original "
                                "request (design §4)",
                                task_id=existing["id"],
                            )
                        admitted = {
                            "task_id": existing["id"],
                            "status": existing["status"],
                            "revision": existing["revision"],
                            "queue_sequence": existing["queue_sequence"],
                            "idempotent_replay": True,
                            "coalesced": False,
                            "lineage_pending": existing["lineage_state"] == "pending",
                        }
                # 2. Active coalesce (internal producers only, design §3/§7).
                if admitted is None and coalesce_key is not None:
                    existing = conn.execute(
                        """
                        SELECT id, status, revision, queue_sequence FROM mesh_tasks
                        WHERE queue_protocol = 1 AND coalesce_key = ?
                          AND status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required')
                        """,
                        (coalesce_key,),
                    ).fetchone()
                    if existing is not None:
                        admitted = {
                            "task_id": existing["id"],
                            "status": existing["status"],
                            "revision": existing["revision"],
                            "queue_sequence": existing["queue_sequence"],
                            "idempotent_replay": True,
                            "coalesced": True,
                        }
                        if turn_source in ("human", "operator"):
                            # [A82 Stage 4b final] A coalesced operator action
                            # is still an operator action: release the stop
                            # hold (same statement as a fresh admission).
                            _release_stop_hold(conn, sid, now)
                if admitted is None:
                    mesh_depth = 0
                    # 3. Canonical recipient + durable enrollment marker.
                    srow = conn.execute(
                        "SELECT backend, status, turn_queue_enrolled, owner_user_id, current_case_id, "
                        "case_role, access FROM sessions WHERE session_id = ?",
                        (sid,),
                    ).fetchone()
                    if require_enrolled:
                        if srow is None:
                            raise TurnNotFoundError("unknown session", session_id=sid)
                        if not srow["turn_queue_enrolled"]:
                            raise OwnershipConflictError(
                                "session is not enrolled in the managed turn queue",
                                session_id=sid,
                            )
                        if (srow["status"] or "") == "closed":
                            raise OwnershipConflictError(
                                "session is closed; admission refused",
                                session_id=sid,
                            )
                    if (
                        srow is not None
                        and srow["access"] is not None
                        and (flow_run_id or expected_deliverable is not None)
                    ):
                        # [#475] A Case turn or a delegated assignment would add
                        # role text and authority to a restricted session.
                        raise ScopeForbiddenError(
                            "a restricted session takes no Case or delegated assignment",
                            session_id=sid,
                        )
                    if turn_source == "agent" or sender_session_id is not None:
                        mesh_depth = _next_mesh_depth(conn, sender)
                        if mesh_depth > _agent_capacity.MAX_MESH_DEPTH:
                            raise ScopeForbiddenError("mesh delegation depth exhausted")
                        recent = conn.execute(
                            "SELECT COUNT(*) FROM mesh_tasks "
                            "WHERE queue_protocol = 1 AND turn_source = 'agent' "
                            "AND sender_session_id = ? AND created_at >= ?",
                            (
                                sender_session_id,
                                (datetime.now(tz=UTC) - timedelta(minutes=10)).isoformat(),
                            ),
                        ).fetchone()[0]
                        if int(recent) >= 30:
                            raise CapacityError("sender mesh fanout limit reached", retry_after=60)
                    elif requester_session_id:
                        # [A104 I2] The session that REQUESTED this work (a
                        # dispatch): persisted in the same column an agent send
                        # uses, so the terminal txn addresses the completion to
                        # it. Never self, never an unknown/closed session — those
                        # simply get no inbox addressing (admission proceeds).
                        req = conn.execute(
                            "SELECT status FROM sessions WHERE session_id = ?",
                            (requester_session_id,),
                        ).fetchone()
                        if (
                            requester_session_id != sid
                            and req is not None
                            and (req["status"] or "") not in ("closed", "cancelled")
                        ):
                            sender_session_id = requester_session_id
                    assignment_id = None
                    if expected_deliverable is not None:
                        case = conn.execute(
                            "SELECT status FROM flow_runs WHERE flow_run_id=?",
                            (flow_run_id,),
                        ).fetchone()
                        if (
                            not sender_session_id
                            or case is None
                            or case["status"] in self._CLOSED_STATUSES
                            or srow is None
                            or srow["case_role"] == "manager"
                            or sender_session_id != _case_latest_manager(conn, flow_run_id)
                        ):
                            raise ScopeForbiddenError(
                                "delegation requires the open Case's current Manager"
                            )
                        assignment_id = new_id
                    if turn_kind == "retry" and parent_task_id:
                        # A human B can commit after the producer's read-side
                        # A/B/R decision. Recheck under the SAME write
                        # transaction that assigns R its sequence and links its
                        # token; R must never land behind an earlier B.
                        decision = self.retry_decision(sid, parent_task_id)
                        if decision.action != "retry":
                            raise OwnershipConflictError(
                                "automatic retry was superseded before admission",
                                session_id=sid,
                                failed_task_id=parent_task_id,
                                decision=decision.action,
                            )
                    inherited = self._assignment_for_turn(
                        conn,
                        turn_kind,
                        sid,
                        idempotency_key,
                        inbox_message_ids,
                    )
                    if inherited is not None:
                        assignment_id = inherited["assignment_id"]
                        sender_session_id = inherited["requester_session_id"]
                        flow_run_id = inherited["case_id"]
                    if turn_kind == _agent_capacity.TURN_KIND:
                        # Commits with the turn: a crash before this leaves the
                        # approved request resumable, after it nothing to redo.
                        mesh_depth = _agent_capacity.consume_for_turn(
                            conn, idempotency_key, sid, sender_session_id
                        )
                    elif inbox_message_ids:
                        mesh_depth = max(
                            _agent_inbox.mesh_wake_depth(conn, sid, inbox_message_ids),
                            _agent_capacity.notice_depth(conn, inbox_message_ids),
                        )
                    elif turn_kind == "retry" and parent_task_id:
                        parent = conn.execute(
                            "SELECT mesh_depth FROM mesh_tasks WHERE id = ?", (parent_task_id,)
                        ).fetchone()
                        mesh_depth = int(parent["mesh_depth"]) if parent else 0
                    if (
                        turn_kind == "watched_job"
                        and idempotency_key
                        and idempotency_key.startswith("watched:")
                    ):
                        consumed = conn.execute(
                            "SELECT consumed_at FROM job_completion_effects WHERE job_id=?",
                            (idempotency_key[len("watched:") :],),
                        ).fetchone()
                        if consumed is not None and consumed["consumed_at"]:
                            raise OwnershipConflictError(
                                "watched job result already consumed",
                                reason="job_consumed",
                            )
                    if idle_only and not _session_idle_for_optional_turn(conn, sid):
                        # [A82 Stage 4d] Optional automation (heartbeat) is
                        # idle-only: never queued behind (or ahead of) real
                        # work, never into a held/closed session.
                        raise OwnershipConflictError(
                            "session is not idle; optional automation refused",
                            session_id=sid,
                            reason="not_idle",
                        )
                    row_backend = backend or (srow["backend"] if srow is not None else None)
                    if not row_backend:
                        raise MalformedTurnError("managed turn has no backend", session_id=sid)
                    # 4. Capacity, counted INSIDE the transaction (design §8).
                    # [#475] Run turns have their own room (``create_app_run``).
                    fleet = conn.execute(
                        f"""
                        SELECT COUNT(*) AS n, COALESCE(SUM(intent_bytes), 0) AS b
                        FROM mesh_tasks INDEXED BY idx_mesh_turns_session_open
                        WHERE {_MANAGED_OPEN_PREDICATE}
                          AND status IN ('queued', 'pending') AND turn_source IS NOT 'app'
                        """
                    ).fetchone()
                    people = turn_source != "app"
                    if people and int(fleet["n"]) + max(0, int(external_waiting)) + 1 > fleet_cap:
                        raise CapacityError(
                            "fleet waiting capacity reached",
                            session_id=sid,
                            managed_waiting=int(fleet["n"]),
                            legacy_waiting=int(external_waiting),
                            cap=fleet_cap,
                            retry_after=1,
                        )
                    if people and int(fleet["b"]) + intent_bytes > MAX_INTENT_BYTES_FLEET:
                        raise CapacityError(
                            "fleet stored-intent byte budget reached",
                            session_id=sid,
                            stored_bytes=int(fleet["b"]),
                            cap=MAX_INTENT_BYTES_FLEET,
                            retry_after=1,
                        )
                    per_session = conn.execute(
                        f"""
                        SELECT COUNT(*) FROM mesh_tasks INDEXED BY idx_mesh_turns_session_open
                        WHERE session_id = ? AND {_MANAGED_OPEN_PREDICATE}
                          AND status IN ('queued', 'pending')
                        """,
                        (sid,),
                    ).fetchone()[0]
                    if int(per_session) + 1 > per_cap:
                        raise CapacityError(
                            "per-session waiting capacity reached",
                            session_id=sid,
                            session_waiting=int(per_session),
                            cap=per_cap,
                            retry_after=1,
                        )
                    # 5. Allocate per-session monotonic sequence via the
                    # session-sequence index (ordered LIMIT 1, design §3).
                    seq_row = conn.execute(
                        """
                        SELECT queue_sequence FROM mesh_tasks
                        WHERE queue_protocol = 1 AND session_id = ?
                          AND queue_sequence IS NOT NULL
                        ORDER BY queue_sequence DESC LIMIT 1
                        """,
                        (sid,),
                    ).fetchone()
                    sequence = (int(seq_row[0]) + 1) if seq_row and seq_row[0] is not None else 1
                    if turn_source in ("human", "operator"):
                        # [A82 Stage 4b rework] An operator action releases the
                        # stop hold (legacy parity: the next send clears
                        # CANCELLED); automation never does.
                        _release_stop_hold(conn, sid, now)
                    conn.execute(
                        """
                        INSERT INTO mesh_tasks (
                            id, session_id, machine_id, backend, action, payload, prompt,
                            status, parent_task_id, created_at, updated_at,
                            queue_protocol, queue_sequence, turn_source, actor_identity, sender_session_id,
                            turn_kind, idempotency_scope, idempotency_key, admission_hash,
                            revision, not_before, expires_at, coalesce_key, flow_run_id,
                            intent_bytes, lineage_state, lineage_token, lineage_lease_until, assignment_id,
                            mesh_depth
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?,
                                  1, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            new_id,
                            sid,
                            machine_id,
                            row_backend,
                            action,
                            payload_json,
                            prompt,
                            parent_task_id,
                            now,
                            now,
                            sequence,
                            turn_source,
                            actor_identity,
                            sender_session_id,
                            turn_kind,
                            idempotency_scope,
                            idempotency_key,
                            admission_hash,
                            not_before,
                            expires_at,
                            coalesce_key,
                            flow_run_id,
                            intent_bytes,
                            "pending" if lineage_token else None,
                            lineage_token,
                            _iso_in(lineage_lease_sec) if lineage_token else None,
                            assignment_id,
                            mesh_depth,
                        ),
                    )
                    if expected_deliverable is not None:
                        conn.execute(
                            "INSERT INTO delegated_assignments "
                            "(assignment_id,case_id,requester_session_id,worker_session_id,expected_deliverable,"
                            "active_turn_id,state,updated_at) VALUES (?,?,?,?,?,?,'active',?)",
                            (
                                new_id,
                                flow_run_id,
                                sender_session_id,
                                sid,
                                expected_deliverable,
                                new_id,
                                now,
                            ),
                        )
                    elif inherited is not None:
                        conn.execute(
                            "UPDATE delegated_assignments SET active_turn_id=?, state='active', "
                            "updated_at=? WHERE assignment_id=?",
                            (new_id, now, assignment_id),
                        )
                        if turn_kind == "watched_job":
                            conn.execute(
                                "UPDATE jobs SET assignment_result_turn_id=? WHERE id=?",
                                (new_id, inherited["job_id"]),
                            )
                    admitted = {
                        "task_id": new_id,
                        "status": "queued",
                        "revision": 1,
                        "queue_sequence": sequence,
                        "idempotent_replay": False,
                        "coalesced": False,
                        "lineage_pending": bool(lineage_token),
                    }
                if producer_token is not None:
                    _link_producer_token(
                        conn,
                        producer_token,
                        admitted["task_id"],
                        str(admitted["status"]),
                        producer_meta,
                        now,
                    )
                if turn_kind == "retry" and parent_task_id and not admitted["idempotent_replay"]:
                    # [A104] A retry of a failed wake carries that wake's messages.
                    _agent_inbox.inherit_retry(conn, parent_task_id, admitted["task_id"], now)
                if inbox_message_ids and not admitted["idempotent_replay"]:
                    # [A104 I4] The wake carries these inbox messages: claim them
                    # pending → delivered IN the admission txn (single-flight — a
                    # racing producer that lost any of them rolls back).
                    ids = sorted({str(m) for m in inbox_message_ids})
                    if _agent_inbox.deliver(conn, ids, admitted["task_id"], now) != len(ids):
                        raise OwnershipConflictError(
                            "inbox messages already claimed by another wake",
                            task_id=admitted["task_id"],
                        )
        except TurnQueueError:
            raise
        except sqlite3.IntegrityError as e:
            raise OwnershipConflictError(
                f"managed enqueue integrity conflict: {e}",
                task_id=new_id,
            )
        except Exception as e:
            raise _turn_backing_error("enqueue_turn", task_id=new_id, err=e)
        # COMMITTED — only now build the acknowledgement (design §3.4).
        assert admitted is not None
        return TurnAdmission(
            admitted["task_id"],
            status=admitted["status"],
            revision=admitted["revision"],
            queue_sequence=admitted["queue_sequence"],
            idempotent_replay=admitted["idempotent_replay"],
            coalesced=admitted["coalesced"],
            lineage_pending=bool(admitted.get("lineage_pending")),
        )

    def claim_turn_lineage(self, task_id: str, token: str, lease_sec: float = 30.0) -> bool:
        """[A82 Stage 4a rework 2] CAS-claim the durable "lineage pending" state
        of a QUEUED row for a recovery writer: only when its lease expired (the
        admitting writer died or stalled). Returns True if this token owns it."""
        now = _now()
        try:
            with self._managed_write("claim_turn_lineage") as conn:
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET lineage_token = ?, lineage_lease_until = ?, updated_at = ?
                    WHERE id = ? AND queue_protocol = 1 AND status = 'queued'
                      AND lineage_state = 'pending'
                      AND (lineage_lease_until IS NULL OR lineage_lease_until <= ?)
                    """,
                    (token, _iso_in(lease_sec), now, task_id, now),
                )
                return conn.execute("SELECT changes()").fetchone()[0] > 0
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("claim_turn_lineage", task_id=task_id, err=e)

    def finalize_turn_lineage(
        self,
        task_id: str,
        token: str,
        flow_run_id: str | None,
        metadata: dict[str, Any],
    ) -> bool:
        """[A82 Stage 4a rework 2] Commit Case membership + lineage metadata and
        clear the durable "lineage pending" state — a CAS on
        `status='queued' AND lineage_state='pending' AND lineage_token=token`.
        A lineage-pending row can never be activated, and an activated row is
        never lineage-pending, so a finalize can never write into an activated
        (frozen) payload. Returns True on commit; False ⇒ the caller lost the
        lease (a recovery writer owns it now) and must not assume success."""
        try:
            with self._managed_write("finalize_turn_lineage") as conn:
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET flow_run_id = ?, lineage_state = 'done', lineage_token = NULL,
                        lineage_lease_until = NULL, updated_at = ?,
                        payload = json_set(COALESCE(payload, '{}'), '$.metadata', json(?))
                    WHERE id = ? AND queue_protocol = 1 AND status = 'queued'
                      AND lineage_state = 'pending' AND lineage_token = ?
                    """,
                    (flow_run_id, _now(), json.dumps(metadata, default=str), task_id, token),
                )
                changed = conn.execute("SELECT changes()").fetchone()[0] > 0
                if changed:
                    conn.execute(
                        "UPDATE mesh_tasks SET intent_bytes = "
                        "COALESCE(length(CAST(payload AS BLOB)), 0) + "
                        "COALESCE(length(CAST(prompt AS BLOB)), 0) WHERE id = ?",
                        (task_id,),
                    )
                return changed
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("finalize_turn_lineage", task_id=task_id, err=e)

    def turn_lineage_owner(self, task_id: str) -> dict[str, Any] | None:
        """[A82 Stage 4a rework 3] (status, lineage_state, lineage_token) for the
        lease fence of the managed-lineage procedure."""
        row = (
            self._conn()
            .execute(
                "SELECT status, lineage_state, lineage_token FROM mesh_tasks "
                "WHERE id = ? AND queue_protocol = 1",
                (task_id,),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def turn_lineage_state(self, task_id: str) -> str | None:
        row = (
            self._conn()
            .execute(
                "SELECT lineage_state FROM mesh_tasks WHERE id = ? AND queue_protocol = 1",
                (task_id,),
            )
            .fetchone()
        )
        return row[0] if row else None

    def list_lineage_recovery(self, limit: int = 25) -> list[dict[str, Any]]:
        """[A82 Stage 4a rework 2] Queued lineage-pending rows whose writer lease
        expired (crash / stall). Bounded: waiting subset, LIMIT."""
        rows = (
            self._conn()
            .execute(
                """
            SELECT * FROM mesh_tasks
            WHERE queue_protocol = 1 AND status = 'queued' AND lineage_state = 'pending'
              AND (lineage_lease_until IS NULL OR lineage_lease_until <= ?)
            ORDER BY created_at ASC, id ASC LIMIT ?
            """,
                (_now(), max(0, int(limit))),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def existing_task_lineage(self, task_id: str) -> dict[str, str] | None:
        """[A82 Stage 4a rework 2] Lineage already written for ``task_id`` by an
        earlier (crashed) writer, so recovery never births a second Case:
        a flow_runs row created FOR the task (birth / dispatch record), else a
        Case membership link (join / attach). Index-served."""
        row = (
            self._conn()
            .execute(
                "SELECT flow_run_id FROM flow_runs WHERE task_id = ? ORDER BY created_at LIMIT 1",
                (task_id,),
            )
            .fetchone()
        )
        if row is not None:
            return {"kind": "own_flow", "flow_run_id": row[0]}
        row = (
            self._conn()
            .execute(
                "SELECT flow_run_id FROM flow_links WHERE entity_type = 'task' AND entity_id = ? "
                "AND role = 'task' LIMIT 1",
                (task_id,),
            )
            .fetchone()
        )
        if row is not None:
            return {"kind": "member", "flow_run_id": row[0]}
        return None

    def managed_waiting_totals(self) -> dict[str, int]:
        """[A82 Stage 4a] Fleet managed queued+pending count and persisted
        stored-intent bytes (design §8). Bounded: served by the open-row partial
        index; the waiting subset itself is capped (count + bytes)."""
        row = (
            self._conn()
            .execute(
                f"""
            SELECT COALESCE(SUM(status IN ('queued', 'pending') AND turn_source IS NOT 'app'), 0) AS n,
                   COALESCE(SUM(CASE WHEN status IN ('queued', 'pending') AND turn_source IS NOT 'app'
                                     THEN intent_bytes ELSE 0 END), 0) AS b,
                   COALESCE(SUM(status = 'queued'), 0) AS q,
                   COALESCE(SUM(status = 'claimed' AND turn_source IS NOT 'app'), 0) AS c,
                   COALESCE(SUM(status = 'pending'), 0) AS p
            FROM mesh_tasks INDEXED BY idx_mesh_turns_session_open
            WHERE {_MANAGED_OPEN_PREDICATE} AND status IN ('queued', 'pending', 'claimed')
            """
            )
            .fetchone()
        )
        # [A82 Stage 7] ``claimed`` (granted, not started) is reported apart:
        # the shared legacy gate counts it, the admission caps do not.
        return {
            "count": int(row["n"]),
            "bytes": int(row["b"]),
            "queued": int(row["q"]),
            "claimed": int(row["c"]),
            "pending": int(row["p"]),
        }

    def managed_queued_bytes(self) -> int:
        """[A82 Stage 4a] Persisted stored-intent byte accounting for the waiting
        (queued+pending) managed subset — the figure admission enforces against
        `MAX_INTENT_BYTES_FLEET` inside its transaction (design §8)."""
        return self.managed_waiting_totals()["bytes"]

    def find_turn_by_idempotency(
        self,
        idempotency_scope: str | None,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        """[A82 Stage 4a] Read-only durable idempotency probe (index-served) so a
        producer can short-circuit a replay BEFORE side effects such as Case
        lineage writes. The admission transaction re-checks authoritatively."""
        row = (
            self._conn()
            .execute(
                """
            SELECT id, status, revision, admission_hash, queue_sequence
            FROM mesh_tasks
            WHERE queue_protocol = 1 AND idempotency_scope IS ? AND idempotency_key = ?
            """,
                (idempotency_scope, idempotency_key),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def select_eligible_turn_heads(
        self,
        limit: int = 25,
        now: str | None = None,
    ) -> list[dict[str, Any]]:
        """[A82 Stage 4a] Fair-scheduler head selection (design §5 step 1-2).

        Reads ONLY the bounded waiting subset (`idx_mesh_turns_waiting`; the
        whole subset is capped by the fleet waiting cap) and applies EVERY
        eligibility filter BEFORE the LIMIT: the row is its session's head (no
        earlier open managed row — a delayed/blocked head holds only its own
        session and a later request can never overtake it), no active slot
        holder, `not_before` reached, session enrolled / not paused / not
        closed. Ordered by acceptance time + stable id. Returns small summaries
        (no prompt/payload bodies); the caller fetches one full row at a time.

        [#475] People's turns come first. App runs fill what is left of ``limit``,
        and only runs that fit a free slot now, taken app by app."""
        ts = now or _now()
        conn = self._conn()
        eligible = f"""
            SELECT t.id, t.session_id, t.revision, t.queue_sequence, t.created_at,
                   t.expires_at, t.turn_source, t.machine_id, s.config_revision
            FROM mesh_tasks t INDEXED BY idx_mesh_turns_waiting
            JOIN sessions s ON s.session_id = t.session_id
            WHERE t.queue_protocol = 1 AND t.status = 'queued'
              AND (t.not_before IS NULL OR t.not_before <= ?)
              AND (t.blocked_until IS NULL OR t.blocked_until <= ?)
              AND (t.lineage_state IS NULL OR t.lineage_state != 'pending')
              AND s.turn_queue_enrolled = 1 AND s.turn_queue_paused = 0
              AND COALESCE(s.status, '') NOT IN ('closed', 'cancelled')
              AND s.turn_queue_hold IS NULL
              AND {_MANAGED_RETRY_GATE_SQL}
              AND ({_MANAGED_AUTOMATION_ROW_SQL} OR {_MANAGED_CASE_BINDING_GATE_SQL})
              AND NOT EXISTS (
                  SELECT 1 FROM mesh_tasks e
                  WHERE e.session_id = t.session_id
                    AND e.queue_protocol = 1
                    AND e.status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required')
                    AND e.queue_sequence < t.queue_sequence
              )
              AND NOT EXISTS (
                  SELECT 1 FROM mesh_tasks a
                  WHERE a.session_id = t.session_id
                    AND a.queue_protocol = 1 AND a.session_id IS NOT NULL
                    AND a.status IN ('pending', 'claimed', 'running', 'recovery_required')
              )
        """
        people = conn.execute(
            f"{eligible} AND t.turn_source IS NOT 'app' "
            "ORDER BY t.created_at ASC, t.id ASC LIMIT ?",
            (ts, ts, max(0, int(limit))),
        ).fetchall()
        heads = [dict(r) for r in people]
        room = max(0, int(limit)) - len(heads)
        if room:
            # [#475] Bounded by the waiting room of runs.
            runs = conn.execute(
                f"{eligible} AND t.turn_source = 'app' ORDER BY t.created_at ASC, t.id ASC",
                (ts, ts),
            ).fetchall()
            if runs:
                heads += _fitting_runs(conn, [dict(r) for r in runs])[:room]
        return heads

    def activate_prepared_turn(
        self,
        task_id: str,
        *,
        expected_revision: int,
        expected_config_revision: int,
        action: str,
        payload: dict[str, Any],
        machine_id: str | None,
        deadline_sec: float | None = None,
    ) -> str:
        """[A82 Stage 4a] Conditionally commit `queued -> pending` with the
        IMMUTABLE prepared execution payload + carrier assignment (design §5
        step 4). Preparation happened OUTSIDE this transaction; here only
        predicates are re-checked (no file/network/model work):

          * the row is still queued at `expected_revision` (else ``"stale"`` —
            re-prepare against the new revision; ``"gone"`` if no longer queued);
          * the session is enrolled, not paused, not closed, and its
            `config_revision` is unchanged (else ``"stale"`` / ``"ineligible"``);
          * the row is still its session's head and no slot holder exists
            (else ``"ineligible"``; the one-active index is the backstop);
          * the prepared payload fits the per-row cap (else ``"oversize"``,
            recorded as a bounded `blocked_reason`, row stays queued);
          * [A82 Stage 8a] no protocol-0 session EXECUTION row of the session
            is still claimed/running (else ``"blocked"``: reason
            ``legacy_work_draining: <id>`` + backoff, row stays queued).
        Returns ``"activated"`` on commit."""
        from .turn_queue import ADMISSION_DEADLINE_SEC, MAX_INTENT_BYTES_PER_ROW

        payload_json = json.dumps(payload)
        prepared_bytes = len(payload_json.encode("utf-8"))
        now = _now()
        deadline = ADMISSION_DEADLINE_SEC if deadline_sec is None else float(deadline_sec)
        try:
            with self._managed_write("activate_turn", deadline) as conn:
                row = conn.execute(
                    "SELECT session_id, status, revision, prompt, lineage_state FROM mesh_tasks "
                    "WHERE id = ? AND queue_protocol = 1",
                    (task_id,),
                ).fetchone()
                if row is None or row["status"] != "queued":
                    return "gone"
                if row["lineage_state"] == "pending":
                    return "ineligible"  # never activate before Case lineage
                if int(row["revision"]) != int(expected_revision):
                    return "stale"
                srow = conn.execute(
                    "SELECT status, turn_queue_enrolled, turn_queue_paused, config_revision, "
                    "turn_queue_hold FROM sessions WHERE session_id = ?",
                    (row["session_id"],),
                ).fetchone()
                if (
                    srow is None
                    or not srow["turn_queue_enrolled"]
                    or srow["turn_queue_paused"]
                    or (srow["status"] or "") in ("closed", "cancelled")
                    or srow["turn_queue_hold"]
                ):
                    # [A82 Stage 4b rework] `cancelled` = operator stop hold:
                    # nothing activates until an operator action releases it.
                    return "ineligible"
                if int(srow["config_revision"]) != int(expected_config_revision):
                    return "stale"
                # Revalidate the durable pause in THIS write transaction. A
                # pause or a newer pause event can land after head selection.
                allowed = conn.execute(
                    f"SELECT 1 FROM mesh_tasks t JOIN sessions s "
                    f"ON s.session_id = t.session_id WHERE t.id = ? "
                    f"AND {_MANAGED_RETRY_GATE_SQL} "
                    f"AND {_MANAGED_CASE_BINDING_GATE_SQL}",
                    (task_id,),
                ).fetchone()
                if allowed is None:
                    return "ineligible"
                blocker = conn.execute(
                    """
                    SELECT 1 FROM mesh_tasks e
                    WHERE e.session_id = ? AND e.queue_protocol = 1
                    AND e.status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required')
                      AND (e.queue_sequence < (SELECT queue_sequence FROM mesh_tasks WHERE id = ?)
                           OR e.status IN ('pending', 'claimed', 'running', 'recovery_required'))
                    LIMIT 1
                    """,
                    (row["session_id"], task_id),
                ).fetchone()
                if blocker is not None:
                    return "ineligible"
                # [#475] A run starts only into a free slot: counted here, so two
                # activations cannot both take the last one.
                run = conn.execute(
                    "SELECT r.app, r.max_parallel FROM inference_run_attempts a "
                    "JOIN inference_runs r ON r.run_id = a.run_id WHERE a.task_id = ?",
                    (task_id,),
                ).fetchone()
                if run is not None and not _RunSlots(conn).take(
                    machine_id, run["app"], run["max_parallel"]
                ):
                    return "ineligible"
                # [A82 Stage 8a] Cutover drain: a protocol-0 session EXECUTION
                # row still claimed/running (left by migration 43 to finish)
                # owns the session's process — no managed turn starts beside
                # it. Index-served; the head backs off with a visible reason.
                legacy = conn.execute(_LEGACY_EXEC_LIVE_SQL, (row["session_id"],)).fetchone()
                if legacy is not None:
                    _apply_turn_block(
                        conn,
                        task_id,
                        f"legacy_work_draining: {legacy[0]}",
                        cap_sec=_LEGACY_DRAIN_BACKOFF_CAP_SEC,
                    )
                    return "blocked"
                prompt_bytes = len((row["prompt"] or "").encode("utf-8"))
                if prepared_bytes + prompt_bytes > MAX_INTENT_BYTES_PER_ROW:
                    _apply_turn_block(
                        conn,
                        task_id,
                        f"prepared_payload_oversize bytes={prepared_bytes}",
                    )
                    return "oversize"
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'pending', activated_at = ?, updated_at = ?,
                        action = ?, payload = ?, machine_id = ?,
                        intent_bytes = ?, blocked_until = NULL,
                        blocked_reason = CASE WHEN blocked_reason LIKE 'backend_conflict:%'
                                         THEN blocked_reason ELSE NULL END,
                        blocked_attempts = CASE WHEN blocked_reason LIKE 'backend_conflict:%'
                                           THEN blocked_attempts ELSE 0 END
                    WHERE id = ? AND queue_protocol = 1 AND status = 'queued'
                      AND (lineage_state IS NULL OR lineage_state != 'pending')
                      AND revision = ?
                    """,
                    (
                        now,
                        now,
                        action,
                        payload_json,
                        machine_id,
                        prepared_bytes + prompt_bytes,
                        task_id,
                        int(expected_revision),
                    ),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    return "stale"
                return "activated"
        except TurnQueueError:
            raise
        except sqlite3.IntegrityError:
            return "ineligible"
        except Exception as e:
            raise _turn_backing_error("activate_prepared_turn", task_id=task_id, err=e)

    def mark_turn_blocked(self, task_id: str, reason: str) -> bool:
        """[A82 Stage 4a rework] A still-queued head that could not be activated
        gets a bounded reason AND an exponential, capped retry backoff
        (`blocked_until`), so it drops out of head selection until then and
        cannot monopolize the per-pass LIMIT (design §5.2: a blocked head holds
        only its own session). Returns True when the reason CHANGED (callers log
        only on a state change)."""
        try:
            with self._managed_write("mark_turn_blocked") as conn:
                return _apply_turn_block(conn, task_id, reason)
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("mark_turn_blocked", task_id=task_id, err=e)

    def count_slot_waiting_sessions(self) -> int:
        """[A82 Stage 4a rework] Sessions whose queued work waits ONLY on their
        own active slot holder (enrolled, unpaused, open). Their progress comes
        from a completion, which is hinted in-process but may commit in another
        process (out-of-process task server), so the scheduler rechecks them on
        a bounded backoff. Bounded by the waiting subset."""
        row = (
            self._conn()
            .execute(
                """
            SELECT COUNT(DISTINCT t.session_id)
            FROM mesh_tasks t INDEXED BY idx_mesh_turns_waiting
            JOIN sessions s ON s.session_id = t.session_id
            WHERE t.queue_protocol = 1 AND t.status = 'queued'
              AND s.turn_queue_enrolled = 1 AND s.turn_queue_paused = 0
              AND COALESCE(s.status, '') NOT IN ('closed', 'cancelled')
              AND s.turn_queue_hold IS NULL
              AND EXISTS (
                  SELECT 1 FROM mesh_tasks a
                  WHERE a.session_id = t.session_id
                    AND a.queue_protocol = 1 AND a.session_id IS NOT NULL
                    AND a.status IN ('pending', 'claimed', 'running', 'recovery_required')
              )
            """
            )
            .fetchone()
        )
        return int(row[0] or 0)

    def next_turn_wake_at(self, now: str | None = None) -> str | None:
        """[A82 Stage 4a rework] Earliest future time a queued row becomes
        time-eligible again (`not_before` / `blocked_until`), or None. Bounded:
        reads only the waiting subset (`idx_mesh_turns_waiting`)."""
        ts_now = now or _now()
        row = (
            self._conn()
            .execute(
                """
            SELECT MIN(w) FROM (
                SELECT CASE WHEN lineage_state = 'pending'
                            THEN COALESCE(lineage_lease_until, '')
                            ELSE max(COALESCE(not_before, ''), COALESCE(blocked_until, ''))
                       END AS w
                FROM mesh_tasks WHERE queue_protocol = 1 AND status = 'queued'
            ) WHERE w > ?
            """,
                (ts_now,),
            )
            .fetchone()
        )
        return row[0] if row and row[0] else None

    def activate_turn(self, task_id: str) -> bool:
        """Transition a managed head `queued -> pending` (design §5 activation).

        Stage 2 provides the atomic `queued -> pending` transition + activation
        timestamp only; the fair scheduler (eligible-head selection, config
        revalidation, expensive context preparation OUTSIDE the transaction) is
        Stage 4. The one-active-session partial unique index is the backstop:
        activating a second turn while a slot-holder exists raises the integrity
        conflict, surfaced as `OwnershipConflictError`. Returns True on
        transition."""
        now = _now()
        try:
            with self._write() as conn:
                # [A82 Stage 4a rework] Activation is also carrier assignment
                # (design §5): an unassigned row takes its session's pin, since
                # claim now requires an exact assignment match.
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'pending', activated_at = ?, updated_at = ?,
                        machine_id = COALESCE(machine_id, (
                            SELECT NULLIF(s.machine_id, '') FROM sessions s
                            WHERE s.session_id = mesh_tasks.session_id))
                    WHERE id = ? AND queue_protocol = 1 AND status = 'queued'
                      AND (lineage_state IS NULL OR lineage_state != 'pending')
                    """,
                    (now, now, task_id),
                )
                return conn.execute("SELECT changes()").fetchone()[0] > 0
        except sqlite3.IntegrityError as e:
            raise OwnershipConflictError(
                f"activation would create a second active slot: {e}",
                task_id=task_id,
            )
        except Exception as e:
            raise _turn_backing_error("activate_turn", task_id=task_id, err=e)

    def revise_turn(
        self,
        task_id: str,
        expected_revision: int,
        *,
        body: str | None = None,
        attachments: list[Any] | None = None,
        actor: str = "",
        max_edits: int = 20,
    ) -> dict[str, Any]:
        """Conditional edit of a QUEUED managed turn + bounded audit, in ONE
        transaction (design §4/§3 revision).

        Compare-and-swap on `id + queue_protocol=1 + status='queued' +
        revision=expected_revision`; a stale revision or a non-queued
        (consumed/withdrawn) turn raises `OwnershipConflictError` (409). The new
        revision row is inserted into `mesh_turn_revisions` ATOMICALLY with the
        bump — both commit or both roll back. Caps edits at `max_edits`
        (design §8). Cannot change recipient/source/Case/sequence."""
        now = _now()
        try:
            with self._managed_write("revise_turn") as conn:
                row = conn.execute(
                    "SELECT status, queue_protocol, revision FROM mesh_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None or row["queue_protocol"] != 1:
                    raise TurnNotFoundError("no managed turn to revise", task_id=task_id)
                if row["status"] != "queued":
                    raise OwnershipConflictError(
                        "only a queued turn is editable (consumption race)",
                        task_id=task_id,
                        status=row["status"],
                    )
                if row["revision"] != expected_revision:
                    raise OwnershipConflictError(
                        "stale revision",
                        task_id=task_id,
                        expected=expected_revision,
                        current=row["revision"],
                    )
                if expected_revision >= max_edits:
                    raise CapacityError(
                        "edit cap reached for this turn",
                        task_id=task_id,
                        max_edits=max_edits,
                    )
                new_rev = expected_revision + 1
                # An edit re-arms a blocked head (its backoff is cleared).
                sets = [
                    "revision = ?",
                    "updated_at = ?",
                    "blocked_until = NULL",
                    "blocked_attempts = 0",
                ]
                params: list[Any] = [new_rev, now]
                if body is not None:
                    sets.append("prompt = ?")
                    params.append(body)
                    # Keep the payload prompt mirror consistent for the edited body.
                    sets.append("payload = json_set(COALESCE(payload, '{}'), '$.prompt', ?)")
                    params.append(body)
                params.append(task_id)
                conn.execute(
                    f"UPDATE mesh_tasks SET {', '.join(sets)} "
                    f"WHERE id = ? AND queue_protocol = 1 AND status = 'queued' "
                    f"AND revision = {expected_revision}",
                    params,
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise OwnershipConflictError(
                        "revise lost the state race",
                        task_id=task_id,
                    )
                if body is not None:
                    # [A82 Stage 4a] Re-account the stored intent and hold the
                    # per-row + fleet byte caps (design §8: an edit cannot grow
                    # the budget beyond its cap). Raising rolls the edit back.
                    from .turn_queue import MAX_INTENT_BYTES_FLEET, MAX_INTENT_BYTES_PER_ROW

                    conn.execute(
                        "UPDATE mesh_tasks SET intent_bytes = "
                        "COALESCE(length(CAST(payload AS BLOB)), 0) + "
                        "COALESCE(length(CAST(prompt AS BLOB)), 0) WHERE id = ?",
                        (task_id,),
                    )
                    own = conn.execute(
                        "SELECT intent_bytes FROM mesh_tasks WHERE id = ?",
                        (task_id,),
                    ).fetchone()[0]
                    if int(own) > MAX_INTENT_BYTES_PER_ROW:
                        raise ByteCapError(
                            "edited intent exceeds the per-row cap",
                            task_id=task_id,
                            intent_bytes=int(own),
                            cap=MAX_INTENT_BYTES_PER_ROW,
                        )
                    total = conn.execute(
                        f"SELECT COALESCE(SUM(intent_bytes), 0) FROM mesh_tasks "
                        f"INDEXED BY idx_mesh_turns_session_open "
                        f"WHERE {_MANAGED_OPEN_PREDICATE} AND status IN ('queued', 'pending')"
                    ).fetchone()[0]
                    if int(total) > MAX_INTENT_BYTES_FLEET:
                        raise CapacityError(
                            "edit would exceed the fleet stored-intent budget",
                            task_id=task_id,
                            stored_bytes=int(total),
                            cap=MAX_INTENT_BYTES_FLEET,
                        )
                # Atomic audit row (design §3: inserted with the queued revision).
                conn.execute(
                    """
                    INSERT INTO mesh_turn_revisions
                        (task_id, revision, actor, change_kind, body,
                         attachments_json, created_at)
                    VALUES (?, ?, ?, 'edit', ?, ?, ?)
                    """,
                    (
                        task_id,
                        new_rev,
                        actor,
                        body,
                        json.dumps(attachments) if attachments is not None else None,
                        now,
                    ),
                )
                return {"id": task_id, "revision": new_rev, "status": "queued"}
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("revise_turn", task_id=task_id, err=e)

    def withdraw_turn(
        self,
        task_id: str,
        expected_revision: int | None = None,
        *,
        actor: str = "",
        audit_reason: str | None = None,
        void_lineage: bool = False,
        connection: sqlite3.Connection | None = None,
    ) -> bool:
        """Conditional withdrawal of a QUEUED managed turn + audit, ONE
        transaction (design §4). A queued withdrawal is a terminal
        `withdrawn` outcome — it NEVER becomes an execution failure (design §3).
        Only a queued row is withdrawable this way; a consumed turn requires
        cancellation/close (Stage 4). Returns True on withdrawal.

        [A82 Stage 4d] ``audit_reason`` (scheduler obsolete withdrawal): a
        ``watched_job`` notification's audit record is written in the SAME
        transaction — both or neither.

        [A82 Stage 6] ``void_lineage`` (operator withdrawal): a WRITTEN Case
        lineage (``done``) is also marked ``void`` — same rule as session close —
        so the caller / scheduler sweep voids the Case link of a turn that will
        never run, preserving an accurate dispatch history for the parent Case."""
        now = _now()
        try:
            with self._joined(connection, "withdraw_turn") as conn:
                row = conn.execute(
                    "SELECT status, queue_protocol, revision FROM mesh_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None or row["queue_protocol"] != 1:
                    raise TurnNotFoundError("no managed turn to withdraw", task_id=task_id)
                if row["status"] != "queued":
                    raise OwnershipConflictError(
                        "only a queued turn is withdrawable here",
                        task_id=task_id,
                        status=row["status"],
                    )
                if expected_revision is not None and row["revision"] != expected_revision:
                    raise OwnershipConflictError(
                        "stale revision on withdraw",
                        task_id=task_id,
                        expected=expected_revision,
                        current=row["revision"],
                    )
                new_rev = int(row["revision"]) + 1
                # [A82 Stage 4a rework 3] A withdrawal resolves a pending
                # lineage (`void`): the in-flight writer's fence/finalize then
                # reports withdrawn, and replays see the withdrawn status.
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'withdrawn', revision = ?, completed_at = ?, updated_at = ?,
                        effects_state = 'telemetry',
                        lineage_state = CASE WHEN lineage_state = 'pending'
                                               OR (? AND lineage_state = 'done')
                                             THEN 'void' ELSE lineage_state END,
                        lineage_token = NULL, lineage_lease_until = NULL
                    WHERE id = ? AND queue_protocol = 1 AND status = 'queued'
                    """,
                    (new_rev, now, now, int(bool(void_lineage)), task_id),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise OwnershipConflictError(
                        "withdraw lost the state race",
                        task_id=task_id,
                    )
                conn.execute(
                    """
                    INSERT INTO mesh_turn_revisions
                        (task_id, revision, actor, change_kind, body,
                         attachments_json, created_at)
                    VALUES (?, ?, ?, 'withdraw', NULL, NULL, ?)
                    """,
                    (task_id, new_rev, actor, now),
                )
                _assignment.settle_turn(conn, task_id, "withdrawn", now)
                if audit_reason:
                    _insert_watched_job_withdrawal_audit(conn, task_id, audit_reason, now)
                # [A104 I5] A withdrawn wake returns its messages to pending
                # (attempts already counted at delivery; dead at the cap) — never
                # a silent re-arm. A rebind withdrawal is not a delivery failure:
                # refunded, no backoff (the messages follow the new seat holder).
                _agent_inbox.settle_turn(
                    conn,
                    task_id,
                    "rebound" if actor.endswith(":manager_rebound") else "withdrawn",
                    now,
                )
                return True
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("withdraw_turn", task_id=task_id, err=e)

    # ------------------------------------------------------------------ #
    # [A82 Stage 4b] Producer 2 — operator cancel of the ACTIVE managed turn
    # and session close with managed rows. Strict: one bounded transaction
    # each, typed errors, never swallowed.
    # ------------------------------------------------------------------ #
    def request_turn_cancel(
        self,
        task_id: str,
        *,
        actor: str = "operator",
        hold_session: bool = False,
        connection: sqlite3.Connection | None = None,
    ) -> "TurnCancelOutcome":
        """Cancel ONE managed turn, token-fenced, in ONE transaction.

        * ``pending`` (never claimed) / ``claimed`` never started: nothing ran,
          so the row becomes terminal ``cancelled`` here (the slot frees; a
          late ``/start-managed`` for the old token is refused 409 and the
          carrier drops the attempt).
        * ``running`` / ``recovery_required``: the backend may be executing.
          Record the cancel against the CURRENT claim token (``cancel_token``)
          and deliver ONE protocol-0 ``cancel_managed`` control row, pinned to
          the claiming carrier, keyed on (task, token) so a repeat is a no-op.
          The row stays owned by that attempt; its own result/recovery
          resolution commits ``cancelled`` (``complete_turn``). Queued rows of
          the session are untouched.
        * terminal ⇒ ``already_terminal``; ``queued`` ⇒ ``not_active``.
        Idempotent: a repeat converges on the same state/control row.

        ``hold_session`` (operator STOP, Stage 4b rework): in the SAME
        transaction the session enters the legacy ``cancelled`` status — the
        stop hold every Case automation consumer already honours (wake
        dispatcher, transient/quota resume, resume-mode choice, orphan sweep),
        and which activation honours for managed turns: nothing queued starts
        until an operator action (a new human/operator admission) releases it."""
        from .turn_queue import CANCEL_MANAGED_ACTION, TurnCancelOutcome

        now = _now()
        try:
            with self._joined(connection, "request_turn_cancel") as conn:
                row = conn.execute(
                    "SELECT id, session_id, backend, status, queue_protocol, claim_token, "
                    "claimed_by, started_at FROM mesh_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None or row["queue_protocol"] != 1:
                    raise TurnNotFoundError("no managed turn to cancel", task_id=task_id)
                status = row["status"]
                if hold_session and status not in (
                    "completed",
                    "failed",
                    "cancelled",
                    "failed_node_offline",
                    "withdrawn",
                    "queued",
                ):
                    conn.execute(
                        "UPDATE sessions SET status = 'cancelled', "
                        "turn_queue_hold = 'operator_stop', updated_at = ? "
                        "WHERE session_id = ? AND COALESCE(status, '') != 'closed'",
                        (now, row["session_id"]),
                    )
                if status in (
                    "completed",
                    "failed",
                    "cancelled",
                    "failed_node_offline",
                    "withdrawn",
                ):
                    return TurnCancelOutcome(
                        task_id=task_id, outcome="already_terminal", status=status
                    )
                if status == "queued":
                    return TurnCancelOutcome(task_id=task_id, outcome="not_active", status=status)
                note = f"cancelled by {actor or 'operator'} before start"[:200]
                if status == "pending" and row["claim_token"] is None:
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET status = 'cancelled', error = ?, cancel_requested_at = ?,
                            completed_at = ?, updated_at = ?, effects_state = 'telemetry'
                        WHERE id = ? AND queue_protocol = 1 AND status = 'pending'
                          AND claim_token IS NULL
                        """,
                        (note, now, now, now, task_id),
                    )
                elif status == "claimed" and row["started_at"] is None:
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET status = 'cancelled', error = ?, cancel_token = claim_token,
                            cancel_requested_at = ?, completed_at = ?, updated_at = ?,
                            effects_state = 'telemetry'
                        WHERE id = ? AND queue_protocol = 1 AND status = 'claimed'
                          AND started_at IS NULL AND claim_token = ?
                        """,
                        (note, now, now, now, task_id, row["claim_token"]),
                    )
                elif status in ("running", "recovery_required", "claimed") and row["claim_token"]:
                    token = str(row["claim_token"])
                    node = str(row["claimed_by"] or "")
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET cancel_token = claim_token,
                            cancel_requested_at = COALESCE(cancel_requested_at, ?),
                            updated_at = ?
                        WHERE id = ? AND queue_protocol = 1 AND claim_token = ?
                          AND status IN ('claimed', 'running', 'recovery_required')
                        """,
                        (now, now, task_id, token),
                    )
                    if conn.execute("SELECT changes()").fetchone()[0] == 0:
                        raise OwnershipConflictError("cancel lost the state race", task_id=task_id)
                    control_id = (
                        f"cancelm-{task_id}-{hashlib.sha256(token.encode()).hexdigest()[:12]}"
                    )
                    retry_prefix = control_id + "-retry-"
                    outstanding = conn.execute(
                        "SELECT id FROM mesh_tasks WHERE session_id = ? AND action = ? "
                        "AND status IN ('pending', 'claimed') "
                        "AND (id = ? OR substr(id, 1, ?) = ?) LIMIT 1",
                        (
                            row["session_id"],
                            CANCEL_MANAGED_ACTION,
                            control_id,
                            len(retry_prefix),
                            retry_prefix,
                        ),
                    ).fetchone()
                    if outstanding:
                        control_id = outstanding["id"]
                    elif conn.execute(
                        "SELECT 1 FROM mesh_tasks WHERE id = ?", (control_id,)
                    ).fetchone():
                        # A receipt is not native termination. An explicit retry
                        # must deliver again, with a fresh control identity so a
                        # late protocol-0 result cannot consume the new request.
                        control_id = retry_prefix + uuid.uuid4().hex[:12]
                    payload = {
                        "target_task_id": task_id,
                        "session": {"session_id": row["session_id"], "backend": row["backend"]},
                    }
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO mesh_tasks (
                            id, session_id, machine_id, backend, action, payload,
                            status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (
                            control_id,
                            row["session_id"],
                            node or None,
                            row["backend"],
                            CANCEL_MANAGED_ACTION,
                            json.dumps(payload),
                            now,
                            now,
                        ),
                    )
                    return TurnCancelOutcome(
                        task_id=task_id,
                        outcome="requested",
                        status=status,
                        node_id=node or None,
                        control_task_id=control_id,
                    )
                else:
                    raise OwnershipConflictError(
                        "managed turn in an uncancellable shape",
                        task_id=task_id,
                        status=status,
                    )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise OwnershipConflictError("cancel lost the state race", task_id=task_id)
                _assignment.settle_turn(conn, task_id, "cancelled", now)
                return TurnCancelOutcome(task_id=task_id, outcome="cancelled", status="cancelled")
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("request_turn_cancel", task_id=task_id, err=e)

    def request_autonomous_stop(self, sid: str, carrier: str, activity_id: str) -> bool:
        """Queue one carrier control addressed to the observed native activity."""
        from .turn_queue import CANCEL_MANAGED_ACTION

        now = _now()
        control_id = f"cancel-native-{activity_id}"
        try:
            with self._managed_write("request_autonomous_stop") as conn:
                existing = conn.execute(
                    "SELECT status FROM mesh_tasks WHERE id = ? AND session_id = ? AND machine_id = ?",
                    (control_id, sid, carrier),
                ).fetchone()
                if existing:
                    return existing["status"] in ("pending", "claimed")
                inserted = conn.execute(
                    """
                    INSERT INTO mesh_tasks (
                        id, session_id, machine_id, backend, action, payload,
                        status, created_at, updated_at
                    )
                    SELECT ?, session_id, ?, backend, ?, ?, 'pending', ?, ?
                    FROM sessions
                    WHERE session_id = ? AND backend = 'claude' AND status != 'closed'
                      AND NOT EXISTS (
                          SELECT 1 FROM mesh_tasks
                          WHERE session_id = ? AND queue_protocol = 1
                            AND status IN ('pending', 'claimed', 'running', 'recovery_required')
                      )
                    """,
                    (
                        control_id,
                        carrier,
                        CANCEL_MANAGED_ACTION,
                        json.dumps({"target_native_activity_id": activity_id}),
                        now,
                        now,
                        sid,
                        sid,
                    ),
                )
                return inserted.rowcount == 1
        except TurnQueueError:
            raise
        except Exception as exc:
            raise _turn_backing_error("request_autonomous_stop", session_id=sid, err=exc) from exc

    def close_session_turns(
        self,
        session_id: str,
        *,
        actor: str = "operator",
        idle_worker_before: str | None = None,
    ) -> "SessionCloseTurns":
        """Durably close an ENROLLED session and withdraw ALL its queued managed
        rows in ONE transaction (design §7: close persists the authoritative
        closed state + the withdrawal, checked by admission and activation,
        which both refuse a closed session inside their own transactions).

        A withdrawn row whose Case lineage was written or is being written is
        marked ``lineage_state='void'`` (the caller/scheduler then voids any
        child Case born for it — ``list_void_lineage``). A still-leased
        lineage writer keeps its lease expiry so the void cleanup waits for it.
        Returns the withdrawn ids and the active slot holder (cancelled by the
        caller through ``request_turn_cancel``). Idempotent.

        ``idle_worker_before`` (the idle reaper) makes the close conditional, in
        the same transaction: see ``_refuse_unless_idle_worker``."""
        sid = (session_id or "").strip()
        now = _now()
        try:
            with self._managed_write("close_session_turns") as conn:
                if idle_worker_before is not None:
                    self._refuse_unless_idle_worker(conn, sid, idle_worker_before)
                return self._close_session_turns(conn, sid, actor, now)
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("close_session_turns", session_id=sid, err=e)

    def _refuse_unless_idle_worker(
        self, conn: sqlite3.Connection, sid: str, idle_before: str
    ) -> None:
        """Raise unless the session is still a worker, idle since ``idle_before``,
        outside any open Case and without open work."""
        row = conn.execute(
            "SELECT status, updated_at, case_role, current_case_id FROM sessions "
            "WHERE session_id = ?",
            (sid,),
        ).fetchone()
        case = None
        if row is not None and row["current_case_id"]:
            case = conn.execute(
                "SELECT status FROM flow_runs WHERE flow_run_id = ?", (row["current_case_id"],)
            ).fetchone()
        if (
            row is None
            or row["case_role"] != "worker"
            or row["status"] not in ("idle", "awaiting_input")
            or str(row["updated_at"] or "") >= idle_before
            or (case is not None and (case["status"] or "") not in self._CLOSED_STATUSES)
            or _session_has_open_work(conn, sid)
        ):
            raise OwnershipConflictError("session is no longer an idle worker", session_id=sid)

    def _close_session_turns(
        self, conn: sqlite3.Connection, sid: str, actor: str, now: str
    ) -> "SessionCloseTurns":
        from .turn_queue import SessionCloseTurns

        srow = conn.execute(
            "SELECT status FROM sessions WHERE session_id = ?",
            (sid,),
        ).fetchone()
        if srow is None:
            raise TurnNotFoundError("unknown session", session_id=sid)
        conn.execute(
            "UPDATE sessions SET status = 'closed', turn_queue_hold = NULL, "
            "updated_at = ? WHERE session_id = ?",
            (now, sid),
        )
        _revoke_sender_caps(conn, now, sid)  # [A82 Stage 5] close revokes
        queued = conn.execute(
            f"""
            SELECT id, revision FROM mesh_tasks INDEXED BY idx_mesh_turns_session_open
            WHERE session_id = ? AND {_MANAGED_OPEN_PREDICATE} AND status = 'queued'
            ORDER BY queue_sequence ASC
            """,
            (sid,),
        ).fetchall()
        withdrawn: list[str] = []
        for q in queued:
            new_rev = int(q["revision"]) + 1
            conn.execute(
                """
                UPDATE mesh_tasks
                SET status = 'withdrawn', revision = ?, completed_at = ?, updated_at = ?,
                effects_state = 'telemetry',
                    lineage_lease_until = CASE WHEN lineage_state = 'pending'
                                               THEN lineage_lease_until ELSE NULL END,
                    lineage_state = CASE WHEN lineage_state IN ('pending', 'done')
                                         THEN 'void' ELSE lineage_state END,
                    lineage_token = NULL
                WHERE id = ? AND queue_protocol = 1 AND status = 'queued'
                """,
                (new_rev, now, now, q["id"]),
            )
            conn.execute(
                """
                INSERT INTO mesh_turn_revisions
                    (task_id, revision, actor, change_kind, body,
                     attachments_json, created_at)
                VALUES (?, ?, ?, 'withdraw', NULL, NULL, ?)
                """,
                (q["id"], new_rev, f"session_close:{actor or 'operator'}"[:128], now),
            )
            # [A82 Stage 4d] a queued job notification leaves its record
            _insert_watched_job_withdrawal_audit(conn, str(q["id"]), "session_closed", now)
            _assignment.settle_turn(conn, str(q["id"]), "withdrawn", now)
            withdrawn.append(str(q["id"]))
        active = conn.execute(
            """
            SELECT id FROM mesh_tasks
            WHERE session_id = ? AND queue_protocol = 1
              AND status IN ('pending', 'claimed', 'running', 'recovery_required')
            LIMIT 1
            """,
            (sid,),
        ).fetchone()
        return SessionCloseTurns(
            session_id=sid,
            withdrawn=withdrawn,
            active_task_id=str(active["id"]) if active else None,
        )

    def list_void_lineage(self, limit: int = 25) -> list[dict[str, Any]]:
        """[A82 Stage 4b] Withdrawn managed rows whose Case lineage still has to
        be voided (``lineage_state='void'``), oldest first, bounded. Served by
        the ``idx_mesh_turns_lineage_void`` partial index (rows leave it once
        voided). Includes each row's inherited writer lease expiry."""
        rows = (
            self._conn()
            .execute(
                """
            SELECT id, session_id, status, lineage_state, lineage_lease_until
            FROM mesh_tasks INDEXED BY idx_mesh_turns_lineage_void
            WHERE queue_protocol = 1 AND lineage_state = 'void'
            ORDER BY created_at ASC, id ASC LIMIT ?
            """,
                (max(0, int(limit)),),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def mark_lineage_voided(self, task_id: str) -> bool:
        """[A82 Stage 4b] CAS ``void`` → ``voided`` once the void cleanup has
        converged (the row leaves the void index). Raises on DB error."""
        try:
            with self._managed_write("mark_lineage_voided") as conn:
                conn.execute(
                    "UPDATE mesh_tasks SET lineage_state = 'voided', lineage_lease_until = NULL, "
                    "updated_at = ? WHERE id = ? AND queue_protocol = 1 "
                    "AND status = 'withdrawn' AND lineage_state = 'void'",
                    (_now(), task_id),
                )
                return conn.execute("SELECT changes()").fetchone()[0] > 0
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("mark_lineage_voided", task_id=task_id, err=e)

    def clear_session_case_if(self, session_id: str, case_id: str) -> bool:
        """[A82 Stage 4b] Strict conditional affiliation clear: only when the
        session is still affiliated to ``case_id`` (a newer affiliation is never
        touched). Raises on DB error (unlike ``set_session_case``)."""
        try:
            with self._managed_write("clear_session_case_if") as conn:
                now = _now()
                conn.execute(
                    "UPDATE sessions SET current_case_id = NULL, case_role = NULL, updated_at = ? "
                    "WHERE session_id = ? AND current_case_id = ?",
                    (now, session_id, case_id),
                )
                cleared = conn.execute("SELECT changes()").fetchone()[0] > 0
                if cleared:
                    _revoke_sender_caps(conn, now, session_id)  # [A82 Stage 5]
                return cleared
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("clear_session_case_if", session_id=session_id, err=e)

    def get_turn_revisions(self, task_id: str) -> list[dict[str, Any]]:
        """Return the append-only edit audit for a managed turn (design §3)."""
        rows = (
            self._conn()
            .execute(
                "SELECT * FROM mesh_turn_revisions WHERE task_id = ? ORDER BY revision ASC",
                (task_id,),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def enroll_session(self, session_id: str) -> None:
        """Mark a session as protocol-1 (managed) enrolled — a scoped UPDATE of
        exactly the enrollment marker (design §3 per-session marker).

        Enrollment eligibility (no legacy in-flight work, backend/carrier
        suitability, no racing legacy admission) is enforced by the caller
        (Stage 4); this is the durable persisted marker only. Byte-identical to
        today for un-enrolled sessions (flag OFF ⇒ default 0)."""
        sid = (session_id or "").strip()
        if not sid:
            return
        # Raised BEFORE the marker commits: a legacy admission racing the
        # enrollment then reads the marker instead of skipping it.
        with self._presence_lock:
            self._enroll_generation += 1
            self._enrolls_in_flight += 1
            self._any_enrolled = True
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE sessions SET turn_queue_enrolled = 1, updated_at = ? "
                    "WHERE session_id = ?",
                    (_now(), sid),
                )
        except Exception as e:
            raise _turn_backing_error("enroll_session", session_id=sid, err=e)
        finally:
            # AFTER the commit: re-raise and bump again, so any refresh that read
            # before the commit can never lower the flag afterwards.
            with self._presence_lock:
                self._enroll_generation += 1
                self._enrolls_in_flight -= 1
                self._any_enrolled = True

    def enroll_session_checked(self, session_id: str) -> bool:
        """[A82 Stage 7] The enrollment service's durable half (design §10 step
        6): ONE bounded write transaction (5 s deadline, typed 503) that checks
        the canonical session row and its durable legacy work, then sets the
        marker. Refuses (``EnrollmentRefusedError``, 409) a closed/cancelled
        session, a session that is not quiescent (status other than idle /
        awaiting_input / error) and any protocol-0 EXECUTION row of the session
        still ``pending``/``claimed``/``running``; unknown session ⇒ 404. Returns
        True when newly enrolled, False when already enrolled (idempotent).

        The caller (``TaskOrchestrator.enroll_session_turn_queue``, in the
        gateway process) owns the flag, carrier-capability and in-memory legacy
        checks plus the admission exclusion. A legacy row inserted after this
        commits is refused by ``enqueue_task``/``claim_task`` (same marker)."""
        from .turn_queue import EnrollmentRefusedError, TurnNotFoundError

        sid = (session_id or "").strip()
        if not sid:
            raise TurnNotFoundError("enrollment requires a session_id")
        with self._presence_lock:
            self._enroll_generation += 1
            self._enrolls_in_flight += 1
            self._any_enrolled = True
        placeholders = ",".join("?" for _ in LEGACY_EXECUTION_ACTIONS)
        enrolled_now = False
        try:
            with self._managed_write("enroll_session") as conn:
                row = conn.execute(
                    "SELECT status, turn_queue_enrolled FROM sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                if row is None:
                    raise TurnNotFoundError("session not found", session_id=sid)
                if int(row["turn_queue_enrolled"] or 0):
                    return False
                status = str(row["status"] or "")
                if status in ("closed", "cancelled"):
                    raise EnrollmentRefusedError(
                        f"session is {status}", reason="session_closed", session_id=sid
                    )
                if status not in ("idle", "awaiting_input", "error"):
                    raise EnrollmentRefusedError(
                        f"session is not quiescent ({status})",
                        reason="session_not_quiescent",
                        session_id=sid,
                        status=status,
                    )
                legacy = conn.execute(
                    "SELECT COUNT(*) FROM mesh_tasks WHERE session_id = ? "
                    "AND COALESCE(queue_protocol, 0) = 0 "
                    f"AND action IN ({placeholders}) "
                    "AND status IN ('pending', 'claimed', 'running')",
                    (sid, *LEGACY_EXECUTION_ACTIONS),
                ).fetchone()[0]
                if legacy:
                    raise EnrollmentRefusedError(
                        f"{legacy} legacy execution row(s) still open",
                        reason="legacy_work_in_flight",
                        session_id=sid,
                        legacy_rows=int(legacy),
                    )
                conn.execute(
                    "UPDATE sessions SET turn_queue_enrolled = 1, updated_at = ? "
                    "WHERE session_id = ?",
                    (_now(), sid),
                )
                enrolled_now = True
            return True
        finally:
            with self._presence_lock:
                self._enroll_generation += 1
                self._enrolls_in_flight -= 1
                if enrolled_now:
                    self._any_enrolled = True

    def unenroll_session_drained(self, session_id: str) -> bool:
        """[A82 Stage 7] Rollback exit (design §10 step 8): remove the marker
        only when the session holds NO managed obligation — no protocol-1 row
        ``queued``/``pending``/``claimed``/``running``/``recovery_required``
        (index-served). Otherwise ``EnrollmentRefusedError``
        (``managed_obligation_remaining``): drain, withdraw or resolve first.
        Not flag-gated (disabling enrollment must never block the exit).
        True when removed, False when not enrolled; unknown session ⇒ 404. The
        process presence flag is lowered by the next scheduler refresh."""
        from .turn_queue import EnrollmentRefusedError, TurnNotFoundError

        sid = (session_id or "").strip()
        if not sid:
            raise TurnNotFoundError("unenrollment requires a session_id")
        with self._managed_write("unenroll_session") as conn:
            row = conn.execute(
                "SELECT turn_queue_enrolled FROM sessions WHERE session_id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                raise TurnNotFoundError("session not found", session_id=sid)
            if not int(row["turn_queue_enrolled"] or 0):
                return False
            open_rows = conn.execute(
                "SELECT COUNT(*) FROM mesh_tasks INDEXED BY idx_mesh_turns_session_open "
                f"WHERE session_id = ? AND {_MANAGED_OPEN_PREDICATE}",
                (sid,),
            ).fetchone()[0]
            if open_rows:
                raise EnrollmentRefusedError(
                    f"{open_rows} managed turn(s) still waiting/active/in recovery",
                    reason="managed_obligation_remaining",
                    session_id=sid,
                    open_rows=int(open_rows),
                )
            # [A82 Stage 8a, final-review F3] Terminal managed turns can still
            # carry obligations: a retry-pause mark the gateway has not recorded
            # yet, or a producer token (Case continuation / watched job /
            # heartbeat / retry / respawn) linked to one and not yet finalized.
            # Both indexes are partial (only the outstanding rows).
            pending_pause = conn.execute(
                "SELECT COUNT(*) FROM mesh_tasks INDEXED BY idx_mesh_tasks_retry_pause "
                "WHERE retry_pause_state = 'pending' AND session_id = ? AND queue_protocol = 1",
                (sid,),
            ).fetchone()[0]
            linked = conn.execute(
                "SELECT COUNT(*) FROM mesh_tasks p INDEXED BY idx_mesh_tasks_producer_link "
                "JOIN mesh_tasks t ON t.id = p.producer_turn_id "
                "WHERE p.producer_turn_id IS NOT NULL AND p.status = 'claimed' "
                "AND t.session_id = ? AND t.queue_protocol = 1",
                (sid,),
            ).fetchone()[0]
            if pending_pause or linked:
                raise EnrollmentRefusedError(
                    f"{pending_pause} retry pause(s) unrecorded, {linked} producer link(s) unfinalized",
                    reason="managed_obligation_remaining",
                    session_id=sid,
                    retry_pauses=int(pending_pause),
                    producer_links=int(linked),
                )
            # [final-review F2] The queue-level pause / operator-stop hold are
            # managed-queue state: an unenrolled session must not keep them (a
            # later re-enrollment would otherwise be skipped forever).
            conn.execute(
                "UPDATE sessions SET turn_queue_enrolled = 0, turn_queue_paused = 0, "
                "turn_queue_hold = NULL, updated_at = ? WHERE session_id = ?",
                (_now(), sid),
            )
        return True

    def issue_sender_capability(
        self,
        task_id: str,
        claim_token: str,
        node_id: str,
        incarnation_id: str,
        presented_generation: int | None = None,
    ) -> Optional["SenderCapabilityGrant"]:
        """[A82 Stage 5] Mint (or confirm) the session's scoped sender capability
        at a CURRENT carrier's managed claim — the authenticated provisioning
        request (design §9). The binding (sender session, Case, role) is read
        from the canonical claimed row + session/Case state in this txn; the
        request only proves ownership (task + claim token + node + registered
        incarnation) and says which generation it already holds.

        * Not the current owner ⇒ ``InvalidCredentialError`` (nothing minted).
        * A closed or unenrolled session has its capability revoked.
        * A live mesh capability with the same carrier incarnation and the
          presented generation ⇒ the binding without a secret (no re-mint).
        * Otherwise a fresh secret, generation+1; every older row of that
          session is deleted (one capability per session; table bounded).

        Only ``sha256(secret)`` is stored; the raw secret is returned once."""
        from .turn_queue import SenderCapabilityGrant

        now = _now()
        try:
            with self._managed_write("issue_sender_capability") as conn:
                row = conn.execute(
                    "SELECT t.session_id, t.claim_token, t.claimed_by, t.claim_incarnation, "
                    "t.status, s.status AS session_status, s.current_case_id, s.case_role, "
                    "s.turn_queue_enrolled, s.access AS session_access, "
                    "n.incarnation_id AS node_incarnation "
                    "FROM mesh_tasks t JOIN sessions s ON s.session_id = t.session_id "
                    "JOIN nodes n ON n.node_id = t.claimed_by "
                    "WHERE t.id = ? AND t.queue_protocol = 1",
                    (task_id,),
                ).fetchone()
                if (
                    row is None
                    or row["status"] not in ("claimed", "running")
                    or not secrets.compare_digest(
                        str(row["claim_token"] or ""), str(claim_token or "")
                    )
                    or row["claimed_by"] != node_id
                    or not incarnation_id
                    or row["claim_incarnation"] != incarnation_id
                    or row["node_incarnation"] != incarnation_id
                ):
                    raise InvalidCredentialError(
                        "current carrier ownership required", task_id=task_id
                    )
                sid: str = row["session_id"]
                case_id: str | None = row["current_case_id"] or None
                role: str | None = row["case_role"] or None
                # [#475] A restricted session gets no sender capability.
                eligible: bool = (
                    bool(row["turn_queue_enrolled"])
                    and row["session_status"] not in ("closed", "cancelled")
                    and row["session_access"] is None
                )
                if not eligible:
                    _revoke_sender_caps(conn, now, sid)
                    return None
                _ensure_agent_name(conn, sid)
                live = conn.execute(
                    "SELECT generation FROM mesh_sender_capabilities "
                    "WHERE sender_session_id = ? AND revoked_at IS NULL AND scope = 'mesh' "
                    "AND node_id = ? AND incarnation_id = ? "
                    "ORDER BY generation DESC LIMIT 1",
                    (sid, node_id, incarnation_id),
                ).fetchone()
                if (
                    live is not None
                    and presented_generation is not None
                    and int(live["generation"]) == int(presented_generation)
                ):
                    return SenderCapabilityGrant(
                        session_id=sid,
                        case_id=case_id,
                        role=role,
                        generation=int(live["generation"]),
                    )
                top = conn.execute(
                    "SELECT MAX(generation) FROM mesh_sender_capabilities WHERE sender_session_id = ?",
                    (sid,),
                ).fetchone()[0]
                generation: int = int(top or 0) + 1
                raw: str = secrets.token_urlsafe(32)
                conn.execute(
                    "DELETE FROM mesh_sender_capabilities WHERE sender_session_id = ?", (sid,)
                )
                conn.execute(
                    "INSERT INTO mesh_sender_capabilities "
                    "(token_hash, sender_session_id, case_id, role, node_id, incarnation_id, "
                    "created_at, generation, issued_task_id, scope) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'mesh')",
                    (
                        _sender_cap_hash(raw),
                        sid,
                        case_id or "",
                        role or "",
                        node_id,
                        incarnation_id,
                        now,
                        generation,
                        task_id,
                    ),
                )
            return SenderCapabilityGrant(
                session_id=sid,
                case_id=case_id,
                role=role,
                generation=generation,
                token=raw,
            )
        except TurnQueueError:
            raise
        except Exception as exc:
            raise _turn_backing_error("issue_sender_capability", task_id=task_id, err=exc)

    def validate_sender_capability(self, raw: str, target_session_id: str) -> "SenderIdentity":
        """Validate a session-bound credential and the target's mesh visibility."""
        from .turn_queue import SenderIdentity

        if not raw or len(raw) > 256:
            raise InvalidCredentialError("unknown sender capability")
        capability_hash = _sender_cap_hash(raw)
        try:
            conn = self._conn()
            sender = _mesh_sender_principal(conn, capability_hash)
            target = conn.execute(
                "SELECT owner_user_id, status FROM sessions WHERE session_id = ?",
                (target_session_id,),
            ).fetchone()
            _require_mesh_peer(sender, target_session_id, target)
            return SenderIdentity(
                session_id=sender["sender_session_id"], capability_hash=capability_hash
            )
        except TurnQueueError:
            raise
        except Exception as exc:
            raise _turn_backing_error("validate_sender_capability", err=exc)

    def mesh_peers(self, raw: str, after: str) -> dict[str, Any]:
        """Resolve the caller and page its managed peers in one read snapshot."""
        if not raw or len(raw) > 256:
            raise InvalidCredentialError("unknown sender capability")
        limit = 20
        try:
            conn = self._conn()
            with self.read_snapshot(budget_sec=1.0):
                sender = _mesh_sender_principal(conn, _sender_cap_hash(raw))
                rows = conn.execute(
                    f"""
                    WITH peers AS (
                        SELECT session_id, backend, model, COALESCE(role_boot, case_role) AS role,
                               status AS session_status, updated_at, turn_queue_hold IS NOT NULL AS held,
                               created_at, repo_path, machine_id, (
                                   SELECT name FROM caller_names
                                   WHERE kind = 'agent' AND subject_id = sessions.session_id
                               ) AS name
                        FROM sessions WHERE owner_user_id IS ? AND session_id > ? AND session_id != ?
                          AND turn_queue_enrolled = 1 AND status NOT IN ('closed', 'cancelled')
                          AND {NOT_APP_RUN_SQL}
                        ORDER BY session_id LIMIT ?
                    )
                    SELECT peers.*, (
                        SELECT COUNT(*) FROM mesh_tasks INDEXED BY idx_mesh_turns_session_open
                        WHERE session_id = peers.session_id AND {_MANAGED_OPEN_PREDICATE}
                    ) AS open_turns, (
                        SELECT substr(COALESCE(m.manual_title, m.generated_title), 1, 200)
                        FROM session_metadata m WHERE m.session_id = peers.session_id
                          AND m.session_created = peers.created_at
                    ) AS title
                    FROM peers ORDER BY session_id
                    """,
                    (sender["owner_user_id"], after, sender["sender_session_id"], limit + 1),
                ).fetchall()
            peers = [dict(row) for row in rows[:limit]]
            for peer in peers:
                peer["project"] = re.split(r"[\\/]", peer["repo_path"].rstrip("\\/"))[-1]
            return {
                "peers": peers,
                "next_cursor": rows[limit - 1]["session_id"] if len(rows) > limit else None,
            }
        except TurnQueueError:
            raise
        except sqlite3.Error as exc:
            raise _turn_backing_error("mesh_peers", err=exc)

    def agent_caller(self, raw: str) -> "_caller_identity.Caller":
        """The agent behind a live session credential."""
        if not raw or len(raw) > 256:
            raise InvalidCredentialError("unknown session credential")
        try:
            conn = self._conn()
            session_id = str(
                _mesh_sender_principal(conn, _sender_cap_hash(raw))["sender_session_id"]
            )
            return _caller_identity.Caller(
                kind="agent",
                id=session_id,
                name=_caller_identity.agent_name(conn, session_id) or session_id,
            )
        except TurnQueueError:
            raise
        except sqlite3.Error as exc:
            raise _turn_backing_error("agent_caller", err=exc)

    def agent_display_name(self, session_id: str) -> str | None:
        return _caller_identity.agent_name(self._conn(), session_id)

    def owner_display_name(self) -> str:
        return _caller_identity.owner_name(self._conn())

    def rename_owner(self, raw: str) -> str:
        """Store the owner's name. An agent can never already have it, or take it later."""
        name = _caller_identity.clean_name(raw)
        with self._write() as conn:
            taken = conn.execute(
                "SELECT 1 FROM caller_names WHERE name = ? COLLATE NOCASE AND kind != 'owner'",
                (name,),
            ).fetchone()
            if taken is not None:
                raise ValueError("an agent already has this name")
            conn.execute(
                "INSERT INTO caller_names (kind, subject_id, name, created_at) "
                "VALUES ('owner', 'owner', ?, ?) "
                "ON CONFLICT(kind, subject_id) DO UPDATE SET name = excluded.name",
                (name, _now()),
            )
        return name

    def record_caller_audit(self, entry: _caller_identity.AuditEntry) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO caller_audit (at, caller_kind, caller_id, caller_name, device, "
                "component, method, route, target, status, peer) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(entry.model_dump().values()),
            )

    def list_caller_audit(
        self, *, caller: str = "", route: str = "", limit: int = 100
    ) -> list[_caller_identity.AuditEntry]:
        return _caller_identity.list_audit(self._conn(), caller=caller, route=route, limit=limit)

    def store_owner_token_uses(self, uses: list[_caller_identity.OwnerTokenUse]) -> None:
        with self._write() as conn:
            conn.executemany(
                "INSERT INTO owner_token_uses (source, peer, client, session_claim, route, "
                "refused, first_seen, last_seen, uses) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(source) DO UPDATE SET last_seen = excluded.last_seen, "
                "uses = uses + excluded.uses",
                [tuple(use.model_dump().values()) for use in uses],
            )

    def prune_caller_records(self, now: datetime) -> None:
        cutoff = (now - _caller_identity.AUDIT_RETENTION).isoformat()
        with self._write() as conn:
            conn.execute("DELETE FROM caller_audit WHERE at < ?", (cutoff,))
            conn.execute(
                "DELETE FROM owner_token_uses WHERE last_seen < ? AND reported_at IS NOT NULL",
                (cutoff,),
            )

    def owner_token_notice(self, now: datetime) -> _owner_token_watch.Notice | None:
        """One step of the watch: retire the token after its quiet period, and return what
        the owner should hear now. The check and the retirement share a transaction."""
        with self._write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO owner_token_watch (id, started_at) VALUES (1, ?)",
                (now.isoformat(),),
            )
            state = _owner_token_watch.read_state(conn)
            assert state is not None  # inserted above, in this transaction
            state = _owner_token_watch.observe(conn, state, now)
            conn.execute(
                "UPDATE owner_token_watch SET quiet_seconds = ?, last_pass_at = ?, uses_seen = ? "
                "WHERE id = 1",
                (
                    state.quiet_seconds,
                    now.isoformat(),
                    state.uses_seen,
                ),
            )
            if _owner_token_watch.should_retire(state):
                conn.execute(
                    "INSERT INTO runtime_flags (flag_name, value, source, set_at, set_by) "
                    "VALUES (?, '1', 'api', ?, 'system:owner-token-watch') "
                    "ON CONFLICT(flag_name) DO UPDATE SET value = excluded.value, "
                    "source = excluded.source, set_at = excluded.set_at, set_by = excluded.set_by",
                    (_caller_identity.OWNER_TOKEN_RETIRED_FLAG, now.isoformat()),
                )
                conn.execute(
                    "UPDATE owner_token_watch SET retired_at = ? WHERE id = 1", (now.isoformat(),)
                )
                logger.info("event=owner_token_retired")
                state = state.model_copy(update={"retired_at": now})
            return _owner_token_watch.pending_notice(conn, state, now)

    def owner_notice_delivered(self, notice: _owner_token_watch.Notice, at: datetime) -> None:
        with self._write() as conn:
            conn.executemany(
                "UPDATE owner_token_uses SET reported_at = ? WHERE source = ?",
                [(at.isoformat(), source) for source in notice.sources],
            )
            conn.execute(
                "UPDATE owner_token_watch SET notified_at = ? WHERE id = 1", (at.isoformat(),)
            )

    def owner_token_report(self) -> _owner_token_watch.WatchReport:
        return _owner_token_watch.report(self._conn())

    def nodes_at(self, peer: str) -> list[str]:
        return _owner_token_watch.nodes_at(self._conn(), peer)

    def capacity_requester(self, raw: str) -> str:
        """Session id behind a live mesh credential."""
        try:
            return str(
                _mesh_sender_principal(self._conn(), _sender_cap_hash(raw))["sender_session_id"]
            )
        except TurnQueueError:
            raise
        except sqlite3.Error as exc:
            raise _turn_backing_error("capacity_requester", err=exc)

    def find_capacity(
        self, source_session_id: str, body: "_agent_capacity.CapacityRequestBody"
    ) -> dict[str, Any] | None:
        try:
            return _agent_capacity.find(self._conn(), source_session_id, body)
        except TurnQueueError:
            raise
        except sqlite3.Error as exc:
            raise _turn_backing_error("find_capacity", err=exc)

    def capacity_status(self, raw: str, operation_id: str) -> dict[str, Any]:
        """The caller's own request; another session's is indistinguishable from none."""
        try:
            conn = self._conn()
            sender = _mesh_sender_principal(conn, _sender_cap_hash(raw))
            return _agent_capacity.status(conn, sender["sender_session_id"], operation_id)
        except TurnQueueError:
            raise
        except sqlite3.Error as exc:
            raise _turn_backing_error("capacity_status", err=exc)

    def request_capacity(
        self,
        raw: str,
        body: "_agent_capacity.CapacityRequestBody",
        placement: "_agent_capacity.CapacityPlacement",
        policy: "_agent_capacity.CapacityPolicy",
        *,
        auto_approved: bool,
    ) -> dict[str, Any]:
        """Durably record a capacity request; the sender is revalidated in the txn."""
        try:
            with self._managed_write("request_capacity") as conn:
                sender = _mesh_sender_principal(conn, _sender_cap_hash(raw))
                return _agent_capacity.submit(
                    conn,
                    source_session_id=sender["sender_session_id"],
                    mesh_depth=_next_mesh_depth(conn, sender),
                    body=body,
                    placement=placement,
                    policy=policy,
                    auto_approved=auto_approved,
                    now=_now(),
                )
        except TurnQueueError:
            raise
        except Exception as exc:
            raise _turn_backing_error("request_capacity", err=exc) from exc

    def capacity_effects(self) -> list[dict[str, Any]]:
        """Expire overdue requests, then list decisions still to be carried out."""
        conn = self._conn()
        if not conn.execute(
            "SELECT 1 FROM approvals WHERE effect_state = 'pending' LIMIT 1"
        ).fetchone():
            return []
        with self._managed_write("capacity_effects") as write:
            _agent_capacity.expire(write, _now())
        return _agent_capacity.undelivered(conn)

    def finish_capacity(self, capacity_id: str, reason: str, *, failed: bool) -> bool:
        with self._managed_write("finish_capacity") as conn:
            ended = _agent_capacity.finish_without_work(conn, capacity_id, reason, failed=failed)
            if ended is None:
                return False
            _agent_inbox.record_notice(
                conn,
                _agent_capacity.notice_id(capacity_id),
                ended[0],
                _agent_inbox.KIND_CAPACITY,
                ended[1],
                _now(),
            )
            return True

    def capacity_attempt_failed(self, capacity_id: str, error: str) -> int:
        with self._managed_write("capacity_attempt_failed") as conn:
            return _agent_capacity.record_attempt(conn, capacity_id, error)

    def capacity_notices(self, message_ids: list[str]) -> list[str]:
        return _agent_capacity.notices(self._conn(), message_ids)

    def capacity_token_usage(self, from_ts: str) -> list[dict[str, Any]]:
        """Per-model tokens spent since ``from_ts`` by sessions agents brought in."""
        rows = self._conn().execute(
            f"""
            SELECT COALESCE(NULLIF(r.model, ''), '') AS model,
                   SUM({_COST_INPUT_EXPR}) AS input,
                   SUM(COALESCE(r.output_tokens, 0)) AS output,
                   SUM(COALESCE(r.cache_read_tokens, 0)) AS cache_read,
                   SUM(COALESCE(r.cache_creation_tokens, 0)) AS cache_creation
            FROM approvals a
            JOIN llm_turns t ON t.session_id = json_extract(a.payload, '$.session_id')
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE a.action = 'agent_capacity' AND r.is_duplicate = 0
              AND COALESCE(r.started_at, t.started_at, t.created_at) >= ?
            GROUP BY r.model
            """,
            (from_ts,),
        )
        return [dict(r) for r in rows]

    def revoke_sender_capabilities(self, session_id: str) -> int:
        """[A82 Stage 5] Explicitly revoke every live sender capability of a
        session (strict; raises typed 503 on DB failure). Returns the count."""
        try:
            with self._managed_write("revoke_sender_capabilities") as conn:
                _revoke_sender_caps(conn, _now(), session_id)
                return int(conn.execute("SELECT changes()").fetchone()[0])
        except TurnQueueError:
            raise
        except Exception as exc:
            raise _turn_backing_error("revoke_sender_capabilities", session_id=session_id, err=exc)

    # ------------------------------------------------------------------
    # App keys (#475). Only the SHA-256 of a key is ever stored.
    # ------------------------------------------------------------------

    def create_app_key(self, key_id: str, app: str, key_hash: str, scope: AppKeyScope) -> None:
        with self._managed_write("create_app_key") as conn:
            conn.execute(
                "INSERT INTO app_keys (key_id, app, key_hash, scope, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (key_id, app, key_hash, scope.model_dump_json(), _now()),
            )

    def app_key_record(self, key_id: str) -> tuple[AppKey, str] | None:
        """The key and its stored hash, revoked keys included."""
        row = self._conn().execute("SELECT * FROM app_keys WHERE key_id = ?", (key_id,)).fetchone()
        return None if row is None else (_app_key(row), str(row["key_hash"]))

    def list_app_keys(self) -> list[AppKey]:
        rows = self._conn().execute("SELECT * FROM app_keys ORDER BY app, created_at")
        return [_app_key(row) for row in rows]

    def revoke_app_key(self, key_id: str) -> bool:
        """False when there is no live key with that id."""
        with self._managed_write("revoke_app_key") as conn:
            cur = conn.execute(
                "UPDATE app_keys SET revoked_at = ? WHERE key_id = ? AND revoked_at IS NULL",
                (_now(), key_id),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # App runs (#475). A run, its attempt, session and turn commit together.
    # ------------------------------------------------------------------

    def app_run_for_key(self, app: str, idempotency_key: str) -> tuple[str, str] | None:
        """``(run_id, body_digest)`` of the run an app's key already made."""
        row = (
            self._conn()
            .execute(
                "SELECT run_id, body_digest FROM inference_runs "
                "WHERE app = ? AND idempotency_key = ?",
                (app, idempotency_key),
            )
            .fetchone()
        )
        return None if row is None else (str(row[0]), str(row[1]))

    def create_app_run(
        self,
        run: NewAppRun,
        insert_session: Callable[[Any, str], str],  # (the open connection, node id)
    ) -> tuple[AppRunRecord, bool]:
        """Admit a run in ONE transaction, and return it with whether it is new.

        ``insert_session`` inserts the run's session for the chosen node on the open
        transaction and returns its id (the session store owns that write).
        A repeat of ``(app, idempotency_key)`` returns the stored run. Raises
        ``RunRefused`` or a ``TurnQueueError``; then nothing was stored."""
        try:
            with self._managed_write("create_app_run") as conn:
                existing = conn.execute(
                    "SELECT run_id, body_digest FROM inference_runs "
                    "WHERE app = ? AND idempotency_key = ?",
                    (run.app, run.idempotency_key),
                ).fetchone()
                if existing is not None:
                    if existing["body_digest"] != run.body_digest:
                        raise RunRefused(409, "idempotency_key_reused")
                    stored = _read_app_run(conn, run.app, existing["run_id"])
                    assert stored is not None
                    return stored, False
                now = _now()
                today = conn.execute(
                    "SELECT COUNT(*) FROM inference_runs WHERE app = ? AND created_at >= ?",
                    (run.app, (datetime.now(UTC) - timedelta(days=1)).isoformat()),
                ).fetchone()[0]
                if today >= run.max_per_day:
                    raise RunRefused(429, "daily_limit_reached")
                waiting = conn.execute(
                    "SELECT COUNT(*) AS n, COALESCE(SUM(r.app = ?), 0) AS mine "
                    "FROM inference_runs r JOIN inference_run_attempts a "
                    "ON a.run_id = r.run_id AND a.ended_at IS NULL "
                    "JOIN mesh_tasks t ON t.id = a.task_id "
                    "WHERE r.status IN ('queued', 'running') "
                    "AND t.status IN ('queued', 'pending')",
                    (run.app,),
                ).fetchone()
                if (
                    waiting["mine"] >= app_limits.MAX_WAITING_RUNS_PER_APP
                    or waiting["n"] >= app_limits.MAX_WAITING_RUNS
                ):
                    raise RunRefused(429, "run_queue_full", "too many runs are waiting")
                node_id = _choose_run_node(conn, run.access, run.backend, run.read_nodes)
                session_id = insert_session(conn, node_id)
                task_id = self._enqueue_run_turn(
                    conn, run.run_id, run.app, run.backend, session_id, node_id, run.run_id
                )
                with _wiping(conn):
                    conn.execute(
                        "INSERT INTO inference_runs (run_id, app, key_id, idempotency_key, "
                        "body_digest, access, backend, model, read_root, max_parallel, status, "
                        "content, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
                        (
                            run.run_id,
                            run.app,
                            run.key_id,
                            run.idempotency_key,
                            run.body_digest,
                            run.access.value,
                            run.backend,
                            run.model,
                            run.read_root,
                            run.max_parallel,
                            run.content.model_dump_json(),
                            now,
                            now,
                        ),
                    )
                conn.execute(
                    "INSERT INTO inference_run_attempts "
                    "(run_id, attempt, session_id, task_id, node_id, created_at) "
                    "VALUES (?, 1, ?, ?, ?, ?)",
                    (run.run_id, session_id, task_id, node_id, now),
                )
                record = _read_app_run(conn, run.app, run.run_id)
                assert record is not None
        except sqlite3.Error as e:
            raise _turn_backing_error("create_app_run", e) from e
        with self._presence_lock:
            self._any_enrolled = True
        return record, True

    def get_app_run(self, app: str, run_id: str) -> AppRunRecord | None:
        try:
            return _read_app_run(self._conn(), app, run_id)
        except sqlite3.Error as e:
            raise _turn_backing_error("get_app_run", e) from e

    def app_run_read_root(self, run_id: str) -> str | None:
        row = (
            self._conn()
            .execute("SELECT read_root FROM inference_runs WHERE run_id = ?", (run_id,))
            .fetchone()
        )
        return row["read_root"] if row else None

    def cancel_app_run(self, app: str, run_id: str) -> AppRunCancel | None:
        """Cancel one app's run; None when it has no such run. Repeating is harmless.

        A run whose turn has not started ends here. A working one gets the ordinary
        token-fenced cancel and stays ``running`` until its attempt ends."""
        node_id: str | None = None
        turn_changed = False
        try:
            with self._managed_write("cancel_app_run") as conn:
                record = _read_app_run(conn, app, run_id)
                if record is None:
                    return None
                if record.status in TERMINAL_STATUSES or not record.attempts:
                    return AppRunCancel(record=record)
                now = _now()
                task_id = record.attempts[-1].task_id
                task = conn.execute(
                    "SELECT status FROM mesh_tasks WHERE id = ?", (task_id,)
                ).fetchone()
                status = str(task["status"]) if task else ""
                ended = status in ("cancelled", "withdrawn")
                if status == "queued":
                    self.withdraw_turn(task_id, actor=f"app:{app}", connection=conn)
                    ended = turn_changed = True
                elif status in ("pending", "claimed", "running", "recovery_required"):
                    outcome = self.request_turn_cancel(task_id, actor=f"app:{app}", connection=conn)
                    ended = outcome.outcome == "cancelled"
                    turn_changed = True
                    node_id = outcome.node_id if outcome.outcome == "requested" else None
                # A turn that already completed is not cancelled after the fact.
                if status != "completed":
                    with _wiping(conn):
                        conn.execute(
                            "UPDATE inference_runs SET updated_at = ?, "
                            "cancel_requested_at = COALESCE(cancel_requested_at, ?) WHERE run_id = ?",
                            (now, now, run_id),
                        )
                if ended:
                    with _wiping(conn):
                        conn.execute(
                            "UPDATE inference_runs SET status = 'cancelled', completed_at = ? "
                            "WHERE run_id = ?",
                            (now, run_id),
                        )
                    conn.execute(
                        "UPDATE inference_run_attempts SET ended_at = ?, outcome = 'cancelled' "
                        "WHERE run_id = ? AND ended_at IS NULL",
                        (now, run_id),
                    )
                    self._close_session_turns(conn, record.attempts[-1].session_id, "app_run", now)
                record = _read_app_run(conn, app, run_id)
                assert record is not None
        except sqlite3.Error as e:
            raise _turn_backing_error("cancel_app_run", e) from e
        return AppRunCancel(record=record, node_id=node_id, turn_changed=turn_changed)

    def app_run_counts(self) -> list[AppRunCounts]:
        """Waiting and running runs per app, in one query."""
        rows = self._conn().execute(
            "SELECT r.app, SUM(COALESCE(t.status, '') IN ('queued', 'pending')) AS waiting, "
            "SUM(COALESCE(t.status, '') NOT IN ('queued', 'pending')) "
            "AS running FROM inference_runs r "
            "LEFT JOIN inference_run_attempts a ON a.run_id = r.run_id AND a.ended_at IS NULL "
            "LEFT JOIN mesh_tasks t ON t.id = a.task_id "
            "WHERE r.status IN ('queued', 'running') GROUP BY r.app ORDER BY r.app"
        )
        return [AppRunCounts.model_validate(dict(row)) for row in rows]

    def app_run_usage(self, since: str) -> list[AppRunUsage]:
        """Tokens of the runs that ended since ``since``, per app and model, in one
        query. A run's usage holds all its attempts that reported any. Codex counts
        cached input inside ``input_tokens``; Claude counts it beside them."""
        rows = self._conn().execute(
            "WITH ended AS (SELECT app, backend, COALESCE(model_used, model) AS model, "
            "json_extract(usage, '$.input_tokens') AS input, "
            "json_extract(usage, '$.output_tokens') AS output, "
            "COALESCE(json_extract(usage, '$.cached_input_tokens'), 0) AS cached, "
            "COALESCE(json_extract(usage, '$.cache_read_input_tokens'), 0) AS cache_read, "
            "COALESCE(json_extract(usage, '$.cache_creation_input_tokens'), 0) AS cache_creation "
            "FROM inference_runs WHERE completed_at >= ?), "
            "priced AS (SELECT *, input IS NOT NULL AND output IS NOT NULL AS known FROM ended) "
            "SELECT app, model, SUM(known) AS runs_with_usage, "
            "SUM(NOT known) AS runs_without_usage, "
            "COALESCE(SUM(CASE WHEN known THEN input - CASE WHEN backend = 'codex' "
            "THEN MIN(cached, input) ELSE 0 END END), 0) AS input, "
            "COALESCE(SUM(CASE WHEN known THEN output END), 0) AS output, "
            "COALESCE(SUM(CASE WHEN known THEN CASE WHEN backend = 'codex' "
            "THEN MIN(cached, input) ELSE cache_read END END), 0) AS cache_read, "
            "COALESCE(SUM(CASE WHEN known THEN cache_creation END), 0) AS cache_creation "
            "FROM priced GROUP BY app, backend, model",
            (since,),
        )
        return [AppRunUsage.model_validate(dict(row)) for row in rows]

    def _enqueue_run_turn(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        app: str,
        backend: str,
        session_id: str,
        node_id: str,
        operation_id: str,
    ) -> str:
        """The one turn of an attempt. Its prompt is a label; the content is added
        to the claim response (``_claim_app_run``)."""
        label = f"app run {run_id}"
        turn = self.enqueue_turn(
            session_id=session_id,
            backend=backend,
            payload={
                "prompt": label,
                "metadata": {"session_id": session_id, "source": "app_run"},
            },
            body=label,
            operation_id=operation_id,
            idempotency_scope=f"app:{app}",
            turn_source="app",
            machine_id=node_id,
            require_enrolled=True,
            connection=conn,
        )
        return str(turn)

    def app_run_silent_nodes(self) -> list[str]:
        """Nodes that hold a working run and are missing, offline or silent."""
        silent = (datetime.now(UTC) - timedelta(seconds=app_limits.NODE_LOST_SEC)).isoformat()
        try:
            rows = self._conn().execute(
                "SELECT DISTINCT t.machine_id FROM inference_runs r "
                "JOIN inference_run_attempts a ON a.run_id = r.run_id AND a.ended_at IS NULL "
                "JOIN mesh_tasks t ON t.id = a.task_id "
                "LEFT JOIN nodes n ON n.node_id = t.machine_id "
                "WHERE r.status IN ('queued', 'running') "
                "AND t.status IN ('claimed', 'running') AND t.machine_id IS NOT NULL "
                "AND (n.node_id IS NULL OR n.status = 'offline' OR n.last_heartbeat < ?)",
                (silent,),
            )
            return [str(r["machine_id"]) for r in rows]
        except sqlite3.Error as e:
            raise _turn_backing_error("app_run_silent_nodes", e) from e

    def app_run_candidates(
        self, queue_timeout_sec: int, limit: int, lost_nodes: Sequence[str] = ()
    ) -> list[AppRunCandidate]:
        """Open runs whose current turn has ended, is lost or has waited too long.
        Bounded by ``limit``; the open runs are bounded by the waiting room."""
        now = datetime.now(UTC)
        silent = (now - timedelta(seconds=app_limits.NODE_LOST_SEC)).isoformat()
        stale = (now - timedelta(seconds=queue_timeout_sec)).isoformat()
        try:
            rows = (
                self._conn()
                .execute(
                    "SELECT r.run_id, r.app, a.attempt, a.task_id, t.status AS turn_status, "
                    "t.error_class, r.cancel_requested_at, r.backend, r.model, "
                    "r.model_used, r.output, r.content, "
                    f"{_KEY_REVOKED_SQL} AS key_revoked, "
                    "(SELECT v.actor FROM mesh_turn_revisions v WHERE v.task_id = t.id "
                    "AND v.change_kind = 'withdraw' ORDER BY v.revision DESC LIMIT 1) "
                    "AS withdrawn_by FROM inference_runs r "
                    "JOIN inference_run_attempts a ON a.run_id = r.run_id AND a.ended_at IS NULL "
                    "LEFT JOIN mesh_tasks t ON t.id = a.task_id "
                    "WHERE r.status IN ('queued', 'running') AND (t.id IS NULL "
                    "OR t.status IN ('completed', 'failed', 'cancelled', 'withdrawn', "
                    "'failed_node_offline', 'recovery_required') "
                    "OR (t.status IN ('claimed', 'running') AND t.claimed_at < ? "
                    "AND t.machine_id IN (SELECT value FROM json_each(?))) "
                    "OR (t.status IN ('queued', 'pending') "
                    f"AND (a.created_at < ? OR {_KEY_REVOKED_SQL}))) "
                    "ORDER BY r.updated_at, r.run_id LIMIT ?",
                    (silent, json.dumps(list(lost_nodes)), stale, max(0, int(limit))),
                )
                .fetchall()
            )
        except sqlite3.Error as e:
            raise _turn_backing_error("app_run_candidates", e) from e
        return [
            AppRunCandidate.model_validate(
                {
                    **{k: v for k, v in dict(r).items() if k != "content"},
                    "output_schema": json.loads(r["content"] or "{}").get("output_schema"),
                }
            )
            for r in rows
        ]

    def finish_app_run(
        self, found: AppRunCandidate, status: str, error_code: str | None = None
    ) -> bool:
        """End a run, if it still is what ``found`` saw; its live turn ends with it,
        in one transaction. False when something changed: the next pass reads again."""
        try:
            with self._managed_write("finish_app_run") as conn:
                attempt = self._end_attempt(conn, found, error_code or status)
                if attempt is None:
                    return False
                now = _now()
                with _wiping(conn):
                    conn.execute(
                        "UPDATE inference_runs SET status = ?, error_code = ?, "
                        "output = CASE WHEN ? = 'completed' THEN output END, "
                        "model_used = CASE WHEN ? = 'completed' THEN model_used END, "
                        "updated_at = ?, completed_at = ? WHERE run_id = ?",
                        (status, error_code, status, status, now, now, found.run_id),
                    )
        except sqlite3.Error as e:
            raise _turn_backing_error("finish_app_run", e) from e
        return True

    def retry_app_run(
        self, found: AppRunCandidate, insert_session: Callable[[Any, str], str]
    ) -> bool:
        """Close the lost attempt and admit the next one, on a newly chosen node, in
        one transaction: a late result of the old attempt then changes nothing.
        Raises ``RunRefused`` when no node can take it or the run's key is revoked;
        then nothing changed."""
        try:
            with self._managed_write("retry_app_run") as conn:
                run = conn.execute(
                    "SELECT access, backend, read_root, key_id, cancel_requested_at "
                    "FROM inference_runs WHERE run_id = ?",
                    (found.run_id,),
                ).fetchone()
                if run is None or run["cancel_requested_at"] is not None:
                    return False
                key = conn.execute(
                    "SELECT * FROM app_keys WHERE key_id = ?", (run["key_id"],)
                ).fetchone()
                if key is None or key["revoked_at"] is not None:
                    raise RunRefused(403, "key_revoked", "the run's key is revoked")
                folders = _app_key(key).scope.read_folders
                if self._end_attempt(conn, found, "lost") is None:
                    return False
                node_id = _choose_run_node(
                    conn,
                    AccessLevel(run["access"]),
                    run["backend"],
                    tuple(f.node for f in folders if f.path == run["read_root"]),
                )
                session_id = insert_session(conn, node_id)
                number = found.attempt + 1
                task_id = self._enqueue_run_turn(
                    conn,
                    found.run_id,
                    found.app,
                    run["backend"],
                    session_id,
                    node_id,
                    f"{found.run_id}-{number}",
                )
                now = _now()
                conn.execute(
                    "INSERT INTO inference_run_attempts "
                    "(run_id, attempt, session_id, task_id, node_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (found.run_id, number, session_id, task_id, node_id, now),
                )
                with _wiping(conn):
                    conn.execute(
                        "UPDATE inference_runs SET output = NULL, model_used = NULL, updated_at = ? "
                        "WHERE run_id = ?",
                        (now, found.run_id),
                    )
        except sqlite3.Error as e:
            raise _turn_backing_error("retry_app_run", e) from e
        return True

    def _end_attempt(
        self, conn: sqlite3.Connection, found: AppRunCandidate, outcome: str
    ) -> str | None:
        """Inside the caller's transaction: close the current attempt, its turn and
        its session, and add its usage to the run. None when ``found`` is outdated."""
        attempt = conn.execute(
            "SELECT a.session_id, t.status, t.usage_json, r.usage FROM inference_runs r "
            "JOIN inference_run_attempts a ON a.run_id = r.run_id AND a.ended_at IS NULL "
            "LEFT JOIN mesh_tasks t ON t.id = a.task_id "
            "WHERE r.run_id = ? AND a.task_id = ? AND r.status IN ('queued', 'running')",
            (found.run_id, found.task_id),
        ).fetchone()
        if attempt is None or attempt["status"] != found.turn_status:
            return None
        now = _now()
        status = attempt["status"]
        if status == "queued":
            self.withdraw_turn(found.task_id, actor="app_run", connection=conn)
        elif status in ("pending", "claimed", "running", "recovery_required"):
            # Tells a carrier that comes back to stop; its attempt is over either way.
            self.request_turn_cancel(found.task_id, actor="app_run", connection=conn)
            conn.execute(
                "UPDATE mesh_tasks SET status = 'failed', error = 'app run attempt lost', "
                "error_class = 'node_lost', completed_at = ?, updated_at = ?, "
                "effects_state = 'telemetry' WHERE id = ? AND queue_protocol = 1 "
                "AND status IN ('claimed', 'running', 'recovery_required')",
                (now, now, found.task_id),
            )
        conn.execute(
            "UPDATE inference_run_attempts SET ended_at = ?, outcome = ? "
            "WHERE run_id = ? AND task_id = ?",
            (now, outcome, found.run_id, found.task_id),
        )
        with _wiping(conn):
            conn.execute(
                "UPDATE inference_runs SET usage = ? WHERE run_id = ?",
                (_added_usage(attempt["usage"], attempt["usage_json"]), found.run_id),
            )
        self._close_session_turns(conn, attempt["session_id"], "app_run", now)
        return str(attempt["session_id"])

    def expired_app_runs(self, before: str, limit: int) -> list[tuple[str, list[str]]]:
        """``(run_id, its sessions)`` of ended runs past retention, oldest first."""
        try:
            conn = self._conn()
            runs = conn.execute(
                "SELECT run_id FROM inference_runs WHERE content_cleared_at IS NULL "
                "AND completed_at < ? AND status IN ('completed', 'failed', 'cancelled') "
                "ORDER BY completed_at LIMIT ?",
                (before, max(0, int(limit))),
            ).fetchall()
            return [
                (
                    str(r["run_id"]),
                    [
                        str(a["session_id"])
                        for a in conn.execute(
                            "SELECT session_id FROM inference_run_attempts WHERE run_id = ?",
                            (r["run_id"],),
                        )
                    ],
                )
                for r in runs
            ]
        except sqlite3.Error as e:
            raise _turn_backing_error("expired_app_runs", e) from e

    def clear_app_run(self, run_id: str) -> None:
        """Drop an ended run's content, output, turns and sessions. Status, usage,
        attempts and the idempotency key stay; the cost estimate is made from usage."""
        try:
            with self._managed_write("clear_app_run") as conn:
                with _wiping(conn):
                    cleared = conn.execute(
                        "UPDATE inference_runs SET content = NULL, output = NULL, "
                        "content_cleared_at = ? WHERE run_id = ? AND content_cleared_at IS NULL "
                        "AND status IN ('completed', 'failed', 'cancelled')",
                        (_now(), run_id),
                    ).rowcount
                if not cleared:
                    return
                sessions = [
                    str(r["session_id"])
                    for r in conn.execute(
                        "SELECT session_id FROM inference_run_attempts WHERE run_id = ?", (run_id,)
                    )
                ]
                for sid in sessions:
                    conn.execute(
                        "DELETE FROM mesh_turn_revisions WHERE task_id IN "
                        "(SELECT id FROM mesh_tasks WHERE session_id = ?)",
                        (sid,),
                    )
                    conn.execute("DELETE FROM task_events WHERE session_id = ?", (sid,))
                    conn.execute("DELETE FROM mesh_tasks WHERE session_id = ?", (sid,))
                self.delete_empty_closed_sessions(sessions, connection=conn)
        except sqlite3.Error as e:
            raise _turn_backing_error("clear_app_run", e) from e

    def node_accepts_staged_files(self, node_id: str) -> bool:
        """Whether the node's last heartbeat advertised multi-file turns."""
        return self._node_advertises(node_id, "staged_files")

    def open_staged_file_ids(self) -> set[str]:
        """Uploads that a turn or delivery which has not finished still needs."""
        rows = self._conn().execute(
            f"SELECT {_STAGED_FILES_SQL} FROM mesh_tasks t WHERE t.status IN "
            "('queued', 'pending', 'claimed', 'running', 'recovery_required')"
        )
        return {ref["file_id"] for row in rows for ref in staged_file_refs(row[0])}

    def _node_advertises(self, node_id: str, feature: str) -> bool:
        """Offline nodes keep their last answer, so queued work is judged the same way."""
        row = (
            self._conn()
            .execute("SELECT live_state FROM nodes WHERE node_id = ?", (node_id,))
            .fetchone()
        )
        try:
            state = json.loads((row[0] if row else None) or "{}")
        except (TypeError, ValueError):
            return False
        return isinstance(state, dict) and state.get(feature) is True

    def node_offers_access(self, node_id: str, backend: str, level: str) -> bool:
        """Whether this LIVE carrier registered that it enforces ``level`` for
        ``backend`` (#475). An unknown node or an unreadable record offers none."""
        row = (
            self._conn()
            .execute(
                "SELECT access_levels FROM nodes WHERE node_id = ? "
                "AND status = 'online' AND last_heartbeat >= ?",
                (node_id, _carrier_fresh_cutoff()),
            )
            .fetchone()
        )
        return row is not None and _offers_access(row[0], backend, level)

    def live_managed_backends(self) -> dict[str, list[str]]:
        """Every live carrier's managed backends (``node_managed_backends`` in one read)."""
        rows = self._conn().execute(
            "SELECT node_id, managed_backends FROM nodes "
            "WHERE status = 'online' AND last_heartbeat >= ?",
            (_carrier_fresh_cutoff(),),
        )
        return {str(r["node_id"]): json.loads(r["managed_backends"] or "[]") for r in rows}

    def node_managed_backends(self, node_id: str, *, live: bool = True) -> list[str]:
        """[A82 Stage 4a rework] Backends the node REGISTERED as managed-capable
        (persisted at registration, so any gateway process can resolve a carrier
        assignment even when the task server runs out of process). Only a LIVE
        carrier counts (rework 2): status online AND a heartbeat within
        `mesh.node_heartbeat_timeout_sec`; an offline/stale node ⇒ [].
        [A82 pre-cutover] ``live=False`` returns the registration regardless of
        liveness (the offline-carrier admission policy); unknown node ⇒ []."""
        if not node_id:
            return []
        row = (
            self._conn()
            .execute(
                "SELECT managed_backends FROM nodes WHERE node_id = ? "
                "AND status = 'online' AND last_heartbeat >= ?",
                (node_id, _carrier_fresh_cutoff()),
            )
            .fetchone()
            if live
            else self._conn()
            .execute(
                "SELECT managed_backends FROM nodes WHERE node_id = ?",
                (node_id,),
            )
            .fetchone()
        )
        if row is None:
            return []
        try:
            vals = json.loads(row[0] or "[]")
        except (TypeError, ValueError):
            return []
        return [v for v in vals if isinstance(v, str)] if isinstance(vals, list) else []

    def requeue_turns_on_dead_carriers(self, limit: int = 25) -> list[str]:
        """[A82 Stage 4a rework 2] A managed row activated to a carrier that then
        went offline / stopped heart-beating must not wedge silently. An
        UNCLAIMED `pending` row (nothing started, no token) on such a carrier is
        returned to `queued` with an operator-visible `blocked_reason`
        (`carrier_offline: <node>`) and the blocked-head backoff; activation
        re-resolves the assignment when a live carrier exists again (a pinned
        session is never relocated). Claimed/running rows are the Stage-3
        recovery machinery's, untouched. Bounded (LIMIT)."""
        cutoff = _carrier_fresh_cutoff()
        moved: list[str] = []
        # Read first (no write lock): the common case — nothing to requeue — never
        # takes BEGIN IMMEDIATE on every scheduler pass.
        # [A82 Stage 7] INDEXED BY the open-row partial index (+ its exact
        # predicate): with history + ANALYZE stats SQLite otherwise chose a full
        # mesh_tasks scan on every scheduler pass.
        if (
            self._conn()
            .execute(
                f"""
            SELECT 1 FROM mesh_tasks t INDEXED BY idx_mesh_turns_session_open
            LEFT JOIN nodes n ON n.node_id = t.machine_id
            WHERE {_MANAGED_OPEN_PREDICATE.replace("queue_protocol", "t.queue_protocol").replace("status IN", "t.status IN")}
              AND t.status = 'pending'
              AND (n.node_id IS NULL OR n.status != 'online' OR n.last_heartbeat < ?)
            LIMIT 1
            """,
                (cutoff,),
            )
            .fetchone()
            is None
        ):
            return moved
        try:
            with self._managed_write("requeue_turns_on_dead_carriers") as conn:
                rows = conn.execute(
                    f"""
                    SELECT t.id, t.machine_id FROM mesh_tasks t INDEXED BY idx_mesh_turns_session_open
                    LEFT JOIN nodes n ON n.node_id = t.machine_id
                    WHERE {_MANAGED_OPEN_PREDICATE.replace("queue_protocol", "t.queue_protocol").replace("status IN", "t.status IN")}
                      AND t.status = 'pending'
                      AND (n.node_id IS NULL OR n.status != 'online' OR n.last_heartbeat < ?)
                    LIMIT ?
                    """,
                    (cutoff, max(0, int(limit))),
                ).fetchall()
                for r in rows:
                    conn.execute(
                        "UPDATE mesh_tasks SET status = 'queued', activated_at = NULL, "
                        "updated_at = ? WHERE id = ? AND queue_protocol = 1 AND status = 'pending'",
                        (_now(), r["id"]),
                    )
                    if conn.execute("SELECT changes()").fetchone()[0]:
                        _apply_turn_block(conn, r["id"], f"carrier_offline: {r['machine_id']}")
                        moved.append(r["id"])
            return moved
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("requeue_turns_on_dead_carriers", err=e)

    def release_carrier_offline_holds(self, node_id: str) -> int:
        """[A82 pre-cutover rework, F6] The carrier ``node_id`` is back online:
        its queued managed rows held ``carrier_offline: <node_id>`` become
        eligible at once (``blocked_until`` cleared) instead of waiting out the
        blocked-head backoff (up to 300 s). The reason stays visible until the
        scheduler activates (or re-blocks) the row. Read first: the common case
        (nothing held for the node) takes no write lock. Returns rows released."""
        reason = f"carrier_offline: {node_id}"
        query = (
            "FROM mesh_tasks WHERE queue_protocol = 1 AND status = 'queued' "
            "AND blocked_reason = ? AND blocked_until IS NOT NULL"
        )
        if (
            not node_id
            or self._conn().execute(f"SELECT 1 {query} LIMIT 1", (reason,)).fetchone() is None
        ):
            return 0
        try:
            with self._managed_write("release_carrier_offline_holds") as conn:
                return conn.execute(
                    f"UPDATE mesh_tasks SET blocked_until = NULL, updated_at = ? WHERE id IN (SELECT id {query})",
                    (_now(), reason),
                ).rowcount
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("release_carrier_offline_holds", err=e)

    def refresh_enrollment_presence(self) -> bool | None:
        """[A82 Stage 4a rework] Reload the process-level presence flag with one
        bounded query. On failure an earlier True stays; an earlier False becomes None
        (unknown ⇒ callers treat enrollment as possibly present and fail closed),
        because another process may have enrolled a session since."""
        with self._presence_lock:
            generation = self._enroll_generation
        try:
            row = (
                self._conn()
                .execute("SELECT 1 FROM sessions WHERE turn_queue_enrolled = 1 LIMIT 1")
                .fetchone()
            )
            present = row is not None
            with self._presence_lock:
                # Never lower the flag while an enrollment is in flight or one
                # started/committed since our read began (its marker may not
                # have been visible to the read).
                if present or (
                    generation == self._enroll_generation and not self._enrolls_in_flight
                ):
                    self._any_enrolled = present
        except sqlite3.Error as e:
            logger.warning("event=turn_queue_enrollment_presence_failed err=%s", e)
            with self._presence_lock:
                self._any_enrolled = self._any_enrolled or None
                return self._any_enrolled
        return self._any_enrolled

    def any_session_enrolled(self) -> bool | None:
        """True / False, or None when it could never be determined. Unknown is
        retried once per call (a single bounded read)."""
        if self._any_enrolled is None:
            return self.refresh_enrollment_presence()
        return self._any_enrolled

    def operator_stop_hold(self, session_id: str) -> str | None:
        """[A82 Stage 4b rework 2] The durable operator-stop hold record of a
        session ('operator_stop') or None. One PK read."""
        row = (
            self._conn()
            .execute(
                "SELECT turn_queue_hold FROM sessions WHERE session_id = ?",
                ((session_id or "").strip(),),
            )
            .fetchone()
        )
        return (row[0] or None) if row else None

    def heartbeat_eligible(
        self,
        session_id: str,
        *,
        exclude_turn_id: str | None = None,
    ) -> bool:
        """[A82 Stage 4d] Is the session truly idle for OPTIONAL automation (a
        cache heartbeat)? See ``_session_idle_for_optional_turn``. Admission
        re-checks the same predicate inside its transaction (``idle_only``)
        and activation re-checks it excluding the heartbeat itself."""
        sid = (session_id or "").strip()
        if not sid:
            return False
        return _session_idle_for_optional_turn(self._conn(), sid, exclude_turn_id)

    def open_session_routes(self) -> list[dict[str, Any]]:
        """[A82 Stage 8a] ``(machine_id, backend, sessions)`` groups of the
        enrolled, non-closed sessions — the carrier-coverage input. One bounded
        scan of the sessions table (no mesh_tasks read)."""
        rows = (
            self._conn()
            .execute(
                "SELECT COALESCE(machine_id, '') AS machine_id, COALESCE(backend, '') AS backend, "
                "COUNT(*) AS sessions FROM sessions "
                "WHERE turn_queue_enrolled = 1 AND COALESCE(status, '') != 'closed' "
                "GROUP BY COALESCE(machine_id, ''), COALESCE(backend, '')"
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def session_ever_claimed(self, session_id: str) -> bool:
        """[A82 Stage 8a] Did any carrier ever claim a row of this session (any
        protocol)? One index-served existence read."""
        row = (
            self._conn()
            .execute(
                "SELECT 1 FROM mesh_tasks WHERE session_id = ? AND claimed_by IS NOT NULL LIMIT 1",
                ((session_id or "").strip(),),
            )
            .fetchone()
        )
        return row is not None

    def is_session_enrolled(self, session_id: str) -> bool:
        row = (
            self._conn()
            .execute(
                "SELECT turn_queue_enrolled FROM sessions WHERE session_id = ?",
                ((session_id or "").strip(),),
            )
            .fetchone()
        )
        return bool(row and row[0])

    def list_turn_requests(
        self,
        session_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Bounded queue cards for one session, without result/payload secrets.

        [A82 Stage 6] Run order (``queue_sequence`` ASC — the active slot holder
        first, then the waiting items in the order they will run); the cursor is
        the last sequence of the previous page. Rows carry a ≤2 KiB preview, never
        the full prompt, and a 1-based ``queue_position`` snapshot."""
        sid = (session_id or "").strip()
        page_size = min(100, max(1, int(limit)))
        cursor = max(0, int(after_sequence))
        try:
            conn = self._conn()
            session = conn.execute(
                "SELECT turn_queue_enrolled, turn_queue_paused, turn_queue_hold "
                "FROM sessions WHERE session_id = ?",
                (sid,),
            ).fetchone()
            if session is None:
                raise TurnNotFoundError("unknown session", session_id=sid)
            rows = conn.execute(
                f"""
                SELECT t.id, t.session_id, t.status, t.revision, t.queue_sequence,
                       t.turn_source, t.turn_kind, t.sender_session_id,
                       CASE WHEN {_MANAGED_CASE_BINDING_GATE_SQL}
                            THEN t.blocked_reason ELSE 'manager_rebound' END AS blocked_reason,
                       t.created_at, t.activated_at, t.started_at,
                       substr(t.prompt, 1, 2048) AS preview
                FROM mesh_tasks t INDEXED BY idx_mesh_turns_session_open
                WHERE t.session_id = ? AND t.queue_protocol = 1
                  AND t.status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required')
                  AND t.queue_sequence > ?
                ORDER BY t.queue_sequence ASC LIMIT ?
                """,
                (sid, cursor, page_size + 1),
            ).fetchall()
            has_more = len(rows) > page_size
            page = [dict(row) for row in rows[:page_size]]
            counts = conn.execute(
                "SELECT COUNT(*) AS open_count, "
                "COALESCE(SUM(CASE WHEN status = 'queued' THEN 1 ELSE 0 END), 0) AS queued, "
                "COALESCE(SUM(CASE WHEN queue_sequence <= ? THEN 1 ELSE 0 END), 0) AS before_cursor, "
                "MAX(CASE WHEN status != 'queued' THEN id END) AS active_id, "
                "MAX(CASE WHEN status != 'queued' THEN status END) AS active_status "
                "FROM mesh_tasks INDEXED BY idx_mesh_turns_session_open "
                "WHERE session_id = ? AND queue_protocol = 1 AND "
                "status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required')",
                (cursor, sid),
            ).fetchone()
            for offset, item in enumerate(page):
                item["preview"] = (
                    (item["preview"] or "")
                    .encode("utf-8")[:2048]
                    .decode(
                        "utf-8",
                        errors="ignore",
                    )
                )
                item["queue_position"] = int(counts["before_cursor"]) + offset + 1
            # [A82 Stage 8a] Operator surface: finished turns whose post-commit
            # effects (notification / history / telemetry) ended `failed` —
            # [review F5] only those AFTER the session's latest delivered turn
            # (a later conversational turn that ran and reached `done`), so the
            # label clears once a reply gets through. Failed rows come from
            # their partial index; each probes only later sequences of its
            # session (idx_mesh_turns_session_sequence).
            effects = conn.execute(
                """
                SELECT COUNT(*),
                       (SELECT f2.id FROM mesh_tasks f2 INDEXED BY idx_mesh_tasks_effects_failed
                        WHERE f2.session_id = ? AND f2.effects_state = 'failed'
                        ORDER BY f2.queue_sequence DESC LIMIT 1)
                FROM mesh_tasks f INDEXED BY idx_mesh_tasks_effects_failed
                WHERE f.session_id = ? AND f.effects_state = 'failed'
                  AND NOT EXISTS (
                      SELECT 1 FROM mesh_tasks d INDEXED BY idx_mesh_turns_session_sequence
                      WHERE d.session_id = f.session_id AND d.queue_protocol = 1
                        AND d.queue_sequence > f.queue_sequence
                        AND d.effects_state = 'done' AND d.started_at IS NOT NULL
                        AND COALESCE(d.turn_kind, '') != 'compaction'
                  )
                """,
                (sid, sid),
            ).fetchone()
            if not int(effects[0] or 0):
                effects = (0, None)
            # [A101] Read-only projection of WHY the head managed turn is held
            # (quota / transient / retry / rebind / carrier / backoff / legacy /
            # lineage) so the session window can surface the hold + the quota
            # resume decision co-located with the composer. Pure mirror of the
            # scheduler gates; no scheduling effect.
            block = self._session_block_state(
                conn, sid, bool(session["turn_queue_paused"]), session["turn_queue_hold"]
            )
            return {
                "effects_failed": int(effects[0] or 0),
                "effects_failed_turn_id": effects[1],
                "turns": page,
                "count": int(counts["open_count"]),
                "queued": int(counts["queued"]),
                "active_turn_id": counts["active_id"],
                "active_status": counts["active_status"],
                "next_cursor": page[-1]["queue_sequence"] if has_more and page else None,
                "enrolled": bool(session["turn_queue_enrolled"]),
                "paused": bool(session["turn_queue_paused"]),
                "hold": session["turn_queue_hold"],
                "blocked": block["blocked"],
                "pause_reason": block["pause_reason"],
                "resume_case_id": block["resume_case_id"],
            }
        except TurnQueueError:
            raise
        except Exception as exc:
            raise _turn_backing_error("list_turn_requests", session_id=sid, err=exc)

    def get_turn_request(self, task_id: str) -> dict[str, Any] | None:
        """One managed editable intent; never expose claim or sender secrets.
        [A82 Stage 6] ``queue_position`` is the 1-based run-order snapshot among
        the session's open rows (None once terminal)."""
        try:
            row = (
                self._conn()
                .execute(
                    f"""
                SELECT t.id, t.session_id, t.status, t.revision, t.queue_sequence,
                       t.turn_source, t.turn_kind, t.sender_session_id,
                       CASE WHEN {_MANAGED_CASE_BINDING_GATE_SQL}
                            THEN t.blocked_reason ELSE 'manager_rebound' END AS blocked_reason,
                       t.prompt AS body, {_STAGED_FILES_SQL} AS staged_files,
                       t.created_at, t.activated_at, t.started_at,
                       t.completed_at, t.flow_run_id, t.effects_state, t.effects_error,
                       CASE WHEN t.status IN ('queued', 'pending', 'claimed', 'running',
                                              'recovery_required')
                            THEN (SELECT COUNT(*) FROM mesh_tasks o
                                  INDEXED BY idx_mesh_turns_session_open
                                  WHERE o.session_id = t.session_id AND o.queue_protocol = 1
                                    AND o.status IN ('queued', 'pending', 'claimed', 'running',
                                                     'recovery_required')
                                    AND o.queue_sequence <= t.queue_sequence)
                       END AS queue_position
                FROM mesh_tasks t WHERE t.id = ? AND t.queue_protocol = 1
                """,
                    (task_id,),
                )
                .fetchone()
            )
            return dict(row) if row else None
        except Exception as exc:
            raise _turn_backing_error("get_turn_request", task_id=task_id, err=exc)

    def turn_session_id(self, task_id: str) -> str | None:
        """[A82 Stage 6] The session that owns a managed row (one PK read)."""
        row = (
            self._conn()
            .execute(
                "SELECT session_id FROM mesh_tasks WHERE id = ? AND queue_protocol = 1",
                (task_id,),
            )
            .fetchone()
        )
        return str(row[0]) if row and row[0] else None

    def _session_block_state(
        self,
        conn: Any,
        session_id: str,
        paused: bool,
        hold: str | None,
        *,
        now: str | None = None,
    ) -> dict[str, Any]:
        """[A101] Read-only projection: WHY the session's head managed turn is
        held, mirroring the scheduler gates (``_MANAGED_RETRY_GATE_SQL`` and its
        factored quota/transient/retry fragments, ``_MANAGED_CASE_BINDING_GATE_SQL``,
        head-select ``not_before``/``blocked_until``/``lineage_state`` and
        ``activate_prepared_turn``'s legacy-drain check).

        Pure read — NO writes, NO scheduling effect. The hold is evaluated on the
        earliest still-``queued`` managed row (exactly the row head-selection would
        try to activate); if none is queued, nothing is held. Reason is reported in
        operator priority (diagnosis §5b): operator hold/pause → quota → transient →
        retry → manager rebind → carrier offline → backoff → legacy drain → lineage.
        ``resume_case_id`` is populated ONLY for the quota hold — the single state
        that needs a manual operator decision (``CaseResumePanel``); every other
        reason is auto-clearing or operator-column and carries no resume affordance.

        Defensive by contract: any projection error degrades to "not blocked" so a
        read-model add can never break the queue page (§7 backing-resource failure).
        """
        empty: dict[str, Any] = {"blocked": False, "pause_reason": None, "resume_case_id": None}
        if hold:
            return {"blocked": True, "pause_reason": "operator_hold", "resume_case_id": None}
        if paused:
            return {"blocked": True, "pause_reason": "operator_pause", "resume_case_id": None}
        ts = now or _now()
        try:
            flags = conn.execute(
                f"""
                SELECT
                  CASE WHEN {_QUOTA_PAUSE_ACTIVE_SQL} THEN 1 ELSE 0 END AS quota_held,
                  CASE WHEN {_TRANSIENT_PAUSE_ACTIVE_SQL} THEN 1 ELSE 0 END AS transient_held,
                  CASE WHEN {_RETRY_PAUSE_PENDING_SQL} THEN 1 ELSE 0 END AS retry_held,
                  CASE WHEN {_MANAGED_CASE_BINDING_GATE_SQL} THEN 0 ELSE 1 END AS rebound,
                  t.blocked_reason AS blocked_reason,
                  t.blocked_until AS blocked_until,
                  t.not_before AS not_before,
                  t.lineage_state AS lineage_state,
                  COALESCE(t.flow_run_id, s.current_case_id) AS case_id
                FROM mesh_tasks t
                JOIN sessions s ON s.session_id = t.session_id
                WHERE t.session_id = ? AND t.queue_protocol = 1 AND t.status = 'queued'
                ORDER BY t.queue_sequence ASC LIMIT 1
                """,
                (session_id,),
            ).fetchone()
            if flags is None:
                return dict(empty)
            if flags["quota_held"]:
                return {
                    "blocked": True,
                    "pause_reason": "quota",
                    "resume_case_id": flags["case_id"],
                }
            if flags["transient_held"]:
                return {"blocked": True, "pause_reason": "transient", "resume_case_id": None}
            if flags["retry_held"]:
                return {"blocked": True, "pause_reason": "retry", "resume_case_id": None}
            if flags["rebound"]:
                return {"blocked": True, "pause_reason": "manager_rebound", "resume_case_id": None}
            reason = str(flags["blocked_reason"] or "")
            if reason.startswith("carrier_offline"):
                return {"blocked": True, "pause_reason": "carrier_offline", "resume_case_id": None}
            if reason.startswith("legacy_work_draining"):
                return {"blocked": True, "pause_reason": "legacy_draining", "resume_case_id": None}
            # A still-live protocol-0 EXECUTION row drains the session even before
            # an activation attempt stamps the ``legacy_work_draining`` reason.
            if conn.execute(_LEGACY_EXEC_LIVE_SQL, (session_id,)).fetchone() is not None:
                return {"blocked": True, "pause_reason": "legacy_draining", "resume_case_id": None}
            if (flags["blocked_until"] and str(flags["blocked_until"]) > ts) or (
                flags["not_before"] and str(flags["not_before"]) > ts
            ):
                conflict = _conflict_class(reason)
                return {
                    "blocked": True,
                    "pause_reason": _CONFLICT_PAUSE_REASON.get(conflict, "backoff"),
                    "resume_case_id": None,
                }
            if flags["lineage_state"] == "pending":
                return {"blocked": True, "pause_reason": "lineage", "resume_case_id": None}
            return dict(empty)
        except Exception as exc:  # never break the queue page on a projection error
            logger.debug("session_block_state projection failed session=%s err=%s", session_id, exc)
            return dict(empty)

    def session_turn_queue_states(self, session_ids: list[str]) -> dict[str, dict[str, Any]]:
        """[A82 Stage 6] Batched queue overlay for a page of session views: for
        each ENROLLED session in ``session_ids``, the waiting count and the
        ledger's active slot holder (read from the ledger, never from
        ``sessions.status``) plus the operator pause/hold. Unenrolled sessions are
        absent. Chunked IN-lists, two indexed sub-reads per enrolled session;
        no N+1 round trips."""
        out: dict[str, dict[str, Any]] = {}
        ids = [str(s) for s in dict.fromkeys(session_ids or []) if s]
        conn = self._conn()
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT s.session_id, s.turn_queue_paused, s.turn_queue_hold,
                       (SELECT COUNT(*) FROM mesh_tasks q INDEXED BY idx_mesh_turns_session_open
                        WHERE q.session_id = s.session_id AND q.queue_protocol = 1
                          AND q.status IN ('queued', 'pending', 'claimed', 'running',
                                           'recovery_required')
                          AND q.status = 'queued') AS queued,
                       (SELECT a.id || char(31) || a.status FROM mesh_tasks a
                        WHERE a.session_id = s.session_id AND a.queue_protocol = 1
                          AND a.status IN ('pending', 'claimed', 'running', 'recovery_required')
                        LIMIT 1) AS active
                FROM sessions s
                WHERE s.turn_queue_enrolled = 1 AND s.session_id IN ({marks})
                """,
                chunk,
            ).fetchall()
            for r in rows:
                active_id, _, active_status = (r["active"] or "").partition(chr(31))
                out[r["session_id"]] = {
                    "queued": int(r["queued"] or 0),
                    "active_turn_id": active_id or None,
                    "active_status": active_status or None,
                    "paused": bool(r["turn_queue_paused"]),
                    "hold": r["turn_queue_hold"],
                }
        return out

    def set_turn_queue_paused(self, session_id: str, paused: bool) -> dict[str, Any]:
        """Operator pause/resume; resume clears only an operator-stop hold."""
        sid = (session_id or "").strip()
        try:
            with self._managed_write("set_turn_queue_paused") as conn:
                row = conn.execute(
                    "SELECT status, turn_queue_enrolled FROM sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                if row is None:
                    raise TurnNotFoundError("unknown session", session_id=sid)
                if not row["turn_queue_enrolled"] or row["status"] == "closed":
                    raise OwnershipConflictError(
                        "session cannot change queue pause", session_id=sid
                    )
                now = _now()
                conn.execute(
                    "UPDATE sessions SET turn_queue_paused = ?, "
                    "config_revision = config_revision + 1, "
                    "updated_at = ? WHERE session_id = ?",
                    (int(paused), now, sid),
                )
                if not paused:
                    # [A82 Stage 6] Resume is the explicit operator release of an
                    # operator stop: the durable hold record AND its `cancelled`
                    # status (activation refuses both). Recovery, Case, provider
                    # deadline and approval gates live elsewhere and stay.
                    _release_stop_hold(conn, sid, now)
                state = conn.execute(
                    "SELECT turn_queue_paused, turn_queue_hold FROM sessions WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                return {
                    "session_id": sid,
                    "paused": bool(state["turn_queue_paused"]),
                    "hold": state["turn_queue_hold"],
                }
        except TurnQueueError:
            raise
        except Exception as exc:
            raise _turn_backing_error("set_turn_queue_paused", session_id=sid, err=exc)

    def get_active_turn(self, session_id: str) -> dict[str, Any] | None:
        """Return the single managed row that OWNS the session's active slot
        (design §4: stop must resolve the ACTIVE ledger row, not the newest
        submitted id).

        Reads the one non-terminal slot-holding protocol-1 row via the
        `idx_mesh_turns_one_active_session` partial unique index. Returns None if
        the session has no active managed turn (it may still have queued rows —
        those do NOT own the slot)."""
        sid = (session_id or "").strip()
        if not sid:
            return None
        row = (
            self._conn()
            .execute(
                """
            SELECT * FROM mesh_tasks
            WHERE session_id = ? AND queue_protocol = 1
              AND status IN ('pending', 'claimed', 'running', 'recovery_required')
            LIMIT 1
            """,
                (sid,),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def claim_turn(
        self,
        task_id: str,
        node_id: str,
        carrier_kind: str,
        incarnation_id: str | None = None,
    ) -> "ClaimToken":
        """Claim a managed pending/claimed turn, minting a FRESH opaque claim
        token bound to task + carrier kind + process incarnation + session
        (design §6).

        Compare-and-swap semantics:
          * `pending` → `claimed`: mints a new token, stamps carrier identity.
          * `claimed` by the SAME carrier process/incarnation that is NOT yet
            started: RE-mints a fresh token (a reoffer/reclaim SUPERSEDES the old
            token — OWN05). A `running`/terminal row cannot be re-claimed.
        Raises `TurnNotFoundError` (404) if the row is absent or not protocol-1,
        `OwnershipConflictError` (409) if it is already running/terminal.

        [A82 Stage 4d] A `pending` NON-human turn carrying ``expires_at``
        (optional automation — a cache heartbeat) is withdrawn in this txn and
        the claim refused with 409 when it is past its deadline
        (``claim:expired``) or the session is no longer idle apart from it
        (``claim:not_idle`` — real work admitted behind it, a hold): it never
        starts late nor ahead of real work. No lineage void is needed:
        automation turns never birth a Case."""
        from .turn_queue import ClaimToken  # local import: avoid cycle at load

        now = _now()
        token = secrets.token_hex(16)
        withdraw_reason: str | None = None
        try:
            with self._write() as conn:
                row = conn.execute(
                    "SELECT id, session_id, status, queue_protocol, payload, machine_id, "
                    "expires_at, turn_source, revision, flow_run_id, assignment_id, backend "
                    "FROM mesh_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None or row["queue_protocol"] != 1:
                    raise TurnNotFoundError("no managed turn for claim", task_id=task_id)
                status = row["status"]
                if status not in ("pending", "claimed"):
                    raise OwnershipConflictError(
                        "turn not claimable in its current state",
                        task_id=task_id,
                        status=status,
                    )
                if not _turn_case_binding_current(conn, row["flow_run_id"], row["session_id"]):
                    if status == "pending":
                        # [A82 Stage 4e review] Never leave an unclaimable row
                        # holding the former Manager's slot: back to the queue
                        # (held there by the binding gate; automation is
                        # withdrawn by prepare), visible with a reason and
                        # operator-withdrawable. Committed, then refused below.
                        conn.execute(
                            "UPDATE mesh_tasks SET status = 'queued', activated_at = NULL, "
                            "updated_at = ? WHERE id = ? AND queue_protocol = 1 "
                            "AND status = 'pending'",
                            (now, task_id),
                        )
                        _apply_turn_block(conn, task_id, "case_manager_rebound")
                        withdraw_reason = "case_manager_rebound"
                    else:
                        raise OwnershipConflictError(
                            "Case Manager changed before claim",
                            task_id=task_id,
                        )
                # [A82 Stage 4a rework] Claim independently verifies the carrier
                # assignment (design §5 step 5) — the poll filter is not a
                # guard. An unassigned managed row is claimable by nobody.
                if not node_id or row["machine_id"] != node_id:
                    raise OwnershipConflictError(
                        "turn is assigned to a different carrier",
                        task_id=task_id,
                        assigned=row["machine_id"],
                        claimant=node_id,
                    )
                if withdraw_reason is None:
                    _require_registered_incarnation(conn, node_id, incarnation_id, task_id)
                # [#475] Decided inside this transaction: the carrier may have
                # registered again without the level since admission.
                restricted, access_refusal = _claim_access(conn, row, node_id)
                if access_refusal and withdraw_reason is None:
                    withdraw_reason = "access_unavailable"
                    logger.warning(
                        "event=claim_access_refused task_id=%s node_id=%s detail=%s",
                        task_id,
                        node_id,
                        access_refusal,
                    )
                app_run = None
                if withdraw_reason is None:
                    app_run, run_refusal = _claim_app_run(conn, task_id, node_id, restricted)
                    if run_refusal:
                        withdraw_reason, access_refusal = "access_unavailable", run_refusal
                if withdraw_reason == "access_unavailable":
                    _withdraw_unenforceable_turn(conn, row, access_refusal, now)
                elif withdraw_reason is not None:
                    pass  # deactivated above (rebound); refused after commit
                elif status == "pending" and row["expires_at"] and row["turn_source"] != "human":
                    if str(row["expires_at"]) <= now:
                        withdraw_reason = "expired"
                    elif not _session_idle_for_optional_turn(conn, row["session_id"], task_id):
                        withdraw_reason = "not_idle"
                if withdraw_reason not in (None, "case_manager_rebound", "access_unavailable"):
                    # [A82 Stage 4d] Optional automation (a deadline-carrying
                    # heartbeat) is never started late, nor ahead of real work
                    # admitted behind it after activation: withdrawn here,
                    # never invoked, and the slot is freed.
                    new_rev = int(row["revision"] or 1) + 1
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET status = 'withdrawn', revision = ?, completed_at = ?,
                            updated_at = ?, effects_state = 'telemetry'
                        WHERE id = ? AND queue_protocol = 1 AND status = 'pending'
                        """,
                        (new_rev, now, now, task_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO mesh_turn_revisions
                            (task_id, revision, actor, change_kind, body,
                             attachments_json, created_at)
                        VALUES (?, ?, ?, 'withdraw', NULL, NULL, ?)
                        """,
                        (task_id, new_rev, f"claim:{withdraw_reason}", now),
                    )
                if withdraw_reason is None:
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET status = 'claimed', claim_token = ?, claimed_by = ?,
                            claim_carrier_kind = ?, claim_incarnation = ?,
                            claimer_incarnation = ?, claimed_at = ?, updated_at = ?,
                            blocked_reason = CASE WHEN blocked_reason LIKE 'backend_conflict:%'
                                             THEN blocked_reason ELSE NULL END
                        WHERE id = ? AND queue_protocol = 1
                          AND status IN ('pending', 'claimed')
                          AND machine_id = ?
                        """,
                        (
                            token,
                            node_id,
                            carrier_kind,
                            incarnation_id,
                            incarnation_id,
                            now,
                            now,
                            task_id,
                            node_id,
                        ),
                    )
                    if conn.execute("SELECT changes()").fetchone()[0] == 0:
                        # Lost the compare-and-swap race (status moved under us).
                        raise OwnershipConflictError(
                            "claim lost the state race",
                            task_id=task_id,
                        )
                    payload: dict[str, Any] = {}
                    try:
                        payload = json.loads(row["payload"]) if row["payload"] else {}
                    # guard-unknown-ok: the payload is data and does not decide the claim
                    except Exception:
                        payload = {}
                    if app_run is not None:
                        # [#475] Only in this response: never stored with the turn.
                        payload["app_run"] = app_run
                    # A restricted session is handed no agent credential.
                    if row["assignment_id"] and not restricted:
                        # Scope a tool proof to this live claim without exposing
                        # the raw queue token or persisting the proof in intent.
                        prompt = (
                            f"{payload.get('prompt', '')}\n\nAssignment tool turn_proof: "
                            f"{_assignment.turn_proof(token)}. Use only as a tool argument."
                        )
                        payload["prompt"] = prompt
                        if isinstance(payload.get("session"), dict):
                            payload["session"]["last_user_message"] = prompt
                    return ClaimToken(
                        token,
                        task_id=task_id,
                        session_id=row["session_id"],
                        node_id=node_id,
                        carrier_kind=carrier_kind,
                        incarnation_id=incarnation_id,
                        status="claimed",
                        payload=payload,
                    )
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("claim_turn", task_id=task_id, err=e)
        # Committed withdrawal / deactivation (outside the txn so it is not
        # rolled back).
        if withdraw_reason == "case_manager_rebound":
            raise OwnershipConflictError(
                "Case Manager changed before claim",
                task_id=task_id,
                reason=withdraw_reason,
            )
        if withdraw_reason == "access_unavailable":
            raise AccessUnavailableError(
                "the turn's access level cannot be enforced; turn withdrawn",
                task_id=task_id,
                reason=withdraw_reason,
            )
        raise OwnershipConflictError(
            f"optional turn withdrawn at claim ({withdraw_reason})",
            task_id=task_id,
            reason=withdraw_reason,
        )

    def start_turn(
        self,
        task_id: str,
        claim_token: str,
        incarnation_id: str | None = None,
    ) -> "StartAuthorization":
        """Authorize `claimed -> running` for a SPECIFIC claim token, once only
        (design §6).

        Idempotent for the SAME live token: an exact repeated start returns an
        EQUAL `StartAuthorization` (already-running with the same token), never a
        second executor (OWN02). A foreign/superseded token, a restarted-carrier
        incarnation mismatch, or a non-claimed/-running state raises
        `OwnershipConflictError` (OWN03/OWN04). `started_at` is recorded as start
        AUTHORIZED, not proof the model saw the prompt."""
        from .turn_queue import StartAuthorization

        now = _now()
        try:
            with self._write() as conn:
                row = conn.execute(
                    "SELECT id, status, queue_protocol, claim_token, "
                    "claim_incarnation, started_at, flow_run_id, session_id, claimed_by "
                    "FROM mesh_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None or row["queue_protocol"] != 1:
                    raise TurnNotFoundError("no managed turn for start", task_id=task_id)
                if row["claim_token"] != claim_token:
                    raise OwnershipConflictError(
                        "start presented a foreign/superseded token",
                        task_id=task_id,
                    )
                if incarnation_id is not None and row["claim_incarnation"] not in (
                    None,
                    incarnation_id,
                ):
                    # A restarted carrier (new incarnation) cannot start an
                    # authorization minted by the old incarnation (OWN04).
                    raise OwnershipConflictError(
                        "start incarnation mismatch (carrier restarted)",
                        task_id=task_id,
                    )
                # [A82 Stage 4e review F3] ...nor once the node re-registered
                # under a new incarnation (the release hook may not have run).
                # A start that presents no incarnation is fenced on the GRANT's
                # incarnation: only a grant minted by the current one starts.
                _require_registered_incarnation(
                    conn,
                    row["claimed_by"],
                    incarnation_id or row["claim_incarnation"],
                    task_id,
                )
                if row["status"] == "running":
                    # Idempotent repeated start for the SAME token (OWN02).
                    return StartAuthorization(
                        task_id=task_id,
                        claim_token=claim_token,
                        started_at=row["started_at"] or now,
                        status="running",
                    )
                if row["status"] != "claimed":
                    raise OwnershipConflictError(
                        "turn not in claimed state for start",
                        task_id=task_id,
                        status=row["status"],
                    )
                if not _turn_case_binding_current(conn, row["flow_run_id"], row["session_id"]):
                    raise OwnershipConflictError(
                        "Case Manager changed before start",
                        task_id=task_id,
                    )
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'running', started_at = ?, updated_at = ?
                    WHERE id = ? AND queue_protocol = 1 AND status = 'claimed'
                      AND claim_token = ?
                    """,
                    (now, now, task_id, claim_token),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise OwnershipConflictError(
                        "start lost the state race",
                        task_id=task_id,
                    )
                return StartAuthorization(
                    task_id=task_id,
                    claim_token=claim_token,
                    started_at=now,
                    status="running",
                )
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("start_turn", task_id=task_id, err=e)

    def release_turn(
        self,
        task_id: str,
        claim_token: str,
        *,
        backend_not_invoked: bool = False,
        node_id: str | None = None,
        blocked_reason: str | None = None,
    ) -> bool:
        """Release a CLAIMED-but-not-started managed turn back to `pending` for
        the current token only (design §6: release before start is safe only for
        the current token; release AFTER start is forbidden without quiescence).

        Returns True if released; a started/running or foreign-token row is left
        untouched and returns False (the caller must go through recovery).

        [A82 Stage 3 rework] ``backend_not_invoked=True`` is the carrier's
        write-ahead attestation that the backend was NEVER invoked for this
        attempt (persisted before invocation) — the strongest quiescence evidence
        — so a ``running``/``recovery_required`` row of the claiming node + token
        may also return to pending (start response lost, or conflict detected
        before submit). The prompt is preserved; token/carrier/incarnation/start
        are cleared so the old attempt can do nothing further.

        [A82 step 4 rework, m2] ``blocked_reason`` (with ``backend_not_invoked``)
        is the backend's pre-submit refusal (``managed_conflict``): recorded on
        the row and counted; a repeated refusal returns it to `queued` under the
        blocked-head backoff (``_apply_backend_conflict``)."""
        now = _now()
        try:
            with self._write() as conn:
                # [A82 Stage 4b] An attempt the operator cancelled is never
                # re-offered: releasing it (nothing ran) ends it `cancelled`.
                cancelled = (
                    conn.execute(
                        "SELECT 1 FROM mesh_tasks WHERE id = ? AND queue_protocol = 1 "
                        "AND cancel_token IS NOT NULL AND cancel_token = ? AND claim_token = ?",
                        (task_id, claim_token, claim_token),
                    ).fetchone()
                    is not None
                )
                if cancelled:
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET status = 'cancelled', completed_at = ?, updated_at = ?,
                            error = COALESCE(error, 'cancelled by operator (backend not invoked)'),
                            effects_state = 'telemetry'
                        WHERE id = ? AND queue_protocol = 1 AND claim_token = ?
                          AND (claimed_by = ? OR ? = 0)
                          AND status IN ('claimed', 'running', 'recovery_required')
                          AND (? = 1 OR (status = 'claimed' AND started_at IS NULL))
                        """,
                        (
                            now,
                            now,
                            task_id,
                            claim_token,
                            node_id or "",
                            1 if backend_not_invoked else 0,
                            1 if backend_not_invoked else 0,
                        ),
                    )
                    return conn.execute("SELECT changes()").fetchone()[0] > 0
                if backend_not_invoked:
                    previous = conn.execute(
                        "SELECT blocked_reason, blocked_attempts FROM mesh_tasks WHERE id = ?",
                        (task_id,),
                    ).fetchone()
                    conn.execute(
                        """
                        UPDATE mesh_tasks
                        SET status = 'pending', claim_token = NULL, claimed_by = NULL,
                            claim_carrier_kind = NULL, claim_incarnation = NULL,
                            claimer_incarnation = NULL, claimed_at = NULL,
                            started_at = NULL, blocked_reason = NULL, updated_at = ?
                        WHERE id = ? AND queue_protocol = 1 AND claim_token = ?
                          AND claimed_by = ?
                          AND status IN ('claimed', 'running', 'recovery_required')
                        """,
                        (now, task_id, claim_token, node_id or ""),
                    )
                    released = conn.execute("SELECT changes()").fetchone()[0] > 0
                    if released and blocked_reason:
                        _apply_backend_conflict(conn, task_id, blocked_reason, previous)
                    return released
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'pending', claim_token = NULL, claimed_by = NULL,
                        claim_carrier_kind = NULL, claim_incarnation = NULL,
                        claimer_incarnation = NULL, claimed_at = NULL, updated_at = ?
                    WHERE id = ? AND queue_protocol = 1 AND status = 'claimed'
                      AND claim_token = ? AND started_at IS NULL
                    """,
                    (now, task_id, claim_token),
                )
                return conn.execute("SELECT changes()").fetchone()[0] > 0
        except Exception as e:
            raise _turn_backing_error("release_turn", task_id=task_id, err=e)

    def _record_case_child_outbox(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        flow_run_id: str | None,
        status: str,
        now: str,
    ) -> None:
        """[A104] The agent-inbox half of every managed terminal txn
        (``complete_turn`` / ``resolve_recovery`` / ``synthesize_managed_terminal``),
        in the CALLER's open transaction — never its own:

          * the completion message addressed to whoever REQUESTED ``task_id`` (its
            persisted ``sender_session_id``; none for a human / system / own turn);
          * if ``task_id`` is a wake carrying messages: completed ⇒ acked, anything
            else ⇒ back to pending (bounded).

        A DB-level failure propagates and rolls the whole terminal txn back, so the
        terminal flip and its message commit together or not at all. (The A84
        Case-addressed ``completion_outbox`` write is retired; the table remains as
        history only.) ``flow_run_id`` is provenance only and kept for the callers'
        signature."""
        if not _assignment.settle_turn(conn, task_id, status, now):
            _agent_inbox.record_completion(conn, task_id, status, now)
        _agent_inbox.settle_turn(conn, task_id, status, now)

    def complete_turn(
        self,
        task_id: str,
        claim_token: str,
        result: dict[str, Any],
        *,
        status: str = "completed",
        native_session_id: str | None = None,
        error: str | None = None,
        artifact_path: str | None = None,
        error_class: str | None = None,
        enrichment: dict[str, Any] | None = None,
        driver_state: dict[str, Any] | None = None,
        salvaged: bool = False,
        app_run: AppRunResult | None = None,
    ) -> "CompletionResult":
        """ATOMIC managed completion (design §6, A82 §15 decision 2).

        In ONE transaction: verify current token + allowed state, write the
        canonical outcome, commit the native session id + active identity onto
        the session row (field-scoped — does NOT clobber concurrent model/pin/
        close changes), and transition the task terminal + release the slot.

        Idempotency & fencing:
          * Identical repeated completion for the current token, already
            terminal ⇒ returns an EQUAL `CompletionResult` (OWN06) — no re-write,
            no duplicated session side effects.
          * A superseded/foreign token ⇒ `OwnershipConflictError` (OWN05).
          * A never-started (queued/pending) turn ⇒ `OwnershipConflictError`
            (OWN08b: managed completion refuses a result for a non-running turn).
        Raises typed failures instead of swallowing — a losing predicate NEVER
        returns silently as success (unlike legacy `complete_task`).

        [A84] Also in the SAME transaction: the transcript enrichment
        (``enrichment``: reply_text / files_modified / usage / return_code), the
        carrier's driver state onto the session row (``driver_state``), the
        session ``task_events`` row (legacy result-route parity) and the
        post-commit effects outbox mark (``effects_state='pending'``) that the
        gateway consumer drains exactly once.

        ``salvaged``: this ``failed`` result carries the agent's whole reply, only the
        backend's wrap-up failed. The turn is then ``completed``, for every reader of the
        row alike, unless the operator had cancelled it. ``result`` keeps the errors.

        [#475] For an app run's turn, ``app_run`` is what it produced: the output is
        stored with the run, and the turn keeps only status, codes and usage."""
        from .turn_queue import TERMINAL_STATUSES, CompletionResult

        if status not in TERMINAL_STATUSES:
            raise MalformedTurnError(
                "complete_turn given a non-terminal status",
                status=status,
            )
        now = _now()
        try:
            with self._write() as conn:
                row = conn.execute(
                    "SELECT id, session_id, status, queue_protocol, claim_token, cancel_token, "
                    "flow_run_id, action, turn_kind, idempotency_key, assignment_id FROM mesh_tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
                if row is None or row["queue_protocol"] != 1:
                    raise TurnNotFoundError("no managed turn for complete", task_id=task_id)
                if row["claim_token"] != claim_token:
                    # Superseded / foreign token, or a never-claimed turn (token
                    # is NULL) ⇒ refuse (OWN05, OWN08b).
                    raise OwnershipConflictError(
                        "complete presented a foreign/superseded token or the "
                        "turn was never claimed",
                        task_id=task_id,
                    )
                cur_status = row["status"]
                revoke_access: bool = _broke_access_level(error_class, result)
                run = conn.execute(
                    "SELECT r.run_id, r.status, r.cancel_requested_at, a.ended_at "
                    "FROM inference_run_attempts a JOIN inference_runs r ON r.run_id = a.run_id "
                    "WHERE a.task_id = ?",
                    (task_id,),
                ).fetchone()
                if run is None and app_run is not None:
                    raise MalformedTurnError("this turn takes no app run result", task_id=task_id)
                if run is not None:
                    # Nothing the carrier sent as text is kept, whatever it sent.
                    if status == "completed" and app_run is None:
                        status, error_class = "failed", "engine_error"
                    result = _app_turn_result(status, error_class, result)
                    error = error_class = None
                    if status != "completed":
                        error = error_class = result["errors"][0]
                    enrichment = {
                        "usage": result["usage"],
                        "return_code": result["return_code"],
                    }
                    native_session_id = driver_state = artifact_path = None
                    salvaged = False
                if cur_status in TERMINAL_STATUSES:
                    if revoke_access and row["session_id"]:
                        # A turn the operator resolved early still retires it.
                        self._commit_completion_identity(
                            conn, row["session_id"], revoke_access=True
                        )
                    conn.execute(
                        """UPDATE native_turn_recoveries SET late_result=?, late_preview=?
                           WHERE task_id=? AND resolved_by='dashboard_operator' AND late_result IS NULL""",
                        (json.dumps(result), _recovery_result_preview(result, error), task_id),
                    )
                    # Already terminal for the SAME token ⇒ idempotent replay
                    # (OWN06). No re-write, no duplicated session side effects.
                    return CompletionResult(
                        task_id=task_id,
                        status=cur_status,
                        native_session_id=native_session_id,
                    )
                if cur_status not in ("running", "recovery_required"):
                    # A claimed-but-never-started turn cannot be completed —
                    # only a started/held turn produces a result (OWN08b).
                    raise OwnershipConflictError(
                        "turn not in a completable state (never started)",
                        task_id=task_id,
                        status=cur_status,
                    )
                # [A82 Stage 4b] The attempt was cancelled by the operator
                # (recorded against THIS token): its failed/interrupted result
                # is truthfully `cancelled`. A turn that finished successfully
                # before the interrupt landed stays `completed`.
                if status == "failed" and _cancel_requested_for(row, claim_token):
                    status = "cancelled"
                elif status == "failed" and salvaged:
                    status, error, error_class = "completed", None, None
                    result = {**result, "success": True}
                # [A82 Stage 4e] A Case turn that FAILED on a quota / transient
                # provider class is marked for the durable pause recorder in
                # THIS txn (the gateway records the Case pause from the mark).
                eclass = (error_class or "").strip().lower() or None
                manager = (
                    conn.execute(
                        "SELECT entity_id FROM flow_links WHERE flow_run_id = ? "
                        "AND entity_type = 'session' AND role = 'manager' "
                        "ORDER BY id DESC LIMIT 1",
                        (row["flow_run_id"],),
                    ).fetchone()
                    if row["flow_run_id"]
                    else None
                )
                pause_mark = (
                    "pending"
                    if status == "failed"
                    and row["flow_run_id"]
                    and eclass in RETRY_PAUSE_ERROR_CLASSES
                    and manager is not None
                    and manager["entity_id"] == row["session_id"]
                    else None
                )
                # Write the canonical outcome + terminal transition.
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = ?, result = ?, error = COALESCE(?, error),
                        artifact_path = COALESCE(?, artifact_path),
                        error_class = COALESCE(?, error_class),
                        retry_pause_state = COALESCE(?, retry_pause_state),
                        completed_at = ?, updated_at = ?, blocked_attempts = 0,
                        blocked_reason = CASE WHEN blocked_reason LIKE 'backend_conflict:%'
                                         THEN NULL ELSE blocked_reason END,
                        effects_state = 'pending'
                    WHERE id = ? AND queue_protocol = 1 AND claim_token = ?
                      AND status IN ('running', 'recovery_required')
                    """,
                    (
                        status,
                        json.dumps(result),
                        error,
                        artifact_path,
                        eclass,
                        pause_mark,
                        now,
                        now,
                        task_id,
                        claim_token,
                    ),
                )
                if conn.execute("SELECT changes()").fetchone()[0] == 0:
                    raise OwnershipConflictError(
                        "completion lost the state race",
                        task_id=task_id,
                    )
                conn.execute(
                    """UPDATE native_turn_recoveries SET decision=?, resolved_at=?, resolved_by='carrier',
                       result_preview=? WHERE task_id=?""",
                    (status, now, _recovery_result_preview(result, error), task_id),
                )
                if enrichment:
                    _apply_turn_enrichment(conn, task_id, enrichment, now)
                if (
                    run is not None
                    and app_run is not None
                    and status == "completed"
                    and run["status"] not in app_limits.TERMINAL_STATUSES
                    and run["ended_at"] is None
                    and run["cancel_requested_at"] is None
                ):
                    # Unchecked until the run is settled; not shown before that.
                    with _wiping(conn):
                        conn.execute(
                            "UPDATE inference_runs SET output = ?, model_used = ?, updated_at = ? "
                            "WHERE run_id = ?",
                            (_stored_output(app_run), app_run.model_used[:256], now, run["run_id"]),
                        )
                if (
                    status == "completed"
                    and row["turn_kind"] == "watched_job"
                    and (
                        not row["assignment_id"]
                        or conn.execute(
                            "SELECT 1 FROM assignment_dispositions WHERE turn_id=?",
                            (task_id,),
                        ).fetchone()
                        is not None
                    )
                ):
                    # A successful watched-job continuation consumed its result.
                    conn.execute(
                        "UPDATE job_completion_effects SET consumed_at=COALESCE(consumed_at, ?), "
                        "updated_at=? WHERE job_id=?",
                        (now, now, str(row["idempotency_key"] or "").removeprefix("watched:")),
                    )
                if row["session_id"]:
                    conn.execute(
                        "INSERT INTO task_events (session_id, task_id, timestamp, success, "
                        "execution_time, error) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            row["session_id"],
                            task_id,
                            now,
                            int(status == "completed"),
                            result.get("execution_time"),
                            error or "",
                        ),
                    )
                # [A84 carry (o)] In this SAME txn: the durable Case completion
                # outbox row for a managed worker child of an outbox-mode Case.
                self._record_case_child_outbox(
                    conn,
                    task_id,
                    row["flow_run_id"],
                    status,
                    now,
                )
                # ATOMICALLY commit the native session id + active identity onto
                # the session row — field-scoped so a stale full-session save
                # cannot revert it (design §6 / OWN08). Only touch columns this
                # completion OWNS; concurrent model/effort/pin/close writers use
                # their own scoped seams and are preserved.
                sid = row["session_id"]
                if sid:
                    self._commit_completion_identity(
                        conn,
                        sid,
                        native_session_id=native_session_id,
                        last_task_id=task_id,
                        driver_state=_reported_driver_state(row["action"], driver_state),
                        revoke_access=revoke_access,
                    )
                return CompletionResult(
                    task_id=task_id,
                    status=status,
                    native_session_id=native_session_id,
                )
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("complete_turn", task_id=task_id, err=e)

    def _commit_completion_identity(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        *,
        native_session_id: str | None = None,
        last_task_id: str | None = None,
        driver_state: dict[str, Any] | None = None,
        revoke_access: bool = False,
    ) -> None:
        """Field-scoped write of the completion-owned session identity columns,
        executed INSIDE the caller's transaction (design §6 atomicity).

        Sets ONLY the native/backend session id + last_task_id + a bumped
        config_revision — never the whole row — so a concurrent stale
        whole-session upsert cannot revert it and a queued model/pin/close change
        is not clobbered. Mirrors the `set_session_case` field-ownership pattern.

        ``revoke_access`` (#475): a restricted session whose engine broke its
        level never takes another turn, on any carrier."""
        sets = ["updated_at = ?", "config_revision = config_revision + 1"]
        params: list[Any] = [_now()]
        if revoke_access:
            sets.insert(0, "access = CASE WHEN access IS NULL THEN NULL ELSE ? END")
            params.insert(0, VIOLATED_ACCESS)
        if native_session_id is not None:
            # [A82 Stage 4b] A session closed meanwhile keeps its cleared native
            # id (legacy close parity: no resume path may pick up a closed
            # backend session), even when its cancelled turn reports later.
            sets.insert(
                0,
                "backend_session_id = CASE WHEN status = 'closed' "
                "THEN backend_session_id ELSE ? END",
            )
            params.insert(0, native_session_id)
        if last_task_id is not None:
            sets.insert(0, "last_task_id = ?")
            params.insert(0, last_task_id)
        # [A84] The carrier's driver state (legacy `_dispatch_to_node` parity:
        # each field the result carries is applied) — field-scoped too.
        for col, value in (driver_state or {}).items():
            if col not in _COMPLETION_DRIVER_COLUMNS or value is None:
                continue
            sets.insert(0, f"{col} = ?")
            params.insert(0, json.dumps(value) if isinstance(value, list) else value)
        params.append(session_id)
        conn.execute(
            f"UPDATE sessions SET {', '.join(sets)} WHERE session_id = ?",
            params,
        )

    def update_session_fields(
        self,
        session_id: str,
        *,
        native_session_id: str | None = None,
        last_task_id: str | None = None,
    ) -> bool:
        """Standalone field-scoped session identity update (design §6 / OWN09).

        A completion-owned, versioned write of exactly the identity columns — the
        sanctioned defence against a stale whole-session save reverting canonical
        completion. Bumps `config_revision`. Returns True on a matched row."""
        sid = (session_id or "").strip()
        if not sid:
            return False
        try:
            with self._write() as conn:
                self._commit_completion_identity(
                    conn,
                    sid,
                    native_session_id=native_session_id,
                    last_task_id=last_task_id,
                )
                return conn.execute("SELECT changes()").fetchone()[0] > 0
        except Exception as e:
            raise _turn_backing_error("update_session_fields", session_id=sid, err=e)

    def enter_recovery(
        self,
        task_id: str,
        claim_token: str,
        reason: str = "",
    ) -> bool:
        """Transition a claimed/running managed turn to `recovery_required`
        (design §6: after start uncertainty, HOLD the slot).

        recovery_required is NOT terminal — it retains the session's active slot
        until quiescence/result is established. Only the current token can move
        its own attempt into recovery. Returns True on transition."""
        now = _now()
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'recovery_required', blocked_reason = ?, updated_at = ?
                    WHERE id = ? AND queue_protocol = 1 AND claim_token = ?
                      AND status IN ('claimed', 'running')
                    """,
                    ((reason or "")[:500], now, task_id, claim_token),
                )
                return conn.execute("SELECT changes()").fetchone()[0] > 0
        except Exception as e:
            raise _turn_backing_error("enter_recovery", task_id=task_id, err=e)

    def reserve_native_recovery(
        self,
        task_id: str,
        token: str,
        node: str,
        incarnation: str,
        native_id: str,
        *,
        reason: str,
        observe_only: bool,
        partial: str,
    ) -> dict:
        """Reserve one bounded observation before the worker touches native work."""
        now = time.time()
        with self._managed_write("reserve_native_recovery") as conn:
            task = self._native_recovery_claim(conn, task_id, token, node, incarnation)
            conn.execute(
                """INSERT OR IGNORE INTO native_turn_recoveries
                   (task_id, native_id, reason, mode, partial)
                   VALUES (?, ?, ?, ?, ?)""",
                (task_id, native_id, reason, "observe" if observe_only else "retrieve", partial),
            )
            state = conn.execute(
                "SELECT * FROM native_turn_recoveries WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if state["native_id"] != native_id:
                raise OwnershipConflictError("native recovery identity changed", task_id=task_id)
            waiting_on_current_observer = (
                state["state"] == "observing" and state["observer_incarnation"] == incarnation
            )
            if (
                state["state"] == "attention"
                or state["next_at"] > now
                and (state["state"] == "waiting" or waiting_on_current_observer)
            ):
                return {"run": False, "delay": min(60, max(5, state["next_at"] - now))}
            if state["attempts"] >= 4:
                conn.execute(
                    """UPDATE native_turn_recoveries SET state='attention', revision=revision+1,
                       reason=substr('Native observation budget exhausted. ' || reason, 1, 500),
                       native_state='unknown', observed_at=?, requested_decision=NULL
                       WHERE task_id=?""",
                    (_now(), task_id),
                )
                return {
                    "run": False,
                    "delay": 30,
                    "changed": True,
                    "session_id": task["session_id"],
                }
            revision = state["revision"] + 1
            conn.execute(
                """UPDATE native_turn_recoveries SET state='observing', attempts=attempts+1,
                   revision=?, next_at=?, native_state='unknown', observer_incarnation=? WHERE task_id=?""",
                (revision, now + 120, incarnation, task_id),
            )
            return {"run": True, "revision": revision, "observe_only": state["mode"] == "observe"}

    def _native_recovery_claim(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        token: str,
        node: str,
        incarnation: str,
    ) -> sqlite3.Row:
        task = conn.execute(
            """SELECT status, claim_token, claimed_by, session_id FROM mesh_tasks
               WHERE id=? AND queue_protocol=1 AND backend='opencode-server'""",
            (task_id,),
        ).fetchone()
        if task is None:
            raise TurnNotFoundError("no managed OpenCode recovery", task_id=task_id)
        if (
            task["status"] != "recovery_required"
            or task["claim_token"] != token
            or task["claimed_by"] != node
        ):
            raise OwnershipConflictError("native recovery claim changed", task_id=task_id)
        _require_registered_incarnation(conn, node, incarnation, task_id)
        return task

    def record_native_recovery(
        self,
        task_id: str,
        token: str,
        node: str,
        incarnation: str,
        native_id: str,
        revision: int,
        *,
        kind: str,
        native_state: str,
        reason: str,
        partial: str,
    ) -> tuple[str | None, str] | None:
        with self._managed_write("record_native_recovery") as conn:
            task = self._native_recovery_claim(conn, task_id, token, node, incarnation)
            row = conn.execute(
                """SELECT attempts, mode, reason, requested_decision FROM native_turn_recoveries
                   WHERE task_id=? AND native_id=? AND revision=? AND state='observing'
                     AND next_at >= ? AND observer_incarnation=?""",
                (task_id, native_id, revision, time.time(), incarnation),
            ).fetchone()
            if row is None:
                return None
            # A deterministic attribution failure can still require a bounded
            # quiescence check. This mode never repeats the history parser.
            mode = "observe" if kind == "ambiguity" else row["mode"]
            needs_attention = (
                kind == "ambiguity" and (native_state == "quiescent" or not native_id)
            ) or row["attempts"] >= 4
            if row["mode"] == "observe" and row["reason"]:
                reason = row["reason"]
            if row["attempts"] >= 4 and kind == "transient":
                reason = "Native observation budget exhausted. " + reason
            conn.execute(
                """UPDATE native_turn_recoveries
                   SET state=?, mode=?, observation_kind=?, native_state=?, observed_at=?, revision=revision+1,
                       next_at=?, reason=?,
                       partial=CASE WHEN ?='' THEN partial ELSE ? END WHERE task_id=?""",
                (
                    "attention" if needs_attention else "waiting",
                    mode,
                    kind,
                    native_state,
                    _now(),
                    time.time() + 5 * 2 ** (row["attempts"] - 1),
                    reason[:500],
                    partial,
                    partial,
                    task_id,
                ),
            )
            if row["requested_decision"] and native_state == "quiescent" and needs_attention:
                result = self._resolve_recovery_locked(
                    conn,
                    task_id,
                    token,
                    None,
                    row["requested_decision"],
                    native_revision=revision + 1,
                )
                return task["session_id"], result.resolved_status
            if row["requested_decision"] and needs_attention:
                conn.execute(
                    "UPDATE native_turn_recoveries SET requested_decision=NULL WHERE task_id=?",
                    (task_id,),
                )
            return task["session_id"], "recovery_required"

    def approve_native_recovery(self, task_id: str, revision: int) -> str:
        with self._managed_write("approve_native_recovery") as conn:
            row = conn.execute(
                """UPDATE native_turn_recoveries
                   SET state='waiting', mode='retrieve', attempts=0, next_at=0,
                       revision=revision+1, native_state='unknown', approved_at=?, requested_decision=NULL
                   WHERE task_id=? AND state='attention' AND revision=?
                     AND EXISTS (SELECT 1 FROM mesh_tasks WHERE id=? AND status='recovery_required')
                   RETURNING (SELECT session_id FROM mesh_tasks WHERE id=?)""",
                (_now(), task_id, revision, task_id, task_id),
            ).fetchone()
            if row is None:
                raise OwnershipConflictError("native recovery approval is stale", task_id=task_id)
            return str(row[0])

    def request_native_resolution(
        self, task_id: str, revision: int, decision: str, note: str
    ) -> tuple[str, str]:
        """Record the operator's decision; returns (session, turn status). A native
        session is checked once more first. Without one there is nothing a carrier
        could ever verify, so the decision takes effect here."""
        if decision not in ("failed", "cancelled"):
            raise MalformedTurnError("invalid native recovery decision", task_id=task_id)
        with self._managed_write("request_native_resolution") as conn:
            blank = conn.execute(
                f"""SELECT t.session_id, t.claim_token FROM native_turn_recoveries r
                    JOIN mesh_tasks t ON t.id=r.task_id
                    WHERE r.task_id=? AND r.revision=? AND t.status='recovery_required'
                      AND {_NO_NATIVE_SESSION}""",
                (task_id, revision),
            ).fetchone()
            if blank is not None:
                conn.execute(
                    """UPDATE native_turn_recoveries SET requested_decision=?, requested_note=?
                       WHERE task_id=?""",
                    (decision, note, task_id),
                )
                result = self._resolve_recovery_locked(
                    conn, task_id, blank["claim_token"], None, decision, native_revision=revision
                )
                return str(blank["session_id"]), result.resolved_status
            row = conn.execute(
                """UPDATE native_turn_recoveries SET state='waiting', mode='observe', attempts=0,
                      next_at=0, revision=revision+1, native_state='unknown', requested_decision=?, requested_note=?
                   WHERE task_id=? AND revision=? AND state='attention' AND native_state='quiescent'
                     AND EXISTS (SELECT 1 FROM mesh_tasks WHERE id=? AND status='recovery_required')
                   RETURNING (SELECT session_id FROM mesh_tasks WHERE id=?)""",
                (decision, note, task_id, revision, task_id, task_id),
            ).fetchone()
            if row is None:
                raise OwnershipConflictError("native recovery resolution is stale", task_id=task_id)
            return str(row[0]), "recovery_required"

    def list_native_recoveries(self, after: str, limit: int) -> list[dict]:
        with self.read_snapshot(budget_sec=5):
            return [
                dict(row)
                for row in self._conn().execute(
                    f"""SELECT t.id AS task_id, t.session_id, t.backend, t.status,
                          coalesce(t.started_at,t.created_at) AS started_at,
                          coalesce({_NO_NATIVE_SESSION}, 0) AS no_native_session,
                          coalesce(r.state,'waiting') AS state,
                          coalesce(r.native_state,'unknown') AS native_state,
                          coalesce(r.reason,t.blocked_reason,'Awaiting carrier observation') AS reason,
                          r.partial, r.observed_at, r.revision, r.approved_at, r.requested_decision
                   FROM mesh_tasks t LEFT JOIN native_turn_recoveries r ON r.task_id=t.id
                   WHERE t.id>? AND t.queue_protocol=1 AND t.status='recovery_required'
                   ORDER BY t.id LIMIT ?""",
                    (after, limit),
                )
            ]

    def list_recent_native_resolutions(self) -> list[dict]:
        with self.read_snapshot(budget_sec=5):
            return [
                dict(row)
                for row in self._conn().execute(
                    """SELECT r.task_id, t.session_id, t.status, r.reason, r.partial, r.resolved_at,
                          r.resolved_by, r.result_preview, r.late_preview
                   FROM native_turn_recoveries r JOIN mesh_tasks t ON t.id=r.task_id
                   WHERE r.resolved_at IS NOT NULL ORDER BY r.resolved_at DESC LIMIT 10""",
                )
            ]

    def resolve_recovery(
        self,
        task_id: str,
        claim_token: str,
        quiescence_evidence: dict[str, Any] | None = None,
        *,
        resolved_status: str = "cancelled",
    ) -> "RecoveryResolution":
        """Operator recovery resolution (design §6).

        Requires the CURRENT token PLUS a recorded authenticated quiescence
        observation (or a durable terminal result). A bare boolean / None / free
        text / offline label is INSUFFICIENT ⇒ `OwnershipConflictError` (409,
        missing evidence — OWN10). Resolves conditionally to the observed terminal
        outcome; it NEVER implicitly replays the prompt (an explicit retry is a
        separate linked request, handled by Stage 4)."""
        from .turn_queue import TERMINAL_STATUSES

        if not _is_quiescence_evidence(quiescence_evidence):
            raise OwnershipConflictError(
                "recovery resolution requires recorded quiescence evidence or a "
                "durable terminal result (a bare boolean/offline label is "
                "insufficient)",
                task_id=task_id,
            )
        if resolved_status not in TERMINAL_STATUSES:
            raise MalformedTurnError(
                "resolve_recovery given a non-terminal status",
                status=resolved_status,
            )
        try:
            with self._managed_write("resolve_recovery") as conn:
                return self._resolve_recovery_locked(
                    conn,
                    task_id,
                    claim_token,
                    quiescence_evidence,
                    resolved_status,
                )
        except TurnQueueError:
            raise
        except Exception as e:
            raise _turn_backing_error("resolve_recovery", task_id=task_id, err=e)

    def _resolve_recovery_locked(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        claim_token: str,
        quiescence_evidence: dict | None,
        resolved_status: str,
        *,
        native_revision: int | None = None,
    ) -> "RecoveryResolution":
        from .turn_queue import RecoveryResolution

        now = _now()
        row = conn.execute(
            "SELECT id, status, queue_protocol, claim_token, cancel_token, "
            "flow_run_id, backend, session_id FROM mesh_tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if row is None or row["queue_protocol"] != 1:
            raise TurnNotFoundError("no managed turn for recovery", task_id=task_id)
        if row["claim_token"] != claim_token:
            raise OwnershipConflictError(
                "recovery presented a foreign/superseded token",
                task_id=task_id,
            )
        if row["status"] != "recovery_required":
            raise OwnershipConflictError(
                "turn is not in recovery_required",
                task_id=task_id,
                status=row["status"],
            )
        # [A82 Stage 4b] An operator cancel recorded against THIS
        # attempt makes a result-less failed resolution truthful as
        # `cancelled`.
        if resolved_status == "failed" and _cancel_requested_for(row, claim_token):
            resolved_status = "cancelled"
        if row["backend"] == "opencode-server":
            observed = conn.execute(
                f"""SELECT r.native_id, r.reason, r.requested_note FROM native_turn_recoveries r
                    JOIN mesh_tasks t ON t.id=r.task_id
                    WHERE r.task_id=? AND r.revision=? AND r.state='attention'
                      AND (r.native_state='quiescent' OR {_NO_NATIVE_SESSION})
                      AND r.requested_decision IS NOT NULL""",
                (task_id, native_revision),
            ).fetchone()
            if observed is None or resolved_status not in ("failed", "cancelled"):
                raise OwnershipConflictError(
                    "OpenCode recovery requires verified native quiescence", task_id=task_id
                )
            quiescence_evidence = {
                "source": "dashboard_operator",
                "outcome": "unattributed",
                "reason": observed["reason"],
                "decision": resolved_status,
                "note": observed["requested_note"] or "",
            }
            conn.execute(
                """UPDATE native_turn_recoveries SET decision=?, resolved_at=?, resolved_by='dashboard_operator',
                   requested_decision=NULL, revision=revision+1 WHERE task_id=?""",
                (resolved_status, now, task_id),
            )
            conn.execute(
                "UPDATE mesh_tasks SET error_class='outcome_unattributed' WHERE id=?", (task_id,)
            )
            if row["session_id"] and observed["native_id"]:
                self._commit_completion_identity(
                    conn,
                    row["session_id"],
                    native_session_id=observed["native_id"],
                    last_task_id=task_id,
                )
        elif native_revision is not None:
            raise OwnershipConflictError(
                "native observation belongs to a different backend", task_id=task_id
            )
        # [A82 Stage 3 rework] Record the evidence/decision that
        # resolved the hold (bounded) on the row itself.
        # People see this text as the turn's result, so a sentence comes first.
        evidence_note = (
            ""
            if resolved_status == "completed"
            else "This turn was interrupted before it finished. What it did until then is not known.\n\n"
        ) + (
            "recovery_resolved: "
            + json.dumps(
                {
                    k: v
                    for k, v in (quiescence_evidence or {}).items()
                    if k not in ("claim_token", "result")
                },
                default=str,
                sort_keys=True,
            )[:1800]
        )
        conn.execute(
            """
            UPDATE mesh_tasks
            SET status = ?, completed_at = ?, updated_at = ?,
                blocked_reason = NULL, error = ?,
                effects_state = 'pending'  -- [A84] a started turn's outcome
            WHERE id = ? AND queue_protocol = 1 AND claim_token = ?
              AND status = 'recovery_required'
            """,
            (resolved_status, now, now, evidence_note, task_id, claim_token),
        )
        if conn.execute("SELECT changes()").fetchone()[0] == 0:
            raise OwnershipConflictError(
                "recovery resolution lost the state race",
                task_id=task_id,
            )
        # [A84 carry (o)] Same-txn durable Case completion outbox row.
        self._record_case_child_outbox(
            conn,
            task_id,
            row["flow_run_id"],
            resolved_status,
            now,
        )
        return RecoveryResolution(
            task_id=task_id,
            resolved_status=resolved_status,
        )

    def cancel_task(
        self,
        task_id: str,
        reason: str,
        *,
        event_session_id: str | None = None,
    ) -> bool:
        """[#177] Terminally cancel a task that can never resolve.

        Distinct from ``fail_task`` (execution outcome) — cancellation is a
        reaper/close-triggered retirement of a row that no worker can ever claim
        (closed session, unknown/offline pinned node, age ceiling). The UPDATE is
        guarded to the live states ``pending``/``claimed`` so a racing completion
        is never clobbered, and to LEGACY (protocol-0) rows: a managed A82 turn
        has its own lifecycle (cancel_managed / close_session_turns / recovery)
        and is never retired here. Returns True iff this call flipped the row to
        ``cancelled``. When ``event_session_id`` resolves to a session, an
        append-only ``task_events`` row records the cancellation for audit.
        """
        now = _now()
        changed = False
        try:
            with self._write() as conn:
                cur = conn.execute(
                    """
                    UPDATE mesh_tasks
                    SET status = 'cancelled', error = ?, completed_at = ?, updated_at = ?
                    WHERE id = ? AND status IN ('pending', 'claimed')
                      AND COALESCE(queue_protocol, 0) = 0
                    """,
                    (reason, now, now, task_id),
                )
                changed = bool(cur.rowcount or 0)
        except Exception as e:
            logger.warning("event=db_cancel_task_failed task_id=%s err=%s", task_id, e)
            return False
        if changed:
            sid = event_session_id
            if not sid:
                row = self.get_task(task_id)
                sid = (row or {}).get("session_id")
            if sid:
                self.append_event(sid, task_id, success=False, error=reason)
        return changed

    def list_stale_pending_tasks(
        self,
        *,
        grace_sec: int = _DEFAULT_PENDING_GRACE_SEC,
        max_age_sec: int = _DEFAULT_PENDING_MAX_AGE_SEC,
        now: datetime | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """[#177] Pending tasks that can never be claimed, each tagged ``_stale_reason``.

        A ``pending`` row is stale when ONE holds:
          * ``session_closed`` — it is bound to a session whose status is terminal
            (``closed``/``cancelled``); flagged immediately (no grace) because a
            closed session never reopens.
          * ``node_unknown`` — pinned to a REAL node id (not NULL, not a reserved
            sentinel) that has no ``nodes`` row, and the row is older than
            ``grace_sec`` (lets a just-registering node settle).
          * ``node_offline`` — pinned to a node whose status is ``offline`` and
            older than ``grace_sec`` (a transient worker blip is shorter than the
            grace window; an affinity-held dispatch already has its own grace).
          * ``age_exceeded`` — older than ``max_age_sec`` AND NOT pinned to a
            currently-online node (claimable work is never age-reaped, however
            long it has queued). This is the reason that retires reserved-sentinel
            single-flight rows (``cont:``/``respawn:``/``qresume:``/``tresume:``) —
            their primary retirement is ``close_case``; this is the leak backstop.

        Only LEGACY (protocol-0) rows are considered: a managed A82 turn
        (queue_protocol 1) legitimately waits behind a busy or offline-pinned
        session (host affinity) and a closed session's managed rows belong to
        ``close_session_turns``.

        A row pinned to an ONLINE node is legitimate queued work and is NEVER
        returned (no reason applies — the pin is live, so even a very old row can
        still be claimed). ``grace_sec``/``max_age_sec`` <= 0 disables that reason.
        ``session_closed`` is always on. Only the lean columns the classifier and
        the reaper consume are selected (not ``payload``/``result``), so counting
        a large orphan backlog stays cheap.
        """
        clock = now or datetime.now(tz=UTC)
        if clock.tzinfo is None:
            clock = clock.replace(tzinfo=UTC)
        rows = (
            self._conn()
            .execute(
                """
            SELECT t.id        AS id,
                   t.session_id AS session_id,
                   t.machine_id AS machine_id,
                   t.created_at AS created_at,
                   t.action   AS action,
                   s.status AS _session_status,
                   n.node_id AS _node_row_id,
                   n.status  AS _node_status
            FROM mesh_tasks t
            LEFT JOIN sessions s ON s.session_id = t.session_id
            LEFT JOIN nodes n ON n.node_id = t.machine_id
            WHERE t.status = 'pending' AND COALESCE(t.queue_protocol, 0) = 0
            ORDER BY t.created_at ASC
            LIMIT ?
            """,
                (limit,),
            )
            .fetchall()
        )
        out: list[dict[str, Any]] = []
        for raw in rows:
            row = dict(raw)
            created = _parse_datetime_utc(row.get("created_at"))
            age_sec = (clock - created).total_seconds() if created else 0.0
            machine_id = row.get("machine_id")
            is_real_pin = bool(machine_id) and machine_id not in _RESERVED_MACHINE_SENTINELS
            pinned_online = is_real_pin and row.get("_node_status") == "online"
            reason: str | None = None
            is_control = row.get("action") in _CONTROL_TEARDOWN_ACTIONS
            if (
                not is_control
                and row.get("session_id")
                and (row.get("_session_status") in ("closed", "cancelled"))
            ):
                reason = "session_closed"
            elif (
                is_real_pin
                and grace_sec > 0
                and age_sec >= grace_sec
                and row.get("_node_row_id") is None
            ):
                reason = "node_unknown"
            elif (
                is_real_pin
                and grace_sec > 0
                and age_sec >= grace_sec
                and row.get("_node_status") == "offline"
            ):
                reason = "node_offline"
            elif max_age_sec > 0 and age_sec >= max_age_sec and not pinned_online:
                reason = "age_exceeded"
            if reason:
                row["_stale_reason"] = reason
                row["_age_sec"] = age_sec
                out.append(row)
        return out

    def get_pending_tasks(
        self,
        node_id: str | None = None,
        backends: list[str] | None = None,
        accept_unpinned: bool = True,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Return pending tasks routable to this node.

        machine_id=NULL means any node can claim it.
        machine_id=<node_id> means only that node can claim it (session affinity).
        """
        params: list[Any] = []
        machine_clause = ""
        if node_id:
            if accept_unpinned:
                machine_clause = "AND (machine_id IS NULL OR machine_id = ?)"
            else:
                machine_clause = "AND machine_id = ?"
            params.append(node_id)

        backend_clause = ""
        if backends:
            placeholders = ",".join("?" * len(backends))
            backend_clause = f"AND backend IN ({placeholders})"
            params.extend(backends)

        params.append(limit)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT * FROM mesh_tasks
            WHERE status = 'pending'
            AND queue_protocol = 0
            {machine_clause}
            {backend_clause}
            ORDER BY created_at ASC
            LIMIT ?
            """,
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def get_pending_managed_turns(
        self,
        node_id: str | None = None,
        backends: list[str] | None = None,
        accept_unpinned: bool = True,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """[A82 Stage 3] Return protocol-1 (managed) PENDING turns routable to a
        carrier that negotiated managed-protocol support (design §6/§7).

        Distinct from :meth:`get_pending_tasks` (which is protocol-0 ONLY) so a
        legacy carrier that never advertised protocol-1 can never see a managed
        row. The execution credential is STRIPPED from this poll view — the claim
        RESPONSE is the only channel that carries the token (design §3.13). The
        carrier executes the claim response's frozen payload, not this snapshot.
        """
        params: list[Any] = []
        machine_clause = ""
        if node_id:
            if accept_unpinned:
                machine_clause = "AND (machine_id IS NULL OR machine_id = ?)"
            else:
                machine_clause = "AND machine_id = ?"
            params.append(node_id)
        backend_clause = ""
        if backends:
            placeholders = ",".join("?" * len(backends))
            backend_clause = f"AND backend IN ({placeholders})"
            params.extend(backends)
        params.append(limit)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT * FROM mesh_tasks
            WHERE status = 'pending'
            AND queue_protocol = 1
            {machine_clause}
            {backend_clause}
            ORDER BY queue_sequence ASC, created_at ASC
            LIMIT ?
            """,
                params,
            )
            .fetchall()
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            # Never serialize the execution credential / admission material
            # through a poll view (design §3.13 — the claim response is the only
            # place the token may appear).
            for _secret in ("claim_token", "idempotency_key", "admission_hash"):
                d.pop(_secret, None)
            if isinstance(d.get("payload"), str):
                try:
                    d["payload"] = json.loads(d["payload"])
                except Exception:
                    pass
            out.append(d)
        return out

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = self._conn().execute("SELECT * FROM mesh_tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def get_task_by_session(self, session_id: str, task_id: str) -> dict[str, Any] | None:
        """Return a task row matching both session_id and task_id."""
        row = (
            self._conn()
            .execute(
                "SELECT * FROM mesh_tasks WHERE session_id = ? AND id = ?",
                (session_id, task_id),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def enrich_task(
        self,
        task_id: str,
        *,
        prompt: str | None = None,
        reply_text: str | None = None,
        parsed_output: Any = None,
        file_changes: Any = None,
        files_modified: Any = None,
        usage: Any = None,
        error_class: str | None = None,
        return_code: int | None = None,
    ) -> None:
        """Populate the artifact-complete columns on a task row.

        This is the DB side of the file-free conversation/artifact store: the
        orchestrator calls this at turn completion (and the backfill calls it for
        historical tasks) so ``mesh_tasks`` holds everything ``results/task_*.json``
        used to hold — full untruncated ``reply_text``, ``parsed_output``,
        per-file ``file_changes``, token ``usage`` — without the 264 MB of raw
        NDJSON. COALESCE keeps existing values when a field isn't supplied so this
        is safe to call repeatedly / partially (idempotent backfill).
        """
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    UPDATE mesh_tasks SET
                        prompt              = COALESCE(?, prompt),
                        reply_text          = COALESCE(?, reply_text),
                        parsed_output_json  = COALESCE(?, parsed_output_json),
                        file_changes_json   = COALESCE(?, file_changes_json),
                        files_modified_json = COALESCE(?, files_modified_json),
                        usage_json          = COALESCE(?, usage_json),
                        error_class         = COALESCE(?, error_class),
                        return_code         = COALESCE(?, return_code),
                        updated_at          = ?
                    WHERE id = ?
                    """,
                    (
                        prompt,
                        reply_text,
                        json.dumps(parsed_output) if parsed_output is not None else None,
                        json.dumps(file_changes) if file_changes is not None else None,
                        json.dumps(files_modified) if files_modified is not None else None,
                        json.dumps(usage) if usage is not None else None,
                        error_class,
                        return_code,
                        _now(),
                        task_id,
                    ),
                )
        except Exception as e:
            logger.warning("event=db_enrich_task_failed task_id=%s err=%s", task_id, e)

    def enrich_tasks_batch(self, rows: list[dict[str, Any]]) -> int:
        """Enrich many task rows in ONE transaction (fast backfill path).

        Each dict: {task_id, prompt?, reply_text?, parsed_output?, file_changes?,
        files_modified?, usage?, error_class?, return_code?}. Same COALESCE
        semantics as enrich_task. Returns the count attempted. Wrapping all
        UPDATEs in a single BEGIN IMMEDIATE avoids 900+ fsync/commit cycles —
        the difference between seconds and minutes on a server with WAL.
        """
        if not rows:
            return 0
        now = _now()
        try:
            with self._write() as conn:
                for r in rows:
                    conn.execute(
                        """
                        UPDATE mesh_tasks SET
                            prompt              = COALESCE(?, prompt),
                            reply_text          = COALESCE(?, reply_text),
                            parsed_output_json  = COALESCE(?, parsed_output_json),
                            file_changes_json   = COALESCE(?, file_changes_json),
                            files_modified_json = COALESCE(?, files_modified_json),
                            usage_json          = COALESCE(?, usage_json),
                            error_class         = COALESCE(?, error_class),
                            return_code         = COALESCE(?, return_code),
                            updated_at          = ?
                        WHERE id = ?
                        """,
                        (
                            r.get("prompt"),
                            r.get("reply_text"),
                            json.dumps(r["parsed_output"])
                            if r.get("parsed_output") is not None
                            else None,
                            json.dumps(r["file_changes"])
                            if r.get("file_changes") is not None
                            else None,
                            json.dumps(r["files_modified"])
                            if r.get("files_modified") is not None
                            else None,
                            json.dumps(r["usage"]) if r.get("usage") is not None else None,
                            r.get("error_class"),
                            r.get("return_code"),
                            now,
                            r["task_id"],
                        ),
                    )
        except Exception as e:
            logger.warning("event=db_enrich_tasks_batch_failed err=%s", e)
        return len(rows)

    def existing_task_ids(self) -> set:
        """All task ids present in mesh_tasks (one query — backfill membership test)."""
        try:
            rows = self._conn().execute("SELECT id FROM mesh_tasks").fetchall()
            return {r[0] for r in rows}
        except Exception:
            return set()

    def get_session_turns(self, session_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """Return the session's tasks as conversation turns, oldest→newest.

        The conversation is a projection of the task ledger: each task row yields
        one user turn (``prompt``) and one assistant turn (``reply_text``). This is
        the file-free replacement for ``transcript.get_transcript`` — no artifact
        files, no NDJSON parsing. Rows lacking ``reply_text`` (not yet backfilled)
        are returned with ``reply_text=None`` so the caller can fall back.
        """
        # Keep the transcript list projection slim. Read failure metadata
        # from bounded fields and avoid duplicating the result blob when the
        # row already has reply_text. Legacy rows can still supply their output.
        rows = (
            self._conn()
            .execute(
                f"""
            WITH recent AS (
                SELECT id, prompt, reply_text, files_modified_json, usage_json,
                       status, result, action, created_at, completed_at, turn_kind,
                       -- Parsing every payload on each poll would be wasteful.
                       CASE WHEN instr(prompt, '📎 File: ')
                            THEN {_STAGED_FILES_SQL} END AS staged_files,
                       backend, error, error_class,
                       CASE WHEN status IN ('failed', 'failed_node_offline')
                                 AND length(CAST(result AS BLOB)) <= 9 * 1024 * 1024
                                 AND json_valid(result)
                            THEN result END AS failure_result
                FROM mesh_tasks t
                WHERE session_id = ?
                  AND status NOT IN ('queued', 'withdrawn')
                  AND COALESCE(action, '') NOT IN (
                      'watched_job', 'cancel_managed', 'cancel_turn', 'cancel_codex', 'close_session'
                  )
                ORDER BY created_at DESC
                LIMIT ?
            )
            SELECT id AS task_id, prompt, staged_files, reply_text, files_modified_json, usage_json,
                   status, CASE WHEN NOT length(trim(COALESCE(reply_text, ''), char(9,10,13,32)))
                                THEN result END AS result,
                   action, created_at, completed_at, turn_kind, backend, error_class,
                   substr(error, 1, 4097) AS error,
                   substr(failure_result ->> '$.errors[0]', 1, 4097) AS result_error,
                   CASE WHEN json_type(failure_result, '$.output') = 'text'
                        THEN length(trim(failure_result ->> '$.output', char(9,10,13,32))) > 0
                        END AS has_stored_output
            FROM recent
            ORDER BY created_at ASC
            """,
                (session_id, limit),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def unconsumed_transcript_task_ids(self, session_id: str, task_ids: list[str]) -> set[str]:
        """Exclude file entries when the durable queue says the turn never ran."""
        blocked: set[str] = set()
        with self.read_snapshot():
            conn = self._conn()
            for offset in range(0, len(task_ids), 500):
                batch = task_ids[offset : offset + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT id FROM mesh_tasks WHERE session_id = ? "
                    f"AND id IN ({placeholders}) AND status IN ('queued', 'withdrawn')",
                    (session_id, *batch),
                )
                blocked.update(row["id"] for row in rows)
        return blocked

    def session_job_notices(self, session_id: str, limit: int = 200) -> list[dict[str, JsonValue]]:
        """One bounded operator notice per terminal job, including consumed history."""
        rows = (
            self._conn()
            .execute(
                "SELECT j.id, substr(j.label,1,512) AS label, j.status, j.exit_code, "
                "j.finished_at, e.consumed_at FROM jobs j "
                "LEFT JOIN job_completion_effects e ON e.job_id=j.id "
                "WHERE j.session_id=? AND j.status != 'running' "
                "AND (j.notify=1 OR j.notify_agent=1) "
                # Federated completions can have a receipt/wake or an older audit
                # without a local jobs row. Recover those through the session index,
                # never by scanning every completion payload or issuing N+1 reads.
                "UNION ALL "
                "SELECT COALESCE(e.job_id,a.id) AS id, "
                "substr(COALESCE(json_extract(CASE WHEN json_valid(e.payload) THEN e.payload END,'$.label'), "
                "json_extract(CASE WHEN json_valid(a.payload) THEN a.payload END,'$.job.label'),a.id),1,512) AS label, "
                "COALESCE(json_extract(CASE WHEN json_valid(e.payload) THEN e.payload END,'$.status'), "
                "json_extract(CASE WHEN json_valid(a.payload) THEN a.payload END,'$.job.status'), "
                "CASE WHEN a.status='failed' THEN 'failed' ELSE 'finished' END) AS status, "
                "json_extract(CASE WHEN json_valid(e.payload) THEN e.payload END,'$.exit_code') AS exit_code, "
                "MIN(a.created_at) AS finished_at,e.consumed_at "
                "FROM mesh_tasks a LEFT JOIN job_completion_effects e ON e.job_id= "
                "CASE WHEN a.action='watched_job' THEN a.id ELSE substr(a.coalesce_key,9) END "
                "WHERE a.session_id=? AND (a.action='watched_job' OR "
                "(a.turn_kind='watched_job' AND e.job_id IS NOT NULL)) "
                "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id=COALESCE(e.job_id,a.id)) "
                "GROUP BY COALESCE(e.job_id,a.id) "
                "ORDER BY finished_at DESC,id DESC LIMIT ?",
                (session_id, session_id, max(1, min(int(limit), 1000))),
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def get_session_turns_tail(self, session_id: str, limit: int = 3) -> list[dict[str, Any]]:
        """Return the session's most-recent ``limit`` *completed* turns, oldest→newest.

        Used by the restart-recovery context injector: when a session's driver was
        lost on a worker restart and the next task starts a fresh SDK session, the
        injector calls this to build a bounded ``<prior_context>`` block so the new
        agent knows where it left off.

        Only returns rows where ``reply_text IS NOT NULL AND status = 'completed'``
        — incomplete or failed turns are excluded so the injector never injects a
        broken half-turn. Fetches DESC then reverses so the slice is oldest→newest
        (the existing ``get_session_turns`` orders ASC from the front and would
        return the *oldest* N rows, not the most recent).
        """
        rows = (
            self._conn()
            .execute(
                """
            SELECT id AS task_id, prompt, reply_text, created_at
            FROM mesh_tasks
            WHERE session_id = ?
              AND reply_text IS NOT NULL
              AND status = 'completed'
              AND COALESCE(action, '') NOT IN (
                  'watched_job', 'cancel_managed', 'cancel_turn', 'cancel_codex', 'close_session'
              )
            ORDER BY created_at DESC
            LIMIT ?
            """,
                (session_id, limit),
            )
            .fetchall()
        )
        return list(reversed([dict(r) for r in rows]))

    def get_interrupted_prompts(self, session_id: str, limit: int = 3) -> list[str]:
        """The newest requests that a stopped worker cut off, oldest first. Ends at a turn
        that finished in another way: "continue" may be cut off too, and names no task."""
        rows = (
            self._conn()
            .execute(
                """
            SELECT prompt, status, error
            FROM mesh_tasks
            WHERE session_id = ?
              AND status IN ('completed', 'failed', 'cancelled')
              AND COALESCE(action, '') NOT IN (
                  'watched_job', 'cancel_managed', 'cancel_turn', 'cancel_codex', 'close_session'
              )
            ORDER BY created_at DESC
            LIMIT ?
            """,
                (session_id, limit),
            )
            .fetchall()
        )
        prompts: list[str] = []
        for row in rows:
            if row["status"] != "failed" or "recovery_resolved: " not in (row["error"] or ""):
                break
            if row["prompt"]:
                prompts.append(row["prompt"])
        return prompts[::-1]

    def list_tasks(
        self,
        status: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM mesh_tasks {where} ORDER BY created_at DESC LIMIT ?",
                params,
            )
            .fetchall()
        )
        # [A82] Never serialize the managed-turn execution credential (or the
        # idempotency/admission material that could aid forgery/replay) through
        # this operator list surface (/api/tasks). The claim token is an
        # execution credential (design §6/§3.13); the carrier claim response is
        # the only place it may appear.
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            for _secret in ("claim_token", "idempotency_key", "admission_hash"):
                d.pop(_secret, None)
            out.append(d)
        return out

    def live_task_sessions(self, session_ids: list[str]) -> set:
        """Sessions (from the given page) that own at least one non-terminal task.

        ONE index-served query for the whole page (``session_id IN (...) AND
        status IN (...)``) — N+1-free and bounded by the page size, mirroring
        ``list_jobs_for_sessions``/``inbox_waiting_for``. This is the single cheap
        condition that unifies session-state awareness: a session parked IDLE/
        AWAITING_INPUT while this returns it is the "stale idle" tell (the
        operator's reported mismatch). Non-terminal statuses come from the shared
        ``_MANAGED_OPEN_STATUSES`` tuple (no drift vs the managed-open predicate).
        Read-path only — never on a timer (#145/#147)."""
        ids = [str(s) for s in session_ids if s]
        if not ids:
            return set()
        placeholders = ",".join("?" for _ in ids)
        status_ph = ",".join("?" for _ in _MANAGED_OPEN_STATUSES)
        rows = (
            self._conn()
            .execute(
                f"SELECT DISTINCT session_id FROM mesh_tasks "
                f"WHERE session_id IN ({placeholders}) AND status IN ({status_ph})",
                [*ids, *_MANAGED_OPEN_STATUSES],
            )
            .fetchall()
        )
        return {str(r["session_id"]) for r in rows if r["session_id"]}

    # ------------------------------------------------------------------
    # FlowRun record (v0.4 §13 item 1, A19) — one row per dispatch flow.
    #
    # This is a RECORD, not a driver/stage-machine. Nothing in the codebase
    # reads current_stage to decide what runs next; these methods only persist
    # and query the flow-state row. The orchestrator write hook is best-effort
    # (try/except) so a failure here can never fail or delay a real task.
    # ------------------------------------------------------------------

    # Full v0.4 §11 field set + dispatch lineage (A21). All optional and
    # NULLable — an A19-style 5-arg write leaves every one of these NULL.
    # Structured fields (plan_review, burn_down_items, execution_result,
    # implementation_review, waived_findings, role_assignments, artifact_links)
    # are stored as caller-supplied JSON-encoded TEXT; db.py does not interpret
    # them. These are RECORD columns: nothing reads them to drive execution.
    _FLOW_EXTRA_FIELDS = (
        "approved_plan",
        "plan_review",
        "burn_down_items",
        "execution_result",
        "implementation_review",
        "waived_findings",
        "closure_summary",
        "role_assignments",
        "artifact_links",
        "status",
        "parent_flow_run_id",
        "dispatched_by",
        "dispatch_file",
        "completion_criteria",
    )

    # [A36] A Case (flow_run) is considered CLOSED — and therefore ineligible for
    # a new turn to attach to — only in these terminal statuses. A NULL status or
    # 'blocked' (needs-attention) is still OPEN: a follow-up turn on a blocked Case
    # legitimately attaches to the SAME Case rather than minting a replacement.
    _CLOSED_STATUSES = ("closed", "cancelled")

    def create_flow_run(
        self,
        task_id: str,
        current_stage: str,
        objective_lock: str | None = None,
        **fields: str | None,
    ) -> str:
        """Insert a new flow_runs row. Returns the generated flow_run_id.

        The A19 3-arg form (task_id, current_stage, objective_lock) is
        unchanged. Any of the §11/lineage columns in _FLOW_EXTRA_FIELDS may be
        passed as keyword args; absent ones stay NULL. updated_at is left NULL
        on create (it marks a later update).

        [A104] ``flow_runs.continuation_mode`` (A84's per-Case routing marker) is
        no longer written or read: delivery goes through the agent inbox for
        every Case. The column stays as inert history.
        """
        unknown = set(fields) - set(self._FLOW_EXTRA_FIELDS)
        if unknown:
            raise ValueError(f"unknown flow_run field(s): {sorted(unknown)}")

        flow_run_id = uuid.uuid4().hex
        cols = ["flow_run_id", "task_id", "current_stage", "objective_lock", "created_at"]
        vals = [flow_run_id, task_id, current_stage, objective_lock, _now()]
        for name in self._FLOW_EXTRA_FIELDS:
            if name in fields:
                cols.append(name)
                vals.append(fields[name])
        placeholders = ", ".join("?" for _ in cols)
        with self._write() as conn:
            conn.execute(
                f"INSERT INTO flow_runs ({', '.join(cols)}) VALUES ({placeholders})",
                vals,
            )
        return flow_run_id

    def get_or_create_task_flow_run(
        self,
        task_id: str,
        current_stage: str,
        objective_lock: str | None = None,
        **fields: str | None,
    ) -> str:
        """[A82 Stage 4a rework 3] Convergent flow_run birth keyed on the task:
        return the flow_run already created FOR ``task_id``, else create it — in
        ONE write transaction, so two concurrent/stalled managed-lineage writers
        converge on the SAME Case and never birth a second one. Raises on DB
        error (the managed lineage path must not swallow)."""
        unknown = set(fields) - set(self._FLOW_EXTRA_FIELDS)
        if unknown:
            raise ValueError(f"unknown flow_run field(s): {sorted(unknown)}")
        with self._write() as conn:
            row = conn.execute(
                "SELECT flow_run_id FROM flow_runs WHERE task_id = ? "
                "ORDER BY created_at ASC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is not None:
                return str(row[0])
            flow_run_id = uuid.uuid4().hex
            cols = ["flow_run_id", "task_id", "current_stage", "objective_lock", "created_at"]
            vals: list[Any] = [flow_run_id, task_id, current_stage, objective_lock, _now()]
            for name in self._FLOW_EXTRA_FIELDS:
                if name in fields:
                    cols.append(name)
                    vals.append(fields[name])
            conn.execute(
                f"INSERT INTO flow_runs ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                vals,
            )
            return flow_run_id

    def append_flow_event_once(
        self,
        flow_run_id: str,
        event_type: str,
        actor: str,
        from_state: str | None = None,
        to_state: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int | None:
        """[A82 Stage 4a rework 3] Idempotent append for the managed lineage:
        the event keyed by (flow_run_id, event_type, entity_type, entity_id) is
        written at most once (existence check + insert in one transaction).
        Returns the existing or new id. Raises on DB error."""
        payload_json = json.dumps(payload) if payload is not None else None
        with self._write() as conn:
            row = conn.execute(
                "SELECT id FROM flow_events WHERE flow_run_id = ? AND event_type = ? "
                "AND entity_type IS ? AND entity_id IS ? LIMIT 1",
                (flow_run_id, event_type, entity_type, entity_id),
            ).fetchone()
            if row is not None:
                return int(row[0])
            cur = conn.execute(
                """
                INSERT INTO flow_events (
                    flow_run_id, event_type, actor, from_state, to_state,
                    entity_type, entity_id, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    flow_run_id,
                    event_type,
                    actor,
                    from_state,
                    to_state,
                    entity_type,
                    entity_id,
                    payload_json,
                    _now(),
                ),
            )
            return int(cur.lastrowid)

    def update_flow_stage(self, flow_run_id: str, current_stage: str) -> None:
        """Update the current_stage of an existing flow_runs row (A19 path).

        Also stamps updated_at so a stage transition is timestamped.
        """
        with self._write() as conn:
            conn.execute(
                "UPDATE flow_runs SET current_stage = ?, updated_at = ? WHERE flow_run_id = ?",
                (current_stage, _now(), flow_run_id),
            )

    def update_flow_run(
        self,
        flow_run_id: str,
        *,
        reopen_by: str | None = None,
        reopen_reason: str = "",
        **fields: str | None,
    ) -> str | None:
        """Update any subset of the §11/lineage columns (and/or current_stage).

        Only the passed fields are written; each update stamps updated_at. A
        RECORD write only — nothing reads these fields to drive execution.

        ``reopen_by`` returns the Case to open instead, in one transaction with its
        event, and returns the status it had (None ⇒ no such Case). A closed or
        already open Case is left as it is, so a concurrent close is never undone.
        """
        allowed = set(self._FLOW_EXTRA_FIELDS) | {"current_stage", "objective_lock"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown flow_run field(s): {sorted(unknown)}")
        if reopen_by is not None:
            fields["status"] = None
        if not fields:
            return None
        set_cols = list(fields.keys())
        assignments = ", ".join(f"{c} = ?" for c in set_cols) + ", updated_at = ?"
        params = [fields[c] for c in set_cols] + [_now(), flow_run_id]
        before: str | None = None
        with self._write() as conn:
            if reopen_by is not None:
                current = conn.execute(
                    "SELECT status FROM flow_runs WHERE flow_run_id=?", (flow_run_id,)
                ).fetchone()
                if current is None:
                    return None
                before = str(current["status"] or "").strip().lower()
                if not before or before in self._CLOSED_STATUSES:
                    return before
            if fields.get("status") in self._CLOSED_STATUSES:
                protected = conn.execute(
                    "SELECT protected_case FROM flow_runs WHERE flow_run_id=?",
                    (flow_run_id,),
                ).fetchone()
                if protected is not None and protected["protected_case"]:
                    raise ValueError("protected Case terminal status changes require close_case")
            if "objective_lock" in fields:
                protected = conn.execute(
                    "SELECT protected_case FROM flow_runs WHERE flow_run_id=?",
                    (flow_run_id,),
                ).fetchone()
                if protected is not None and protected["protected_case"]:
                    raise ValueError(
                        "protected Case intent changes require an authorized contract revision"
                    )
            conn.execute(
                f"UPDATE flow_runs SET {assignments} WHERE flow_run_id = ?",
                params,
            )
            if reopen_by is not None:
                conn.execute(
                    "INSERT INTO flow_events (flow_run_id, event_type, actor, from_state, "
                    "to_state, payload_json, created_at) VALUES (?, ?, ?, ?, 'open', ?, ?)",
                    (
                        flow_run_id,
                        "flow.unblocked" if before == "blocked" else "flow.status_changed",
                        reopen_by,
                        before,
                        json.dumps({"reason": reopen_reason}),
                        _now(),
                    ),
                )
        return before

    def get_flow_run(self, flow_run_id: str) -> dict[str, Any] | None:
        """Read a single flow_runs row by id, or None if absent."""
        row = (
            self._conn()
            .execute(
                "SELECT * FROM flow_runs WHERE flow_run_id = ?",
                (flow_run_id,),
            )
            .fetchone()
        )
        return dict(row) if row is not None else None

    def list_flow_runs(
        self,
        task_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Read path for flow_runs. Optional task_id filter; newest first."""
        clauses, params = [], []
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM flow_runs {where} ORDER BY created_at DESC LIMIT ?",
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def list_child_flow_runs(
        self,
        parent_flow_run_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Reverse-lookup: flow_runs whose parent_flow_run_id is the given id.

        This is the child→parent recovery path (M2 dispatch lineage): given a
        Manager/parent flow_run, list the child flows it dispatched. Read-only —
        nothing reads these rows to drive execution. Oldest-first (dispatch order).
        """
        rows = (
            self._conn()
            .execute(
                "SELECT * FROM flow_runs WHERE parent_flow_run_id = ? "
                "ORDER BY created_at ASC LIMIT ?",
                (parent_flow_run_id, limit),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Work Control Substrate (A25) — authoritative case relationships +
    # append-only case audit trail. flow_links relate a case (flow_run) to
    # EXISTING gateway entities (task/session/approval/artifact/job/flow); it is
    # NOT a second task ledger. flow_events are append-only lifecycle evidence.
    # A RECORD/relationship layer only: nothing here is read to DRIVE execution.
    # ------------------------------------------------------------------

    def create_flow_link(
        self,
        flow_run_id: str,
        entity_type: str,
        entity_id: str,
        role: str,
        created_by: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int | None:
        """Create (or reuse) an authoritative case↔entity link. Idempotent.

        The unique index on (flow_run_id, entity_type, entity_id, role) makes a
        repeat call a no-op — the existing row's id is returned rather than
        raising or duplicating. Returns the link id, or None on unexpected error.
        `metadata` is JSON-encoded verbatim; db.py does not interpret it.
        """
        payload = json.dumps(metadata) if metadata is not None else None
        with self._write() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO flow_links (
                    flow_run_id, entity_type, entity_id, role,
                    created_at, created_by, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (flow_run_id, entity_type, entity_id, role, _now(), created_by, payload),
            )
            if entity_type == "session" and role == "manager":
                # [A104 D4] The replaced seat holder's pending messages of
                # this Case follow the rebind record to the new holder.
                _agent_inbox.follow_case_rebind(conn, flow_run_id, _now())
            if cur.rowcount:
                return int(cur.lastrowid)
            # Already existed (unique conflict ignored) — return the existing id.
            row = conn.execute(
                """
                SELECT id FROM flow_links
                WHERE flow_run_id = ? AND entity_type = ? AND entity_id = ? AND role = ?
                """,
                (flow_run_id, entity_type, entity_id, role),
            ).fetchone()
            return int(row["id"]) if row is not None else None

    def list_flow_links(
        self,
        flow_run_id: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        role: str | None = None,
        limit: int = 200,
        created_by: str | None = None,
        *,
        after_id: int = 0,
    ) -> list[dict[str, Any]]:
        """Read a bounded, oldest-first page of Case links.
        Every filter (incl. ``created_by``) is applied in SQL BEFORE ``limit``
        (A104 I7: unrelated links can never push a wanted one out).

        With `flow_run_id` this is the forward lookup (all entities linked to a
        case); with `entity_type`+`entity_id` it is the reverse lookup (which
        cases reference this entity). Read-only.
        """
        clauses, params = [], []
        if flow_run_id:
            clauses.append("flow_run_id = ?")
            params.append(flow_run_id)
        if entity_type:
            clauses.append("entity_type = ?")
            params.append(entity_type)
        if entity_id:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        if role:
            clauses.append("role = ?")
            params.append(role)
        if created_by:
            clauses.append("created_by = ?")
            params.append(created_by)
        if after_id:
            clauses.append("id > ?")
            params.append(after_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM flow_links {where} ORDER BY id ASC LIMIT ?",
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def count_flow_links(self, flow_run_id: str) -> int:
        return (
            self._conn()
            .execute(
                "SELECT COUNT(*) FROM flow_links WHERE flow_run_id = ?",
                (flow_run_id,),
            )
            .fetchone()[0]
        )

    def iter_case_links(
        self,
        flow_run_id: str,
        entity_type: str,
        role: str | None = None,
    ) -> Generator[dict[str, Any], None, None]:
        """Traverse matching links in bounded batches, closing each SQL cursor before yielding."""
        if not flow_run_id:
            return
        after_id = 0
        while True:
            rows = self.list_flow_links(
                flow_run_id,
                entity_type,
                role=role,
                after_id=after_id,
            )
            if not rows:
                return
            yield from rows
            after_id = rows[-1]["id"]

    def case_roster_session_page(
        self, flow_run_id: str, after_id: int, limit: int
    ) -> list[dict[str, Any]]:
        """Oldest link per session, joined to only the session fields displayed."""
        rows = self._conn().execute(
            """
            SELECT link.id, link.entity_id, link.role,
                   s.session_id, s.backend, s.status, s.model, s.machine_id, s.updated_at,
                   s.last_result_summary, s.last_summary
            FROM (
                SELECT MIN(id) AS id FROM flow_links
                WHERE flow_run_id = ? AND entity_type = 'session'
                GROUP BY entity_id HAVING MIN(id) > ?
                ORDER BY id LIMIT ?
            ) members
            JOIN flow_links link ON link.id = members.id
            LEFT JOIN sessions s ON s.session_id = link.entity_id
            ORDER BY link.id
            """,
            (flow_run_id, after_id, limit),
        )
        return [dict(row) for row in rows]

    def case_roster_job_page(
        self,
        flow_run_id: str,
        before: tuple[str, str] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        cursor_filter = "AND (j.created_at, j.id) < (?, ?)" if before is not None else ""
        rows = self._conn().execute(
            f"""
            SELECT j.id, j.label, j.command, j.session_id, j.node_id, j.status,
                   j.started_at, j.started_epoch, j.finished_at, j.exit_code, j.created_at,
                   j.tail,
                   NOT EXISTS(SELECT 1 FROM sessions s WHERE s.session_id = j.session_id) AS orphaned
            FROM (
                SELECT DISTINCT entity_id FROM flow_links
                WHERE flow_run_id = ? AND entity_type = 'session'
            ) members
            JOIN jobs j ON j.session_id = members.entity_id
            WHERE 1 = 1 {cursor_filter}
            ORDER BY j.created_at DESC, j.id DESC LIMIT ?
            """,
            (flow_run_id, *(before or ()), limit),
        )
        return [dict(row) for row in rows]

    def case_roster_totals(self, flow_run_id: str) -> tuple[dict[str, int], dict[str, int]]:
        """Case-wide counts and tokens, without loading membership or history into Python."""
        members = (
            "WITH members AS (SELECT DISTINCT entity_id FROM flow_links "
            "WHERE flow_run_id = ? AND entity_type = 'session') "
        )
        conn = self._conn()
        counts = conn.execute(
            members
            + """
            SELECT (SELECT COUNT(*) FROM members) AS sessions,
                   COUNT(*) AS jobs,
                   COUNT(*) FILTER (WHERE LOWER(TRIM(j.status)) = 'running') AS running_jobs
            FROM members JOIN jobs j ON j.session_id = members.entity_id
            """,
            (flow_run_id,),
        ).fetchone()
        tokens = dict(
            conn.execute(
                members
                + f"""
            SELECT COALESCE(SUM({_COST_INPUT_EXPR}), 0) AS input,
                   COALESCE(SUM(r.output_tokens), 0) AS output,
                   COALESCE(SUM(r.cache_read_tokens), 0) AS cache_read,
                   COALESCE(SUM(r.cache_creation_tokens), 0) AS cache_creation
            FROM members
            JOIN llm_turns t ON t.session_id = members.entity_id
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE r.is_duplicate = 0
            """,
                (flow_run_id,),
            ).fetchone()
        )
        tokens["total"] = sum(tokens.values())
        return dict(counts), tokens

    def list_session_case_links(
        self,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Reverse index: EVERY session→case link joined to its case summary.

        This is the authoritative, whole-substrate session affiliation source.
        A single JOIN of ``flow_links`` (entity_type='session') to ``flow_runs``
        replaces the frontend's old N+1 per-case fanout AND its 100-case cap — so
        a session linked to a case anywhere in the backlog is resolved, never
        rendered a false Standalone (milestone authority rule 7). Read-only.

        ``limit`` is None by default (unbounded — no artificial cap); pass an int
        only for a defensive ceiling. Ordered by link id DESC (NEWEST link first):
        a long-lived session that worked several cases resolves to its MOST RECENT
        one (the builder keeps the first per session) — the useful "what is it on
        now?" answer, and deterministic.

        [A37] The "most-recent" resolution is no longer a SHATTER MASK: A36 stopped
        the per-turn Case mint, so a session now carries ONE authoritative session
        link per Case (from ``open_case``/birth), never one per turn. The durable
        ``sessions.current_case_id`` is the canonical "current Case"; this derived
        index remains for the whole-substrate Sessions surface and history.
        """
        sql = (
            "SELECT fl.flow_run_id AS flow_run_id, fl.entity_id AS session_id, "
            "       fl.role AS role, fl.created_at AS created_at, "
            "       fr.objective_lock AS objective_lock, fr.status AS status, "
            "       fr.current_stage AS current_stage "
            "FROM flow_links fl "
            "LEFT JOIN flow_runs fr ON fr.flow_run_id = fl.flow_run_id "
            "WHERE fl.entity_type = 'session' "
            "ORDER BY fl.id DESC"
        )
        params: list[Any] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._conn().execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    @contextmanager
    def compact_session_case_data(
        self,
    ) -> Generator[tuple[list[dict], Generator[dict, None, None]], None, None]:
        """Newest links and streamed cases from ONE read snapshot, including orphans.

        Only titles need survive each case row. Do not fetchall objectives: a large
        shared objective must neither repeat per session nor accumulate per case.
        The caller consumes the case iterator before leaving this read scope.
        """
        conn = self._conn()
        newest = (
            "WITH newest AS (SELECT MAX(id) AS id FROM flow_links "
            "WHERE entity_type = 'session' AND entity_id IS NOT NULL AND entity_id != '' "
            "GROUP BY entity_id) "
        )
        with self.read_snapshot():
            cursor = None
            try:
                links = [
                    dict(row)
                    for row in conn.execute(
                        newest + "SELECT fl.flow_run_id, fl.entity_id AS session_id, fl.role "
                        "FROM flow_links fl JOIN newest n ON n.id = fl.id ORDER BY fl.id DESC"
                    )
                ]
                cursor = conn.execute(
                    newest + "SELECT fr.flow_run_id, fr.objective_lock, fr.status "
                    "FROM flow_runs fr WHERE fr.flow_run_id IN "
                    "(SELECT fl.flow_run_id FROM flow_links fl JOIN newest n ON n.id = fl.id)"
                )
                yield links, (dict(row) for row in cursor)
            finally:
                if cursor is not None:
                    cursor.close()

    def find_open_case_for_session(self, session_id: str) -> str | None:
        """[A36] The session's newest still-OPEN Case, or None.

        Returns the ``flow_run_id`` of the most recent Case (flow_run) linked to
        this session via ``flow_links`` (entity_type='session') whose status is
        NOT in ``_CLOSED_STATUSES`` (NULL/'blocked' count as open — see the
        constant). This is the lookup-or-reuse the admission path (A36) uses to
        ATTACH a turn to an existing Case instead of minting one per turn.

        Read-only; served by ``idx_flow_links_entity``. A blank session_id ⇒ None
        (⇒ the caller takes the Case-less standalone path). Raises
        ``BackingStoreError`` when it could not be read: "no Case" would file the
        turn outside the Case it belongs to, for good.
        """
        sid = (session_id or "").strip()
        if not sid:
            return None
        placeholders = ", ".join("?" for _ in self._CLOSED_STATUSES)
        try:
            row = (
                self._conn()
                .execute(
                    f"""
                SELECT fl.flow_run_id AS flow_run_id
                FROM flow_links fl
                JOIN flow_runs fr ON fr.flow_run_id = fl.flow_run_id
                WHERE fl.entity_type = 'session' AND fl.entity_id = ?
                  AND (fr.status IS NULL OR fr.status NOT IN ({placeholders}))
                ORDER BY fl.id DESC
                LIMIT 1
                """,
                    (sid, *self._CLOSED_STATUSES),
                )
                .fetchone()
            )
            return str(row["flow_run_id"]) if row is not None else None
        except Exception as e:
            raise _turn_backing_error("find_open_case", e, session_id=sid) from e

    def open_case(
        self,
        objective: str,
        session_id: str,
        role: str = "manager",
        completion_criteria: str | None = None,
        round_cap: int | None = None,
    ) -> str:
        """[A36] The ONLY sanctioned Case-birth path.

        Creates exactly one Case (flow_run) for an explicit managed objective and
        attaches ``session_id`` to it in ``role`` (manager|worker|reviewer). Unlike
        the retired per-turn mint, this is called deliberately by a managed
        entrypoint (the Manager role, M3.1) — never unconditionally inside the
        enqueue path. The optional ``completion_criteria`` (MAX salvage — the
        checkable "done" condition) is persisted on the Case and later demanded by
        ``close_case`` in A37. Returns the new flow_run_id.

        [M3.4/A52] The optional ``round_cap`` is the autonomous-continuation
        backstop (:func:`case_round_cap`). When given it is folded INTO
        ``completion_criteria`` as the JSON object ``{"round_cap": N, "criteria": …}``
        — no new column — so the human done-gate and the machine cap ride the same
        field. When ``round_cap`` is None the criteria is stored verbatim
        (byte-identical to the pre-A52 behaviour).

        Writes the Case row + the session link + a ``flow.created`` event as one
        logical birth. current_stage starts at 'objective_lock' (the objective is
        locked at open); status stays NULL (open). task_id is NULL — a Case is an
        objective, not a task.
        """
        stored_criteria = _compose_completion_criteria(completion_criteria, round_cap)
        flow_run_id = self.create_flow_run(
            None,
            "objective_lock",
            objective_lock=objective,
            completion_criteria=stored_criteria,
        )
        self.create_flow_link(
            flow_run_id,
            "session",
            session_id,
            role,
            created_by="manager",
        )
        self.append_flow_event(
            flow_run_id,
            "flow.created",
            "manager",
            to_state="objective_lock",
            entity_type="session",
            entity_id=session_id,
            payload={"role": role, "objective": objective},
        )
        return flow_run_id

    def open_protected_case_from_birth_capability(
        self,
        objective: str,
        session_id: str,
        *,
        capability_id: str,
        completion_criteria: str | None = None,
    ) -> str:
        """Birth a protected Case from the active, claim-bound owner turn."""
        row = (
            self._conn()
            .execute(
                "SELECT b.source_task_id, b.actor_identity, t.prompt "
                "FROM case_birth_authorities b JOIN mesh_tasks t ON t.id=b.source_task_id "
                "WHERE b.capability_id=? AND b.session_id=? AND b.revoked_at IS NULL",
                (capability_id, session_id),
            )
            .fetchone()
        )
        if row is None:
            raise ScopeForbiddenError("current owner-turn Case birth capability required")
        actor: str = str(row["actor_identity"])
        source_kind: str = "telegram" if actor.startswith("telegram:") else "web"
        task_id: str = str(row["source_task_id"])
        criteria: list[str] = [completion_criteria] if completion_criteria else []
        return self.open_protected_case(
            objective=objective,
            session_id=session_id,
            owner_input=str(row["prompt"] or ""),
            source_kind=source_kind,
            source_ref=task_id,
            actor_identity=actor,
            invocation_id=f"case-birth:{task_id}",
            obligations=[
                {
                    "obligation_id": "owner-objective",
                    "requirement": objective,
                    "required": True,
                }
            ],
            completion_criteria=criteria,
            birth_capability_id=capability_id,
            source_task_id=task_id,
        )

    def open_protected_case(
        self,
        objective: str,
        session_id: str,
        *,
        owner_input: str,
        source_kind: str,
        source_ref: str,
        actor_identity: str,
        invocation_id: str,
        obligations: list[CaseObligationInput | dict[str, Any]],
        completion_criteria: list[str] | None = None,
        birth_capability_id: str | None = None,
        source_task_id: str | None = None,
    ) -> str:
        """Atomically create an enrolled Case with immutable owner provenance.

        Caller authentication and source-turn resolution belong to the controller
        boundary. This internal DB method validates bounded shape, creates the
        Case/intake/revision/obligations in one transaction, and replays an exact
        invocation retry without creating another Case.
        """
        objective_text: str = str(objective or "")
        original_input: str = str(owner_input or "")
        session: str = str(session_id or "").strip()
        source: str = str(source_kind or "").strip()
        source_reference: str = str(source_ref or "").strip()
        actor: str = str(actor_identity or "").strip()
        invocation: str = str(invocation_id or "").strip()
        if not objective_text.strip() or len(objective_text.encode("utf-8")) > 8192:
            raise ValueError("objective must be nonempty and at most 8 KiB")
        if not original_input.strip() or len(original_input.encode("utf-8")) > 65536:
            raise ValueError("owner input must be nonempty and at most 64 KiB")
        if not session or len(session) > 256:
            raise ValueError("invalid manager session id")
        if (
            source not in {"web", "telegram", "api"}
            or not source_reference
            or len(source_reference) > 256
        ):
            raise ValueError("invalid owner input source")
        if not actor or len(actor) > 256 or not invocation or len(invocation) > 256:
            raise ValueError("invalid owner identity or invocation id")
        parsed_obligations: list[CaseObligationInput] = [
            item
            if isinstance(item, CaseObligationInput)
            else CaseObligationInput.model_validate(item)
            for item in obligations
        ]
        if not parsed_obligations or len(parsed_obligations) > 32:
            raise ValueError("protected Case requires 1 to 32 obligations")
        obligation_ids: list[str] = []
        for item in parsed_obligations:
            if (
                not item.obligation_id
                or len(item.obligation_id) > 128
                or not item.requirement.strip()
                or len(item.requirement.encode("utf-8")) > 4096
            ):
                raise ValueError("invalid Case obligation")
            obligation_ids.append(item.obligation_id)
        if len(set(obligation_ids)) != len(obligation_ids):
            raise ValueError("duplicate Case obligation id")
        criteria: list[str] = [str(x) for x in (completion_criteria or [])]
        serialized_contract: str = json.dumps(
            {
                "objective": objective_text,
                "criteria": criteria,
                "obligations": [item.model_dump() for item in parsed_obligations],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if (
            len(serialized_contract.encode("utf-8")) + len(original_input.encode("utf-8")) > 65536
            or len(criteria) > 32
        ):
            raise ValueError("protected contract exceeds 64 KiB or 32 criteria")
        owner_digest: str = hashlib.sha256(original_input.encode("utf-8")).hexdigest()
        obligations_json: str = json.dumps(
            [item.model_dump() for item in parsed_obligations],
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        request_payload: str = json.dumps(
            {
                "objective": objective_text,
                "owner_digest": owner_digest,
                "source_kind": source,
                "source_ref": source_reference,
                "actor_identity": actor,
                "invocation_id": invocation,
                "criteria": criteria,
                "obligations": json.loads(obligations_json),
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        request_digest: str = hashlib.sha256(request_payload.encode("utf-8")).hexdigest()
        now: str = _now()
        with self._managed_write("open_protected_case") as conn:
            _refuse_restricted_manager(conn, session)
            birth_authority = None
            if birth_capability_id:
                birth_authority = conn.execute(
                    "SELECT b.token_hash, b.session_id, b.source_task_id, b.actor_identity, b.case_id, "
                    "b.expires_at, b.revoked_at, t.prompt, t.status AS task_status, t.turn_source, "
                    "t.actor_identity AS task_actor, s.case_role, s.status AS session_status "
                    "FROM case_birth_authorities b JOIN mesh_tasks t ON t.id=b.source_task_id "
                    "JOIN sessions s ON s.session_id=b.session_id WHERE b.capability_id=?",
                    (birth_capability_id,),
                ).fetchone()
                if (
                    birth_authority is None
                    or birth_authority["session_id"] != session
                    or birth_authority["source_task_id"] != source_task_id
                    or birth_authority["actor_identity"] != actor
                    or birth_authority["task_actor"] != actor
                    or birth_authority["prompt"] != original_input
                    or birth_authority["task_status"] not in ("claimed", "running")
                    or birth_authority["turn_source"] not in ("human", "operator")
                    or birth_authority["case_role"] != "manager"
                    or birth_authority["session_status"] in ("closed", "cancelled")
                    or birth_authority["revoked_at"] is not None
                    or str(birth_authority["expires_at"]) <= now
                ):
                    raise ScopeForbiddenError(
                        "Case birth capability no longer matches the active owner turn"
                    )
                expected_source: str = "telegram" if actor.startswith("telegram:") else "web"
                if (
                    source != expected_source
                    or source_reference != str(source_task_id)
                    or invocation != f"case-birth:{source_task_id}"
                ):
                    raise ScopeForbiddenError(
                        "Case birth request does not match the trusted owner turn"
                    )
                if birth_authority["case_id"] is None:
                    active_case = conn.execute(
                        "SELECT 1 FROM flow_links l JOIN flow_runs f ON f.flow_run_id=l.flow_run_id "
                        "WHERE l.entity_type='session' AND l.entity_id=? AND l.role='manager' "
                        "AND (f.status IS NULL OR f.status NOT IN ('closed','cancelled')) LIMIT 1",
                        (session,),
                    ).fetchone()
                    if active_case is not None:
                        raise ScopeForbiddenError("Manager already owns an open Case")
            prior = conn.execute(
                "SELECT i.case_id, i.request_digest FROM case_intakes i WHERE i.invocation_id=?",
                (invocation,),
            ).fetchone()
            if prior is not None:
                if prior["request_digest"] != request_digest:
                    raise OwnershipConflictError(
                        "protected Case invocation was replayed with different input"
                    )
                if birth_authority is not None and birth_authority["case_id"] != prior["case_id"]:
                    raise ScopeForbiddenError(
                        "Case birth capability is not bound to the existing invocation"
                    )
                return str(prior["case_id"])

            case_id: str = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO flow_runs (flow_run_id, current_stage, objective_lock, completion_criteria, "
                "status, created_at, protected_case, active_revision) "
                "VALUES (?, 'objective_lock', ?, ?, NULL, ?, 1, 1)",
                (case_id, objective_text, json.dumps(criteria, ensure_ascii=False), now),
            )
            conn.execute(
                "INSERT INTO flow_links (flow_run_id, entity_type, entity_id, role, created_by, created_at) "
                "VALUES (?, 'session', ?, 'manager', 'controller', ?)",
                (case_id, session, now),
            )
            conn.execute(
                "UPDATE sessions SET current_case_id=?, case_role='manager' WHERE session_id=?",
                (case_id, session),
            )
            conn.execute(
                "INSERT INTO case_intakes (case_id, source_kind, source_ref, owner_input, owner_digest, "
                "request_digest, actor_identity, invocation_id, source_task_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    case_id,
                    source,
                    source_reference,
                    original_input,
                    owner_digest,
                    request_digest,
                    actor,
                    invocation,
                    source_task_id,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO case_contract_revisions (case_id, revision, interpretation, criteria_json, obligations_json, "
                "creator_identity, authorization_ref, base_revision, created_at) "
                "VALUES (?, 1, ?, ?, ?, ?, ?, NULL, ?)",
                (
                    case_id,
                    objective_text,
                    json.dumps(criteria, ensure_ascii=False),
                    obligations_json,
                    actor,
                    invocation,
                    now,
                ),
            )
            conn.executemany(
                "INSERT INTO case_obligations (case_id, obligation_id, current_revision, requirement, required) "
                "VALUES (?, ?, 1, ?, ?)",
                [
                    (case_id, item.obligation_id, item.requirement, int(item.required))
                    for item in parsed_obligations
                ],
            )
            conn.execute(
                "INSERT INTO flow_events (flow_run_id, event_type, actor, to_state, entity_type, entity_id, "
                "payload_json, created_at) VALUES (?, 'flow.created', ?, 'objective_lock', 'session', ?, ?, ?)",
                (
                    case_id,
                    actor,
                    session,
                    json.dumps({"protected": True, "owner_digest": owner_digest}),
                    now,
                ),
            )
            if birth_authority is not None:
                manager_actions: list[str] = [
                    "read",
                    "record_review",
                    "revise",
                    "close",
                    "dispatch",
                    "wait",
                    "watch",
                    "resume_assignment",
                    "publish_artifact",
                    "plan",
                ]
                conn.execute(
                    "INSERT INTO case_capabilities (capability_id, token_hash, case_id, session_id, "
                    "principal_id, role, actions_json, assignment_id, submission_id, revision, expires_at, "
                    "created_at) VALUES (?, ?, ?, ?, ?, 'manager', ?, NULL, NULL, 1, ?, ?)",
                    (
                        birth_capability_id,
                        birth_authority["token_hash"],
                        case_id,
                        session,
                        f"manager:{session}",
                        json.dumps(manager_actions, separators=(",", ":")),
                        birth_authority["expires_at"],
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE case_birth_authorities SET case_id=? WHERE capability_id=? AND case_id IS NULL",
                    (case_id, birth_capability_id),
                )
            return case_id

    def get_protected_case_invocation(
        self,
        invocation_id: str,
        *,
        objective: str,
        owner_input: str,
        source_kind: str,
        source_ref: str,
        actor_identity: str,
        obligations: list[CaseObligationInput | dict[str, Any]],
        completion_criteria: list[str] | None = None,
    ) -> dict[str, str | None] | None:
        """Find an exact protected invocation replay before a caller creates a session."""
        parsed: list[CaseObligationInput] = [
            item
            if isinstance(item, CaseObligationInput)
            else CaseObligationInput.model_validate(item)
            for item in obligations
        ]
        criteria: list[str] = [str(item) for item in (completion_criteria or [])]
        if not parsed or len(parsed) > 32 or len(criteria) > 32:
            raise ValueError("protected contract exceeds its configured item bounds")
        owner_digest: str = hashlib.sha256(owner_input.encode("utf-8")).hexdigest()
        payload: str = json.dumps(
            {
                "objective": objective,
                "owner_digest": owner_digest,
                "source_kind": source_kind,
                "source_ref": source_ref,
                "actor_identity": actor_identity,
                "invocation_id": invocation_id,
                "criteria": criteria,
                "obligations": [item.model_dump() for item in parsed],
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        request_digest: str = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        row = (
            self._conn()
            .execute(
                "SELECT i.case_id, i.request_digest, i.source_task_id, "
                "(SELECT entity_id FROM flow_links WHERE flow_run_id=i.case_id AND entity_type='session' "
                "AND role='manager' ORDER BY id LIMIT 1) AS manager_session_id "
                "FROM case_intakes i WHERE i.invocation_id=?",
                (invocation_id,),
            )
            .fetchone()
        )
        if row is None:
            return None
        if row["request_digest"] != request_digest:
            raise OwnershipConflictError(
                "protected Case invocation was replayed with different input"
            )
        return {
            "case_id": str(row["case_id"]),
            "manager_session_id": str(row["manager_session_id"] or "") or None,
            "source_task_id": str(row["source_task_id"] or "") or None,
        }

    def get_case_intake(self, case_id: str) -> CaseIntakeRecord | None:
        row = (
            self._conn()
            .execute(
                "SELECT case_id, source_kind, source_ref, source_task_id, owner_input, owner_digest, request_digest, "
                "actor_identity, invocation_id FROM case_intakes WHERE case_id=?",
                (case_id,),
            )
            .fetchone()
        )
        return CaseIntakeRecord(**dict(row)) if row is not None else None

    def attach_case_source_task(self, case_id: str, task_id: str) -> None:
        """Attach the one canonical ingress task to a protected Case, once."""
        normalized_task: str = str(task_id or "").strip()
        if not normalized_task or len(normalized_task) > 256:
            raise ValueError("invalid source task id")
        with self._managed_write("attach_case_source_task") as conn:
            row = conn.execute(
                "SELECT source_task_id FROM case_intakes WHERE case_id=?",
                (case_id,),
            ).fetchone()
            if row is None:
                raise ValueError("protected Case intake not found")
            if row["source_task_id"] == normalized_task:
                return
            if row["source_task_id"] is not None:
                raise OwnershipConflictError("protected Case already has a different source task")
            conn.execute(
                "UPDATE case_intakes SET source_task_id=? WHERE case_id=? AND source_task_id IS NULL",
                (normalized_task, case_id),
            )

    def submit_case_evidence(
        self,
        *,
        case_id: str,
        submission_id: str,
        obligation_id: str,
        revision: int,
        assignment_id: str,
        task_id: str,
        submitter_id: str,
        claims: list[CaseClaimInput | dict[str, Any]],
    ) -> str:
        """Record one immutable, idempotent submission against the active contract."""
        normalized: dict[str, str] = {
            "case_id": str(case_id or "").strip(),
            "submission_id": str(submission_id or "").strip(),
            "obligation_id": str(obligation_id or "").strip(),
            "assignment_id": str(assignment_id or "").strip(),
            "task_id": str(task_id or "").strip(),
            "submitter_id": str(submitter_id or "").strip(),
        }
        if any(not value or len(value) > 256 for value in normalized.values()):
            raise ValueError("invalid protected submission identity")
        if revision <= 0:
            raise ValueError("invalid contract revision")
        parsed_claims: list[CaseClaimInput] = [
            item if isinstance(item, CaseClaimInput) else CaseClaimInput.model_validate(item)
            for item in claims
        ]
        if not parsed_claims or len(parsed_claims) > 32:
            raise ValueError("submission requires 1 to 32 claims")
        refs: list[str] = []
        for claim in parsed_claims:
            refs.extend(claim.evidence_refs)
        if len(refs) > 64 or len(set(refs)) != len(refs):
            raise ValueError("submission evidence references must be unique and bounded")
        claims_json: str = json.dumps(
            [claim.model_dump() for claim in parsed_claims],
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        refs_json: str = json.dumps(refs, ensure_ascii=False, separators=(",", ":"))
        if len(claims_json.encode("utf-8")) + len(refs_json.encode("utf-8")) > 65536:
            raise ValueError("protected submission exceeds 64 KiB")
        request_payload: str = json.dumps(
            {**normalized, "revision": revision, "claims": json.loads(claims_json), "refs": refs},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        request_hash: str = hashlib.sha256(request_payload.encode("utf-8")).hexdigest()
        now: str = _now()
        with self._managed_write("submit_case_evidence") as conn:
            prior = conn.execute(
                "SELECT submission_id, request_hash FROM case_submissions "
                "WHERE case_id=? AND idempotency_key=?",
                (normalized["case_id"], normalized["submission_id"]),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash:
                    raise OwnershipConflictError("submission retry changed its request body")
                return str(prior["submission_id"])
            current = conn.execute(
                "SELECT f.protected_case, f.active_revision, f.status, o.required, o.state "
                "FROM flow_runs f JOIN case_obligations o ON o.case_id=f.flow_run_id "
                "WHERE f.flow_run_id=? AND o.obligation_id=? AND o.current_revision=f.active_revision",
                (normalized["case_id"], normalized["obligation_id"]),
            ).fetchone()
            if current is None or not current["protected_case"]:
                raise ValueError("protected Case obligation not found")
            if int(current["active_revision"] or 0) != revision:
                raise ValueError("stale contract revision")
            if current["status"] in self._CLOSED_STATUSES:
                raise ValueError("terminal Case cannot accept a submission")
            if not current["required"] or current["state"] == "waived":
                raise ValueError("submission targets a non-required obligation")
            assignment = conn.execute(
                "SELECT case_id, worker_session_id, active_turn_id, state, report FROM delegated_assignments "
                "WHERE assignment_id=?",
                (normalized["assignment_id"],),
            ).fetchone()
            if (
                assignment is None
                or assignment["case_id"] != normalized["case_id"]
                or assignment["worker_session_id"] != normalized["submitter_id"]
                or assignment["active_turn_id"] != normalized["task_id"]
                or assignment["state"] != "completed"
            ):
                raise ScopeForbiddenError(
                    "submission requires the current completed worker assignment"
                )
            disposition = conn.execute(
                "SELECT payload FROM assignment_dispositions WHERE turn_id=?",
                (normalized["task_id"],),
            ).fetchone()
            if disposition is None:
                raise ScopeForbiddenError(
                    "submission requires the worker's final assignment disposition"
                )
            try:
                disposition_evidence = set(
                    json.loads(str(disposition["payload"])).get("evidence") or []
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                raise ScopeForbiddenError("assignment disposition is malformed") from None
            if not set(refs) <= disposition_evidence:
                raise ScopeForbiddenError(
                    "submission evidence must be declared in the assignment disposition"
                )
            if current["state"] not in ("pending", "rework_requested"):
                raise OwnershipConflictError("obligation is not accepting a new submission")
            submission_count = conn.execute(
                "SELECT COUNT(*) FROM case_submissions WHERE case_id=?",
                (normalized["case_id"],),
            ).fetchone()[0]
            if int(submission_count) >= _PROTECTED_CASE_MAX_SUBMISSIONS:
                raise ValueError("protected Case submission limit reached")
            sources: list[CaseEvidenceReference] = self._resolve_case_evidence_refs_snapshot(
                normalized["case_id"],
                refs,
            )
            if any(source.digest == "" for source in sources):
                raise ValueError("evidence source has no durable digest")
            conn.execute(
                "INSERT INTO case_submissions (submission_id, case_id, obligation_id, revision, "
                "assignment_id, task_id, submitter_id, claims_json, evidence_refs_json, request_hash, "
                "idempotency_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    normalized["submission_id"],
                    normalized["case_id"],
                    normalized["obligation_id"],
                    revision,
                    normalized["assignment_id"],
                    normalized["task_id"],
                    normalized["submitter_id"],
                    claims_json,
                    refs_json,
                    request_hash,
                    normalized["submission_id"],
                    now,
                ),
            )
            conn.execute(
                "UPDATE case_obligations SET state='awaiting_review', current_submission_id=?, "
                "current_receipt_id=NULL WHERE case_id=? AND obligation_id=? AND current_revision=?",
                (
                    normalized["submission_id"],
                    normalized["case_id"],
                    normalized["obligation_id"],
                    revision,
                ),
            )
            conn.execute(
                "INSERT INTO flow_events (flow_run_id, event_type, actor, entity_type, entity_id, "
                "payload_json, created_at) VALUES (?, 'case.submitted', ?, 'submission', ?, ?, ?)",
                (
                    normalized["case_id"],
                    normalized["submitter_id"],
                    normalized["submission_id"],
                    json.dumps(
                        {
                            "obligation_id": normalized["obligation_id"],
                            "revision": revision,
                            "evidence_count": len(refs),
                        },
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )
            return normalized["submission_id"]

    def issue_case_capability_for_claim(
        self,
        task_id: str,
        claim_token: str,
        node_id: str,
        incarnation_id: str,
        presented_capability_id: str | None = None,
    ) -> CaseCapabilityGrant | None:
        """Issue or renew the exact Case authority needed by a claimed turn.

        The task/session/Case/role/assignment bindings are derived from the
        current managed claim inside one write transaction. Carriers can present
        a capability id they already hold to renew it without sending the raw
        token back through the gateway. A new raw token is returned only when a
        new binding must be provisioned.
        """
        from .turn_queue import InvalidCredentialError

        now: str = _now()
        presented_id: str = str(presented_capability_id or "").strip()
        if len(presented_id) > 64:
            presented_id = ""
        with self._managed_write("issue_case_capability_for_claim") as conn:
            row = conn.execute(
                "SELECT t.session_id, t.claim_token, t.claimed_by, t.claim_incarnation, t.status, "
                "t.assignment_id, t.flow_run_id, s.status AS session_status, s.current_case_id, "
                "s.case_role, s.turn_queue_enrolled, f.protected_case, f.active_revision, f.status AS case_status, "
                "s.access AS session_access, "
                "t.turn_source, t.actor_identity, t.prompt, "
                "n.incarnation_id AS node_incarnation "
                "FROM mesh_tasks t JOIN sessions s ON s.session_id=t.session_id "
                "JOIN nodes n ON n.node_id=t.claimed_by "
                "LEFT JOIN flow_runs f ON f.flow_run_id=s.current_case_id "
                "WHERE t.id=? AND t.queue_protocol=1",
                (task_id,),
            ).fetchone()
            if (
                row is None
                or row["status"] not in ("claimed", "running")
                or not secrets.compare_digest(str(row["claim_token"] or ""), str(claim_token or ""))
                or row["claimed_by"] != node_id
                or not incarnation_id
                or row["claim_incarnation"] != incarnation_id
                or row["node_incarnation"] != incarnation_id
            ):
                raise InvalidCredentialError("current carrier ownership required", task_id=task_id)
            if row["session_access"] is not None:
                return None  # [#475] no Case authority for a restricted session
            case_id: str = str(row["current_case_id"] or "")
            case_is_active_protected: bool = bool(
                case_id
                and row["protected_case"]
                and row["case_status"] not in self._CLOSED_STATUSES
            )
            if not case_is_active_protected:
                return self._issue_case_birth_capability_for_claim(
                    conn,
                    row,
                    task_id=task_id,
                    session_id=str(row["session_id"]),
                    presented_capability_id=presented_id,
                    now=now,
                )
            if row["session_status"] in ("closed", "cancelled") or not row["turn_queue_enrolled"]:
                raise ScopeForbiddenError(
                    "protected managed turn is outside its active Case membership"
                )
            if row["flow_run_id"] != case_id:
                birth_source = conn.execute(
                    "SELECT 1 FROM case_intakes WHERE case_id=? AND source_task_id=?",
                    (case_id, task_id),
                ).fetchone()
                if birth_source is None:
                    raise ScopeForbiddenError(
                        "protected managed turn is outside its active Case membership"
                    )

            session_id: str = str(row["session_id"])
            role: str = str(row["case_role"] or "")
            revision: int = int(row["active_revision"] or 0)
            assignment_id: str | None = None
            if role == "manager":
                if _case_latest_manager(conn, case_id) != session_id:
                    raise ScopeForbiddenError(
                        "only the current Case Manager can execute protected work"
                    )
                actions: list[str] = [
                    "read",
                    "record_review",
                    "revise",
                    "close",
                    "dispatch",
                    "wait",
                    "watch",
                    "resume_assignment",
                    "publish_artifact",
                    "plan",
                ]
                principal_id: str = f"manager:{session_id}"
            elif role == "worker":
                assignment_id = str(row["assignment_id"] or "")
                assignment = (
                    conn.execute(
                        "SELECT case_id, worker_session_id, active_turn_id, state FROM delegated_assignments "
                        "WHERE assignment_id=?",
                        (assignment_id,),
                    ).fetchone()
                    if assignment_id
                    else None
                )
                if (
                    assignment is None
                    or assignment["case_id"] != case_id
                    or assignment["worker_session_id"] != session_id
                    or assignment["active_turn_id"] != task_id
                    or assignment["state"] != "active"
                ):
                    raise ScopeForbiddenError("protected worker turn lacks its active assignment")
                actions = ["submit"]
                principal_id = f"worker:{session_id}"
            else:
                raise ScopeForbiddenError("protected managed turn has no supported Case role")

            if presented_id:
                live = conn.execute(
                    "SELECT capability_id, role, actions_json, assignment_id, revision "
                    "FROM case_capabilities WHERE capability_id=? AND session_id=? AND case_id=? "
                    "AND revoked_at IS NULL",
                    (presented_id, session_id, case_id),
                ).fetchone()
                if (
                    live is not None
                    and live["role"] == role
                    and json.loads(str(live["actions_json"])) == actions
                    and live["assignment_id"] == assignment_id
                    and live["revision"] == revision
                ):
                    expires_at = (datetime.now(UTC) + timedelta(seconds=3600)).isoformat()
                    conn.execute(
                        "UPDATE case_capabilities SET expires_at=? WHERE capability_id=?",
                        (expires_at, presented_id),
                    )
                    return CaseCapabilityGrant(capability_id=presented_id)

            # One live authority per session keeps old assignment/revision
            # capabilities from surviving a rebinding or contract revision.
            conn.execute(
                "UPDATE case_capabilities SET revoked_at=? WHERE session_id=? AND revoked_at IS NULL",
                (now, session_id),
            )
            _prune_case_capabilities(conn, now)
            token: str = secrets.token_urlsafe(32)
            capability_id: str = uuid.uuid4().hex
            expires_at = (datetime.now(UTC) + timedelta(seconds=3600)).isoformat()
            conn.execute(
                "INSERT INTO case_capabilities (capability_id, token_hash, case_id, session_id, "
                "principal_id, role, actions_json, assignment_id, submission_id, revision, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                (
                    capability_id,
                    hashlib.sha256(token.encode("utf-8")).hexdigest(),
                    case_id,
                    session_id,
                    principal_id,
                    role,
                    json.dumps(actions, separators=(",", ":")),
                    assignment_id,
                    revision,
                    expires_at,
                    now,
                ),
            )
            return CaseCapabilityGrant(capability_id=capability_id, token=token)

    def _issue_case_birth_capability_for_claim(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        task_id: str,
        session_id: str,
        presented_capability_id: str,
        now: str,
    ) -> CaseCapabilityGrant | None:
        """Grant Case birth only to a Manager executing one trusted owner turn."""
        actor: str = str(row["actor_identity"] or "")
        if (
            row["case_role"] != "manager"
            or row["session_status"] in ("closed", "cancelled")
            or not row["turn_queue_enrolled"]
            or row["status"] not in ("claimed", "running")
            or row["turn_source"] not in ("human", "operator")
            or not (actor.startswith("operator:web:") or actor.startswith("telegram:"))
            or not str(row["prompt"] or "").strip()
        ):
            return None
        active_turns = conn.execute(
            "SELECT id FROM mesh_tasks WHERE session_id=? AND queue_protocol=1 "
            "AND status IN ('claimed','running') ORDER BY queue_sequence DESC LIMIT 2",
            (session_id,),
        ).fetchall()
        if len(active_turns) != 1 or str(active_turns[0]["id"]) != task_id:
            return None
        active_case = conn.execute(
            "SELECT 1 FROM flow_links l JOIN flow_runs f ON f.flow_run_id=l.flow_run_id "
            "WHERE l.entity_type='session' AND l.entity_id=? AND l.role='manager' "
            "AND (f.status IS NULL OR f.status NOT IN ('closed','cancelled')) LIMIT 1",
            (session_id,),
        ).fetchone()
        if active_case is not None:
            return None
        if presented_capability_id:
            prior = conn.execute(
                "SELECT capability_id, source_task_id, actor_identity FROM case_birth_authorities "
                "WHERE capability_id=? AND session_id=? AND revoked_at IS NULL",
                (presented_capability_id, session_id),
            ).fetchone()
            if (
                prior is not None
                and prior["source_task_id"] == task_id
                and prior["actor_identity"] == actor
            ):
                expires_at = (datetime.now(UTC) + timedelta(seconds=900)).isoformat()
                conn.execute(
                    "UPDATE case_birth_authorities SET expires_at=? WHERE capability_id=?",
                    (expires_at, presented_capability_id),
                )
                return CaseCapabilityGrant(capability_id=presented_capability_id, birth=True)
        conn.execute(
            "UPDATE case_birth_authorities SET revoked_at=? WHERE session_id=? AND revoked_at IS NULL",
            (now, session_id),
        )
        conn.execute(
            "DELETE FROM case_birth_authorities WHERE capability_id IN ("
            "SELECT capability_id FROM case_birth_authorities WHERE expires_at<=? "
            "ORDER BY expires_at LIMIT 256)",
            (now,),
        )
        token: str = secrets.token_urlsafe(32)
        capability_id: str = uuid.uuid4().hex
        expires_at = (datetime.now(UTC) + timedelta(seconds=900)).isoformat()
        conn.execute(
            "INSERT INTO case_birth_authorities (capability_id, token_hash, session_id, source_task_id, "
            "actor_identity, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                capability_id,
                hashlib.sha256(token.encode("utf-8")).hexdigest(),
                session_id,
                task_id,
                actor,
                expires_at,
                now,
            ),
        )
        return CaseCapabilityGrant(capability_id=capability_id, token=token, birth=True)

    def get_case_submission(self, case_id: str, submission_id: str) -> dict[str, Any] | None:
        """Return a bounded claim/reference packet without resolving artifact bytes."""
        row = (
            self._conn()
            .execute(
                "SELECT s.submission_id, s.case_id, s.obligation_id, s.revision, s.assignment_id, "
                "s.task_id, s.submitter_id, s.claims_json, s.evidence_refs_json, f.active_revision, "
                "o.current_submission_id, o.requirement, o.required, o.state "
                "FROM case_submissions s JOIN flow_runs f ON f.flow_run_id=s.case_id "
                "JOIN case_obligations o ON o.case_id=s.case_id AND o.obligation_id=s.obligation_id "
                "WHERE s.case_id=? AND s.submission_id=?",
                (case_id, submission_id),
            )
            .fetchone()
        )
        if row is None:
            return None
        return {
            "submission_id": str(row["submission_id"]),
            "case_id": str(row["case_id"]),
            "obligation_id": str(row["obligation_id"]),
            "requirement": str(row["requirement"]),
            "required": bool(row["required"]),
            "state": str(row["state"]),
            "revision": int(row["revision"]),
            "active_revision": int(row["active_revision"] or 0),
            "current": row["current_submission_id"] == row["submission_id"],
            "assignment_id": row["assignment_id"],
            "task_id": row["task_id"],
            "submitter_id": str(row["submitter_id"]),
            "claims": json.loads(str(row["claims_json"])),
            "evidence_refs": json.loads(str(row["evidence_refs_json"])),
        }

    def record_case_evidence_read(
        self,
        *,
        case_id: str,
        submission_id: str,
        revision: int,
        session_id: str,
        ref_id: str,
    ) -> str:
        """Append a reviewer read receipt for the current bytes of one submitted source."""
        source, read_id = self.read_case_submission_evidence(
            case_id=case_id,
            submission_id=submission_id,
            revision=revision,
            session_id=session_id,
            ref_id=ref_id,
        )
        return read_id

    def read_case_submission_evidence(
        self,
        *,
        case_id: str,
        submission_id: str,
        revision: int,
        session_id: str,
        ref_id: str,
    ) -> tuple[CaseEvidenceReference, str]:
        """Resolve bytes and commit their reviewer receipt in one bounded transaction."""
        now: str = _now()
        read_id: str = uuid.uuid4().hex
        with self._managed_write("read_case_submission_evidence") as conn:
            submission = conn.execute(
                "SELECT s.evidence_refs_json, s.revision, f.active_revision, s.submitter_id, "
                "o.current_submission_id "
                "FROM case_submissions s JOIN flow_runs f ON f.flow_run_id=s.case_id "
                "JOIN case_obligations o ON o.case_id=s.case_id AND o.obligation_id=s.obligation_id "
                "WHERE s.case_id=? AND s.submission_id=?",
                (case_id, submission_id),
            ).fetchone()
            if submission is None or int(submission["revision"]) != revision:
                raise ValueError("submission not found at requested revision")
            if (
                int(submission["active_revision"] or 0) != revision
                or submission["current_submission_id"] != submission_id
            ):
                raise ValueError("submission is stale")
            if str(submission["submitter_id"]) == str(session_id):
                raise ScopeForbiddenError(
                    "submission author cannot produce independent review evidence"
                )
            refs: list[str] = json.loads(str(submission["evidence_refs_json"]))
            if ref_id not in refs:
                raise ScopeForbiddenError("evidence reference is not part of this submission")
            prior_reader = conn.execute(
                "SELECT 1 FROM case_evidence_reads WHERE case_id=? AND submission_id=? "
                "AND revision=? AND session_id=? LIMIT 1",
                (case_id, submission_id, revision, session_id),
            ).fetchone()
            reader_count = conn.execute(
                "SELECT COUNT(DISTINCT session_id) FROM case_evidence_reads "
                "WHERE case_id=? AND submission_id=? AND revision=?",
                (case_id, submission_id, revision),
            ).fetchone()[0]
            if prior_reader is None and int(reader_count) >= _PROTECTED_CASE_MAX_EVIDENCE_READERS:
                raise ValueError("protected evidence reader limit reached for this submission")
            source: CaseEvidenceReference = self._resolve_case_evidence_refs_snapshot(
                case_id, [ref_id]
            )[0]
            conn.execute(
                "INSERT OR IGNORE INTO case_evidence_reads "
                "(read_id, case_id, submission_id, revision, session_id, ref_id, digest, read_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (read_id, case_id, submission_id, revision, session_id, ref_id, source.digest, now),
            )
            row = conn.execute(
                "SELECT read_id FROM case_evidence_reads WHERE case_id=? AND submission_id=? "
                "AND revision=? AND session_id=? AND ref_id=? AND digest=?",
                (case_id, submission_id, revision, session_id, ref_id, source.digest),
            ).fetchone()
            return source, str(row["read_id"])

    def record_case_review_receipt(
        self,
        *,
        case_id: str,
        receipt_id: str,
        submission_id: str,
        revision: int,
        reviewer_id: str,
        verdict: str,
        inspected_digests: dict[str, str],
        challenge: dict[str, Any] | None = None,
    ) -> str:
        """Record one immutable independent review bound to every current source digest."""
        allowed_verdicts: set[str] = {
            "accept",
            "accept_with_qualifications",
            "rework_requested",
            "reject",
            "waived",
        }
        if verdict not in allowed_verdicts:
            raise ValueError("invalid protected review verdict")
        if not case_id or not receipt_id or not submission_id or not reviewer_id:
            raise ValueError("protected review identity is required")
        challenge_json: str = json.dumps(challenge or {}, ensure_ascii=False, separators=(",", ":"))
        now: str = _now()
        with self._managed_write("record_case_review_receipt") as conn:
            submission = conn.execute(
                "SELECT s.obligation_id, s.revision, s.submitter_id, s.assignment_id, s.evidence_refs_json, "
                "f.active_revision, o.current_submission_id, o.required FROM case_submissions s "
                "JOIN flow_runs f ON f.flow_run_id=s.case_id JOIN case_obligations o "
                "ON o.case_id=s.case_id AND o.obligation_id=s.obligation_id "
                "WHERE s.case_id=? AND s.submission_id=?",
                (case_id, submission_id),
            ).fetchone()
            if submission is None or int(submission["revision"]) != revision:
                raise ValueError("submission not found at requested revision")
            if int(submission["active_revision"] or 0) != revision:
                raise ValueError("review targets a stale contract revision")
            if not submission["required"] or submission["current_submission_id"] != submission_id:
                raise ValueError("review targets a non-current obligation submission")
            if str(submission["submitter_id"]) == str(reviewer_id):
                raise ValueError("submission author cannot review their own work")
            refs: list[str] = json.loads(str(submission["evidence_refs_json"]))
            if set(inspected_digests) != set(refs):
                raise ValueError("review must inspect every submitted evidence reference")
            sources: list[CaseEvidenceReference] = self._resolve_case_evidence_refs_snapshot(
                case_id, refs
            )
            current_digests: dict[str, str] = {
                source.reference_id: source.digest for source in sources
            }
            if inspected_digests != current_digests:
                raise ValueError("review evidence changed since inspection")
            read_rows = conn.execute(
                "SELECT ref_id, digest FROM case_evidence_reads WHERE case_id=? AND submission_id=? "
                "AND revision=? AND session_id=?",
                (case_id, submission_id, revision, reviewer_id),
            ).fetchall()
            read_digests: dict[str, str] = {
                str(row["ref_id"]): str(row["digest"]) for row in read_rows
            }
            if any(read_digests.get(ref) != digest for ref, digest in current_digests.items()):
                raise ScopeForbiddenError(
                    "reviewer must read every current evidence reference first"
                )
            inspected_json: str = json.dumps(
                inspected_digests, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
            if len(inspected_json.encode("utf-8")) + len(challenge_json.encode("utf-8")) > 65536:
                raise ValueError("review receipt exceeds 64 KiB")
            prior_receipt = conn.execute(
                "SELECT case_id, submission_id, revision, reviewer_id, verdict, "
                "inspected_digests_json, challenge_json FROM case_review_receipts WHERE receipt_id=?",
                (receipt_id,),
            ).fetchone()
            if prior_receipt is not None:
                if (
                    prior_receipt["case_id"] != case_id
                    or prior_receipt["submission_id"] != submission_id
                    or int(prior_receipt["revision"]) != revision
                    or prior_receipt["reviewer_id"] != reviewer_id
                    or prior_receipt["verdict"] != verdict
                    or prior_receipt["inspected_digests_json"] != inspected_json
                    or prior_receipt["challenge_json"] != challenge_json
                ):
                    raise OwnershipConflictError("review retry changed its request body")
                return receipt_id
            conn.execute(
                "INSERT INTO case_review_receipts (receipt_id, case_id, submission_id, revision, "
                "reviewer_id, verdict, inspected_digests_json, challenge_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt_id,
                    case_id,
                    submission_id,
                    revision,
                    reviewer_id,
                    verdict,
                    inspected_json,
                    challenge_json,
                    now,
                ),
            )
            next_state: str = (
                "accepted"
                if verdict in {"accept", "accept_with_qualifications"}
                else "rework_requested"
            )
            conn.execute(
                "UPDATE case_obligations SET state=?, current_receipt_id=? "
                "WHERE case_id=? AND obligation_id=? AND current_submission_id=? AND current_revision=?",
                (
                    next_state,
                    receipt_id,
                    case_id,
                    submission["obligation_id"],
                    submission_id,
                    revision,
                ),
            )
            if next_state == "rework_requested" and submission["assignment_id"]:
                conn.execute(
                    "UPDATE case_capabilities SET revoked_at=? WHERE case_id=? AND role='worker' "
                    "AND assignment_id=? AND revoked_at IS NULL",
                    (now, case_id, submission["assignment_id"]),
                )
            conn.execute(
                "INSERT INTO flow_events (flow_run_id, event_type, actor, entity_type, entity_id, "
                "payload_json, created_at) VALUES (?, ?, ?, 'submission', ?, ?, ?)",
                (
                    case_id,
                    "case.reviewed",
                    reviewer_id,
                    submission_id,
                    json.dumps(
                        {
                            "receipt_id": receipt_id,
                            "verdict": verdict,
                            "revision": revision,
                            "evidence_digests": current_digests,
                        },
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )
            return receipt_id

    def _case_acceptance_snapshot(
        self,
        conn: sqlite3.Connection,
        case_id: str,
        revision: int,
    ) -> tuple[str, list[dict[str, Any]], set[str]]:
        """Return the canonical digest and refs for a ready, current Case outcome."""
        case = conn.execute(
            "SELECT i.owner_digest, f.objective_lock, f.active_revision, r.interpretation, r.criteria_json "
            "FROM flow_runs f JOIN case_intakes i ON i.case_id=f.flow_run_id "
            "JOIN case_contract_revisions r ON r.case_id=f.flow_run_id AND r.revision=? "
            "WHERE f.flow_run_id=? AND f.protected_case=1",
            (revision, case_id),
        ).fetchone()
        if case is None or int(case["active_revision"] or 0) != revision:
            raise CaseCloseBlocked("protected Case revision is missing or stale")
        rows = conn.execute(
            "SELECT o.obligation_id, o.requirement, o.state, o.required, o.current_submission_id, "
            "o.current_receipt_id, s.submitter_id, s.revision AS submission_revision, "
            "s.claims_json, s.evidence_refs_json, r.reviewer_id, r.verdict, "
            "r.revision AS receipt_revision, r.inspected_digests_json "
            "FROM case_obligations o LEFT JOIN case_submissions s "
            "ON s.submission_id=o.current_submission_id AND s.case_id=o.case_id "
            "LEFT JOIN case_review_receipts r ON r.receipt_id=o.current_receipt_id AND r.case_id=o.case_id "
            "WHERE o.case_id=? AND o.current_revision=? AND o.required=1 ORDER BY o.obligation_id",
            (case_id, revision),
        ).fetchall()
        if not rows:
            raise CaseCloseBlocked("protected Case has no current required obligations")
        obligations: list[dict[str, Any]] = []
        all_refs: set[str] = set()
        authors: set[str] = set()
        for row in rows:
            if (
                row["state"] != "accepted"
                or not row["current_submission_id"]
                or not row["current_receipt_id"]
                or row["submission_revision"] != revision
                or row["receipt_revision"] != revision
                or row["verdict"] not in ("accept", "accept_with_qualifications")
                or row["reviewer_id"] == row["submitter_id"]
            ):
                raise CaseCloseBlocked(
                    f"obligation {row['obligation_id']} lacks a current independent acceptance"
                )
            refs: list[str] = json.loads(str(row["evidence_refs_json"]))
            sources: list[CaseEvidenceReference] = self._resolve_case_evidence_refs_snapshot(
                case_id, refs
            )
            current_digests: dict[str, str] = {
                source.reference_id: source.digest for source in sources
            }
            try:
                receipt_digests: dict[str, str] = json.loads(str(row["inspected_digests_json"]))
            except (TypeError, ValueError):
                receipt_digests = {}
            if receipt_digests != current_digests:
                raise CaseCloseBlocked(
                    f"obligation {row['obligation_id']} evidence changed after review"
                )
            read_rows = conn.execute(
                "SELECT ref_id, digest FROM case_evidence_reads WHERE case_id=? AND submission_id=? "
                "AND revision=? AND session_id=?",
                (case_id, row["current_submission_id"], revision, row["reviewer_id"]),
            ).fetchall()
            read_digests: dict[str, str] = {
                str(item["ref_id"]): str(item["digest"]) for item in read_rows
            }
            if any(read_digests.get(ref) != digest for ref, digest in current_digests.items()):
                raise CaseCloseBlocked(
                    f"obligation {row['obligation_id']} reviewer did not inspect current evidence"
                )
            authors.add(str(row["submitter_id"]))
            all_refs.update(refs)
            obligations.append(
                {
                    "obligation_id": str(row["obligation_id"]),
                    "requirement": str(row["requirement"]),
                    "submission_id": str(row["current_submission_id"]),
                    "submission_author": str(row["submitter_id"]),
                    "claims": json.loads(str(row["claims_json"])),
                    "review_receipt_id": str(row["current_receipt_id"]),
                    "evidence_digests": current_digests,
                }
            )
        payload: dict[str, Any] = {
            "case_id": case_id,
            "revision": revision,
            "owner_digest": str(case["owner_digest"]),
            "owner_objective": str(case["objective_lock"] or ""),
            "interpretation": str(case["interpretation"]),
            "criteria": json.loads(str(case["criteria_json"])),
            "obligations": obligations,
        }
        digest: str = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            ),
        ).hexdigest()
        return digest, obligations, authors

    def record_case_closure_receipt(
        self,
        *,
        case_id: str,
        receipt_id: str,
        revision: int,
        reviewer_id: str,
        verdict: str,
        challenge: dict[str, Any],
    ) -> str:
        """Bind independent whole-Case review to the assembled current outcome."""
        if verdict not in {
            "accept",
            "accept_with_qualifications",
            "rework_requested",
            "insufficient",
        }:
            raise ValueError("invalid Case closure verdict")
        required_challenge_fields: set[str] = {
            "expected_outcome",
            "strongest_mismatch",
            "check_ref",
            "check_operation",
            "check_result",
        }
        if not required_challenge_fields <= set(challenge):
            raise ValueError("Case closure review requires an explicit discriminating check")
        if any(not str(challenge.get(field) or "").strip() for field in required_challenge_fields):
            raise ValueError("Case closure review challenge fields must be nonempty")
        challenge_json: str = json.dumps(
            challenge, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        if len(challenge_json.encode("utf-8")) > 65536:
            raise ValueError("Case closure review exceeds 64 KiB")
        now: str = _now()
        with self._managed_write("record_case_closure_receipt") as conn:
            case = conn.execute(
                "SELECT i.actor_identity, f.active_revision, f.status, "
                "(SELECT entity_id FROM flow_links WHERE flow_run_id=f.flow_run_id "
                "AND entity_type='session' AND role='manager' ORDER BY id LIMIT 1) AS manager_session "
                "FROM flow_runs f JOIN case_intakes i ON i.case_id=f.flow_run_id "
                "WHERE f.flow_run_id=? AND f.protected_case=1",
                (case_id,),
            ).fetchone()
            if case is None or int(case["active_revision"] or 0) != revision:
                raise ValueError("Case closure review targets an unknown or stale revision")
            if case["status"] in self._CLOSED_STATUSES:
                raise ValueError("terminal Case cannot be reviewed")
            if reviewer_id in {str(case["actor_identity"]), str(case["manager_session"])}:
                raise ScopeForbiddenError(
                    "Case owner or Manager cannot independently review closure"
                )
            acceptance_digest, obligations, authors = self._case_acceptance_snapshot(
                conn, case_id, revision
            )
            if reviewer_id in authors:
                raise ScopeForbiddenError(
                    "submission author cannot independently review Case closure"
                )
            check_ref: str = str(challenge["check_ref"])
            if not any(check_ref in obligation["evidence_digests"] for obligation in obligations):
                raise ValueError(
                    "discriminating check must reference inspected current Case evidence"
                )
            read_rows = conn.execute(
                "SELECT submission_id, ref_id, digest FROM case_evidence_reads "
                "WHERE case_id=? AND revision=? AND session_id=?",
                (case_id, revision, reviewer_id),
            ).fetchall()
            read_digests: dict[tuple[str, str], str] = {
                (str(item["submission_id"]), str(item["ref_id"])): str(item["digest"])
                for item in read_rows
            }
            for obligation in obligations:
                for ref_id, digest in obligation["evidence_digests"].items():
                    if read_digests.get((obligation["submission_id"], ref_id)) != digest:
                        raise ScopeForbiddenError(
                            "closure reviewer must read every current evidence reference"
                        )
            prior_receipt = conn.execute(
                "SELECT reviewer_id, verdict, acceptance_digest, challenge_json "
                "FROM case_closure_receipts WHERE receipt_id=?",
                (receipt_id,),
            ).fetchone()
            if prior_receipt is not None:
                if (
                    prior_receipt["reviewer_id"] != reviewer_id
                    or prior_receipt["verdict"] != verdict
                    or prior_receipt["acceptance_digest"] != acceptance_digest
                    or prior_receipt["challenge_json"] != challenge_json
                ):
                    raise OwnershipConflictError("closure review retry changed its request body")
                return receipt_id
            closure_review_count = conn.execute(
                "SELECT COUNT(*) FROM case_closure_receipts WHERE case_id=? AND revision=?",
                (case_id, revision),
            ).fetchone()[0]
            if int(closure_review_count) >= _PROTECTED_CASE_MAX_CLOSURE_REVIEWS:
                raise ValueError("protected Case closure review limit reached for this revision")
            conn.execute(
                "INSERT INTO case_closure_receipts (receipt_id, case_id, revision, reviewer_id, verdict, "
                "acceptance_digest, challenge_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    receipt_id,
                    case_id,
                    revision,
                    reviewer_id,
                    verdict,
                    acceptance_digest,
                    challenge_json,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO flow_events (flow_run_id, event_type, actor, entity_type, entity_id, "
                "payload_json, created_at) VALUES (?, 'case.closure_reviewed', ?, 'closure_receipt', ?, ?, ?)",
                (
                    case_id,
                    reviewer_id,
                    receipt_id,
                    json.dumps(
                        {
                            "verdict": verdict,
                            "revision": revision,
                            "acceptance_digest": acceptance_digest,
                        },
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )
            return receipt_id

    def issue_case_capability(
        self,
        *,
        case_id: str | None,
        session_id: str | None,
        role: str,
        actions: list[str],
        principal_id: str | None = None,
        assignment_id: str | None = None,
        submission_id: str | None = None,
        revision: int | None = None,
        ttl_sec: int = 300,
    ) -> str:
        """Mint a short-lived, hashed controller capability for one canonical principal."""
        allowed_roles: set[str] = {"operator", "manager", "worker", "reviewer"}
        allowed_actions: set[str] = {
            "open",
            "read",
            "read_evidence",
            "submit",
            "review",
            "review_closure",
            "record_review",
            "revise",
            "close",
            "cancel",
            "dispatch",
            "wait",
            "watch",
            "resume_assignment",
            "publish_artifact",
            "plan",
        }
        action_set: list[str] = sorted(set(actions))
        if role not in allowed_roles or not action_set or not set(action_set) <= allowed_actions:
            raise ValueError("invalid protected capability role or actions")
        if not case_id or len(case_id) > 256:
            raise ValueError("case-scoped capability requires a Case id")
        if ttl_sec < 1 or ttl_sec > 3600:
            raise ValueError("capability TTL must be 1 to 3600 seconds")
        principal: str = str(principal_id or session_id or "").strip()
        if not principal or len(principal) > 256:
            raise ValueError("capability principal is required")
        if role in {"worker", "reviewer", "manager"} and not session_id:
            raise ValueError("session-scoped capability requires a session")
        if role == "worker" and set(action_set) != {"submit"}:
            raise ValueError("worker capability may only submit its assigned result")
        if role == "operator" and not set(action_set) <= {"read", "revise", "cancel"}:
            raise ValueError("operator capability action is outside the operator scope")
        if role == "worker":
            if not assignment_id or not {"submit"} <= set(action_set):
                raise ValueError("worker capability must bind a submission assignment")
            membership = (
                self._conn()
                .execute(
                    "SELECT 1 FROM delegated_assignments WHERE assignment_id=? AND case_id=? "
                    "AND worker_session_id=?",
                    (assignment_id, case_id, session_id),
                )
                .fetchone()
            )
            if membership is None:
                raise ScopeForbiddenError("worker session is not assigned to this Case")
        elif role == "manager":
            if not set(action_set) <= {
                "read",
                "record_review",
                "revise",
                "close",
                "dispatch",
                "wait",
                "watch",
                "resume_assignment",
                "publish_artifact",
                "plan",
            }:
                raise ValueError("Manager capability action is outside the Manager scope")
            membership = (
                self._conn()
                .execute(
                    "SELECT 1 FROM flow_links WHERE flow_run_id=? AND entity_type='session' "
                    "AND entity_id=? AND role='manager' LIMIT 1",
                    (case_id, session_id),
                )
                .fetchone()
            )
            if membership is None:
                raise ScopeForbiddenError("manager session is not linked to this Case")
        elif role == "reviewer":
            if revision is None:
                raise ValueError("reviewer capability must bind a contract revision")
            membership = (
                self._conn()
                .execute(
                    "SELECT 1 FROM flow_links WHERE flow_run_id=? AND entity_type='session' "
                    "AND entity_id=? AND role='reviewer' LIMIT 1",
                    (case_id, session_id),
                )
                .fetchone()
            )
            if membership is None:
                raise ScopeForbiddenError("reviewer session is not linked to this Case")
            if "review_closure" in action_set:
                if (
                    not {"read", "read_evidence", "review_closure"} <= set(action_set)
                    or submission_id is not None
                ):
                    raise ValueError(
                        "Case reviewer capability must bind closure and evidence-read actions"
                    )
            else:
                if not submission_id or not {"read_evidence", "review"} <= set(action_set):
                    raise ValueError("submission reviewer capability must bind a submission")
                author = (
                    self._conn()
                    .execute(
                        "SELECT submitter_id, revision FROM case_submissions WHERE case_id=? AND submission_id=?",
                        (case_id, submission_id),
                    )
                    .fetchone()
                )
                if (
                    author is None
                    or int(author["revision"]) != revision
                    or author["submitter_id"] == session_id
                ):
                    raise ScopeForbiddenError(
                        "reviewer must be independent from the current submission author"
                    )
        token: str = secrets.token_urlsafe(32)
        capability_id: str = uuid.uuid4().hex
        expires_at: str = (datetime.now(UTC) + timedelta(seconds=ttl_sec)).isoformat()
        now: str = _now()
        with self._managed_write("issue_case_capability") as conn:
            _prune_case_capabilities(conn, now)
            conn.execute(
                "INSERT INTO case_capabilities (capability_id, token_hash, case_id, session_id, "
                "principal_id, role, actions_json, assignment_id, submission_id, revision, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    capability_id,
                    hashlib.sha256(token.encode("utf-8")).hexdigest(),
                    case_id,
                    session_id,
                    principal,
                    role,
                    json.dumps(action_set, separators=(",", ":")),
                    assignment_id,
                    submission_id,
                    revision,
                    expires_at,
                    now,
                ),
            )
        return token

    def validate_case_capability(
        self,
        token: str,
        *,
        case_id: str,
        session_id: str | None,
        action: str,
        assignment_id: str | None = None,
        submission_id: str | None = None,
        revision: int | None = None,
        role: str | None = None,
    ) -> CaseCapabilityRecord:
        """Validate token, expiry, principal and every supplied capability scope."""
        if not token or len(token) > 256:
            raise ScopeForbiddenError("invalid protected capability")
        token_hash: str = hashlib.sha256(token.encode("utf-8")).hexdigest()
        row = (
            self._conn()
            .execute(
                "SELECT capability_id, case_id, session_id, principal_id, role, actions_json, assignment_id, "
                "submission_id, revision, expires_at, revoked_at FROM case_capabilities WHERE token_hash=?",
                (token_hash,),
            )
            .fetchone()
        )
        if row is None or row["revoked_at"] is not None or str(row["expires_at"]) <= _now():
            raise ScopeForbiddenError("protected capability is invalid or expired")
        actions: list[str] = json.loads(str(row["actions_json"]))
        checks: list[bool] = [
            row["case_id"] == case_id,
            row["session_id"] == session_id,
            action in actions,
            assignment_id is None or row["assignment_id"] == assignment_id,
            submission_id is None or row["submission_id"] == submission_id,
            revision is None or row["revision"] == revision,
            role is None or row["role"] == role,
        ]
        if not all(checks):
            raise ScopeForbiddenError("protected capability scope does not match request")
        case = (
            self._conn()
            .execute(
                "SELECT protected_case, active_revision, status FROM flow_runs WHERE flow_run_id=?",
                (case_id,),
            )
            .fetchone()
        )
        if (
            case is None
            or not case["protected_case"]
            or case["status"] in self._CLOSED_STATUSES
            or (
                row["revision"] is not None
                and int(row["revision"]) != int(case["active_revision"] or 0)
            )
        ):
            raise ScopeForbiddenError("protected capability is stale for the current Case state")
        if role == "manager" and _case_latest_manager(self._conn(), case_id) != session_id:
            raise ScopeForbiddenError(
                "protected capability no longer belongs to the current Manager"
            )
        if role == "worker":
            membership = (
                self._conn()
                .execute(
                    "SELECT 1 FROM delegated_assignments WHERE assignment_id=? AND case_id=? "
                    "AND worker_session_id=?",
                    (row["assignment_id"], case_id, session_id),
                )
                .fetchone()
            )
            if membership is None:
                raise ScopeForbiddenError(
                    "protected capability assignment membership is no longer active"
                )
        return CaseCapabilityRecord(
            capability_id=str(row["capability_id"]),
            case_id=row["case_id"],
            session_id=row["session_id"],
            principal_id=str(row["principal_id"]),
            role=str(row["role"]),
            actions=actions,
            assignment_id=row["assignment_id"],
            submission_id=row["submission_id"],
            revision=row["revision"],
            expires_at=str(row["expires_at"]),
        )

    def validate_case_birth_capability(
        self,
        token: str,
        *,
        session_id: str,
    ) -> CaseCapabilityRecord:
        """Validate the one-turn authority to open a Case on this Manager session."""
        if not token or len(token) > 256 or not session_id:
            raise ScopeForbiddenError("invalid Case birth capability")
        token_hash: str = hashlib.sha256(token.encode("utf-8")).hexdigest()
        row = (
            self._conn()
            .execute(
                "SELECT b.capability_id, b.session_id, b.source_task_id, b.actor_identity, b.case_id, "
                "b.expires_at, b.revoked_at, t.status AS task_status, t.turn_source, "
                "t.actor_identity AS task_actor, t.prompt, s.case_role, s.status AS session_status "
                "FROM case_birth_authorities b JOIN mesh_tasks t ON t.id=b.source_task_id "
                "JOIN sessions s ON s.session_id=b.session_id WHERE b.token_hash=?",
                (token_hash,),
            )
            .fetchone()
        )
        if (
            row is None
            or row["session_id"] != session_id
            or row["revoked_at"] is not None
            or str(row["expires_at"]) <= _now()
            or row["task_status"] not in ("claimed", "running")
            or row["turn_source"] not in ("human", "operator")
            or row["task_actor"] != row["actor_identity"]
            or not str(row["prompt"] or "").strip()
            or row["case_role"] != "manager"
            or row["session_status"] in ("closed", "cancelled")
            or not (
                str(row["actor_identity"]).startswith("operator:web:")
                or str(row["actor_identity"]).startswith("telegram:")
            )
        ):
            raise ScopeForbiddenError("Case birth authority is invalid for this Manager turn")
        active_turns = (
            self._conn()
            .execute(
                "SELECT id FROM mesh_tasks WHERE session_id=? AND queue_protocol=1 "
                "AND status IN ('claimed','running') ORDER BY queue_sequence DESC LIMIT 2",
                (session_id,),
            )
            .fetchall()
        )
        if len(active_turns) != 1 or str(active_turns[0]["id"]) != str(row["source_task_id"]):
            raise ScopeForbiddenError("Case birth authority is not the active owner turn")
        if row["case_id"] is None:
            active_case = (
                self._conn()
                .execute(
                    "SELECT 1 FROM flow_links l JOIN flow_runs f ON f.flow_run_id=l.flow_run_id "
                    "WHERE l.entity_type='session' AND l.entity_id=? AND l.role='manager' "
                    "AND (f.status IS NULL OR f.status NOT IN ('closed','cancelled')) LIMIT 1",
                    (session_id,),
                )
                .fetchone()
            )
            if active_case is not None:
                raise ScopeForbiddenError("Manager already owns an open Case")
        else:
            case = (
                self._conn()
                .execute(
                    "SELECT 1 FROM case_intakes i JOIN flow_runs f ON f.flow_run_id=i.case_id "
                    "WHERE i.case_id=? AND i.source_task_id=? AND f.protected_case=1 "
                    "AND f.status IS NULL",
                    (row["case_id"], row["source_task_id"]),
                )
                .fetchone()
            )
            if case is None:
                raise ScopeForbiddenError("Case birth replay no longer matches an open Case")
        return CaseCapabilityRecord(
            capability_id=str(row["capability_id"]),
            case_id=None,
            session_id=str(row["session_id"]),
            principal_id=f"manager:{session_id}",
            role="manager",
            actions=["open"],
            assignment_id=None,
            submission_id=None,
            revision=None,
            expires_at=str(row["expires_at"]),
        )

    def revise_case_contract(
        self,
        case_id: str,
        *,
        expected_revision: int,
        interpretation: str,
        obligations: list[CaseObligationInput | dict[str, Any]],
        actor_identity: str,
        authorization_ref: str,
        completion_criteria: list[str] | None = None,
        owner_turn_session_id: str | None = None,
        owner_capability_id: str | None = None,
    ) -> int:
        """Create and activate one immutable contract revision with a DB CAS."""
        actor: str = str(actor_identity or "").strip()
        authorization: str = str(authorization_ref or "").strip()
        interpretation_text: str = str(interpretation or "")
        if not actor or len(actor) > 256 or not authorization or len(authorization) > 256:
            raise ValueError("contract revision requires an authorized principal reference")
        if not interpretation_text.strip() or len(interpretation_text.encode("utf-8")) > 65536:
            raise ValueError("interpretation must be nonempty and at most 64 KiB")
        parsed_obligations: list[CaseObligationInput] = [
            item
            if isinstance(item, CaseObligationInput)
            else CaseObligationInput.model_validate(item)
            for item in obligations
        ]
        if not parsed_obligations or len(parsed_obligations) > 32:
            raise ValueError("protected Case requires 1 to 32 obligations")
        ids: list[str] = [item.obligation_id for item in parsed_obligations]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate Case obligation id")
        criteria: list[str] = [str(x) for x in (completion_criteria or [])]
        criteria_json: str = json.dumps(criteria, ensure_ascii=False)
        if len(criteria) > 32 or len(criteria_json.encode("utf-8")) > 65536:
            raise ValueError("contract criteria exceed the configured bounds")
        obligations_json: str = json.dumps(
            [item.model_dump() for item in parsed_obligations],
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        new_revision: int = expected_revision + 1
        now: str = _now()
        with self._managed_write("revise_case_contract") as conn:
            if owner_turn_session_id is not None:
                owner = conn.execute(
                    "SELECT i.actor_identity, f.status AS case_status, s.current_case_id, s.case_role, "
                    "s.status AS session_status, s.turn_queue_enrolled "
                    "FROM case_intakes i JOIN flow_runs f ON f.flow_run_id=i.case_id "
                    "JOIN sessions s ON s.session_id=? AND s.current_case_id=i.case_id "
                    "WHERE i.case_id=?",
                    (owner_turn_session_id, case_id),
                ).fetchone()
                active_turns = conn.execute(
                    "SELECT id, actor_identity, turn_source, prompt FROM mesh_tasks "
                    "WHERE session_id=? AND queue_protocol=1 AND status IN ('claimed','running') "
                    "ORDER BY queue_sequence DESC LIMIT 2",
                    (owner_turn_session_id,),
                ).fetchall()
                owner_actor: str = str(owner["actor_identity"] or "") if owner is not None else ""
                if (
                    owner is None
                    or owner["case_role"] != "manager"
                    or owner["session_status"] in ("closed", "cancelled")
                    or not owner["turn_queue_enrolled"]
                    or owner["case_status"] in self._CLOSED_STATUSES
                    or _case_latest_manager(conn, case_id) != owner_turn_session_id
                    or len(active_turns) != 1
                    or active_turns[0]["turn_source"] not in ("human", "operator")
                    or active_turns[0]["actor_identity"] != owner_actor
                    or not str(active_turns[0]["prompt"] or "").strip()
                    or not (
                        owner_actor.startswith("operator:web:")
                        or owner_actor.startswith("telegram:")
                    )
                ):
                    raise ScopeForbiddenError(
                        "contract revision requires the original owner’s active Manager turn",
                    )
                actor = owner_actor
                authorization = (
                    "owner-turn:"
                    + hashlib.sha256(
                        f"{active_turns[0]['id']}\0{authorization}".encode(),
                    ).hexdigest()
                )
            current = conn.execute(
                "SELECT protected_case, active_revision, status, i.owner_input "
                "FROM flow_runs f LEFT JOIN case_intakes i ON i.case_id=f.flow_run_id "
                "WHERE f.flow_run_id=?",
                (case_id,),
            ).fetchone()
            if current is None or not current["protected_case"]:
                raise ValueError("protected Case not found")
            if owner_turn_session_id is not None:
                manager_capability = conn.execute(
                    "SELECT session_id, role, actions_json, revision, expires_at, revoked_at "
                    "FROM case_capabilities WHERE capability_id=? AND case_id=?",
                    (owner_capability_id or "", case_id),
                ).fetchone()
                if (
                    manager_capability is None
                    or manager_capability["session_id"] != owner_turn_session_id
                    or manager_capability["role"] != "manager"
                    or manager_capability["revoked_at"] is not None
                    or str(manager_capability["expires_at"]) <= now
                    or "revise" not in json.loads(str(manager_capability["actions_json"]))
                    or int(manager_capability["revision"] or 0)
                    != int(current["active_revision"] or 0)
                ):
                    raise ScopeForbiddenError(
                        "Manager revision capability is stale or out of scope"
                    )
            if int(current["active_revision"] or 0) != expected_revision:
                replay = conn.execute(
                    "SELECT interpretation, criteria_json, obligations_json, creator_identity, "
                    "authorization_ref, base_revision FROM case_contract_revisions "
                    "WHERE case_id=? AND revision=?",
                    (case_id, new_revision),
                ).fetchone()
                if replay is not None and (
                    replay["interpretation"] == interpretation_text
                    and replay["criteria_json"] == criteria_json
                    and replay["obligations_json"] == obligations_json
                    and replay["creator_identity"] == actor
                    and replay["authorization_ref"] == authorization
                    and replay["base_revision"] == expected_revision
                ):
                    return new_revision
                raise ValueError("stale contract revision")
            if current["status"] in self._CLOSED_STATUSES:
                raise ValueError("terminal Case cannot be revised")
            pending_assignment = conn.execute(
                "SELECT a.assignment_id, a.state, t.status AS turn_status "
                "FROM delegated_assignments a LEFT JOIN mesh_tasks t ON t.id=a.active_turn_id "
                "WHERE a.case_id=? AND (a.state IN ('active','waiting','continuing','unresolved') "
                "OR t.status IN ('queued','pending','claimed','running','recovery_required')) "
                "ORDER BY a.updated_at LIMIT 1",
                (case_id,),
            ).fetchone()
            if pending_assignment is not None:
                turn_state: str = (
                    f" with a {pending_assignment['turn_status']} worker turn"
                    if pending_assignment["turn_status"]
                    in (
                        "queued",
                        "pending",
                        "claimed",
                        "running",
                        "recovery_required",
                    )
                    else ""
                )
                raise ValueError(
                    "protected Case revision is blocked while assignment "
                    f"{pending_assignment['assignment_id']} is {pending_assignment['state']}"
                    f"{turn_state}; "
                    "resolve it before revising the contract",
                )
            revision_count = conn.execute(
                "SELECT COUNT(*) FROM case_contract_revisions WHERE case_id=?",
                (case_id,),
            ).fetchone()[0]
            if int(revision_count) >= _PROTECTED_CASE_MAX_REVISIONS:
                raise ValueError("protected Case contract revision limit reached")
            contract_size: int = (
                len(str(current["owner_input"] or "").encode("utf-8"))
                + len(interpretation_text.encode("utf-8"))
                + len(criteria_json.encode("utf-8"))
                + len(obligations_json.encode("utf-8"))
            )
            if contract_size > 65536:
                raise ValueError("protected contract exceeds 64 KiB")
            conn.execute(
                "INSERT INTO case_contract_revisions (case_id, revision, interpretation, criteria_json, obligations_json, "
                "creator_identity, authorization_ref, base_revision, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    case_id,
                    new_revision,
                    interpretation_text,
                    criteria_json,
                    obligations_json,
                    actor,
                    authorization,
                    expected_revision,
                    now,
                ),
            )
            next_ids: set[str] = set(ids)
            prior_ids = {
                str(row[0])
                for row in conn.execute(
                    "SELECT obligation_id FROM case_obligations WHERE case_id=?",
                    (case_id,),
                ).fetchall()
            }
            for item in parsed_obligations:
                conn.execute(
                    "INSERT INTO case_obligations (case_id, obligation_id, current_revision, requirement, required) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(case_id, obligation_id) DO UPDATE SET "
                    "current_revision=excluded.current_revision, requirement=excluded.requirement, "
                    "required=excluded.required, state='pending', current_submission_id=NULL, current_receipt_id=NULL",
                    (
                        case_id,
                        item.obligation_id,
                        new_revision,
                        item.requirement,
                        int(item.required),
                    ),
                )
            for retired_id in prior_ids - next_ids:
                conn.execute(
                    "UPDATE case_obligations SET current_revision=?, required=0, state='waived', "
                    "requirement='Retired by authorized contract revision', current_submission_id=NULL, "
                    "current_receipt_id=NULL WHERE case_id=? AND obligation_id=?",
                    (new_revision, case_id, retired_id),
                )
            changed = conn.execute(
                "UPDATE flow_runs SET active_revision=?, completion_criteria=?, updated_at=? "
                "WHERE flow_run_id=? AND protected_case=1 AND active_revision=? "
                "AND COALESCE(status,'') NOT IN ('closed','cancelled')",
                (new_revision, criteria_json, now, case_id, expected_revision),
            ).rowcount
            if not changed:
                raise ValueError("contract revision compare-and-swap failed")
            if owner_capability_id:
                capability_changed = conn.execute(
                    "UPDATE case_capabilities SET revision=? WHERE capability_id=? AND case_id=? "
                    "AND session_id=? AND role='manager' AND revision=? AND revoked_at IS NULL",
                    (
                        new_revision,
                        owner_capability_id,
                        case_id,
                        owner_turn_session_id,
                        expected_revision,
                    ),
                ).rowcount
                if not capability_changed:
                    raise ScopeForbiddenError(
                        "Manager revision capability changed during contract update"
                    )
            conn.execute(
                "INSERT INTO flow_events (flow_run_id, event_type, actor, from_state, to_state, payload_json, created_at) "
                "VALUES (?, 'case.contract_revised', ?, ?, ?, ?, ?)",
                (
                    case_id,
                    actor,
                    str(expected_revision),
                    str(new_revision),
                    json.dumps({"authorization_ref": authorization}),
                    now,
                ),
            )
            return new_revision

    def _case_has_unresolved_approval(self, flow_run_id: str) -> bool:
        """[A37] Whether the Case has an approval linked to it still 'pending'.

        Uses the authoritative approval→case links (entity_type='approval'; written
        by the approval service) joined to the approvals row in a SINGLE indexed
        query (no per-link fanout — CLAUDE.md §8). Read-only. A failed lookup raises:
        "unknown" must never read as "nothing pending".

        ``case_resume`` approvals are deliberately excluded: they are a quota-restore
        notice, not a work-correctness gate. A Case should always be closable even
        when a resume proposal is pending — the close supersedes it.
        """
        # An approval whose expires_at has passed no longer blocks a close: an
        # ignored proposal must not wedge a Case forever (the expires_at column
        # existed but nothing enforced it). NULL expiry still blocks (a genuine
        # open-ended gate); expire_stale_approvals() flips past-due rows to
        # 'expired' so the queue is honest, not just silently ignored here.
        row = (
            self._conn()
            .execute(
                """
                SELECT 1 FROM flow_links fl
                JOIN approvals a ON a.id = fl.entity_id
                WHERE fl.flow_run_id = ? AND fl.entity_type = 'approval'
                  AND a.status = 'pending'
                  AND a.action != 'case_resume'
                  AND (a.expires_at IS NULL OR a.expires_at > ?)
                LIMIT 1
                """,
                (flow_run_id, _now()),
            )
            .fetchone()
        )
        return row is not None

    def cancel_case_pending_approvals(
        self,
        flow_run_id: str,
        *,
        resolved_by: str = "case_closed",
    ) -> int:
        """Cancel every still-pending approval linked to a Case. Returns the count.

        An explicit operator close/interrupt of a Case makes any dangling proposal
        (respawn/resume) moot — cancelling them is the honest resolution, and it is
        what unwedges a Case whose ignored proposal would otherwise block the
        criteria-gated close. Terminal transition only (pending → 'cancelled'); an
        already-resolved approval is untouched. Appends one audit event per Case, in
        the same transaction."""
        with self._write() as conn:
            return _cancel_pending_approvals(conn, flow_run_id, resolved_by, _now())

    def expire_stale_approvals(self, *, limit: int = 500) -> int:
        """Flip past-``expires_at`` pending approvals to 'expired'. Returns the count.

        Enforces the approval TTL the schema always carried but nothing swept: an
        ignored proposal auto-resolves instead of blocking forever. Bounded (SQLite
        has no UPDATE ... LIMIT), NULL-expiry rows are never touched (open-ended by
        design). Idempotent; safe to call on any cadence."""
        now = _now()
        capped = max(1, min(int(limit or 500), 1000))
        with self._write() as conn:
            ids = [
                str(r["id"])
                for r in conn.execute(
                    """
                    SELECT id FROM approvals
                    WHERE status = 'pending'
                      AND expires_at IS NOT NULL AND expires_at <= ?
                    ORDER BY expires_at ASC LIMIT ?
                    """,
                    (now, capped),
                ).fetchall()
            ]
            if not ids:
                return 0
            placeholders = ",".join("?" * len(ids))
            conn.execute(
                f"""
                UPDATE approvals
                SET status = 'expired', resolved_by = 'system_expiry', resolved_at = ?
                WHERE id IN ({placeholders}) AND status = 'pending'
                """,
                (now, *ids),
            )
        return len(ids)

    def close_case(
        self,
        flow_run_id: str,
        *,
        outcome: str = "closed",
        actor: str = "operator",
        criteria_reconciliation: list[dict[str, Any]] | None = None,
        resolve_pending_approvals: bool = False,
        force: bool = False,
        require_dead_manager: str | None = None,
    ) -> bool:
        """[A37] Authoritatively close a Case — the ONLY status→terminal write path.

        Sets ``flow_runs.status`` to a terminal value and appends the matching
        ``flow.closed`` / ``flow.status_changed`` event, but ONLY when the Case can
        honestly close. Refuses (``CaseCloseBlocked``, a structured error — never a
        crash) while:
          * an approval linked to the Case is still pending;
          * a child flow of the Case is still open;
          * the Case's ``completion_criteria`` are not each recorded met or
            explicitly waived-with-reason in ``criteria_reconciliation``.

        Idempotent: closing an already-terminal Case returns False (no-op, no
        duplicate event). ``outcome`` must be a terminal status (see
        ``_CLOSED_STATUSES``). Returns True iff this call performed the close.
        Distinct from a task ending — ``Task finished != Case completed``; a task's
        terminal outcome NEVER reaches here.

        ``require_dead_manager`` (orphan cleanup) refuses when that session is no
        longer the Case's closed or cancelled Manager.

        Every check, the approval cancellation, the terminal status, its event and
        the inbox/token retirement are one transaction: a refusal or a failure
        changes nothing. A database failure raises ``BackingStoreError``; the Case
        is then still open, or closed as asked when it is an ``OutcomeUnknownError``.
        The same call can be repeated either way."""
        if outcome not in self._CLOSED_STATUSES:
            raise ValueError(
                f"close outcome must be terminal {self._CLOSED_STATUSES}, got {outcome!r}"
            )
        try:
            row = self.get_flow_run(flow_run_id)
        except sqlite3.Error as e:
            raise _turn_backing_error("close_case", e, case_id=flow_run_id) from e
        if row is None:
            raise ValueError(f"unknown case: {flow_run_id}")
        if (row.get("status") or "") in self._CLOSED_STATUSES:
            return False  # already terminal — idempotent no-op
        if row.get("protected_case"):
            return self._close_protected_case(
                flow_run_id,
                outcome=outcome,
                actor=actor,
                resolve_pending_approvals=resolve_pending_approvals,
                force=force,
                require_dead_manager=require_dead_manager,
            )

        try:
            with self._managed_write("close_case") as conn:
                return self._close_ordinary_case(
                    conn,
                    flow_run_id,
                    outcome=outcome,
                    actor=actor,
                    criteria_reconciliation=criteria_reconciliation,
                    resolve_pending_approvals=resolve_pending_approvals,
                    force=force,
                    require_dead_manager=require_dead_manager,
                )
        except sqlite3.Error as e:
            raise _turn_backing_error("close_case", e, case_id=flow_run_id) from e

    def _close_ordinary_case(
        self,
        conn: sqlite3.Connection,
        flow_run_id: str,
        *,
        outcome: str,
        actor: str,
        criteria_reconciliation: list[dict[str, Any]] | None,
        resolve_pending_approvals: bool,
        force: bool,
        require_dead_manager: str | None,
    ) -> bool:
        """The body of ``close_case``, inside its open write transaction.

        ``conn`` is this thread's cached connection, so the ``self`` read helpers
        used here read inside the transaction. Do not call one that writes: it
        would wait for the write lock this thread already holds."""
        now = _now()
        row = self.get_flow_run(flow_run_id)
        if row is None:
            raise ValueError(f"unknown case: {flow_run_id}")
        if (row.get("status") or "") in self._CLOSED_STATUSES:
            return False
        if require_dead_manager is not None:
            self._require_dead_manager(conn, flow_run_id, require_dead_manager)
        open_children = conn.execute(
            "SELECT COUNT(*) FROM flow_runs WHERE parent_flow_run_id=? "
            "AND COALESCE(status,'') NOT IN ('closed','cancelled')",
            (flow_run_id,),
        ).fetchone()[0]
        if open_children:
            raise CaseCloseBlocked(f"case has {open_children} open child flow(s)")
        # An explicit operator close (or a force/orphan cleanup) supersedes a
        # dangling proposal: cancel the Case's pending approvals so the guard below
        # passes, instead of refusing on a decision nobody is going to make. The
        # guard still blocks a NON-operator (auto/Manager) close on a live approval.
        if resolve_pending_approvals or force:
            _cancel_pending_approvals(conn, flow_run_id, actor, now)
        if self._case_has_unresolved_approval(flow_run_id):
            raise CaseCloseBlocked("case has an unresolved required approval")

        # force = orphan cleanup (Manager session is terminal): the completion
        # criteria and any rework verdict are moot — there is no agent left to meet
        # or supersede them — so a forced close waives both. A normal close still
        # honours every gate.
        if not force:
            unresolved = _unreconciled_criteria(
                row.get("completion_criteria"),
                criteria_reconciliation,
            )
            if unresolved:
                raise CaseCloseBlocked(f"completion_criteria not reconciled: {unresolved}")

        # [M3.2] Unresolved Case-level rework gate. A task-scoped accept/waive
        # only resolves its own task; it cannot supersede a Case-level request.
        if not force:
            review_events = self.list_flow_events_of_types(
                flow_run_id,
                sorted(_REVIEW_EVENT_TYPES),
                newest_first=True,
                limit=1,
                case_level_only=True,
            )
            if review_events and review_events[0].get("event_type") == "review.rework_requested":
                raise CaseCloseBlocked(
                    "case has an unresolved rework request (latest review verdict is "
                    "rework_requested)"
                )

        # A task-scoped rework is a separate legacy review obligation. Keep it
        # blocking until a later task-scoped accept/waive resolves that review
        # cycle; a Case-level verdict cannot silently clear it (or vice versa).
        if not force:
            scoped_review = conn.execute(
                "SELECT event_type FROM flow_events WHERE flow_run_id=? "
                "AND entity_type IS NOT NULL AND entity_id IS NOT NULL "
                f"AND event_type IN ({','.join('?' * len(_REVIEW_EVENT_TYPES))}) "
                "ORDER BY id DESC LIMIT 1",
                (flow_run_id, *sorted(_REVIEW_EVENT_TYPES)),
            ).fetchone()
            if (
                scoped_review is not None
                and scoped_review["event_type"] == "review.rework_requested"
            ):
                raise CaseCloseBlocked("case has an unresolved task review rework request")

        if not force and outcome == "closed":
            unresolved_assignment = conn.execute(
                "SELECT assignment_id, state FROM delegated_assignments a WHERE case_id=? AND ("
                "a.state IN ('active','waiting','continuing') OR "
                f"(a.state='unresolved' AND NOT ({_ABANDONED_ASSIGNMENT_SQL})) OR "
                "(a.state IN ('completed','failed','decision_needed') AND COALESCE(("
                "SELECT event_type FROM flow_events e WHERE e.flow_run_id=a.case_id "
                "AND e.entity_type='task' AND e.entity_id=a.assignment_id "
                "AND e.event_type IN ('review.accepted','review.waived','review.rework_requested') "
                "ORDER BY e.id DESC LIMIT 1),'') NOT IN ('review.accepted','review.waived'))) LIMIT 1",
                (flow_run_id,),
            ).fetchone()
            if unresolved_assignment is not None:
                raise CaseCloseBlocked(
                    _assignment_refusal(
                        unresolved_assignment["assignment_id"],
                        unresolved_assignment["state"],
                        "needs resolution or review",
                    )
                )
        changed = conn.execute(
            "UPDATE flow_runs SET status=?, updated_at=? WHERE flow_run_id=? "
            "AND COALESCE(status,'') NOT IN ('closed','cancelled')",
            (outcome, now, flow_run_id),
        ).rowcount
        if not changed:
            return False
        conn.execute(
            "INSERT INTO flow_events (flow_run_id,event_type,actor,to_state,payload_json,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                flow_run_id,
                "flow.closed" if outcome == "closed" else "flow.status_changed",
                actor,
                outcome,
                json.dumps({"outcome": outcome, "reconciliation": criteria_reconciliation or None}),
                now,
            ),
        )
        conn.execute(
            "UPDATE delegated_assignments SET state='cancelled', updated_at=? WHERE case_id=? "
            "AND state IN ('active','waiting','continuing','unresolved')",
            (now, flow_run_id),
        )
        conn.execute(
            "UPDATE mesh_tasks SET status='cancelled', completed_at=?, updated_at=?, effects_state='telemetry', "
            "error='assignment Case closed' WHERE assignment_id IN "
            "(SELECT assignment_id FROM delegated_assignments WHERE case_id=?) "
            "AND status IN ('queued','pending','claimed') AND started_at IS NULL",
            (now, now, flow_run_id),
        )
        _agent_inbox.cancel_assignment_wakes(conn, flow_run_id, now)
        _agent_inbox.kill_case(conn, flow_run_id, "case_closed", now)
        # [#177] Retire this Case's pending single-flight dispatch tokens
        # (cont:/respawn:/qresume:/tresume:, all riding CONTINUATION_MACHINE_SENTINEL).
        # Once the Case is terminal these wakes are moot; left pending they linger
        # forever (the Manager session is gone, no worker can claim the sentinel).
        # Claimed rows are mid-delivery and finalize/release on their own; only
        # pending tokens are swept here. The age ceiling is the backstop for any
        # stuck claimed token.
        _cancel_dispatch_tokens(conn, flow_run_id, now)
        return True

    def _require_dead_manager(
        self, conn: sqlite3.Connection, flow_run_id: str, session_id: str
    ) -> None:
        """Inside a close transaction: refuse when another session has become this
        Case's Manager, or ``session_id``'s row is live again. A session with no row
        is one the caller knows only from its JSON copy."""
        row = conn.execute(
            "SELECT status FROM sessions WHERE session_id=?", (session_id,)
        ).fetchone()
        if self.case_manager_session_id(flow_run_id) != session_id or (
            row is not None and row["status"] not in ("closed", "cancelled")
        ):
            raise CaseCloseBlocked("manager_session_recovered")

    def block_interrupted_case(
        self, flow_run_id: str, *, actor: str, reason: str, cancelled_tasks: list[str]
    ) -> tuple[str, bool]:
        """Mark a Case blocked and record its ``flow.interrupted`` event, in one
        transaction. Returns ``(status, already)``.

        A Case closed in the meantime stays closed: its status is returned and
        nothing is written. ``already`` means an earlier kill is on record, so no
        second event is written; a round-cap escalation is not a kill. After a
        failure neither change exists. A retry writes both, but its event lists only
        the tasks the retry itself cancelled: nothing else recorded the earlier ones.
        """
        now = _now()
        with self._managed_write("interrupt_case") as conn:
            row = self.get_flow_run(flow_run_id)
            if row is None:
                raise ValueError(f"unknown case: {flow_run_id}")
            status = str(row.get("status") or "")
            if status in self._CLOSED_STATUSES:
                return status, False
            already = (
                self.count_flow_events(
                    flow_run_id, "flow.interrupted", exclude_reason="round_cap_exhausted"
                )
                > 0
            )
            if status != "blocked":
                conn.execute(
                    "UPDATE flow_runs SET status='blocked', updated_at=? WHERE flow_run_id=?",
                    (now, flow_run_id),
                )
            if not already:
                conn.execute(
                    "INSERT INTO flow_events (flow_run_id, event_type, actor, payload_json, created_at) "
                    "VALUES (?, 'flow.interrupted', ?, ?, ?)",
                    (
                        flow_run_id,
                        actor,
                        json.dumps({"reason": reason, "cancelled_tasks": cancelled_tasks}),
                        now,
                    ),
                )
            return "blocked", already

    def _close_protected_case(
        self,
        case_id: str,
        *,
        outcome: str,
        actor: str,
        resolve_pending_approvals: bool,
        force: bool,
        require_dead_manager: str | None,
    ) -> bool:
        """Atomically close an enrolled Case only on fresh independent receipts."""
        if outcome not in {"closed", "cancelled"}:
            raise ValueError("protected Case outcome must be closed or cancelled")
        now: str = _now()
        with self._managed_write("close_protected_case") as conn:
            case = conn.execute(
                "SELECT status, active_revision FROM flow_runs WHERE flow_run_id=? AND protected_case=1",
                (case_id,),
            ).fetchone()
            if case is None:
                raise ValueError("protected Case not found")
            if case["status"] in self._CLOSED_STATUSES:
                return False
            if require_dead_manager is not None:
                self._require_dead_manager(conn, case_id, require_dead_manager)
            child = conn.execute(
                "SELECT 1 FROM flow_runs WHERE parent_flow_run_id=? "
                "AND COALESCE(status,'') NOT IN ('closed','cancelled') LIMIT 1",
                (case_id,),
            ).fetchone()
            if child is not None:
                raise CaseCloseBlocked("case has open child flow(s)")
            if resolve_pending_approvals or force:
                pending_ids = [
                    str(item["entity_id"])
                    for item in conn.execute(
                        "SELECT fl.entity_id FROM flow_links fl JOIN approvals a ON a.id=fl.entity_id "
                        "WHERE fl.flow_run_id=? AND fl.entity_type='approval' AND a.status='pending'",
                        (case_id,),
                    ).fetchall()
                ]
                if pending_ids:
                    marks: str = ",".join("?" * len(pending_ids))
                    conn.execute(
                        f"UPDATE approvals SET status='cancelled', resolved_by=?, resolved_at=? "
                        f"WHERE id IN ({marks}) AND status='pending'",
                        (actor, now, *pending_ids),
                    )
                    conn.execute(
                        "INSERT INTO flow_events (flow_run_id, event_type, actor, entity_type, "
                        "payload_json, created_at) VALUES (?, 'approval.cancelled', ?, 'approval', ?, ?)",
                        (
                            case_id,
                            actor,
                            json.dumps({"cancelled_ids": pending_ids, "reason": "case_terminal"}),
                            now,
                        ),
                    )
            unresolved_approval = conn.execute(
                "SELECT 1 FROM flow_links fl JOIN approvals a ON a.id=fl.entity_id "
                "WHERE fl.flow_run_id=? AND fl.entity_type='approval' AND a.status='pending' "
                "AND a.action!='case_resume' AND (a.expires_at IS NULL OR a.expires_at>?) LIMIT 1",
                (case_id, now),
            ).fetchone()
            if unresolved_approval is not None:
                raise CaseCloseBlocked("case has an unresolved required approval")

            if outcome == "closed":
                revision: int = int(case["active_revision"] or 0)
                acceptance_digest, obligations, authors = self._case_acceptance_snapshot(
                    conn, case_id, revision
                )
                closure_receipt = conn.execute(
                    "SELECT receipt_id, reviewer_id, verdict, acceptance_digest FROM case_closure_receipts "
                    "WHERE case_id=? AND revision=? ORDER BY created_at DESC, receipt_id DESC LIMIT 1",
                    (case_id, revision),
                ).fetchone()
                principals = conn.execute(
                    "SELECT i.actor_identity, (SELECT entity_id FROM flow_links WHERE flow_run_id=f.flow_run_id "
                    "AND entity_type='session' AND role='manager' ORDER BY id LIMIT 1) AS manager_session "
                    "FROM flow_runs f JOIN case_intakes i ON i.case_id=f.flow_run_id WHERE f.flow_run_id=?",
                    (case_id,),
                ).fetchone()
                if (
                    closure_receipt is None
                    or closure_receipt["verdict"] not in ("accept", "accept_with_qualifications")
                    or closure_receipt["acceptance_digest"] != acceptance_digest
                    or closure_receipt["reviewer_id"] in authors
                    or closure_receipt["reviewer_id"]
                    in {
                        str(principals["actor_identity"]),
                        str(principals["manager_session"]),
                    }
                ):
                    raise CaseCloseBlocked("Case lacks a fresh independent whole-outcome review")
                active_assignment = conn.execute(
                    "SELECT assignment_id, state FROM delegated_assignments a WHERE case_id=? "
                    "AND state IN ('active','waiting','continuing','unresolved') "
                    f"AND NOT ({_ABANDONED_ASSIGNMENT_SQL}) LIMIT 1",
                    (case_id,),
                ).fetchone()
                if active_assignment is not None:
                    raise CaseCloseBlocked(
                        _assignment_refusal(
                            active_assignment["assignment_id"],
                            active_assignment["state"],
                            "is still active",
                        )
                    )

            status_changed = conn.execute(
                "UPDATE flow_runs SET status=?, disposition=?, updated_at=? WHERE flow_run_id=? "
                "AND protected_case=1 AND COALESCE(status,'') NOT IN ('closed','cancelled')",
                (
                    outcome,
                    "objective_satisfied" if outcome == "closed" else "cancelled",
                    now,
                    case_id,
                ),
            ).rowcount
            if not status_changed:
                return False
            conn.execute(
                "INSERT INTO flow_events (flow_run_id, event_type, actor, to_state, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    case_id,
                    "flow.closed" if outcome == "closed" else "flow.status_changed",
                    actor,
                    outcome,
                    json.dumps(
                        {
                            "outcome": outcome,
                            "disposition": "objective_satisfied"
                            if outcome == "closed"
                            else "cancelled",
                            "protected": True,
                            "revision": int(case["active_revision"] or 0),
                        },
                        separators=(",", ":"),
                    ),
                    now,
                ),
            )
            conn.execute(
                "UPDATE delegated_assignments SET state='cancelled', updated_at=? WHERE case_id=? "
                "AND state IN ('active','waiting','continuing','unresolved')",
                (now, case_id),
            )
            conn.execute(
                "UPDATE mesh_tasks SET status='cancelled', completed_at=?, updated_at=?, "
                "effects_state='telemetry', error='assignment Case closed' WHERE assignment_id IN "
                "(SELECT assignment_id FROM delegated_assignments WHERE case_id=?) "
                "AND status IN ('queued','pending','claimed') AND started_at IS NULL",
                (now, now, case_id),
            )
            _agent_inbox.cancel_assignment_wakes(conn, case_id, now)
            _agent_inbox.kill_case(conn, case_id, "case_closed", now)
        self._cancel_case_pending_dispatch_tokens(case_id)
        return True

    def _cancel_case_pending_dispatch_tokens(self, flow_run_id: str) -> int:
        """[#177] Best-effort post-commit sweep for a protected close. An ordinary
        close runs ``_cancel_dispatch_tokens`` in its own transaction."""
        now = _now()
        try:
            with self._write() as conn:
                n = _cancel_dispatch_tokens(conn, flow_run_id, now)
                # [A104 I4] Undelivered messages of a closed Case are dead.
                _agent_inbox.kill_case(conn, flow_run_id, "case_closed", now)
            if n:
                logger.info(
                    "event=case_close_cancelled_dispatch_tokens case=%s count=%d",
                    flow_run_id,
                    n,
                )
            return n
        except Exception as e:
            logger.warning(
                "event=db_cancel_case_dispatch_tokens_failed case=%s err=%s",
                flow_run_id,
                e,
            )
            return 0

    def append_flow_event(
        self,
        flow_run_id: str,
        event_type: str,
        actor: str,
        from_state: str | None = None,
        to_state: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int | None:
        """Append one case lifecycle event. Append-only (never updated/deleted).

        Returns the new event id. `payload` is JSON-encoded verbatim and should
        stay a COMPACT reference + short reason — bulk evidence lives in
        artifacts/timelines/task results, not here.
        """
        payload_json = json.dumps(payload) if payload is not None else None
        with self._write() as conn:
            if event_type.startswith("review.") and entity_type == "task" and entity_id:
                _assignment.require_reviewable(conn, flow_run_id, entity_id, event_type)
            cur = conn.execute(
                """
                INSERT INTO flow_events (
                    flow_run_id, event_type, actor, from_state, to_state,
                    entity_type, entity_id, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    flow_run_id,
                    event_type,
                    actor,
                    from_state,
                    to_state,
                    entity_type,
                    entity_id,
                    payload_json,
                    _now(),
                ),
            )
            if event_type.startswith("review.") and entity_type == "task" and entity_id:
                # [A104 I4] A tagged review of a task consumes the message about
                # it — same txn, no wake needed.
                _agent_inbox.ack_about_task(conn, entity_id, _now(), reason="reviewed")
            return int(cur.lastrowid)

    def append_flow_event_if(
        self,
        flow_run_id: str,
        decide: Callable[[], tuple[str, dict[str, Any]] | None],
        *,
        actor: str = "system",
        entity_type: str | None = None,
        entity_id: str | None = None,
    ) -> str | None:
        """Check, then append one Case event, in one write transaction.

        ``decide`` returns ``(event_type, payload)``, or None to write nothing. Its
        reads see the state the event is appended to: no other writer can change
        the Case in between. It must only read — a write inside it deadlocks on the
        write lock. Returns the appended event type, or None."""
        with self._write() as conn:
            decision = decide()
            if decision is None:
                return None
            event_type, payload = decision
            conn.execute(
                """
                INSERT INTO flow_events (
                    flow_run_id, event_type, actor, entity_type, entity_id,
                    payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    flow_run_id,
                    event_type,
                    actor,
                    entity_type,
                    entity_id,
                    json.dumps(payload),
                    _now(),
                ),
            )
            return event_type

    def has_flow_event(
        self,
        flow_run_id: str,
        event_type: str,
        reason: str | None = None,
        entity_id: str | None = None,
    ) -> bool:
        """[A104 I7] Existence of one fact in a Case's event log by a TARGETED query
        (type, optional ``payload.reason`` / ``entity_id``) — never inferred from an
        oldest-N window, however long the log."""
        sql = "SELECT 1 FROM flow_events WHERE flow_run_id = ? AND event_type = ?"
        args: list[Any] = [flow_run_id, event_type]
        if reason is not None:
            sql += " AND json_extract(payload_json, '$.reason') = ?"
            args.append(reason)
        if entity_id is not None:
            sql += " AND entity_id = ?"
            args.append(entity_id)
        return self._conn().execute(sql + " LIMIT 1", args).fetchone() is not None

    def count_flow_events(
        self,
        flow_run_id: str,
        event_type: str | None = None,
        *,
        exclude_reason: str | None = None,
    ) -> int:
        """[A104 I7] Exact count of a Case's events (optionally of one type,
        optionally excluding a ``payload.reason``) — a targeted COUNT, never a
        fold over an oldest-N window."""
        sql = "SELECT COUNT(*) FROM flow_events WHERE flow_run_id = ?"
        args: list[Any] = [flow_run_id]
        if event_type is not None:
            sql += " AND event_type = ?"
            args.append(event_type)
        if exclude_reason is not None:
            sql += " AND COALESCE(json_extract(payload_json, '$.reason'), '') != ?"
            args.append(exclude_reason)
        return int(self._conn().execute(sql, args).fetchone()[0])

    def list_flow_events_of_types(
        self,
        flow_run_id: str,
        event_types: list[str],
        *,
        newest_first: bool = False,
        limit: int = 5000,
        case_level_only: bool = False,
    ) -> list[dict[str, Any]]:
        """[A104 I7] A Case's events of the given types only (filtered in SQL
        BEFORE the bound, so unrelated history can never push them out).

        ``case_level_only`` excludes task/job-scoped verdicts; they cannot
        supersede a Case-level review obligation.
        """
        types = [str(t) for t in event_types] or [""]
        scope_filter: str = (
            " AND entity_type IS NULL AND entity_id IS NULL" if case_level_only else ""
        )
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM flow_events WHERE flow_run_id = ? AND event_type IN ({','.join('?' * len(types))})"
                f"{scope_filter} "
                f"ORDER BY id {'DESC' if newest_first else 'ASC'} LIMIT ?",
                (flow_run_id, *types, int(limit)),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def list_flow_events(
        self,
        flow_run_id: str,
        limit: int = 500,
        *,
        newest: bool = False,
    ) -> list[dict[str, Any]]:
        """List a case's events in insertion order (the audit trail). Read-only.

        [A104 I7] AUDIT display only — no component derives state from this
        window. ``newest=True`` returns the newest ``limit`` events (still in
        insertion order), which is what a timeline of a long Case must show."""
        if newest:
            rows = (
                self._conn()
                .execute(
                    "SELECT * FROM (SELECT * FROM flow_events WHERE flow_run_id = ? "
                    "ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                    (flow_run_id, limit),
                )
                .fetchall()
            )
            return [dict(r) for r in rows]
        rows = (
            self._conn()
            .execute(
                "SELECT * FROM flow_events WHERE flow_run_id = ? ORDER BY id ASC LIMIT ?",
                (flow_run_id, limit),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def max_flow_event_ids(self, flow_run_ids: list[str]) -> dict[str, int]:
        """The newest flow_event id per Case, in ONE batched query. Read-only.

        The session-reason batch uses it as a cheap gate (a Case with no events
        has no pause to read). ``MAX(id)`` is served straight
        from ``idx_flow_events_flow(flow_run_id, id)`` (no row scan). Cases with no
        events are absent from the result (the caller treats that as 'compute')."""
        ids = [str(x) for x in flow_run_ids if x]
        if not ids:
            return {}
        placeholders = ",".join("?" * len(ids))
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT flow_run_id, MAX(id) AS max_id
            FROM flow_events
            WHERE flow_run_id IN ({placeholders})
            GROUP BY flow_run_id
            """,
                (*ids,),
            )
            .fetchall()
        )
        return {str(r["flow_run_id"]): int(r["max_id"]) for r in rows}

    # ------------------------------------------------------------------
    # [A56 / M4] Spec authoring → scored review gate → decomposer-as-DAG.
    #
    # For a feature-sized intent a Manager authors a spec (durable evidence via an
    # ``artifact`` flow_link + ``spec.authored`` event), a SEPARATE plan-reviewer
    # seat scores it against R1 (``_score_spec_review``), and ONLY an accepted score
    # unlocks decomposition. Decomposition expands the approved objective into N
    # ``task_attached`` flow_links ON THE SAME CASE with dependency edges on
    # ``metadata_json`` — a task-DAG as DATA. It creates ZERO new ``flow_runs``: the
    # orphan-flow_run scatter is the exact failure mode M2.5 exists to prevent (§0.2
    # anti-goal). This layer RECORDS + gates; nothing here is read to
    # DRIVE execution (the Manager dispatches from the DAG in order — A56 delivers the
    # DAG as data; the parallel executor is the out-of-scope A57 spike).
    # ------------------------------------------------------------------

    def publish_artifact(
        self,
        flow_run_id: str,
        artifact_id: str,
        *,
        kind: str = "artifact",
        title: str | None = None,
        uri: str | None = None,
        actor: str = "manager",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """[A56/M4] Publish a durable artifact onto a Case: an ``artifact`` flow_link
        + an ``artifact.published`` event (evidence, not a second ledger).

        Idempotent via the flow_links unique index (repeat call reuses the link).
        Returns ``{"ok": True, "link_id", "event_id", "artifact_id"}`` on a publish.
        ``metadata`` is JSON-encoded verbatim (kind/title/uri are folded in for the
        link record); db.py does not interpret it.
        """
        link_meta: dict[str, Any] = {"kind": kind}
        if title is not None:
            link_meta["title"] = title
        if uri is not None:
            link_meta["uri"] = uri
        if metadata:
            link_meta.update(metadata)
        link_id = self.create_flow_link(
            flow_run_id,
            "artifact",
            artifact_id,
            kind,
            created_by=actor,
            metadata=link_meta,
        )
        event_id = self.append_flow_event(
            flow_run_id,
            "artifact.published",
            actor,
            entity_type="artifact",
            entity_id=artifact_id,
            payload={"artifact_id": artifact_id, "kind": kind, "title": title, "uri": uri},
        )
        return {
            "ok": True,
            "link_id": link_id,
            "event_id": event_id,
            "artifact_id": artifact_id,
        }

    def publish_spec(
        self,
        flow_run_id: str,
        spec_id: str,
        spec_body: str,
        *,
        title: str | None = None,
        actor: str = "manager",
    ) -> dict[str, Any]:
        """[A56/M4] Author a spec ON a Case as durable evidence — a specialised
        :func:`publish_artifact` (kind='spec') plus a distinct ``spec.authored``
        event so the audit trail names the authoring step explicitly.

        The spec is stored as an ``artifact`` flow_link carrying the (bounded) body
        on ``metadata_json`` so the Case is self-describing from the DB alone. This
        writes the SPEC; it does NOT grade it (that is :func:`record_spec_review`, a
        separate seat) — the author never approves its own spec.
        """
        result = self.publish_artifact(
            flow_run_id,
            spec_id,
            kind="spec",
            title=title,
            actor=actor,
            metadata={"body": spec_body},
        )
        # If publish_artifact wrote, name the authoring step.
        if result.get("ok"):
            result["event_id"] = self.append_flow_event(
                flow_run_id,
                "spec.authored",
                actor,
                entity_type="artifact",
                entity_id=spec_id,
                payload={"spec_id": spec_id, "title": title},
            )
            result["spec_id"] = spec_id
            self.update_flow_stage(flow_run_id, "spec_authoring")
        return result

    def record_spec_review(
        self,
        flow_run_id: str,
        spec_id: str,
        scores: dict[str, Any],
        *,
        reviewer: str = "reviewer",
        reason: str | None = None,
    ) -> dict[str, Any]:
        """[A56/M4] Score a spec against R1 by a SEPARATE plan-reviewer seat and
        record the verdict as the canonical ``review.*`` event (reusing M3.2 vocab)
        PLUS a ``spec.review_scored`` event carrying the full score-card.

        ``scores`` maps each ``SPEC_REVIEW_DIMENSIONS`` key to 0–2. The verdict is
        computed by :func:`_score_spec_review` (≥8/12 AND no critical-zero) — it is
        NOT taken on the caller's word, so a low or malformed card cannot self-report
        a pass. ``reviewer`` should differ from the spec's author (the SEAT is
        separate); the db records whoever the API/orchestrator seam passes. The
        resulting ``review.accepted`` / ``review.rework_requested`` event is what
        :func:`decompose_case` gates on.
        """
        graded = _score_spec_review(scores)
        review_event_type = REVIEW_VERDICT_EVENT_TYPES[graded["verdict"]]
        # The full score-card as durable evidence (its own event so the audit trail
        # carries the numbers, not just the pass/fail verdict).
        self.append_flow_event(
            flow_run_id,
            "spec.review_scored",
            reviewer,
            entity_type="artifact",
            entity_id=spec_id,
            payload={
                "spec_id": spec_id,
                "scores": {d: scores.get(d) for d in SPEC_REVIEW_DIMENSIONS},
                "total": graded["total"],
                "max": graded["max"],
                "threshold": graded["threshold"],
                "passed": graded["passed"],
                "critical_zero": graded["critical_zero"],
                "missing": graded["missing"],
                "out_of_range": graded["out_of_range"],
                "reason": reason,
            },
        )
        # The canonical M3.2 verdict event — the ONE the decompose-gate reads.
        review_event_id = self.append_flow_event(
            flow_run_id,
            review_event_type,
            reviewer,
            entity_type="artifact",
            entity_id=spec_id,
            payload={"verdict": graded["verdict"], "spec_id": spec_id, "reason": reason},
        )
        return {
            "ok": True,
            "spec_id": spec_id,
            "verdict": graded["verdict"],
            "passed": graded["passed"],
            "total": graded["total"],
            "max": graded["max"],
            "threshold": graded["threshold"],
            "critical_zero": graded["critical_zero"],
            "missing": graded["missing"],
            "out_of_range": graded["out_of_range"],
            "event_id": review_event_id,
            "event_type": review_event_type,
        }

    def latest_spec_review(
        self,
        flow_run_id: str,
        spec_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the latest scored verdict for this Case and optional spec."""
        sql = (
            "SELECT payload_json FROM flow_events "
            "WHERE flow_run_id = ? AND event_type = 'spec.review_scored'"
        )
        params: list[str] = [flow_run_id]
        if spec_id is not None:
            sql += " AND entity_id = ?"
            params.append(spec_id)
        row = self._conn().execute(sql + " ORDER BY id DESC LIMIT 1", params).fetchone()
        return (_event_payload(dict(row)) or {}) if row is not None else None

    def decompose_case(
        self,
        flow_run_id: str,
        spec_id: str,
        tasks: list[dict[str, Any]],
        *,
        actor: str = "manager",
    ) -> dict[str, Any]:
        """[A56/M4] Expand an APPROVED objective into a task-DAG ON THIS ONE CASE.

        Each entry in ``tasks`` is ``{"task_key": str, "objective": str,
        "depends_on": [task_key, ...], ...(optional planning hints)}``. For each we
        create exactly ONE ``flow_link`` with ``entity_type='task'``,
        ``role='task_attached'``, ``entity_id=task_key`` (a PLAN node id, never a
        flow_run), and the dependency edges + objective on ``metadata_json``. It
        creates ZERO ``flow_runs`` — the DAG is N attached links on the SAME Case, the
        exact shape M2.5 exists to enforce (orphan flow_runs are the anti-goal).

        HARD GATES (each writes nothing and returns a structured refusal):
          * the spec was never scored, or its latest score did NOT pass ⇒
            ``spec_not_approved`` (the scored-review gate is a REAL block, not a warning);
          * duplicate/empty ``task_key`` ⇒ ``invalid_task_keys``;
          * a ``depends_on`` edge to an unknown task_key ⇒ ``unknown_dependency``;
          * the dependency graph has a CYCLE ⇒ ``cyclic_dependencies`` (a DAG must be
            acyclic — a cycle is unschedulable).

        On success returns ``{"ok": True, "task_keys": [...], "order": [...],
        "link_ids": [...]}`` where ``order`` is one valid topological schedule and
        appends one ``case.decomposed`` event. Idempotent per (case, task_key, role)
        via the flow_links unique index.
        """
        review = self.latest_spec_review(flow_run_id, spec_id)
        if review is None or review.get("passed") is not True:
            return {
                "ok": False,
                "reason": "spec_not_approved",
                "review": review,
            }

        # ---- Validate the DAG as pure DATA before any write (all-or-nothing) ----
        keys: list[str] = []
        deps: dict[str, list[str]] = {}
        for t in tasks:
            key = str((t or {}).get("task_key") or "").strip()
            if not key or key in deps:
                return {"ok": False, "reason": "invalid_task_keys", "task_key": key}
            keys.append(key)
            deps[key] = [str(d).strip() for d in (t.get("depends_on") or []) if str(d).strip()]
        keyset = set(keys)
        for key, edges in deps.items():
            for d in edges:
                if d not in keyset:
                    return {
                        "ok": False,
                        "reason": "unknown_dependency",
                        "task_key": key,
                        "depends_on": d,
                    }
        order = _topological_order(keys, deps)
        if order is None:
            return {"ok": False, "reason": "cyclic_dependencies"}

        # Prepare payloads before taking the write lock. The second review
        # lookup and publication share one transaction, including cross-process writes.
        by_key = {str(t.get("task_key")).strip(): t for t in tasks}
        link_payloads: list[tuple[str, str]] = []
        for key in keys:
            t = by_key[key]
            meta: dict[str, Any] = {
                "objective": t.get("objective"),
                "depends_on": deps[key],
                "spec_id": spec_id,
            }
            for hint in ("estimated_hours", "priority", "human_task", "files"):
                if hint in t:
                    meta[hint] = t[hint]
            link_payloads.append((key, json.dumps(meta)))
        event_payload = json.dumps({"spec_id": spec_id, "task_count": len(keys), "order": order})
        with self._write() as conn:
            review = self.latest_spec_review(flow_run_id, spec_id)
            if review is None or review.get("passed") is not True:
                return {"ok": False, "reason": "spec_not_approved", "review": review}
            now = _now()
            conn.executemany(
                """INSERT INTO flow_links
                   (flow_run_id, entity_type, entity_id, role, created_at, created_by, metadata_json)
                   VALUES (?, 'task', ?, 'task_attached', ?, ?, ?)
                   ON CONFLICT(flow_run_id, entity_type, entity_id, role) DO NOTHING""",
                ((flow_run_id, key, now, actor, meta) for key, meta in link_payloads),
            )
            # Read back IDs in bounded batches, retaining the caller's key order.
            ids_by_key: dict[str, int] = {}
            for start in range(0, len(keys), 200):
                chunk = keys[start : start + 200]
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""SELECT id, entity_id FROM flow_links
                        WHERE flow_run_id = ? AND entity_type = 'task'
                          AND role = 'task_attached' AND entity_id IN ({marks})""",
                    (flow_run_id, *chunk),
                )
                ids_by_key.update((row["entity_id"], row["id"]) for row in rows)
            link_ids = [ids_by_key[key] for key in keys]
            conn.execute(
                """INSERT INTO flow_events
                   (flow_run_id, event_type, actor, entity_type, entity_id, payload_json, created_at)
                   VALUES (?, 'case.decomposed', ?, 'artifact', ?, ?, ?)""",
                (flow_run_id, actor, spec_id, event_payload, now),
            )
            conn.execute(
                "UPDATE flow_runs SET current_stage = 'decomposed', updated_at = ? WHERE flow_run_id = ?",
                (now, flow_run_id),
            )
        return {
            "ok": True,
            "task_keys": keys,
            "order": order,
            "link_ids": link_ids,
        }

    def list_dag_tasks(self, flow_run_id: str) -> list[dict[str, Any]]:
        """[A56/M4] The decomposed task-DAG of a Case: every ``task_attached`` link
        with its parsed dependency edges. Read-only — the Manager's "what do I
        dispatch, and in what order?" read. Returns ``[{task_key, objective,
        depends_on, metadata}, ...]`` in link-id order."""
        out: list[dict[str, Any]] = []
        for link in self.iter_case_links(flow_run_id, "task", role="task_attached"):
            meta = {}
            raw = link.get("metadata_json")
            if raw:
                try:
                    meta = json.loads(raw)
                except (ValueError, TypeError):
                    meta = {}
            out.append(
                {
                    "task_key": link.get("entity_id"),
                    "objective": meta.get("objective"),
                    "depends_on": meta.get("depends_on") or [],
                    "metadata": meta,
                }
            )
        return out

    # ------------------------------------------------------------------
    # [A46 / M3.3] Durable worker-wait relay. A Manager's ``wait_for_worker``
    # is a pure in-process long-poll: its whole state lives in the mcp_manager
    # subprocess and is LOST if the Manager/gateway crashes mid-wait. The
    # completion SIGNAL is already durable (a worker turn records an
    # authoritative ``task.finished`` event); only the WAITER is not. These two
    # methods close that asymmetry by recording the wait intent as an
    # append-only ``worker.wait_pending`` marker at dispatch and letting a
    # resumed Manager reconcile its outstanding waits against ``task.finished``
    # — reusing the existing flow_events substrate, no new schema.
    # ------------------------------------------------------------------

    def reconcile_worker_waits(
        self,
        flow_run_id: str,
        *,
        actor: str = "manager",
    ) -> dict[str, Any]:
        """[A46 → A104 shim over ``pending_for``] What a resuming Manager must act
        on in this Case, in the legacy response shape (D5/D7):
          * ``resolved`` — finished children whose completion is still waiting to
            be consumed (inbox messages pending / in flight);
          * ``pending`` — requested children still running.
        Read-only: consumption happens by a tagged review or a completed wake."""
        if self.get_flow_run(flow_run_id) is None:
            return {"ok": False, "reason": "unknown_case", "resolved": [], "pending": []}
        view = _agent_inbox.case_pending(self._conn(), flow_run_id)
        resolved = [
            {"task_id": m.about_task_id, "outcome": m.outcome or "success"}
            for m in view.messages
            if m.kind in (_agent_inbox.KIND_COMPLETION, _assignment.REPORT)
        ]
        pending = [{"task_id": t} for t in view.outstanding_task_ids]
        jobs = view.watched_jobs()
        assignments = _assignment.read_case(self._conn(), flow_run_id)
        known = {entry["task_id"] for entry in pending}
        pending.extend(
            {"task_id": a["assignment_id"]}
            for a in assignments
            if a["state"] not in (*_assignment.FINAL, "cancelled")
            and a["assignment_id"] not in known
        )
        return {
            "ok": True,
            "reason": None,
            "resolved": resolved,
            "pending": pending,
            **({"assignments": assignments} if assignments else {}),
            **({"watched_jobs": jobs} if jobs else {}),
        }

    def arm_wait_group(
        self,
        flow_run_id: str,
        wait_group_id: str,
        condition: str,
        member_task_ids: list[str],
        *,
        actor: str = "manager",
    ) -> int | None:
        """[M3.4 → A104 shim, D2/D5] Store a delivery FILTER with the inbox: an
        ``ALL`` (or ``NAMED``) group holds the completions of its members until
        every member is terminal, then they are delivered in ONE wake. ``ANY`` is
        the inbox default (each completion is delivered as it lands) and stores
        nothing that holds. Not a ledger: one ``inbox.filter_armed`` audit event.

        Idempotent per (case, wait_group_id) (an upsert). Returns the audit event id."""
        cond = str(condition or "ANY").upper()
        cond = "ALL" if cond in ("ALL", "NAMED") else "ANY"
        members = [str(m) for m in (member_task_ids or []) if m]
        self.inbox_arm_filter(flow_run_id, wait_group_id, cond, members)
        event_id = self.append_flow_event(
            flow_run_id,
            "inbox.filter_armed",
            actor,
            entity_type="wait_group",
            entity_id=wait_group_id,
            payload={"wait_group_id": wait_group_id, "condition": cond, "member_task_ids": members},
        )
        try:
            # Keep the requester's cache warm while it waits on the group: the
            # owner is the session that requested the members (role-free).
            placeholders = ",".join("?" * len(members))
            row = (
                self._conn()
                .execute(
                    f"SELECT sender_session_id FROM mesh_tasks WHERE id IN ({placeholders}) "
                    "AND sender_session_id IS NOT NULL LIMIT 1",
                    members,
                )
                .fetchone()
                if members
                else None
            )
            if row is not None and row["sender_session_id"]:
                self.ensure_cache_heartbeat_owner(
                    str(row["sender_session_id"]),
                    reason="case_wait_group",
                    owner_type="wait_group",
                    owner_id=f"{flow_run_id}:{wait_group_id}",
                    expected_runtime_sec=None,
                )
        except Exception as e:
            logger.debug(
                "event=cache_heartbeat_wait_group_owner_failed case=%s wait_group=%s err=%s",
                flow_run_id,
                wait_group_id,
                e,
            )
        return event_id

    def token_to_turn(self, *, coalesce_key: str, session_id: str) -> str:
        """The ONE managed turn id a producer trigger maps to: the durably
        linked id when the token row ``coalesce_key`` (a continuation token id)
        is linked, else the deterministic id for its CURRENT durable attempt
        (1 when the token does not exist yet). A crash retry after the token
        claim rediscovers the same id (SYS03). Read-only."""
        key = (coalesce_key or "").strip()
        sid = (session_id or "").strip()
        row = (
            self._conn()
            .execute(
                "SELECT payload, producer_turn_id FROM mesh_tasks WHERE id = ? "
                "AND COALESCE(queue_protocol, 0) = 0",
                (key,),
            )
            .fetchone()
        )
        if row is not None and row["producer_turn_id"]:
            return str(row["producer_turn_id"])
        return producer_turn_id(key, sid, _token_attempt(row["payload"] if row else None))

    def producer_token_attempt(self, token_id: str, session_id: str, payload: Any) -> int:
        """[A82 Stage 4c rework] The attempt to admit NEXT for an unlinked token:
        the durable payload counter, but never one whose turn (this session's
        automation scope, key ``<token>#<n>``) already ended — so a garbled or
        lost counter converges instead of replaying a terminal turn forever.
        One range read on the idempotency index."""
        from .turn_queue import TERMINAL_STATUSES

        attempt = _token_attempt(payload)
        rows = (
            self._conn()
            .execute(
                "SELECT idempotency_key, status FROM mesh_tasks "
                "WHERE queue_protocol = 1 AND idempotency_scope = ? "
                "AND idempotency_key >= ? AND idempotency_key < ?",
                (f"automation:{session_id}:continuation", f"{token_id}#", f"{token_id}$"),
            )
            .fetchall()
        )
        for r in rows:
            if r["status"] not in TERMINAL_STATUSES:
                continue
            try:
                attempt = max(attempt, int(str(r["idempotency_key"]).rsplit("#", 1)[1]) + 1)
            except (IndexError, ValueError):
                continue
        return attempt

    def continuation_token_for_turn(self, turn_id: str) -> dict[str, Any] | None:
        """The continuation token still LINKED (unfinalized) to ``turn_id``, with
        its payload decoded, or None. Served by the partial link index."""
        row = (
            self._conn()
            .execute(
                "SELECT * FROM mesh_tasks INDEXED BY idx_mesh_tasks_producer_link "
                "WHERE producer_turn_id = ? AND status = 'claimed'",
                (turn_id,),
            )
            .fetchone()
        )
        if row is None:
            return None
        out = dict(row)
        out["payload"] = _token_payload(out.get("payload"))
        return out

    def reconcile_heartbeat_finalizers(self, limit: int = 25) -> list[dict[str, Any]]:
        """[A82 Stage 4d] Durable finalization of cache-heartbeat leases linked
        to a managed heartbeat turn that reached a terminal outcome — the
        restart-safe completion path (no in-memory finalizer; design §7).

        Per lease, ONE transaction (`_finalize_heartbeat_lease`): CAS the lease
        ``claimed``→``completed`` fenced to the linked turn and, only when THIS
        call won the CAS and the turn actually ran (completed / failed), apply
        the controller transition (beat counted, circuit / stop rules as
        legacy). Withdrawn (expired / obsolete / session close), cancelled
        (operator stop) and node-offline turns complete the lease with NO beat.
        A re-run converges (the CAS is lost ⇒ nothing is counted twice).
        Bounded, served by the partial link index. Returns the leases finalized
        by THIS call. Raises on a read error; a per-lease write error is logged
        and retried next call."""
        from .turn_queue import TERMINAL_STATUSES

        placeholders = ",".join("?" * len(TERMINAL_STATUSES))
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT t.id AS token_id, t.payload AS token_payload,
                   t.producer_turn_id AS turn_id, x.status AS turn_status,
                   x.result AS turn_result, x.session_id AS session_id
            FROM mesh_tasks t INDEXED BY idx_mesh_tasks_producer_link
            JOIN mesh_tasks x ON x.id = t.producer_turn_id
            WHERE t.producer_turn_id IS NOT NULL AND t.status = 'claimed'
              AND t.action = ? AND x.status IN ({placeholders})
            LIMIT ?
            """,
                (CACHE_HEARTBEAT_ACTION, *TERMINAL_STATUSES, int(limit)),
            )
            .fetchall()
        )
        done: list[dict[str, Any]] = []
        for r in rows:
            try:
                item = self._finalize_heartbeat_lease(
                    str(r["token_id"]),
                    str(r["turn_id"]),
                    str(r["turn_status"]),
                    _token_payload(r["token_payload"]),
                    _token_payload(r["turn_result"]),
                    str(r["session_id"] or ""),
                )
            except Exception as e:  # noqa: BLE001 — stays linked; next call re-runs
                logger.warning(
                    "event=heartbeat_finalize_failed lease=%s turn=%s err=%s",
                    r["token_id"],
                    r["turn_id"],
                    e,
                )
                continue
            if item is not None:
                done.append(item)
        return done

    def _finalize_heartbeat_lease(
        self,
        lease_id: str,
        turn_id: str,
        turn_status: str,
        payload: dict[str, Any],
        result: dict[str, Any],
        session_id: str,
    ) -> dict[str, Any] | None:
        heartbeat_id = str(payload.get("heartbeat_id") or "")
        beat = turn_status in ("completed", "failed")
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        cache_read = int(usage.get("cache_read_input_tokens") or usage.get("cache_read") or 0)
        cache_creation = int(
            usage.get("cache_creation_input_tokens") or usage.get("cache_creation") or 0
        )
        if beat and cache_read <= 0 and cache_creation <= 0 and session_id:
            evidence = self.cache_evidence_for_task(session_id, turn_id)
            if evidence:
                cache_read = int(evidence.get("cache_read_tokens") or 0)
                cache_creation = int(evidence.get("cache_creation_tokens") or 0)
        success = turn_status == "completed" and bool(result.get("success", True))
        lease_result = json.dumps(
            {
                "heartbeat_id": heartbeat_id,
                "wake_task_id": turn_id,
                "turn_id": turn_id,
                "turn_status": turn_status,
                "beat": beat,
                "success": success,
                "cache_read_tokens": cache_read,
                "cache_creation_tokens": cache_creation,
            }
        )
        now = _now()
        with self._managed_write("finalize_heartbeat_lease") as conn:
            conn.execute(
                """
                UPDATE mesh_tasks
                SET status = 'completed', result = ?, completed_at = ?, updated_at = ?
                WHERE id = ? AND status = 'claimed' AND producer_turn_id = ?
                  AND action = ? AND COALESCE(queue_protocol, 0) = 0
                """,
                (lease_result, now, now, lease_id, turn_id, CACHE_HEARTBEAT_ACTION),
            )
            if conn.execute("SELECT changes()").fetchone()[0] == 0:
                return None
            hb = (
                conn.execute(
                    "SELECT * FROM session_cache_heartbeats WHERE id = ?",
                    (heartbeat_id,),
                ).fetchone()
                if beat and heartbeat_id
                else None
            )
            if hb is not None:
                self._apply_cache_heartbeat_result(
                    conn,
                    dict(hb),
                    turn_id,
                    success=success,
                    output=str(result.get("output") or ""),
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_creation,
                    error_class=str(result.get("error_class") or ""),
                )
        return {
            "lease_id": lease_id,
            "turn_id": turn_id,
            "turn_status": turn_status,
            "heartbeat_id": heartbeat_id,
            "beat": hb is not None,
        }

    # ------------------------------------------------------------------ #
    # [A82 Stage 4e] Producer 5 (quota / transient retry) + producer 7
    # (Manager respawn): durable pause marks, the A/B/R rule, supersede,
    # the retry / respawn token finalizer and the respawn binding.
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    # [A84 carry (o)] Case completion-outbox read / drain surface.
    # ------------------------------------------------------------------ #
    def pending_for(
        self,
        recipient_session_id: str,
        *,
        case_id: str | None = None,
        exact_case: bool = False,
        limit: int = _agent_inbox.PENDING_LIMIT,
    ) -> "_agent_inbox.PendingView":
        """[A104 I3] THE read of "what is waiting for this agent" — see
        :func:`src.control.agent_inbox.pending_for`."""
        return _agent_inbox.pending_for(
            self._conn(),
            recipient_session_id,
            case_id=case_id,
            exact_case=exact_case,
            limit=limit,
        )

    def mesh_reply_previews(
        self, requester: str, task_ids: list[str]
    ) -> list[tuple[str, str, str]]:
        """Bounded text from this requester's completed standalone mesh turns."""
        ids = task_ids[:32]
        if not ids:
            return []
        with self.read_snapshot(budget_sec=1.0):
            rows = (
                self._conn()
                .execute(
                    "SELECT id, status, "
                    "substr(COALESCE(result ->> '$.output', error, ''), 1, 768) AS preview "
                    "FROM mesh_tasks WHERE sender_session_id = ? "
                    "AND (turn_source = 'agent' OR turn_kind = 'capacity') "
                    "AND flow_run_id IS NULL "
                    f"AND id IN ({','.join('?' for _ in ids)}) ORDER BY completed_at, id",
                    (requester, *ids),
                )
                .fetchall()
            )
        return [(row["id"], row["status"], row["preview"]) for row in rows]

    def explicit_requester_problem(
        self,
        requester_session_id: str,
        target_session_id: str,
        case_id: str | None,
    ) -> str | None:
        """[A104 R1] Why a SELF-ASSERTED requester id cannot be trusted, or None.

        The id rides the requesting agent's process env, which can be stale (the
        SDK env filter keeps a worker process's own ``SESSION_ID``). Valid only if
        it is an open session, not the target, and — for a Case dispatch — a member
        of that Case; for a Case-less dispatch it must be executing a turn right now
        (only an executing agent can call a tool)."""
        if not requester_session_id or requester_session_id == target_session_id:
            return "self_or_empty"
        conn = self._conn()
        row = conn.execute(
            "SELECT status FROM sessions WHERE session_id = ?",
            (requester_session_id,),
        ).fetchone()
        if row is None:
            return "unknown_session"
        if (row["status"] or "") in ("closed", "cancelled"):
            return "closed_session"
        if case_id:
            member = conn.execute(
                "SELECT 1 FROM flow_links WHERE flow_run_id = ? AND entity_type = 'session' "
                "AND entity_id = ? LIMIT 1",
                (case_id, requester_session_id),
            ).fetchone()
            return None if member is not None else "not_a_case_member"
        executing = conn.execute(
            "SELECT 1 FROM mesh_tasks WHERE session_id = ? AND queue_protocol = 1 "
            "AND status IN ('claimed', 'running') LIMIT 1",
            (requester_session_id,),
        ).fetchone()
        return None if executing is not None else "not_executing"

    def resolve_dispatch_requester(self, case_id: str, target_session_id: str) -> str | None:
        """[A104 R1] Requester of a dispatch that carries no explicit requester id
        (an un-redeployed ``mcp_manager``): the member session of ``case_id`` that
        is EXECUTING a turn right now — only an executing agent can call a tool —
        excluding the target and any session whose executing turn is itself a
        dispatched/requested child. Exactly one candidate or None: never a guess,
        never a role read."""
        if not case_id:
            return None
        rows = (
            self._conn()
            .execute(
                "SELECT DISTINCT t.session_id FROM flow_links l "
                "JOIN mesh_tasks t ON t.session_id = l.entity_id "
                "WHERE l.flow_run_id = ? AND l.entity_type = 'session' "
                "AND t.queue_protocol = 1 AND t.status IN ('claimed', 'running') "
                "AND t.session_id != ? AND t.sender_session_id IS NULL "
                "AND COALESCE(json_extract(t.payload, '$.metadata.source'), '') != 'automation_session' "
                "LIMIT 2",
                (case_id, target_session_id or ""),
            )
            .fetchall()
        )
        return str(rows[0]["session_id"]) if len(rows) == 1 else None

    def inbox_ready_recipients(
        self, limit: int = _agent_inbox.PENDING_LIMIT
    ) -> list[tuple[str, str | None]]:
        """[A104] (recipient, case) pairs with a deliverable message (backoff elapsed)."""
        return _agent_inbox.ready_recipients(self._conn(), _now(), limit)

    def inbox_waiting_for(self, session_ids: list[str]) -> dict[str, bool]:
        """[A104] Batched ``pending_for(sid).waiting()`` for a session list."""
        return _agent_inbox.waiting_for(self._conn(), list(session_ids))

    def inbox_rounds_used(self, case_id: str) -> int:
        return _agent_inbox.rounds_used(self._conn(), case_id)

    def inbox_successor(self, session_id: str) -> str | None:
        return _agent_inbox.successor_of(self._conn(), session_id)

    def inbox_readdress(self, from_session_id: str, to_session_id: str, case_id: str | None) -> int:
        with self._write() as conn:
            return _agent_inbox.readdress(conn, from_session_id, to_session_id, case_id, _now())

    def inbox_awaits_seat_respawn(self, session_id: str) -> bool:
        return _agent_inbox.awaits_seat_respawn(self._conn(), session_id)

    def inbox_end_unavailable_assignment_checkpoints(
        self, session_id: str, case_id: str | None
    ) -> None:
        with self._managed_write("end_unavailable_assignment_checkpoints") as conn:
            now = _now()
            ended = _agent_inbox.end_unavailable_assignment_checkpoints(
                conn, session_id, case_id, now
            )
            for assignment_id in ended:
                row = conn.execute(
                    "UPDATE delegated_assignments SET state='unresolved', issue='worker_unavailable', updated_at=? "
                    "WHERE assignment_id=? AND worker_session_id=? AND state IN ('continuing','unresolved') RETURNING *",
                    (now, assignment_id, session_id),
                ).fetchone()
                if row is not None:
                    _agent_inbox.enqueue_assignment(
                        conn,
                        row,
                        _assignment.PROGRESS,
                        f"{row['active_turn_id']}-unavailable",
                        "worker_unavailable",
                        now,
                    )

    def inbox_follow_case_rebind(self, case_id: str) -> int:
        """[A104 D4] Withdraw queued wakes stranded on a replaced Manager seat
        (their messages return, refunded) and move the Case's pending messages
        of replaced seat holders to the current one. Returns rows moved."""
        conn = self._conn()
        stranded = _agent_inbox.rebound_wake_turns(conn, case_id)
        for turn_id in stranded:
            try:
                self.withdraw_turn(turn_id, actor="scheduler:obsolete:manager_rebound")
            except TurnQueueError:
                pass  # raced (activated / withdrawn): settlement owns it
        if not stranded and not _agent_inbox.has_rebound_pending(conn, case_id):
            return 0  # the steady state: no write lock taken
        with self._write() as conn:
            return _agent_inbox.follow_case_rebind(conn, case_id, _now())

    def inbox_kill_case(self, case_id: str, reason: str) -> int:
        with self._write() as conn:
            return _agent_inbox.kill_case(conn, case_id, reason, _now())

    def inbox_kill_recipient(self, session_id: str, case_id: str | None, reason: str) -> list[str]:
        with self._write() as conn:
            return _agent_inbox.kill_recipient(conn, session_id, case_id, reason, _now())

    def inbox_sweep_settled(self) -> "_agent_inbox.SettleResult":
        with self._write() as conn:
            return _agent_inbox.sweep_settled(conn, _now())

    def inbox_unalerted_dead(self, limit: int = 50) -> list["_agent_inbox.InboxMessage"]:
        return _agent_inbox.unalerted_dead(self._conn(), limit)

    def inbox_mark_alerted(self, message_ids: list[str]) -> int:
        with self._write() as conn:
            return _agent_inbox.mark_alerted(conn, list(message_ids), _now())

    def inbox_arm_filter(
        self, case_id: str, filter_id: str, condition: str, member_task_ids: list[str]
    ) -> None:
        with self._write() as conn:
            _agent_inbox.arm_filter(
                conn, case_id, filter_id, condition, list(member_task_ids), _now()
            )

    def inbox_list_filters(self, case_id: str) -> list[dict[str, Any]]:
        return _agent_inbox.list_filters(self._conn(), case_id)

    def pending_retry_pauses(self, limit: int = 25) -> list[dict[str, Any]]:
        """Failed managed Case turns marked (in their completion txn) for the
        Case-pause recorder. Bounded; served by the partial index."""
        rows = (
            self._conn()
            .execute(
                "SELECT * FROM mesh_tasks INDEXED BY idx_mesh_tasks_retry_pause "
                "WHERE retry_pause_state = 'pending' LIMIT ?",
                (int(limit),),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def mark_retry_pause_done(self, task_id: str) -> bool:
        """CAS a pause mark ``pending``→``done`` (the recorder ran). Raises."""
        with self._managed_write("mark_retry_pause_done") as conn:
            conn.execute(
                "UPDATE mesh_tasks SET retry_pause_state = 'done', updated_at = ? "
                "WHERE id = ? AND retry_pause_state = 'pending'",
                (_now(), task_id),
            )
            return conn.execute("SELECT changes()").fetchone()[0] > 0

    # ------------------------------------------------------------------ #
    # [A84] Managed-completion effects outbox (mesh_tasks.effects_state):
    # 'pending' (marked in the terminal txn) → 'notifying' (notify fence) →
    # 'notified' → 'done' | 'failed'. Drained by the gateway consumer.
    # ------------------------------------------------------------------ #
    _PENDING_EFFECTS_SQL = (
        "SELECT id FROM mesh_tasks INDEXED BY idx_mesh_tasks_turn_effects "
        "WHERE effects_state IN ('pending', 'notifying', 'notified', 'telemetry') "
        "ORDER BY completed_at LIMIT ?"
    )

    def pending_turn_effects(self, limit: int = 25) -> list[str]:
        """Ids of terminal managed turns with effects outstanding, oldest
        completion first. Bounded; served by the partial index (ids only, so a
        batch never loads large result bodies)."""
        rows = self._conn().execute(self._PENDING_EFFECTS_SQL, (int(limit),)).fetchall()
        return [str(r[0]) for r in rows]

    def transition_turn_effects(
        self,
        task_id: str,
        from_state: str,
        to_state: str,
        *,
        error: str | None = None,
        bump_attempts: bool = False,
        fence: str | None = None,
        new_fence: str | None = None,
    ) -> bool:
        """CAS ``effects_state`` ``from_state``→``to_state`` (optionally
        recording ``error`` and counting a failed attempt). ``fence`` also
        requires the row to still carry that notify fence (only its holder
        may move it); ``new_fence`` stamps one (taking the fence). True iff
        this call moved the row. Raises on a DB error."""
        with self._managed_write("transition_turn_effects") as conn:
            conn.execute(
                "UPDATE mesh_tasks SET effects_state = ?, "
                "effects_error = COALESCE(?, effects_error), "
                "effects_attempts = effects_attempts + ?, "
                "effects_fence = COALESCE(?, effects_fence), updated_at = ? "
                "WHERE id = ? AND effects_state = ? AND (? IS NULL OR effects_fence = ?)",
                (
                    to_state,
                    (error or None) and str(error)[:2000],
                    1 if bump_attempts else 0,
                    new_fence,
                    _now(),
                    task_id,
                    from_state,
                    fence,
                    fence,
                ),
            )
            return conn.execute("SELECT changes()").fetchone()[0] > 0

    def record_turn_effects_failure(
        self, task_id: str, error: str, max_attempts: int
    ) -> str | None:
        """[A84 review F4] Count one failed pass of a row whose processing
        raised outside the per-effect containment (garbled row, read error).
        At ``max_attempts`` it ends ``failed`` (visible; it leaves the index,
        so poisoned rows cannot starve newer ones). A fenced ``notifying`` row
        is never touched (its send may be in flight). Returns the new state."""
        with self._managed_write("record_turn_effects_failure") as conn:
            conn.execute(
                "UPDATE mesh_tasks SET effects_attempts = effects_attempts + 1, "
                "effects_error = ?, updated_at = ?, effects_state = CASE "
                "WHEN effects_attempts + 1 >= ? THEN 'failed' ELSE effects_state END "
                "WHERE id = ? AND effects_state IN ('pending', 'notified', 'telemetry')",
                (str(error)[:2000], _now(), int(max_attempts), task_id),
            )
            row = conn.execute(
                "SELECT effects_state FROM mesh_tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            return str(row[0]) if row and row[0] is not None else None

    def project_turn_session(
        self,
        session_id: str,
        task_id: str,
        *,
        entry: dict[str, Any],
        summary: str,
        files_modified: list[str],
        artifact_path: str | None = None,
        session_status: str | None = None,
    ) -> bool:
        """[A84] Field-scoped, idempotent session projection of a managed turn
        (the legacy ``_task_worker`` session update, without a whole-row save):
        appends ``entry`` to ``task_history`` once per task id (last 20 kept)
        and, only while this turn is the session's latest completion
        (``last_task_id``), sets the last-result preview fields.
        [A82 Stage 8a] ...and the terminal session badge ``session_status``
        (legacy ``_session_status_after_result`` parity: a failed turn shows
        needs-attention) — only ``awaiting_input``/``error``, never over a
        closed or operator-stopped (``cancelled``) session. Raises."""
        with self._managed_write("project_turn_session") as conn:
            row = conn.execute(
                "SELECT task_history, last_task_id FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return False
            try:
                history = json.loads(row["task_history"] or "[]")
            except (TypeError, ValueError):
                history = []
            if not isinstance(history, list):
                history = []
            if not any(isinstance(h, dict) and h.get("task_id") == task_id for h in history):
                history = (history + [entry])[-20:]
            sets = ["task_history = ?", "updated_at = ?"]
            params: list[Any] = [json.dumps(history), _now()]
            if str(row["last_task_id"] or "") == task_id:
                sets += [
                    "last_result_summary = ?",
                    "last_summary = ?",
                    "last_files_modified = ?",
                    "last_artifact_path = COALESCE(?, last_artifact_path)",
                ]
                params += [summary, summary, json.dumps(files_modified), artifact_path]
                if session_status in ("awaiting_input", "error"):
                    # Never BUSY (queued is not busy) and never `cancelled`: on
                    # an enrolled session that status is the operator-stop
                    # gate of activation, owned by the stop/hold path.
                    sets.append(
                        "status = CASE WHEN status IN ('closed', 'cancelled') "
                        "THEN status ELSE ? END"
                    )
                    params.append(session_status)
            conn.execute(
                f"UPDATE sessions SET {', '.join(sets)} WHERE session_id = ?",
                params + [session_id],
            )
            return True

    def decide_retry(self, **kw: Any) -> "Any":
        """The pure A/B/R rule (``turn_queue.decide_retry``)."""
        from .turn_queue import decide_retry

        return decide_retry(**kw)

    def retry_decision(
        self,
        session_id: str,
        failed_task_id: str,
        *,
        pause_eligible: bool = True,
        held: bool = False,
    ) -> "Any":
        """A/B/R decision for failed turn A of ``session_id`` from the ledger:
        B = the session's real (non-automation) managed turns accepted AFTER A
        (queue sequence; creation time when A is a legacy row) that were not
        withdrawn / cancelled — whether still waiting or already run (an
        intervening manual recovery). A missing A is not retryable."""
        from .turn_queue import decide_retry

        conn = self._conn()
        a = conn.execute(
            "SELECT status, queue_protocol, queue_sequence, created_at "
            "FROM mesh_tasks WHERE id = ?",
            (failed_task_id,),
        ).fetchone()
        if a is None:
            return decide_retry(
                failed_task_id=failed_task_id,
                earlier_waiting=[],
                pause_eligible=pause_eligible,
                failed_status="missing",
                held=held,
            )
        if int(a["queue_protocol"] or 0) == 1 and a["queue_sequence"] is not None:
            after, value = "queue_sequence > ?", int(a["queue_sequence"])
        else:
            after, value = "created_at > ?", str(a["created_at"] or "")
        rows = conn.execute(
            f"""
            SELECT id FROM mesh_tasks
            WHERE session_id = ? AND queue_protocol = 1 AND turn_source != 'system'
              AND status NOT IN ('withdrawn', 'cancelled') AND id != ? AND {after}
            ORDER BY queue_sequence LIMIT 20
            """,
            ((session_id or "").strip(), failed_task_id, value),
        ).fetchall()
        return decide_retry(
            failed_task_id=failed_task_id,
            earlier_waiting=[r["id"] for r in rows],
            pause_eligible=pause_eligible,
            failed_status=str(a["status"] or ""),
            held=held,
        )

    def _close_retry_pause(
        self,
        conn: sqlite3.Connection,
        case_id: str,
        pause_type: str,
        pause_event_id: int | None,
        payload: dict[str, Any],
        now: str,
        *,
        manual: bool = False,
    ) -> int | None:
        """Inside the caller's txn: append the pause-closing event iff the Case
        is open and the pause named by ``pause_event_id`` is still the current
        one (``manual``: a quota resume with no pause — the resume accounting
        event is appended while the Case is open). Returns the event id."""
        close_event, family = RETRY_PAUSE_EVENTS[pause_type]
        case = conn.execute(
            "SELECT status FROM flow_runs WHERE flow_run_id = ?",
            (case_id,),
        ).fetchone()
        if case is None or (case["status"] or "") in self._CLOSED_STATUSES:
            return None
        if not manual:
            ph = ",".join("?" * len(family))
            newest = conn.execute(
                f"SELECT id, event_type FROM flow_events WHERE flow_run_id = ? "
                f"AND event_type IN ({ph}) ORDER BY id DESC LIMIT 1",
                (case_id, *family),
            ).fetchone()
            if newest is None or pause_event_id is None or int(newest["id"]) != int(pause_event_id):
                return None
        cur = conn.execute(
            """
            INSERT INTO flow_events (
                flow_run_id, event_type, actor, from_state, to_state,
                entity_type, entity_id, payload_json, created_at
            ) VALUES (?, ?, 'system', NULL, NULL, 'session', ?, ?, ?)
            """,
            (
                case_id,
                close_event,
                payload.get("session_id") or payload.get("resumed_session_id"),
                json.dumps(payload),
                now,
            ),
        )
        return int(cur.lastrowid)

    def supersede_retry_obligation(
        self,
        token_id: str,
        *,
        case_id: str,
        pause_type: str,
        pause_event_id: int | None,
        outcome: str,
        payload: dict[str, Any],
    ) -> bool:
        """A/B/R ``supersede`` / ``drop`` in ONE transaction: the (unlinked)
        retry token is consumed with ``outcome`` AND — only if that pause is
        still current — the pause is closed. Both or neither. A lost CAS (the
        token is linked or finalized) writes nothing and returns False."""
        now = _now()
        body = dict(payload, outcome=outcome)
        with self._managed_write("supersede_retry_obligation") as conn:
            conn.execute(
                """
                UPDATE mesh_tasks
                SET status = 'completed', result = ?, completed_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending' AND producer_turn_id IS NULL
                  AND COALESCE(queue_protocol, 0) = 0 AND action IN (?, ?)
                """,
                (json.dumps(body), now, now, token_id, *RETRY_TOKEN_ACTIONS),
            )
            if conn.execute("SELECT changes()").fetchone()[0] == 0:
                return False
            self._close_retry_pause(conn, case_id, pause_type, pause_event_id, body, now)
        return True

    _RECOVERY_OUTCOME = {
        "completed": "retried",
        "failed": "retry_failed",
        "failed_node_offline": "retry_failed",
        "cancelled": "retry_cancelled",
        "withdrawn": "retry_withdrawn",
    }

    def reconcile_recovery_finalizers(self, limit: int = 25) -> list[dict[str, Any]]:
        """Durable finalization of retry (producer 5) and respawn (producer 7)
        tokens linked to a managed turn that reached a terminal outcome — the
        restart-safe completion path (no in-memory finalizer; design §7).

        Per token ONE transaction: CAS the token ``claimed``→``completed``
        fenced to the linked turn; for a retry token the CAS winner also closes
        the pause it was retrying (only if still current and the Case open) —
        the pause is cleared at R's terminal commit, never at enqueue. Every
        terminal outcome consumes a retry obligation (a cancelled / withdrawn R
        is never re-run). Bounded, served by the partial link index; a per-token
        error is logged and retried next call."""
        from .turn_queue import TERMINAL_STATUSES

        placeholders = ",".join("?" * len(TERMINAL_STATUSES))
        actions = (*RETRY_TOKEN_ACTIONS, RESPAWN_ACTION)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT t.id AS token_id, t.action AS action, t.payload AS token_payload,
                   t.producer_turn_id AS turn_id, x.status AS turn_status,
                   x.session_id AS session_id
            FROM mesh_tasks t INDEXED BY idx_mesh_tasks_producer_link
            JOIN mesh_tasks x ON x.id = t.producer_turn_id
            WHERE t.producer_turn_id IS NOT NULL AND t.status = 'claimed'
              AND t.action IN (?, ?, ?) AND x.status IN ({placeholders})
            LIMIT ?
            """,
                (*actions, *TERMINAL_STATUSES, int(limit)),
            )
            .fetchall()
        )
        done: list[dict[str, Any]] = []
        for r in rows:
            try:
                item = self._finalize_recovery_token(
                    str(r["token_id"]),
                    str(r["action"]),
                    str(r["turn_id"]),
                    str(r["turn_status"]),
                    _token_payload(r["token_payload"]),
                    str(r["session_id"] or ""),
                )
            except Exception as e:  # noqa: BLE001 — stays linked; next call re-runs
                logger.warning(
                    "event=recovery_finalize_failed token=%s turn=%s err=%s",
                    r["token_id"],
                    r["turn_id"],
                    e,
                )
                continue
            if item is not None:
                done.append(item)
        return done

    def _finalize_recovery_token(
        self,
        token_id: str,
        action: str,
        turn_id: str,
        turn_status: str,
        payload: dict[str, Any],
        session_id: str,
    ) -> dict[str, Any] | None:
        now = _now()
        outcome = self._RECOVERY_OUTCOME.get(turn_status, turn_status)
        case_id = str(payload.get("case_id") or "")
        body = {
            "turn_id": turn_id,
            "turn_status": turn_status,
            "outcome": outcome,
            "session_id": session_id,
        }
        closed: int | None = None
        with self._managed_write("finalize_recovery_token") as conn:
            conn.execute(
                """
                UPDATE mesh_tasks
                SET status = 'completed', result = ?, completed_at = ?, updated_at = ?
                WHERE id = ? AND status = 'claimed' AND producer_turn_id = ?
                  AND action = ? AND COALESCE(queue_protocol, 0) = 0
                """,
                (json.dumps(body), now, now, token_id, turn_id, action),
            )
            if conn.execute("SELECT changes()").fetchone()[0] == 0:
                return None
            if action in RETRY_TOKEN_ACTIONS and case_id:
                pause_type = "quota" if action == QUOTA_RESUME_ACTION else "transient"
                event = {
                    "paused_task_id": payload.get("paused_task_id"),
                    "attempt": payload.get("attempt"),
                    "outcome": outcome,
                    "turn_id": turn_id,
                    "turn_status": turn_status,
                    "session_id": session_id,
                }
                if pause_type == "quota":
                    event.update(
                        {
                            "mode": "in_place",
                            "actor": payload.get("actor"),
                            "resumed_session_id": session_id,
                        }
                    )
                closed = self._close_retry_pause(
                    conn,
                    case_id,
                    pause_type,
                    payload.get("pause_event_id"),
                    event,
                    now,
                    manual=pause_type == "quota" and payload.get("pause_event_id") is None,
                )
        return {
            "token_id": token_id,
            "action": action,
            "turn_id": turn_id,
            "turn_status": turn_status,
            "outcome": outcome,
            "case_id": case_id,
            "pause_closed": closed is not None,
        }

    def record_respawn_link(
        self,
        token_id: str,
        *,
        case_id: str,
        new_session_id: str,
        dead_session_id: str | None = None,
        generation: int = 0,
        node_id: str | None = None,
    ) -> str | None:
        """[Producer 7] The DURABLE new-session link of a Manager respawn, ONE
        convergent transaction (a re-run converges; raises on DB error):
        the Case's ``manager`` session link (unique ⇒ get-or-create), the new
        session's Case affiliation (role manager), ``case.manager_respawned``
        once per (Case, new session), and the respawn token's payload naming
        the new session. Returns the new session id, or None when a concurrent
        Case closure leaves no seat to fill and the unused session is closed."""
        now = _now()
        sid = (new_session_id or "").strip()
        with self._managed_write("record_respawn_link") as conn:
            tok = conn.execute(
                "SELECT payload, status FROM mesh_tasks WHERE id = ? AND action = ? "
                "AND COALESCE(queue_protocol, 0) = 0",
                (token_id, RESPAWN_ACTION),
            ).fetchone()
            if tok is None:
                raise TurnNotFoundError("no respawn token", task_id=token_id)
            if token_id != respawn_task_id(case_id, generation):
                raise OwnershipConflictError("respawn token generation mismatch", task_id=token_id)
            token_payload = _token_payload(tok["payload"])
            if (
                token_payload.get("case_id") not in (None, case_id)
                or token_payload.get("dead_session_id") not in (None, dead_session_id)
                or token_payload.get("generation") not in (None, int(generation))
            ):
                raise OwnershipConflictError("respawn token binding changed", task_id=token_id)
            case = conn.execute(
                "SELECT status FROM flow_runs WHERE flow_run_id = ?",
                (case_id,),
            ).fetchone()
            if case is None or (case["status"] or "") in self._CLOSED_STATUSES:
                unused = conn.execute(
                    "SELECT 1 FROM sessions WHERE session_id = ? AND status = 'idle' "
                    "AND current_case_id IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM flow_links WHERE entity_type = 'session' "
                    "AND entity_id = ? AND role = 'manager')",
                    (sid, sid),
                ).fetchone()
                if unused is not None:
                    self._close_session_turns(conn, sid, "respawn_case_closed", now)
                return None
            manager = conn.execute(
                "SELECT entity_id FROM flow_links WHERE flow_run_id = ? "
                "AND entity_type = 'session' AND role = 'manager' "
                "ORDER BY id DESC LIMIT 1",
                (case_id,),
            ).fetchone()
            if manager is None or str(manager["entity_id"]) not in (dead_session_id, sid):
                raise OwnershipConflictError(
                    "Case Manager was rebound during respawn", case_id=case_id
                )
            if manager["entity_id"] == dead_session_id:
                old = conn.execute(
                    "SELECT turn_queue_hold, status, driver_status FROM sessions WHERE session_id = ?",
                    (dead_session_id,),
                ).fetchone()
                if old is not None and old["turn_queue_hold"] == "operator_stop":
                    raise OwnershipConflictError(
                        "dead Manager was stopped during respawn", case_id=case_id
                    )
                if (
                    generation < 0
                    and old is not None
                    and old["status"] not in ("closed", "cancelled")
                    and not (old["status"] == "error" and old["driver_status"] == "lost")
                ):
                    raise OwnershipConflictError(
                        "Manager came back before operator respawn", case_id=case_id
                    )
            _refuse_restricted_manager(conn, sid)
            conn.execute(
                "UPDATE sessions SET current_case_id = ?, case_role = 'manager', "
                "continued_from = COALESCE(continued_from, ?), "
                "updated_at = ? WHERE session_id = ?",
                (case_id, dead_session_id or None, now, sid),
            )
            if conn.execute("SELECT changes()").fetchone()[0] == 0:
                raise TurnNotFoundError("respawned session row missing", session_id=sid)
            conn.execute(
                """
                INSERT OR IGNORE INTO flow_links (
                    flow_run_id, entity_type, entity_id, role, created_at, created_by,
                    metadata_json
                ) VALUES (?, 'session', ?, 'manager', ?, 'system', NULL)
                """,
                (case_id, sid, now),
            )
            # [A104 D4] Lineage is recorded (continued_from above) and the dead
            # Manager's pending messages of this Case follow the rebind.
            _agent_inbox.follow_case_rebind(conn, case_id, now)
            seen = conn.execute(
                "SELECT id FROM flow_events WHERE flow_run_id = ? AND event_type = "
                "'case.manager_respawned' AND entity_type = 'session' AND entity_id = ? LIMIT 1",
                (case_id, sid),
            ).fetchone()
            if seen is None:
                conn.execute(
                    """
                    INSERT INTO flow_events (
                        flow_run_id, event_type, actor, from_state, to_state,
                        entity_type, entity_id, payload_json, created_at
                    ) VALUES (?, 'case.manager_respawned', 'system', NULL, NULL,
                              'session', ?, ?, ?)
                    """,
                    (
                        case_id,
                        sid,
                        json.dumps(
                            {
                                "reason": "manager_session_dead",
                                "dead_session_id": dead_session_id,
                                "generation": int(generation),
                                "node_id": node_id,
                                "managed": True,
                            }
                        ),
                        now,
                    ),
                )
            payload = _token_payload(tok["payload"])
            if payload.get("new_session_id") != sid:
                payload.update({"new_session_id": sid, "case_id": case_id})
                conn.execute(
                    "UPDATE mesh_tasks SET payload = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(payload), now, token_id),
                )
        return sid

    def record_manager_unavailable(self, case_id: str, session_id: str | None) -> bool:
        """Record a strand once for a seat that still belongs to an open Case."""
        with self._managed_write("record_manager_unavailable") as conn:
            case = conn.execute(
                "SELECT status FROM flow_runs WHERE flow_run_id = ?", (case_id,)
            ).fetchone()
            if case is None or case["status"] in self._CLOSED_STATUSES:
                return False
            if _case_latest_manager(conn, case_id) != session_id:
                return False
            existing = conn.execute(
                "SELECT 1 FROM flow_events WHERE flow_run_id = ? "
                "AND event_type = 'case.manager_unavailable' AND entity_id IS ? LIMIT 1",
                (case_id, session_id),
            ).fetchone()
            if existing is not None:
                return False
            conn.execute(
                "INSERT INTO flow_events (flow_run_id, event_type, actor, entity_type, "
                "entity_id, payload_json, created_at) "
                "VALUES (?, 'case.manager_unavailable', 'system', 'session', ?, ?, ?)",
                (
                    case_id,
                    session_id,
                    json.dumps(
                        {"reason": "manager_session_unavailable", "manager_session_id": session_id}
                    ),
                    _now(),
                ),
            )
            return True

    def turn_held_by_case_rebind(self, task_id: str) -> bool:
        """[A82 Stage 4e review F2] True when the binding gate
        (``_MANAGED_CASE_BINDING_GATE_SQL``) holds managed row ``task_id``: its
        session was a Manager of the row's Case and a newer Manager link
        exists. The SAME predicate head selection exempts automation rows from,
        so activation revalidation withdraws exactly the rows the exemption
        admits (none is re-selected and found ineligible forever)."""
        row = (
            self._conn()
            .execute(
                f"SELECT NOT ({_MANAGED_CASE_BINDING_GATE_SQL}) AS held "
                "FROM mesh_tasks t WHERE t.id = ? AND t.queue_protocol = 1",
                (task_id,),
            )
            .fetchone()
        )
        return bool(row is not None and row["held"])

    def withdraw_rebound_automation(
        self,
        session_id: str,
        case_id: str,
        *,
        actor: str,
    ) -> list[str]:
        """[Producer 7] Withdraw the QUEUED Case automation turns (every
        automation kind: continuation wakes, retries, watched-job
        notifications, heartbeats) of a replaced Manager session for
        ``case_id`` — the 4c rebound rule applied at respawn, the same rule
        activation revalidation applies (``turn_held_by_case_rebind``). Human /
        operator / runtime turns are never touched. Each withdrawal is its own
        conditional txn (a withdrawn job notification leaves its 4d audit
        record in it); a raced row is skipped (activation revalidation still
        withdraws it). Their tokens are then finalized by the durable
        finalizers (continuation re-armed for the new Manager; a retry
        obligation consumed)."""
        from .turn_queue import TurnQueueError

        rows = (
            self._conn()
            .execute(
                """
            SELECT id, revision FROM mesh_tasks
            WHERE session_id = ? AND queue_protocol = 1 AND status = 'queued'
              AND turn_source = 'system' AND idempotency_scope LIKE 'automation:%'
              AND flow_run_id = ?
            """,
                ((session_id or "").strip(), case_id),
            )
            .fetchall()
        )
        out: list[str] = []
        for r in rows:
            try:
                if self.withdraw_turn(
                    str(r["id"]), int(r["revision"]), actor=actor, audit_reason="manager_rebound"
                ):
                    out.append(str(r["id"]))
            except TurnQueueError:
                continue
        return out

    def list_open_cases(
        self, limit: int = 200, *, include_protected: bool = True
    ) -> list[dict[str, Any]]:
        """[M3.4] Open (non-terminal) Cases — the Wake-Dispatcher's per-tick scan set.

        A Case is open while its ``status`` is NULL/'' or any non-terminal value
        (terminal = ``_CLOSED_STATUSES``). Read-only; newest first."""
        placeholders = ",".join("?" * len(self._CLOSED_STATUSES))
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT * FROM flow_runs
            WHERE COALESCE(status, '') NOT IN ({placeholders})
              AND (? OR protected_case = 0)
            ORDER BY created_at DESC LIMIT ?
            """,
                (*self._CLOSED_STATUSES, include_protected, limit),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def case_manager_session_id(self, flow_run_id: str) -> str | None:
        """[M3.4] The session bound to a Case as its Manager (the wake target), or
        None. Reads the authoritative ``flow_links`` (entity_type='session',
        role='manager'); the most recent such link wins."""
        row = (
            self._conn()
            .execute(
                """SELECT entity_id FROM flow_links
               WHERE flow_run_id = ? AND entity_type = 'session' AND role = 'manager'
               ORDER BY id DESC LIMIT 1""",
                (flow_run_id,),
            )
            .fetchone()
        )
        return (str(row["entity_id"] or "") or None) if row is not None else None

    def case_reason_evidence(self, flow_run_ids: list[str]) -> dict[str, CaseReasonEvidence]:
        """Status and independent latest pause facts, one SELECT per 500 IDs.

        Correlated bounded reads use the existing (flow_run_id, id) index, just
        like the single-Case pause helpers. No payload/history is materialized;
        a missing Case stays absent and NULL status keeps its open semantics.
        """
        ids: list[str] = sorted({cid for cid in flow_run_ids if cid})
        out: dict[str, CaseReasonEvidence] = {}
        for start in range(0, len(ids), 500):
            chunk: list[str] = ids[start : start + 500]
            marks: str = ",".join("?" for _ in chunk)
            rows = (
                self._conn()
                .execute(
                    f"""
                SELECT f.flow_run_id, f.status,
                       (SELECT e.event_type FROM flow_events e
                        WHERE e.flow_run_id=f.flow_run_id AND e.event_type IN
                            ('flow.quota_paused', 'flow.quota_resumed',
                             'flow.quota_pause_declined', 'case.manager_respawned')
                        ORDER BY e.id DESC LIMIT 1) AS quota_event,
                       (SELECT e.event_type FROM flow_events e
                        WHERE e.flow_run_id=f.flow_run_id AND e.event_type IN
                            ('flow.transient_paused', 'flow.transient_resumed',
                             'flow.transient_pause_exhausted', 'case.manager_respawned')
                        ORDER BY e.id DESC LIMIT 1) AS retry_event
                FROM flow_runs f WHERE f.flow_run_id IN ({marks})
                """,
                    chunk,
                )
                .fetchall()
            )
            for row in rows:
                out[str(row["flow_run_id"])] = CaseReasonEvidence(
                    status=row["status"],
                    quota_paused=row["quota_event"] == "flow.quota_paused",
                    retry_paused=row["retry_event"] == "flow.transient_paused",
                )
        return out

    def case_quota_pause(self, flow_run_id: str) -> dict[str, Any] | None:
        """[quota-resume] The Case's OPEN quota pause, or None.

        A pause opens with ``flow.quota_paused`` (written when a Manager turn on
        this Case died on ``usage_limit``) and closes with the next
        ``flow.quota_resumed`` / ``flow.quota_pause_declined`` /
        ``case.manager_respawned`` — a Case that already got a Manager back, or
        whose resume the operator declined, is no longer waiting on quota. Reading
        it back off the append-only ledger (rather than a new status column)
        keeps the pause on the same substrate as every other Case fact and makes
        it survive a gateway restart for free.

        ONE bounded query over the three relevant event types, newest first —
        deliberately not ``list_flow_events`` (which is ``ORDER BY id ASC LIMIT
        500``, i.e. the OLDEST 500 events: on a long-running Case the pause we
        need is exactly what that window drops). Returns the payload of the
        newest still-open pause, enriched with ``paused_at``/``event_id`` so
        callers can build a deterministic resume id.
        """
        rows = (
            self._conn()
            .execute(
                """
            SELECT * FROM flow_events
            WHERE flow_run_id = ?
              AND event_type IN ('flow.quota_paused', 'flow.quota_resumed',
                                 'flow.quota_pause_declined', 'case.manager_respawned')
            ORDER BY id DESC LIMIT 1
            """,
                (flow_run_id,),
            )
            .fetchall()
        )
        if not rows:
            return None
        newest = dict(rows[0])
        if str(newest.get("event_type") or "") != "flow.quota_paused":
            return None
        return {
            **(_event_payload(newest) or {}),
            "paused_at": newest.get("created_at"),
            "event_id": newest.get("id"),
        }

    def transient_pause(self, flow_run_id: str) -> dict[str, Any] | None:
        """[transient-resume] The Case's OPEN transient-provider pause, or None.

        Mirrors :meth:`case_quota_pause` exactly (same append-only substrate, same
        newest-first bounded query, survives a gateway restart for free). A pause
        opens with ``flow.transient_paused`` (a Manager turn on this Case died on a
        terminal transient 5xx) and closes with the next ``flow.transient_resumed``
        (the retry was delivered), ``flow.transient_pause_exhausted`` (the bounded
        retry budget ran out) or ``case.manager_respawned`` (the Case already got a
        Manager back a different way). Returns the newest still-open pause's
        payload, enriched with ``paused_at``/``event_id``.
        """
        rows = (
            self._conn()
            .execute(
                """
            SELECT * FROM flow_events
            WHERE flow_run_id = ?
              AND event_type IN ('flow.transient_paused', 'flow.transient_resumed',
                                 'flow.transient_pause_exhausted', 'case.manager_respawned')
            ORDER BY id DESC LIMIT 1
            """,
                (flow_run_id,),
            )
            .fetchall()
        )
        if not rows:
            return None
        newest = dict(rows[0])
        if str(newest.get("event_type") or "") != "flow.transient_paused":
            return None
        return {
            **(_event_payload(newest) or {}),
            "paused_at": newest.get("created_at"),
            "event_id": newest.get("id"),
        }

    def recent_transient_pause_count(self, flow_run_id: str, since_iso: str) -> int:
        """[transient-resume] How many ``flow.transient_paused`` events this Case
        has recorded at or after ``since_iso`` (a UTC ISO-8601 string).

        Used to derive the current attempt number over a rolling window: a burst
        of transient failures escalates the backoff, but a lone 529 hours later
        starts fresh because the old pauses fall outside the window — so the bound
        self-resets without needing a 'the retry finally succeeded' hook.
        ISO-8601 UTC strings compare correctly lexicographically, matching how
        ``created_at`` is stored and how ``case_quota_pause`` treats it.
        """
        row = (
            self._conn()
            .execute(
                """
            SELECT COUNT(*) AS n FROM flow_events
            WHERE flow_run_id = ?
              AND event_type = 'flow.transient_paused'
              AND created_at >= ?
            """,
                (flow_run_id, since_iso),
            )
            .fetchone()
        )
        return int((dict(row) if row else {}).get("n") or 0)

    def case_round_cap(self, flow_run_id: str) -> int:
        """[M3.4] The continuation round cap for a Case. Carried in
        ``completion_criteria`` as JSON ``{"round_cap": N}`` when present; otherwise
        ``DEFAULT_CONTINUATION_ROUND_CAP``. A cap is a sibling termination criterion,
        NOT a new column."""
        row = self.get_flow_run(flow_run_id)
        raw = (row or {}).get("completion_criteria")
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                parsed = json.loads(raw)
                cap = parsed.get("round_cap")
                if isinstance(cap, int) and cap > 0:
                    return cap
            except Exception:
                pass
        return DEFAULT_CONTINUATION_ROUND_CAP

    # ------------------------------------------------------------------
    # [A54 / M3.4 Job 2] Durable Case reconstruction. A Manager that lost its
    # in-process context (compaction, restart, respawn) must be able to pick a
    # Case back up knowing everything that matters from the DB ALONE, in ONE
    # bounded read. get_case_brief is that single read (the agent inbox holds the
    # outstanding waits durably by itself) — no new table, no new column.
    # ------------------------------------------------------------------

    def get_case_brief(self, case_id: str) -> dict[str, Any] | None:
        """[A54 → A104] The full working state of a Case, reconstructed from the DB.

        Pending/waiting state comes from the agent inbox (``case_pending`` — the
        union of ``pending_for`` over the Case's agents); no oldest-N event window
        is read (I7). Bounded reads: the Case row, its requested children (one
        query, newest 256), the newest review verdicts (one query), the filters.

        Shape (unchanged keys — the Manager tool and respawn prompt read them):
          * ``case_id`` / ``objective`` / ``status`` / ``current_stage`` /
            ``completion_criteria``
          * ``round_cap`` / ``rounds_used`` (completed wake rounds) / ``rounds_remaining``
          * ``workers`` — one entry per requested child of the Case:
            ``{task_id, finished, outcome, latest_review}``
          * ``worker_session_ids`` / ``latest_review``
          * ``open_waits`` — requested children still running
          * ``ready_waits`` — finished children whose completion is not yet consumed
          * ``wait_groups`` — the D2 delivery filters
            ``{wait_group_id, condition, members, satisfied, presented_task_ids, retire}``
        Returns ``None`` for an unknown Case."""
        row = self.get_flow_run(case_id)
        if row is None:
            return None
        conn = self._conn()
        view = _agent_inbox.case_pending(conn, case_id)
        ready = sorted(
            {
                str(m.about_task_id)
                for m in view.messages
                if m.kind in (_agent_inbox.KIND_COMPLETION, _assignment.REPORT)
            }
        )
        children = conn.execute(
            "SELECT id, status FROM mesh_tasks WHERE flow_run_id = ? AND "
            "(assignment_id IS NULL OR id=assignment_id) AND ("
            "sender_session_id IS NOT NULL OR id IN (SELECT entity_id FROM flow_links "
            "WHERE flow_run_id = ? AND entity_type = 'task' AND role = 'task' "
            "AND created_by = 'manager')) ORDER BY created_at DESC LIMIT 256",
            (case_id, case_id),
        ).fetchall()
        review_by_task: dict[str, dict[str, Any]] = {}
        latest_case_review: dict[str, Any] | None = None
        review_types: list[str] = sorted(_REVIEW_EVENT_TYPES)
        review_placeholders: str = ",".join("?" * len(review_types))
        case_review = conn.execute(
            "SELECT event_type, payload_json FROM flow_events "
            f"WHERE flow_run_id=? AND event_type IN ({review_placeholders}) "
            "AND entity_type IS NULL AND entity_id IS NULL ORDER BY id DESC LIMIT 1",
            (case_id, *review_types),
        ).fetchone()
        if case_review is not None:
            pl = _event_payload(dict(case_review)) or {}
            latest_case_review = {
                "verdict": pl.get("verdict"),
                "reason": pl.get("reason"),
                "event_type": case_review["event_type"],
            }
        for e in conn.execute(
            "SELECT event_type, entity_type, entity_id, payload_json FROM flow_events "
            f"WHERE flow_run_id=? AND event_type IN ({review_placeholders}) "
            "AND entity_type='task' AND entity_id IS NOT NULL ORDER BY id DESC LIMIT 500",
            (case_id, *review_types),
        ).fetchall():
            pl = _event_payload(dict(e)) or {}
            rec = {
                "verdict": pl.get("verdict"),
                "reason": pl.get("reason"),
                "event_type": e["event_type"],
            }
            if e["entity_id"] not in review_by_task:
                review_by_task[str(e["entity_id"])] = rec
        live = ("queued", "pending", "claimed", "running", "recovery_required")
        workers: list[dict[str, Any]] = []
        assignments = _assignment.read_case(conn, case_id)
        assignment_by_id = {a["assignment_id"]: a for a in assignments}
        for c in reversed(children):
            tid, st = str(c["id"]), str(c["status"] or "")
            done = st not in live
            assignment = assignment_by_id.get(tid)
            if assignment:
                st = assignment["state"]
                done = st in (*_assignment.FINAL, "cancelled")
            workers.append(
                {
                    "task_id": tid,
                    "finished": done,
                    "outcome": st
                    if assignment
                    else (("success" if st == "completed" else st) if done else None),
                    "latest_review": review_by_task.get(tid),
                }
            )
        worker_session_ids = [
            str(r["entity_id"])
            for r in conn.execute(
                "SELECT entity_id FROM flow_links WHERE flow_run_id = ? AND entity_type = 'session' "
                "AND role = 'worker' ORDER BY id",
                (case_id,),
            ).fetchall()
        ]
        wait_groups = [
            {**g, "presented_task_ids": [t for t in g["members"] if t in ready], "retire": False}
            for g in _agent_inbox.list_filters(conn, case_id)
        ]
        for g in wait_groups:
            g.pop("created_at", None)
        round_cap = self.case_round_cap(case_id)
        rounds_used = _agent_inbox.rounds_used(conn, case_id)
        case_brief: dict[str, Any] = {
            "case_id": case_id,
            "objective": row.get("objective_lock") or row.get("objective"),
            "status": row.get("status"),
            "current_stage": row.get("current_stage"),
            "completion_criteria": _parse_completion_criteria(row.get("completion_criteria")),
            "round_cap": round_cap,
            "rounds_used": rounds_used,
            "rounds_remaining": max(0, round_cap - rounds_used),
            "workers": workers,
            "worker_session_ids": worker_session_ids,
            "latest_review": latest_case_review,
            "open_waits": sorted(
                set(view.outstanding_task_ids)
                | {
                    a["assignment_id"]
                    for a in assignments
                    if a["state"] not in (*_assignment.FINAL, "cancelled")
                }
            ),
            "assignments": assignments,
            "ready_waits": ready,
            "wait_groups": wait_groups,
        }
        if row.get("protected_case"):
            protected_rows = conn.execute(
                "SELECT i.owner_input, i.owner_digest, i.source_kind, i.source_ref, i.source_task_id, "
                "i.actor_identity, i.invocation_id, f.active_revision, r.interpretation, r.criteria_json, "
                "o.obligation_id, o.requirement, o.required, o.state, o.current_submission_id, "
                "s.task_id AS submission_task_id, s.evidence_refs_json, s.claims_json, "
                "o.current_receipt_id, receipt.verdict, receipt.reviewer_id "
                "FROM case_intakes i JOIN flow_runs f ON f.flow_run_id=i.case_id "
                "JOIN case_contract_revisions r ON r.case_id=f.flow_run_id AND r.revision=f.active_revision "
                "JOIN case_obligations o ON o.case_id=f.flow_run_id AND o.current_revision=f.active_revision "
                "LEFT JOIN case_submissions s ON s.case_id=o.case_id AND s.submission_id=o.current_submission_id "
                "LEFT JOIN case_review_receipts receipt ON receipt.receipt_id=o.current_receipt_id "
                "WHERE i.case_id=? ORDER BY o.obligation_id LIMIT 32",
                (case_id,),
            ).fetchall()
            if protected_rows:
                first = protected_rows[0]
                obligations = [
                    {
                        "obligation_id": str(item["obligation_id"]),
                        "requirement": str(item["requirement"]),
                        "required": bool(item["required"]),
                        "state": str(item["state"]),
                        "submission_id": item["current_submission_id"],
                        "submission_task_id": item["submission_task_id"],
                        "evidence_refs": json.loads(str(item["evidence_refs_json"] or "[]")),
                        "claims": json.loads(str(item["claims_json"] or "[]")),
                        "receipt_id": item["current_receipt_id"],
                        "verdict": item["verdict"],
                        "reviewer_id": item["reviewer_id"],
                    }
                    for item in protected_rows
                ]
                try:
                    criteria: list[str] = json.loads(str(first["criteria_json"]))
                except (TypeError, ValueError):
                    criteria = []
                closure_row = conn.execute(
                    "SELECT receipt_id, reviewer_id, verdict, acceptance_digest, created_at "
                    "FROM case_closure_receipts WHERE case_id=? AND revision=? "
                    "ORDER BY created_at DESC, receipt_id DESC LIMIT 1",
                    (case_id, int(first["active_revision"])),
                ).fetchone()
                case_brief["acceptance"] = {
                    "protected": True,
                    "owner_input": str(first["owner_input"]),
                    "owner_digest": str(first["owner_digest"]),
                    "source_kind": str(first["source_kind"]),
                    "source_ref": str(first["source_ref"]),
                    "source_task_id": first["source_task_id"],
                    "actor_identity": str(first["actor_identity"]),
                    "invocation_id": str(first["invocation_id"]),
                    "active_revision": int(first["active_revision"]),
                    "interpretation": str(first["interpretation"]),
                    "criteria": criteria,
                    "obligations": obligations,
                    "closure_receipt": dict(closure_row) if closure_row is not None else None,
                }
        return case_brief

    def resolve_case_evidence_ref(self, case_id: str, ref_id: str) -> CaseEvidenceReference:
        """Resolve one bounded, Case-linked task or terminal job result."""
        return self.resolve_case_evidence_refs(case_id, [ref_id])[0]

    def resolve_case_evidence_refs(
        self,
        case_id: str,
        ref_ids: list[str],
    ) -> list[CaseEvidenceReference]:
        """Resolve a bounded evidence bundle with batched ownership and size checks."""
        with self.read_snapshot():
            return self._resolve_case_evidence_refs_snapshot(case_id, ref_ids)

    def _resolve_case_evidence_refs_snapshot(
        self,
        case_id: str,
        ref_ids: list[str],
    ) -> list[CaseEvidenceReference]:
        normalized_case_id: str = str(case_id or "").strip()
        if not normalized_case_id or len(normalized_case_id) > 256:
            raise ValueError("invalid case id")
        normalized_refs: list[str] = [str(ref or "").strip() for ref in ref_ids]
        if (
            not normalized_refs
            or len(normalized_refs) > 64
            or len(set(normalized_refs)) != len(normalized_refs)
        ):
            raise ValueError("evidence bundle requires 1 to 64 unique references")
        parsed: dict[str, tuple[str, str]] = {}
        for ref in normalized_refs:
            if len(ref) > 512 or ":" not in ref:
                raise ValueError("invalid evidence reference")
            kind, source_id = ref.split(":", 1)
            if kind not in {"job", "task"} or not source_id or len(source_id) > 256:
                raise ValueError("unsupported evidence reference")
            if not source_id.isascii() or not all(
                char.isalnum() or char in "._-" for char in source_id
            ):
                raise ValueError("invalid evidence reference")
            parsed[ref] = (kind, source_id)
        if self.get_flow_run(normalized_case_id) is None:
            raise ValueError("unknown case")
        conn = self._conn()
        job_ids: list[str] = [source for kind, source in parsed.values() if kind == "job"]
        task_ids: list[str] = [source for kind, source in parsed.values() if kind == "task"]
        job_info: dict[str, Any] = {}
        task_info: dict[str, Any] = {}
        job_contents: dict[str, str] = {}
        task_contents: dict[str, str] = {}
        total_bytes: int = 0

        if job_ids:
            marks = ",".join("?" * len(job_ids))
            rows = conn.execute(
                f"SELECT j.id, j.status, j.finished_at, j.exit_code, "
                "length(CAST(COALESCE(j.tail, '') AS BLOB)) AS content_bytes "
                f"FROM jobs j WHERE j.id IN ({marks}) AND (j.launch_case_id=? OR EXISTS ("
                "SELECT 1 FROM delegated_assignments a WHERE a.assignment_id=j.assignment_id "
                "AND a.case_id=?))",
                (*job_ids, normalized_case_id, normalized_case_id),
            ).fetchall()
            job_info = {str(row["id"]): dict(row) for row in rows}
            if len(job_info) != len(job_ids):
                raise ValueError("job evidence is not linked to this case")
            for job_id in job_ids:
                info = job_info[job_id]
                if info["status"] not in JOB_TERMINAL_STATUSES or not info["finished_at"]:
                    raise ValueError("job evidence has no durable terminal result")
                size = int(info["content_bytes"] or 0)
                if size > _CASE_EVIDENCE_MAX_BYTES:
                    raise ValueError("job evidence exceeds 256 KiB")
                total_bytes += size + 128

        if task_ids:
            marks = ",".join("?" * len(task_ids))
            task_content_sql: str = (
                "COALESCE(NULLIF(t.reply_text,''), NULLIF(t.result,''), "
                "NULLIF(t.parsed_output_json,''), NULLIF(t.file_changes_json,''), "
                "NULLIF(t.files_modified_json,''))"
            )
            rows = conn.execute(
                f"SELECT t.id, t.status, length(CAST({task_content_sql} AS BLOB)) AS content_bytes "
                f"FROM mesh_tasks t WHERE t.id IN ({marks}) AND (t.flow_run_id=? OR EXISTS ("
                "SELECT 1 FROM delegated_assignments a WHERE a.case_id=? "
                "AND (a.assignment_id=t.assignment_id OR a.active_turn_id=t.id)) OR EXISTS ("
                "SELECT 1 FROM flow_links l WHERE l.flow_run_id=? AND l.entity_type='task' "
                "AND l.entity_id=t.id))",
                (*task_ids, normalized_case_id, normalized_case_id, normalized_case_id),
            ).fetchall()
            task_info = {str(row["id"]): dict(row) for row in rows}
            if len(task_info) != len(task_ids):
                raise ValueError("task evidence is not linked to this case")
            for task_id in task_ids:
                info = task_info[task_id]
                if info["status"] != "completed":
                    raise ValueError("task evidence has no terminal result")
                size = int(info["content_bytes"] or 0)
                if size <= 0:
                    raise ValueError("task evidence has no canonical result")
                if size > _CASE_EVIDENCE_MAX_BYTES:
                    raise ValueError("task evidence exceeds 256 KiB")
                total_bytes += size

        if total_bytes > 1024 * 1024:
            raise ValueError("evidence bundle exceeds 1 MiB")

        if job_ids:
            marks = ",".join("?" * len(job_ids))
            rows = conn.execute(
                "SELECT j.id, j.status, j.exit_code, "
                f"CASE WHEN length(CAST(COALESCE(j.tail, '') AS BLOB)) <= {_CASE_EVIDENCE_MAX_BYTES} "
                "THEN COALESCE(j.tail, '') ELSE NULL END AS tail "
                f"FROM jobs j WHERE j.id IN ({marks})",
                job_ids,
            ).fetchall()
            job_contents = {
                str(row["id"]): json.dumps(
                    {
                        "job_id": str(row["id"]),
                        "status": str(row["status"]),
                        "exit_code": row["exit_code"],
                        "tail": str(row["tail"] or ""),
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
                for row in rows
            }
        if task_ids:
            marks = ",".join("?" * len(task_ids))
            task_content_sql = (
                "COALESCE(NULLIF(t.reply_text,''), NULLIF(t.result,''), "
                "NULLIF(t.parsed_output_json,''), NULLIF(t.file_changes_json,''), "
                "NULLIF(t.files_modified_json,''))"
            )
            rows = conn.execute(
                f"SELECT t.id, CASE WHEN length(CAST({task_content_sql} AS BLOB)) <= "
                f"{_CASE_EVIDENCE_MAX_BYTES} THEN {task_content_sql} ELSE NULL END AS content "
                f"FROM mesh_tasks t WHERE t.id IN ({marks})",
                task_ids,
            ).fetchall()
            task_contents = {str(row["id"]): str(row["content"] or "") for row in rows}

        references: list[CaseEvidenceReference] = []
        for ref in normalized_refs:
            kind, source_id = parsed[ref]
            content: str = job_contents[source_id] if kind == "job" else task_contents[source_id]
            if len(content.encode("utf-8")) > _CASE_EVIDENCE_MAX_BYTES:
                raise ValueError("evidence reference exceeds 256 KiB")
            references.append(
                CaseEvidenceReference(
                    case_id=normalized_case_id,
                    reference_id=ref,
                    kind=kind,
                    source_id=source_id,
                    content=content,
                    digest=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                )
            )
        return references

    def create_approval(
        self,
        approval_id: str,
        action: str,
        session_id: str | None = None,
        task_id: str | None = None,
        risk: str = "medium",
        reversible: bool = True,
        requested_by: str = "",
        payload: dict[str, Any] | None = None,
        expires_at: str | None = None,
        flow_run_id: str | None = None,
        request_key: RequestKey | None = None,
    ) -> str:
        """Insert a new pending approval, with its link to the Case in the same
        transaction: the closure gate finds a Case's approvals only through that link.
        Raises ``BackingStoreError`` when it is not stored; an id that exists already
        is left as it is.

        With ``request_key`` the key is stored in that transaction too. Returns the id
        of the stored approval: for a repeat of the key, the one made the first time,
        with nothing written. ``RequestKeyReused`` for a key used with another body."""
        now = _now()
        try:
            with self._managed_write("create_approval") as conn:
                if request_key is not None:
                    stored = _claim_request_key(
                        conn,
                        request_key,
                        state="completed",
                        resource_id=approval_id,
                        now=now,
                    )
                    if stored is not None:
                        return str(stored.resource_id)
                conn.execute(
                    """
                    INSERT INTO approvals (
                        id, session_id, task_id, action, risk, reversible,
                        status, requested_by, payload, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        approval_id,
                        session_id,
                        task_id,
                        action,
                        risk,
                        1 if reversible else 0,
                        requested_by,
                        json.dumps(payload) if payload is not None else None,
                        now,
                        expires_at,
                    ),
                )
                if flow_run_id:
                    conn.execute(
                        "INSERT OR IGNORE INTO flow_links (flow_run_id, entity_type, entity_id, "
                        "role, created_at, created_by) "
                        "VALUES (?, 'approval', ?, 'approval', ?, 'system')",
                        (flow_run_id, approval_id, now),
                    )
            return approval_id
        # guard-unknown-ok: a known id is this same request, stored already
        except sqlite3.Error as e:
            if "UNIQUE constraint failed: approvals.id" in str(e):
                logger.debug("event=db_create_approval_duplicate id=%s", approval_id)
                return approval_id
            raise _turn_backing_error("create_approval", e, approval_id=approval_id) from e

    # ------------------------------------------------------------------
    # Request keys (#452): for requests whose side effects span transactions.
    # ------------------------------------------------------------------

    def reserve_request_key(
        self, request_key: RequestKey, resource_id: str | None
    ) -> RequestKeyRecord | None:
        """Reserve the key before the first side effect. None: reserved by this call.
        Otherwise the record a repeat finds, with nothing written.
        ``RequestKeyReused`` for a key used with another body."""
        try:
            with self._managed_write("reserve_request_key") as conn:
                return _claim_request_key(
                    conn, request_key, state="reserved", resource_id=resource_id, now=_now()
                )
        except sqlite3.Error as e:
            raise _turn_backing_error("reserve_request_key", e) from e

    def complete_request_key(self, request_key: RequestKey, answer: dict[str, Any]) -> None:
        """Store the answer of a reserved key. One over ``MAX_ANSWER_BYTES`` is not
        stored, and the key stays reserved."""
        encoded: str = json.dumps(answer)
        if len(encoded) > MAX_ANSWER_BYTES:
            logger.warning("event=request_key_answer_too_large bytes=%d", len(encoded))
            return
        try:
            with self._managed_write("complete_request_key") as conn:
                conn.execute(
                    "UPDATE request_keys SET state = 'completed', answer_json = ?, "
                    "updated_at = ? WHERE scope = ? AND key = ?",
                    (encoded, _now(), request_key.scope, request_key.key),
                )
        except sqlite3.Error as e:
            raise _turn_backing_error("complete_request_key", e) from e

    def release_request_key(self, request_key: RequestKey) -> None:
        """Drop a reservation whose request definitely changed nothing."""
        try:
            with self._managed_write("release_request_key") as conn:
                conn.execute(
                    "DELETE FROM request_keys WHERE scope = ? AND key = ? AND state = 'reserved'",
                    (request_key.scope, request_key.key),
                )
        except sqlite3.Error as e:
            raise _turn_backing_error("release_request_key", e) from e

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = (
            self._conn().execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        )
        return dict(row) if row else None

    def list_approvals(
        self,
        status: str | None = None,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM approvals {where} ORDER BY created_at DESC LIMIT ?",
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def list_case_approvals(self, case_id: str, action: str) -> list[dict[str, Any]]:
        """The Case-level approvals of one kind, newest first, read by the ``case_id`` in
        their payload. Not a page of the newest approvals overall: an answer missing
        from such a page would be asked for again."""
        rows = (
            self._conn()
            .execute(
                "SELECT * FROM approvals WHERE action = ? "
                "AND CASE WHEN json_valid(payload) THEN json_extract(payload, '$.case_id') END = ? "
                "ORDER BY created_at DESC",
                (action, case_id),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def resolve_approval(self, approval_id: str, status: str, resolved_by: str = "") -> bool:
        """Guarded transition: only a PENDING approval moves to a terminal status.

        Returns True iff exactly this call performed the transition. The
        ``status = 'pending'`` guard in the WHERE makes the resolve atomic — a
        concurrent double-resolve (two surfaces racing) results in exactly one
        True; the loser sees False (caller maps to already_resolved). This is the
        same optimistic-claim pattern as ``claim_task``. Raises ``BackingStoreError``
        when the decision could not be stored.
        """
        if status not in ("approved", "rejected", "expired"):
            return False
        now = _now()
        try:
            with self._managed_write("resolve_approval") as conn:
                cur = conn.execute(
                    """
                    UPDATE approvals
                       SET status = ?, resolved_by = ?, resolved_at = ?
                     WHERE id = ? AND status = 'pending'
                    """,
                    (status, resolved_by, now, approval_id),
                )
                return cur.rowcount == 1
        except sqlite3.Error as e:
            raise _turn_backing_error("resolve_approval", e, approval_id=approval_id) from e

    # ------------------------------------------------------------------
    # Task events
    # ------------------------------------------------------------------

    def append_event(
        self,
        session_id: str,
        task_id: str,
        success: bool,
        execution_time: float | None = None,
        error: str = "",
    ) -> None:
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    INSERT INTO task_events
                        (session_id, task_id, timestamp, success, execution_time, error)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, task_id, _now(), int(success), execution_time, error),
                )
        except Exception as e:
            logger.warning("event=db_append_event_failed session_id=%s err=%s", session_id, e)

    def get_events(
        self,
        session_id: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        rows = (
            self._conn()
            .execute(
                "SELECT * FROM task_events WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                (session_id, limit),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Nodes
    # ------------------------------------------------------------------

    def upsert_node(
        self,
        node_id: str,
        tailscale_ip: str,
        api_port: int,
        backends: list[str],
        max_concurrent: int,
        status: str = "online",
        projects_root: str = "",
        repos: list[dict] | None = None,
        models: dict[str, list[dict]] | None = None,
        incarnation_id: str | None = None,
        managed_backends: list[str] | None = None,
        access_levels: dict[str, list[str]] | None = None,
        app_runs: int = 0,
    ) -> str:
        """Upsert a node record and return the new incarnation_id.

        New workers provide a process incarnation_id that remains stable across
        controller restarts and re-registration. Older workers omit it, so we
        mint a fresh UUID and preserve the previous restart-detection behavior.
        list_stale_claims uses the mismatch between claimer_incarnation and the
        node's current incarnation_id to detect claims orphaned by a restart.
        """
        now = _now()
        incarnation_id = incarnation_id or uuid.uuid4().hex
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    INSERT INTO nodes
                        (node_id, tailscale_ip, api_port, backends, max_concurrent,
                         status, last_heartbeat, registered_at, updated_at,
                         projects_root, repos, model_capabilities, incarnation_id,
                         managed_backends, access_levels, app_runs)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        tailscale_ip   = excluded.tailscale_ip,
                        api_port       = excluded.api_port,
                        backends       = excluded.backends,
                        max_concurrent = excluded.max_concurrent,
                        status         = excluded.status,
                        last_heartbeat = excluded.last_heartbeat,
                        updated_at     = excluded.updated_at,
                        projects_root  = excluded.projects_root,
                        repos          = excluded.repos,
                        model_capabilities = excluded.model_capabilities,
                        incarnation_id = excluded.incarnation_id,
                        managed_backends = excluded.managed_backends,
                        access_levels = excluded.access_levels,
                        app_runs = excluded.app_runs
                    """,
                    (
                        node_id,
                        tailscale_ip,
                        api_port,
                        json.dumps(backends),
                        max_concurrent,
                        status,
                        now,
                        now,
                        now,
                        projects_root,
                        json.dumps(repos or []),
                        json.dumps(models or {}),
                        incarnation_id,
                        json.dumps(list(managed_backends or [])),
                        json.dumps(access_levels or {}),
                        app_runs,
                    ),
                )
                # [A82 Stage 5] Carrier replacement: a new registered incarnation
                # revokes every sender capability provisioned to an older one.
                conn.execute(
                    "UPDATE mesh_sender_capabilities SET revoked_at = ? "
                    "WHERE node_id = ? AND incarnation_id != ? AND revoked_at IS NULL",
                    (now, node_id, incarnation_id),
                )
        except Exception as e:
            logger.warning("event=db_upsert_node_failed node_id=%s err=%s", node_id, e)
            raise
        return incarnation_id

    def heartbeat_node(
        self,
        node_id: str,
        live_state: str | None = None,
        model_capabilities: str | None = None,
        *,
        report_incarnation: str | None = None,
    ) -> None:
        now = _now()
        try:
            strict = report_incarnation is not None
            write = self._managed_write("native_heartbeat") if strict else self._write()
            with write as conn:
                updated = conn.execute(
                    """
                    UPDATE nodes
                    SET last_heartbeat = ?, status = 'online', updated_at = ?,
                        live_state = COALESCE(?, live_state),
                        live_state_updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE live_state_updated_at END,
                        model_capabilities = COALESCE(?, model_capabilities)
                    WHERE node_id = ? AND (? IS NULL OR incarnation_id = ?)
                    """,
                    (
                        now,
                        now,
                        live_state,
                        live_state,
                        now,
                        model_capabilities,
                        node_id,
                        report_incarnation,
                        report_incarnation,
                    ),
                )
                if strict and updated.rowcount != 1:
                    raise OwnershipConflictError("native heartbeat incarnation changed")
        except Exception as e:
            if report_incarnation is not None:
                raise
            logger.warning("event=db_heartbeat_node_failed node_id=%s err=%s", node_id, e)

    def mark_node_offline(self, node_id: str) -> None:
        now = _now()
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE nodes SET status = 'offline', updated_at = ? WHERE node_id = ?",
                    (now, node_id),
                )
        except Exception as e:
            logger.warning("event=db_mark_node_offline_failed node_id=%s err=%s", node_id, e)

    def list_nodes(self, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            rows = (
                self._conn()
                .execute("SELECT * FROM nodes WHERE status = ? ORDER BY node_id", (status,))
                .fetchall()
            )
        else:
            rows = self._conn().execute("SELECT * FROM nodes ORDER BY node_id").fetchall()
        return [dict(r) for r in rows]

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        row = self._conn().execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Watched jobs
    # ------------------------------------------------------------------

    def _assignment_for_turn(
        self,
        conn: sqlite3.Connection,
        kind: str,
        session_id: str,
        operation_id: str | None,
        inbox_ids: list[str] | None,
    ) -> sqlite3.Row | None:
        """Resolve continuation provenance from the ledger, never the session's Case."""
        if kind == "watched_job" and operation_id and operation_id.startswith("watched:"):
            job_id = operation_id.removeprefix("watched:")
            assignment = self._watched_assignment(conn, job_id)
            if assignment is not None and (
                assignment["state"] != "waiting"
                or assignment["job_id"] != job_id
                or assignment["turn_status"] != "completed"
            ):
                raise OwnershipConflictError("assignment checkpoint not ready", job_id=job_id)
        elif kind == "continuation" and inbox_ids and len(inbox_ids) == 1:
            assignment = _agent_inbox.assignment_checkpoint(conn, inbox_ids[0])
            if assignment is not None and (
                assignment["state"] not in ("continuing", "unresolved")
                or inbox_ids[0] != f"{_assignment.CONTINUE}:{assignment['active_turn_id']}"
            ):
                raise OwnershipConflictError("assignment checkpoint superseded")
        else:
            return None
        if assignment is not None:
            case = conn.execute(
                "SELECT status FROM flow_runs WHERE flow_run_id=?",
                (assignment["case_id"],),
            ).fetchone()
            if (
                session_id != assignment["worker_session_id"]
                or case is None
                or case["status"] in self._CLOSED_STATUSES
            ):
                raise ScopeForbiddenError(
                    "assignment continuation outside its open Case or owning worker"
                )
        return assignment

    def _watched_assignment(self, conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT a.*, t.status AS turn_status, f.status AS case_status FROM jobs j "
            "JOIN delegated_assignments a USING(assignment_id) "
            "JOIN mesh_tasks t ON t.id=a.active_turn_id JOIN flow_runs f ON f.flow_run_id=a.case_id "
            "WHERE j.id=?",
            (job_id,),
        ).fetchone()

    def watched_assignment(self, job_id: str) -> dict[str, Any] | None:
        row = self._watched_assignment(self._conn(), job_id)
        return dict(row) if row is not None else None

    def assignment_reports(self, assignment_ids: list[str]) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in assignment_ids)
        return [
            dict(row)
            for row in self._conn().execute(
                f"SELECT assignment_id,state,expected_deliverable,report FROM delegated_assignments "
                f"WHERE assignment_id IN ({placeholders}) AND report IS NOT NULL ORDER BY updated_at",
                assignment_ids,
            )
        ]

    def assignment_for_turn(self, task_id: str) -> dict[str, Any] | None:
        row = (
            self._conn()
            .execute(
                "SELECT a.*, origin.prompt AS objective, f.protected_case, f.active_revision, "
                "i.owner_input, i.owner_digest, r.interpretation, r.criteria_json, r.obligations_json "
                "FROM mesh_tasks t "
                "JOIN delegated_assignments a USING(assignment_id) "
                "JOIN mesh_tasks origin ON origin.id=a.assignment_id "
                "JOIN flow_runs f ON f.flow_run_id=a.case_id "
                "LEFT JOIN case_intakes i ON i.case_id=a.case_id "
                "LEFT JOIN case_contract_revisions r ON r.case_id=a.case_id AND r.revision=f.active_revision "
                "WHERE t.id=?",
                (task_id,),
            )
            .fetchone()
        )
        return dict(row) if row is not None else None

    def resume_assignment(
        self, case_id: str, assignment_id: str, manager_id: str
    ) -> dict[str, str]:
        """Put the unresolved checkpoint back in the same worker's inbox."""
        now = _now()
        with self._managed_write("resume_assignment") as conn:
            row = conn.execute(
                "SELECT a.*, f.status AS case_status, s.status AS worker_status "
                "FROM delegated_assignments a JOIN flow_runs f ON f.flow_run_id=a.case_id "
                "JOIN sessions s ON s.session_id=a.worker_session_id "
                "WHERE a.case_id=? AND a.assignment_id=?",
                (case_id, assignment_id),
            ).fetchone()
            if row is None:
                raise TurnNotFoundError("assignment not found in this Case")
            if _case_latest_manager(conn, case_id) != manager_id:
                raise ScopeForbiddenError("only the current Case Manager can resume an assignment")
            if (
                row["case_status"] in self._CLOSED_STATUSES
                or row["state"] != "unresolved"
                or row["worker_status"] in ("closed", "cancelled")
            ):
                raise OwnershipConflictError(
                    "resume requires an unresolved assignment and available worker"
                )
            _agent_inbox.enqueue_assignment(
                conn,
                row,
                _assignment.CONTINUE,
                row["active_turn_id"],
                "manager_resume",
                now,
                worker=True,
            )
            _agent_inbox.rearm_assignment_checkpoint(conn, row["active_turn_id"], now)
            return {"status": "pending", "assignment_id": assignment_id}

    def record_assignment_disposition(self, report: _assignment.Disposition) -> dict[str, str]:
        content = report.model_dump_json()
        now = _now()
        with self._managed_write("assignment_disposition") as conn:
            prior = conn.execute(
                "SELECT d.payload, t.claim_token FROM assignment_dispositions d "
                "JOIN mesh_tasks t ON t.id=d.turn_id WHERE d.turn_id=?",
                (report.turn_id,),
            ).fetchone()
            if prior is not None:
                _assignment.require_proof(prior["claim_token"], report.turn_proof)
                if prior["payload"] != content:
                    raise OwnershipConflictError("turn already recorded a different disposition")
                return {"status": "accepted", "disposition": report.disposition}
            assignment = _assignment.active_owner(
                conn,
                report.session_id,
                report.node_id,
                report.turn_id,
                report.turn_proof,
            )
            if assignment["state"] != "active":
                raise OwnershipConflictError("assignment is not awaiting this turn's disposition")
            # One detached job per checkpoint. The result of the incoming job
            # is already in this turn's prompt. An outgoing job must be named.
            outstanding = conn.execute(
                "SELECT id FROM jobs WHERE assignment_id=? AND assignment_result_turn_id IS NULL LIMIT 2",
                (assignment["assignment_id"],),
            ).fetchall()
            if report.disposition == "yield":
                job = conn.execute(
                    "SELECT id FROM jobs WHERE id=? AND assignment_id=? AND assignment_result_turn_id IS NULL",
                    (report.job_id, assignment["assignment_id"]),
                ).fetchone()
                if job is None or any(row["id"] != report.job_id for row in outstanding):
                    raise OwnershipConflictError(
                        "yield must identify this assignment's outstanding job"
                    )
                state = "waiting"
                conn.execute(
                    "UPDATE job_completion_effects SET action_state='pending', action_attempts=0, "
                    "action_error=NULL, updated_at=? WHERE job_id=? AND action_state='dead' "
                    "AND consumed_at IS NULL",
                    (now, report.job_id),
                )
            elif outstanding:
                raise OwnershipConflictError(
                    "record a yield for the outstanding job before reporting"
                )
            else:
                state = "continuing" if report.disposition == "continue" else report.disposition
            conn.execute(
                "INSERT INTO assignment_dispositions(turn_id,payload) VALUES (?,?)",
                (report.turn_id, content),
            )
            conn.execute(
                "UPDATE delegated_assignments SET state=?, job_id=COALESCE(?,job_id), checkpoint=?, "
                "report=?, issue=NULL, recovery_used=0, updated_at=? WHERE assignment_id=?",
                (
                    state,
                    report.job_id,
                    report.summary,
                    content if state in _assignment.FINAL else None,
                    now,
                    assignment["assignment_id"],
                ),
            )
            if state in _assignment.FINAL:
                _agent_inbox.enqueue_assignment(
                    conn,
                    assignment,
                    _assignment.REPORT,
                    assignment["assignment_id"],
                    state,
                    now,
                )
            return {"status": "accepted", "disposition": report.disposition}

    def register_job(
        self,
        job_id: str,
        node_id: str,
        label: str,
        session_id: str | None = None,
        command: str | None = None,
        cwd: str | None = None,
        log_path: str | None = None,
        notify: bool = True,
        notify_agent: bool = False,
        *,
        turn_id: str | None = None,
        turn_proof: str | None = None,
        operation_id: str | None = None,
        attach_pid: int | None = None,
        timeout_sec: int | None = None,
        strict: bool = False,
    ) -> str | None:
        """Register the job and any assignment progress in one transaction."""
        if timeout_sec is not None:
            self._require_job_control(node_id, "enforce a time limit on a job")
        now = _now()
        try:
            with self._managed_write("register_job") as conn:
                assignment = None
                request_hash = None
                if turn_id:
                    assignment = _assignment.active_owner(
                        conn, session_id or "", node_id, turn_id, turn_proof or ""
                    )
                    if (
                        not operation_id
                        or not notify_agent
                        or not (command or "").strip()
                        or attach_pid is not None
                    ):
                        raise OwnershipConflictError(
                            "assignment jobs require operation_id and worker continuation"
                        )
                    job_id = producer_turn_id(
                        operation_id, assignment["assignment_id"], 1, prefix="job"
                    )
                    request_hash = _canonical_admission_hash(
                        {
                            "command": command,
                            "label": label,
                            "cwd": cwd,
                            "log_path": log_path,
                            # Absent when unset: retries of older requests keep their hash.
                            **({"timeout_sec": timeout_sec} if timeout_sec is not None else {}),
                        }
                    )
                    prior = conn.execute(
                        "SELECT assignment_request_hash FROM jobs WHERE id=?",
                        (job_id,),
                    ).fetchone()
                    if prior is not None:
                        if prior["assignment_request_hash"] != request_hash:
                            raise OwnershipConflictError(
                                "job operation_id reused for different work"
                            )
                        return job_id
                    if (
                        assignment["state"] != "active"
                        or conn.execute(
                            "SELECT 1 FROM jobs WHERE assignment_id=? AND assignment_result_turn_id IS NULL LIMIT 1",
                            (assignment["assignment_id"],),
                        ).fetchone()
                        is not None
                    ):
                        raise OwnershipConflictError(
                            "assignment already has outstanding work for this turn"
                        )
                elif (
                    session_id
                    and conn.execute(
                        "SELECT 1 FROM mesh_tasks WHERE session_id=? AND queue_protocol=1 "
                        "AND status='running' AND assignment_id IS NOT NULL",
                        (session_id,),
                    ).fetchone()
                    is not None
                ):
                    raise ScopeForbiddenError(
                        "assignment job requires the current controller turn_id"
                    )
                conn.execute(
                    """
                    INSERT INTO jobs
                        (id, session_id, node_id, label, command, cwd, status,
                         started_at, started_epoch, log_path, notify, notify_agent,
                         created_at, updated_at, assignment_id, launch_turn_id,
                         assignment_request_hash, pid, pgid, timeout_sec)
                    VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        session_id,
                        node_id,
                        label,
                        command,
                        cwd,
                        now,
                        time.time(),
                        log_path,
                        int(notify and assignment is None),
                        int(notify_agent),
                        now,
                        now,
                        assignment["assignment_id"] if assignment else None,
                        turn_id,
                        request_hash,
                        attach_pid,
                        0 if attach_pid is not None else None,
                        timeout_sec,
                    ),
                )
                if assignment is not None:
                    conn.execute(
                        "UPDATE jobs SET launch_case_id=? WHERE id=?",
                        (assignment["case_id"], job_id),
                    )
                    conn.execute(
                        "UPDATE delegated_assignments SET job_id=?, updated_at=? WHERE assignment_id=?",
                        (job_id, now, assignment["assignment_id"]),
                    )
                    _agent_inbox.enqueue_assignment(
                        conn, assignment, _assignment.PROGRESS, job_id, "launched", now
                    )
                return job_id
        except (ScopeForbiddenError, OwnershipConflictError):
            raise
        except sqlite3.IntegrityError:
            if strict:
                raise
            logger.debug("event=db_register_job_duplicate job_id=%s", job_id)
            return None
        except Exception as exc:
            if strict:
                raise
            logger.warning("event=db_register_job_failed job_id=%s err=%s", job_id, exc)
            return None

    def watch_case_job(self, case_id: str, job_id: str, manager_id: str) -> dict[str, JsonValue]:
        """Subscribe the current Case Manager to one worker job from that Case."""
        with self._managed_write("watch_case_job") as conn:
            case = conn.execute(
                "SELECT status, (SELECT entity_id FROM flow_links "
                "WHERE flow_run_id = f.flow_run_id AND entity_type = 'session' AND role = 'manager' "
                "ORDER BY id DESC LIMIT 1) AS manager_id FROM flow_runs f WHERE flow_run_id = ?",
                (case_id,),
            ).fetchone()
            if case is None:
                return {"ok": False, "reason": "case_not_found"}
            if case["manager_id"] != manager_id:
                return {"ok": False, "reason": "not_case_manager"}
            if case["status"] in self._CLOSED_STATUSES:
                return {"ok": False, "reason": "case_closed"}
            job = conn.execute(
                "SELECT session_id, status FROM jobs WHERE id = ? AND launch_case_id = ?",
                (job_id, case_id),
            ).fetchone()
            if job is None or not job["session_id"] or job["session_id"] == manager_id:
                return {"ok": False, "reason": "not_a_worker_job_launched_in_this_case"}
            return _agent_inbox.watch_job(
                conn, case_id, job_id, manager_id, job["session_id"], job["status"], _now()
            )

    def start_job(
        self,
        job_id: str,
        pid: int,
        pgid: int,
        log_path: str | None = None,
        started_epoch: float | None = None,
        observed_command: str | None = None,
    ) -> None:
        """Record PID/PGID for a spawned job."""
        now = _now()
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    UPDATE jobs
                    SET pid = ?, pgid = ?, log_path = COALESCE(?, log_path),
                        started_epoch = COALESCE(?, started_epoch),
                        last_checked_at = ?,
                        last_probe_error = '',
                        last_seen_command = COALESCE(?, last_seen_command),
                        last_seen_started_epoch = COALESCE(?, last_seen_started_epoch),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        pid,
                        pgid,
                        log_path,
                        started_epoch,
                        now,
                        observed_command,
                        started_epoch,
                        now,
                        job_id,
                    ),
                )
        except Exception as e:
            logger.warning("event=db_start_job_failed job_id=%s err=%s", job_id, e)

    def record_job_probe(
        self,
        job_id: str,
        *,
        checked_at: str | None = None,
        observed_command: str | None = None,
        observed_started_epoch: float | None = None,
        probe_error: str = "",
        tail: str | None = None,
    ) -> None:
        """Persist the worker's latest look at a running job, with its recent output."""
        now = checked_at or _now()
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    UPDATE jobs
                    SET last_checked_at = ?,
                        last_probe_error = ?,
                        last_seen_command = COALESCE(?, last_seen_command),
                        last_seen_started_epoch = COALESCE(?, last_seen_started_epoch),
                        tail = COALESCE(?, tail),
                        updated_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (
                        now,
                        probe_error,
                        observed_command,
                        observed_started_epoch,
                        tail,
                        now,
                        job_id,
                    ),
                )
        except Exception as e:
            logger.warning("event=db_record_job_probe_failed job_id=%s err=%s", job_id, e)

    def complete_job(
        self,
        job_id: str,
        exit_code: int,
        tail: str = "",
    ) -> None:
        """Mark a running job as done."""
        now = _now()
        with self._managed_write("complete_job") as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'done', exit_code = ?, tail = ?,
                    finished_at = ?, updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (exit_code, tail, now, now, job_id),
            )

    def fail_job(
        self,
        job_id: str,
        error: str,
        status: str = "failed",
        *,
        exit_code: int | None = None,
    ) -> None:
        """End a running job in any state other than ``done``."""
        now = _now()
        with self._managed_write("fail_job") as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, exit_code = ?, tail = ?, finished_at = ?, updated_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (status, exit_code, error, now, now, job_id),
            )

    def _require_job_control(self, node_id: str, purpose: str) -> None:
        """An older worker ignores what it does not know: refuse instead of pretending."""
        if not self._node_advertises(node_id, "job_control"):
            raise CarrierUpgradeRequiredError(
                f"Worker '{node_id}' needs an update and a restart before it can {purpose}.",
                node_id=node_id,
            )

    def request_job_cancel(
        self,
        job_id: str,
        *,
        owner: tuple[str, str] | None,
        turn_id: str | None = None,
        turn_proof: str | None = None,
    ) -> dict[str, JsonValue]:
        """Ask the worker to stop a job; the worker reports how it really ended.

        ``owner`` is the calling agent's (session, node), held to the rule of
        ``consume_job_result``; None is the operator. A job that has already ended
        keeps its result.
        """
        with self._managed_write("request_job_cancel") as conn:
            row = conn.execute(
                "SELECT id, session_id, node_id, label, status, command, assignment_id, "
                "cancel_requested_at FROM jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise TurnNotFoundError("job not found", job_id=job_id)
            if owner is not None:
                self._require_job_owner(conn, row, *owner, turn_id, turn_proof)
            if row["status"] == "running" and row["cancel_requested_at"] is None:
                if not (row["command"] or "").strip():
                    raise OwnershipConflictError("this process was not started by the worker")
                self._require_job_control(row["node_id"], "cancel a job")
                now = _now()
                conn.execute(
                    "UPDATE jobs SET cancel_requested_at=?, updated_at=? WHERE id=?",
                    (now, now, job_id),
                )
            return {
                "job_id": job_id,
                "label": row["label"],
                "node_id": row["node_id"],
                "status": row["status"],
                "cancel_requested": row["status"] == "running",
            }

    def _require_job_owner(
        self,
        conn: sqlite3.Connection,
        job: sqlite3.Row,
        session_id: str,
        node_id: str,
        turn_id: str | None,
        turn_proof: str | None,
    ) -> None:
        if job["session_id"] != session_id or job["node_id"] != node_id:
            raise PermissionError("job is not owned by this session and node")
        if job["assignment_id"] is not None:
            owner = _assignment.active_owner(
                conn, session_id, node_id, turn_id or "", turn_proof or ""
            )
            if owner["assignment_id"] != job["assignment_id"]:
                raise ScopeForbiddenError("job belongs to a different assignment")

    def job_node_matches(self, job_id: str, node_id: str) -> bool | None:
        row = (
            self._conn()
            .execute(
                "SELECT node_id = ? FROM jobs WHERE id = ?",
                (node_id, job_id),
            )
            .fetchone()
        )
        return bool(row[0]) if row is not None else None

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        row = self._conn().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def list_jobs(
        self,
        node_id: str | None = None,
        status: str | None = None,
        session_id: str | None = None,
        ownership: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if node_id:
            clauses.append("node_id = ?")
            params.append(node_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        elif ownership == "unowned":
            # "Unowned" from the UI's perspective = not attached to a session the UI
            # can actually show. That is a genuinely NULL session_id OR an ORPHANED
            # one: set, but matching no known session (e.g. a job registered with a
            # backend/native UUID instead of the gateway session id). Both would
            # otherwise be invisible in EVERY session view and the old null-only
            # System panel — so a registered job could silently vanish. Surface both.
            clauses.append(
                "(jobs.session_id IS NULL OR NOT EXISTS "
                "(SELECT 1 FROM sessions WHERE sessions.session_id = jobs.session_id))"
            )
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        # Authoritatively flag orphaned jobs (session_id set but no matching session)
        # so the UI can render them honestly — with an "orphaned" marker instead of a
        # dead session link — no matter which view surfaces them. Correlated subquery,
        # no extra round-trip; the flag is additive so other callers ignore it.
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT jobs.*, completion.consumed_at,
                   CASE
                     WHEN jobs.session_id IS NOT NULL
                          AND NOT EXISTS (
                            SELECT 1 FROM sessions
                            WHERE sessions.session_id = jobs.session_id
                          )
                     THEN 1 ELSE 0
                   END AS orphaned
            FROM jobs LEFT JOIN job_completion_effects completion ON completion.job_id=jobs.id
            {where} ORDER BY created_at DESC LIMIT ?
            """,
                params,
            )
            .fetchall()
        )
        return [{k: v for k, v in dict(r).items() if k != "completion_enrolled"} for r in rows]

    def running_job_sessions(self, session_ids: list[str]) -> set[str]:
        """Requested owners with a running job; historical terminals never cap it."""
        ids: list[str] = sorted({sid for sid in session_ids if sid})
        out: set[str] = set()
        for start in range(0, len(ids), 500):
            chunk: list[str] = ids[start : start + 500]
            marks: str = ",".join("?" for _ in chunk)
            rows = (
                self._conn()
                .execute(
                    f"SELECT DISTINCT session_id FROM jobs "
                    f"WHERE status='running' AND session_id IN ({marks})",
                    chunk,
                )
                .fetchall()
            )
            out.update(str(row["session_id"]) for row in rows)
        return out

    def list_jobs_for_sessions(
        self, session_ids: list[str], limit: int = 200
    ) -> list[dict[str, Any]]:
        """[Cockpit] All jobs owned by ANY of `session_ids` in one query (no N+1).

        Used by the Case roster: a Case's sessions (manager + workers) are the join
        key, since a `watch_job` job carries the SESSION_ID of the process that
        registered it. Carries the same `orphaned` flag as list_jobs so a job whose
        session vanished is still rendered honestly."""
        if not session_ids:
            return []
        placeholders = ",".join("?" for _ in session_ids)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT jobs.*,
                   CASE
                     WHEN jobs.session_id IS NOT NULL
                          AND NOT EXISTS (
                            SELECT 1 FROM sessions
                            WHERE sessions.session_id = jobs.session_id
                          )
                     THEN 1 ELSE 0
                   END AS orphaned
            FROM jobs
            WHERE jobs.session_id IN ({placeholders})
            ORDER BY created_at DESC LIMIT ?
            """,
                [*session_ids, limit],
            )
            .fetchall()
        )
        return [{k: v for k, v in dict(r).items() if k != "completion_enrolled"} for r in rows]

    def get_session_token_totals(self, session_ids: list[str]) -> dict[str, dict[str, int]]:
        """[Cockpit] Batched per-session token totals (no N+1, no double-count).

        Authoritative per-request token columns live in llm_model_requests (one
        table deeper than llm_turns, which has no session_id); we join on turn_id
        and MUST filter is_duplicate=0 or retried/duplicated requests double-count.

        Cache de-duplication (A65): codex/adapter rows are recorded with
        ``input_token_semantics='includes_cache'`` — ``input_tokens`` already
        CONTAINS the cached-input portion AND ``cache_read_tokens`` reports it
        separately. Adding both double-counts the cached tokens (the codex burn
        was inflated ~2x). We subtract the cache from ``input`` for exactly those
        sources (proven against the DB: input >= cache_read in every such row);
        claude rows are recorded exclusive-cache (input excludes the cache) and
        are left untouched.

        ``total`` is the sum of ALL FOUR buckets (input + output + cache_read +
        cache_creation) — the same definition ``pricing.TokenTotals.total`` uses.
        This was previously ``input + output`` (cache excluded), so the roster
        "Total tokens" and the Session-detail cost could disagree. Returns
        {session_id: {input, output, cache_read, cache_creation, total}}.
        Sessions with no recorded requests are simply absent (caller renders 0)."""
        if not session_ids:
            return {}
        placeholders = ",".join("?" for _ in session_ids)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT t.session_id AS session_id,
                   COALESCE(SUM({_COST_INPUT_EXPR}), 0)              AS input,
                   COALESCE(SUM(r.output_tokens), 0)                 AS output,
                   COALESCE(SUM(r.cache_read_tokens), 0)             AS cache_read,
                   COALESCE(SUM(r.cache_creation_tokens), 0)         AS cache_creation
            FROM llm_turns t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE t.session_id IN ({placeholders}) AND r.is_duplicate = 0
            GROUP BY t.session_id
            HAVING COUNT(r.input_tokens) + COUNT(r.output_tokens)
                 + COUNT(r.cache_read_tokens) + COUNT(r.cache_creation_tokens) > 0
            """,
                list(session_ids),
            )
            .fetchall()
        )
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            d = dict(r)
            d["total"] = (
                (d.get("input") or 0)
                + (d.get("output") or 0)
                + (d.get("cache_read") or 0)
                + (d.get("cache_creation") or 0)
            )
            out[d["session_id"]] = d
        return out

    def session_usage_incomplete(self, session_id: str) -> bool:
        """Detect missing counters for this session with indexed, bounded-output reads."""
        row = (
            self._conn()
            .execute(
                """
            SELECT EXISTS (
                SELECT 1
                FROM llm_turns t
                WHERE t.session_id = ? AND t.started_at IS NOT NULL
                  AND COALESCE(t.final_status, '') != 'withdrawn'
                  AND NOT EXISTS (
                    SELECT 1 FROM llm_model_requests r WHERE r.turn_id = t.turn_id
                      AND r.is_duplicate = 0 AND (
                        r.input_tokens IS NOT NULL OR r.output_tokens IS NOT NULL
                        OR r.cache_read_tokens IS NOT NULL OR r.cache_creation_tokens IS NOT NULL
                      )
                  )
            ) OR EXISTS (
                SELECT 1
                FROM llm_turns t JOIN llm_model_requests r ON r.turn_id = t.turn_id
                WHERE t.session_id = ? AND r.is_duplicate = 0
                  AND COALESCE(t.final_status, '') != 'withdrawn'
                  AND COALESCE(r.usage_coverage, 'unknown') NOT IN ('complete', 'aggregate_only')
            ) OR EXISTS (
                SELECT 1 FROM mesh_tasks m
                WHERE m.session_id = ? AND m.started_at IS NOT NULL
                  AND m.status != 'withdrawn'
                  AND m.action IN ('create_session', 'resume_session', 'compact_session', 'run_oneoff', 'proactive_turn')
                  AND NOT EXISTS (SELECT 1 FROM llm_turns t WHERE t.turn_id = m.id)
            )
            """,
                (session_id, session_id, session_id),
            )
            .fetchone()
        )
        return bool(row[0])

    def session_provider_cost(self, session_id: str) -> dict[str, Any]:
        """Sum normalized per-turn SDK estimates with honest partial coverage."""
        row = (
            self._conn()
            .execute(
                """SELECT COUNT(*) AS turns,
                      COUNT(json_extract(metrics_json, '$.provider_reported_cost_usd')) AS priced_turns,
                      SUM(json_extract(metrics_json, '$.provider_reported_cost_usd')) AS usd
               FROM llm_turns WHERE session_id = ? AND COALESCE(final_status, '') != 'withdrawn'""",
                (session_id,),
            )
            .fetchone()
        )
        return {
            "usd": row["usd"],
            "priced_turns": row["priced_turns"],
            "turns": row["turns"],
            "coverage": "complete"
            if row["turns"] and row["turns"] == row["priced_turns"]
            else "partial",
        }

    def session_recovery_evidence(self, session_id: str) -> list[dict[str, Any]]:
        """One bounded join links old/new sessions, durable estimates and actual turns.
        A fork is not a recovery of the session it continues, so it is left out."""
        rows = (
            self._conn()
            .execute(
                f"""WITH related(session_id) AS MATERIALIZED (
                   SELECT ? UNION SELECT session_id FROM (
                       SELECT s.session_id FROM sessions s INDEXED BY idx_sessions_continued_from
                       WHERE s.continued_from = ? AND {_agent_inbox.REPLACEMENT_SQL} LIMIT 100
                   )
               ), recent AS MATERIALIZED (
                   SELECT turn.* FROM related r
                   CROSS JOIN mesh_tasks turn INDEXED BY idx_mesh_tasks_session_created
                   WHERE turn.session_id = r.session_id AND turn.turn_kind IN ('respawn', 'retry')
                   ORDER BY turn.created_at DESC LIMIT 20
               )
               SELECT token.id AS token_id, token.payload, turn.id AS task_id,
                      turn.session_id, turn.turn_kind, turn.status,
                      CASE WHEN {_agent_inbox.REPLACEMENT_SQL}
                           THEN s.continued_from END AS prior_session_id,
                      t.metrics_json, t.coverage_json, t.observed_models, t.requested_model,
                      t.final_status, t.backend, t.projection_version
               FROM recent turn
               JOIN sessions s ON s.session_id = turn.session_id
               JOIN mesh_tasks token ON token.id = turn.idempotency_key AND token.producer_turn_id = turn.id
               LEFT JOIN llm_turns t ON t.turn_id = turn.id
               WHERE token.action IN (?, ?)
               ORDER BY turn.created_at DESC LIMIT 20""",
                (session_id, session_id, RESPAWN_ACTION, QUOTA_RESUME_ACTION),
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def latest_context_observation(self, session_id: str) -> dict[str, Any] | None:
        """Latest turn only: a missing measurement must not revive pre-compact context."""
        row = (
            self._conn()
            .execute(
                """SELECT metrics_json, requested_model, observed_models, backend, projection_version,
                      COALESCE(ended_at, started_at, created_at) AS observed_at
               FROM llm_turns WHERE session_id = ? AND COALESCE(final_status, '') != 'withdrawn'
               ORDER BY COALESCE(started_at, created_at) DESC, turn_id DESC LIMIT 1""",
                (session_id,),
            )
            .fetchone()
        )
        if row is None:
            return None
        from src.services.context_economics import context_metrics

        metrics = context_metrics({**dict(row), "metrics": json.loads(row["metrics_json"] or "{}")})
        models = json.loads(row["observed_models"] or "[]")
        model = models[0] if len(models) == 1 else None if models else row["requested_model"]
        return {
            "context_tokens": metrics.get("turn_exit_context_tokens"),
            "context_window_tokens": metrics.get("context_window_tokens"),
            "model": model,
            "observed_at": row["observed_at"],
        }

    def recent_cache_write(
        self,
        session_id: str,
        turns: int | None = None,
    ) -> dict[str, Any] | None:
        """[quota-resume] The LARGEST prompt-cache write this session ever
        performed — the only observed quantity that answers "what does resuming
        this conversation cost?".

        Resuming hours later re-writes the whole prompt cache (the provider's TTL
        is ~1h), so the cost scales with the CONVERSATION, not with the next
        prompt. Context size itself is NOT recorded (rows carry
        ``usage_granularity='invocation_total'`` /
        ``usage_coverage='aggregate_only'``), so the estimate uses the biggest
        cache write the session actually performed.

        The window is the WHOLE session, not a recent slice — this was a live
        defect. A fat Manager loads its bulk context on the FIRST turn (observed:
        220k on turn 1) and then only writes small deltas per turn, so the last-N
        window saw ~20k and told the operator a 336k resume cost a cent → it
        resumed ``in_place`` and paid the very rewrite this seam exists to avoid.
        A session that ever wrote 220k has at least a 220k context to rebuild, so
        the whole-session MAX is the honest lower bound. It can over-count a
        session that was ``/compact``-ed after a big write, but over-counting only
        ever recommends the CHEAP ``fresh_manager`` — it costs transcript detail,
        never money. ``turns`` (optional) caps the scan to the newest N turns for
        callers that explicitly want a recency window; the default is the whole
        session. ``is_duplicate=0`` so a retried invocation cannot double-count.
        Returns ``{cache_creation, model, observed_at}`` or None."""
        if turns is not None:
            rows = (
                self._conn()
                .execute(
                    """
                SELECT r.cache_creation_tokens AS cache_creation,
                       r.model                 AS model,
                       COALESCE(t.ended_at, t.created_at) AS observed_at
                FROM (
                    SELECT turn_id, ended_at, created_at FROM llm_turns
                    WHERE session_id = ?
                    ORDER BY COALESCE(ended_at, created_at) DESC
                    LIMIT ?
                ) t
                JOIN llm_model_requests r ON r.turn_id = t.turn_id
                WHERE r.is_duplicate = 0
                """,
                    (session_id, max(1, int(turns))),
                )
                .fetchall()
            )
            if not rows:
                return None
            best = max(rows, key=lambda r: int(r["cache_creation"] or 0))
            return dict(best)
        # Whole-session largest cache write (the default, correct path). This
        # reads telemetry we already store (per-request cache_creation_tokens) —
        # it does NOT re-measure or re-derive anything. It is index-driven via
        # idx_llm_turns_session (session_id) → idx_llm_model_requests_turn: the
        # optimizer enters through this session's turns only. Do NOT drop that
        # index or reorder these joins — without the session_id index SQLite
        # falls back to a full scan of llm_model_requests, and this runs on the
        # UI-polled resume-state path.
        row = (
            self._conn()
            .execute(
                """
            SELECT r.cache_creation_tokens AS cache_creation,
                   r.model                 AS model,
                   COALESCE(t.ended_at, t.created_at) AS observed_at
            FROM llm_turns t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE t.session_id = ? AND r.is_duplicate = 0
            ORDER BY r.cache_creation_tokens DESC
            LIMIT 1
            """,
                (session_id,),
            )
            .fetchone()
        )
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # A65 cost read-model — bounded SQL aggregates over the same
    # llm_model_requests telemetry (is_duplicate=0 everywhere, includes_cache
    # corrected). Each call is ONE bounded GROUP BY; pricing lives in
    # src/control/cost_read_model.py.
    # ------------------------------------------------------------------

    def cost_usage_rows(
        self,
        *,
        dimension: str,
        granularity: str = "day",
        from_ts: str | None = None,
        to_ts: str | None = None,
        repo_path: str | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Per (time-bucket, dimension, model) token rows — the explorer fuel.

        One bounded GROUP BY over llm_model_requests joined to their turn/session
        (no N+1). ``dimension`` is one of project|backend|model|role|session;
        ``granularity='day'`` buckets by the request's UTC date. Rows carry the
        normalized (uncached) input + the four raw buckets; the assembler prices
        per model in Python and rolls up. ``is_duplicate=0`` replicates the
        proven de-dup filter; turns with no session_id are excluded here and
        surfaced separately via ``cost_unattributed``."""
        if dimension not in _COST_DIMENSIONS:
            raise ValueError(f"unknown cost dimension: {dimension}")
        dim_expr: str = _COST_DIMENSIONS[dimension]
        bucket_expr: str = (
            "substr(COALESCE(r.started_at, t.started_at, t.created_at), 1, 10)"
            if granularity == "day"
            else "''"
        )
        where = ["r.is_duplicate = 0", "t.session_id IS NOT NULL"]
        params: list[Any] = []
        if from_ts:
            where.append("COALESCE(r.started_at, t.started_at, t.created_at) >= ?")
            params.append(from_ts)
        if to_ts:
            where.append("COALESCE(r.started_at, t.started_at, t.created_at) <= ?")
            params.append(to_ts)
        if repo_path:
            where.append("s.repo_path = ?")
            params.append(repo_path)
        params.append(max(1, min(int(limit), 100_000)))
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT {bucket_expr} AS bucket,
                   {dim_expr} AS dim,
                   COALESCE(NULLIF(r.model, ''), '') AS model,
                   SUM({_COST_INPUT_EXPR})                              AS input,
                   SUM(COALESCE(r.output_tokens, 0))                    AS output,
                   SUM(COALESCE(r.cache_read_tokens, 0))                AS cache_read,
                   SUM(COALESCE(r.cache_creation_tokens, 0))            AS cache_creation,
                   COALESCE(NULLIF(t.backend, ''), s.backend, 'unknown') AS backend,
                   COALESCE(NULLIF(s.case_role, ''), 'standalone')      AS role
            FROM llm_turns t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            LEFT JOIN sessions s ON s.session_id = t.session_id
            WHERE {" AND ".join(where)}
            GROUP BY bucket, dim, r.model
            ORDER BY bucket, dim, model
            LIMIT ?
            """,
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def cost_case_rows(self, flow_run_id: str) -> Generator[dict[str, Any], None, None]:
        """Stream per-session/model usage with the oldest membership role.

        Each session joins through its first link exactly once, including those
        carrying additional historical role links.
        """
        cursor = self._conn().execute(
            f"""
            SELECT t.session_id AS session_id,
                   COALESCE(NULLIF(fl.role, ''), 'member') AS role,
                   COALESCE(NULLIF(r.model, ''), '') AS model,
                   SUM({_COST_INPUT_EXPR})                            AS input,
                   SUM(COALESCE(r.output_tokens, 0))                  AS output,
                   SUM(COALESCE(r.cache_read_tokens, 0))              AS cache_read,
                   SUM(COALESCE(r.cache_creation_tokens, 0))          AS cache_creation
            FROM (
                SELECT MIN(id) AS id FROM flow_links
                WHERE flow_run_id = ? AND entity_type = 'session'
                GROUP BY entity_id
            ) members
            JOIN flow_links fl ON fl.id = members.id
            JOIN llm_turns t ON t.session_id = fl.entity_id
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE r.is_duplicate = 0
            GROUP BY t.session_id, r.model
            ORDER BY t.session_id, model
            """,
            (flow_run_id,),
        )
        try:
            for row in cursor:
                yield dict(row)
        finally:
            cursor.close()

    def cost_session_model_rows(
        self,
        *,
        from_ts: str | None = None,
        to_ts: str | None = None,
        repo_path: str | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        """Per (session, model) token rows within a window — the top-spenders
        fuel. The assembler prices per model, rolls each session up, and sorts by
        USD. Bounded (LIMIT) so the read stays cheap on a grown DB."""
        where = ["r.is_duplicate = 0", "t.session_id IS NOT NULL"]
        params: list[Any] = []
        if from_ts:
            where.append("COALESCE(r.started_at, t.started_at, t.created_at) >= ?")
            params.append(from_ts)
        if to_ts:
            where.append("COALESCE(r.started_at, t.started_at, t.created_at) <= ?")
            params.append(to_ts)
        if repo_path:
            where.append("s.repo_path = ?")
            params.append(repo_path)
        params.append(max(1, min(int(limit), 100_000)))
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT t.session_id AS session_id,
                   COALESCE(NULLIF(r.model, ''), '') AS model,
                   SUM({_COST_INPUT_EXPR})                            AS input,
                   SUM(COALESCE(r.output_tokens, 0))                  AS output,
                   SUM(COALESCE(r.cache_read_tokens, 0))              AS cache_read,
                   SUM(COALESCE(r.cache_creation_tokens, 0))          AS cache_creation,
                   s.repo_path                                        AS repo_path,
                   COALESCE(NULLIF(t.backend, ''), s.backend, 'unknown') AS backend,
                   COALESCE(NULLIF(s.case_role, ''), 'standalone')    AS role
            FROM llm_turns t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            LEFT JOIN sessions s ON s.session_id = t.session_id
            WHERE {" AND ".join(where)}
            GROUP BY t.session_id, r.model
            ORDER BY (SUM({_COST_INPUT_EXPR}) + COALESCE(SUM(r.output_tokens), 0)) DESC
            LIMIT ?
            """,
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def cost_unattributed(
        self,
        *,
        from_ts: str | None = None,
        to_ts: str | None = None,
    ) -> list[dict[str, Any]]:
        """Per-model tokens on turns with NO session_id (not attributable to any
        session/project). Surfaced honestly as an ``unattributed`` bucket rather
        than silently dropped (the audit found 26 orphan-session + 14 no-session
        turns ≈ 11M tokens, ~0.2%)."""
        where = ["r.is_duplicate = 0", "t.session_id IS NULL"]
        params: list[Any] = []
        if from_ts:
            where.append("COALESCE(r.started_at, t.started_at, t.created_at) >= ?")
            params.append(from_ts)
        if to_ts:
            where.append("COALESCE(r.started_at, t.started_at, t.created_at) <= ?")
            params.append(to_ts)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT COALESCE(NULLIF(r.model, ''), '') AS model,
                   SUM({_COST_INPUT_EXPR})                            AS input,
                   SUM(COALESCE(r.output_tokens, 0))                  AS output,
                   SUM(COALESCE(r.cache_read_tokens, 0))              AS cache_read,
                   SUM(COALESCE(r.cache_creation_tokens, 0))          AS cache_creation
            FROM llm_turns t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE {" AND ".join(where)}
            GROUP BY r.model
            """,
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def list_cost_projects(
        self,
        *,
        from_ts: str | None = None,
        to_ts: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Distinct repo_paths with usage — the project-filter dropdown fuel,
        ordered by total tokens so the spenders float to the top. Rows also carry
        the per-project token rollup for the dashboard's spend-by-project card."""
        where = ["r.is_duplicate = 0", "t.session_id IS NOT NULL"]
        params: list[Any] = []
        if from_ts:
            where.append("COALESCE(r.started_at, t.started_at, t.created_at) >= ?")
            params.append(from_ts)
        if to_ts:
            where.append("COALESCE(r.started_at, t.started_at, t.created_at) <= ?")
            params.append(to_ts)
        params.append(max(1, min(int(limit), 1000)))
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT COALESCE(NULLIF(s.repo_path, ''), '<no repo path>') AS repo_path,
                   SUM({_COST_INPUT_EXPR})                            AS input,
                   SUM(COALESCE(r.output_tokens, 0))                  AS output,
                   SUM(COALESCE(r.cache_read_tokens, 0))              AS cache_read,
                   SUM(COALESCE(r.cache_creation_tokens, 0))          AS cache_creation
            FROM llm_turns t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            LEFT JOIN sessions s ON s.session_id = t.session_id
            WHERE {" AND ".join(where)}
            GROUP BY s.repo_path
            ORDER BY (SUM({_COST_INPUT_EXPR}) + COALESCE(SUM(r.output_tokens), 0)
                      + COALESCE(SUM(r.cache_read_tokens), 0)) DESC
            LIMIT ?
            """,
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def get_session_turn_counts(self, session_ids: list[str]) -> dict[str, int]:
        """[Cockpit] Batched turn count per session (no N+1). Counts ALL turns
        (including ones with no model-request row yet, e.g. an in-flight turn), so
        it is an honest activity depth — the operator's "was the manager shallow?"
        signal — not just turns that produced billed requests."""
        if not session_ids:
            return {}
        placeholders = ",".join("?" for _ in session_ids)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT session_id, COUNT(*) AS turn_count
            FROM llm_turns WHERE session_id IN ({placeholders})
              AND COALESCE(final_status, '') != 'withdrawn'
            GROUP BY session_id
            """,
                list(session_ids),
            )
            .fetchall()
        )
        return {r["session_id"]: r["turn_count"] for r in rows}

    def get_terminal_jobs_since(self, since: str) -> list[dict[str, Any]]:
        """Return jobs that reached a terminal state after `since`."""
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM jobs WHERE updated_at > ? AND {JOB_TERMINAL_SQL}",
                (since,),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def job_completion_page(self, after_id: str = "", limit: int = 25) -> dict[str, JsonValue]:
        """Compact eligible terminals, keyset-paged independently of wall clocks.

        Repeated sweeps discover transitions behind a previous cursor. The index
        covers the eligibility predicate; large command/log/history blobs are not
        materialized. Existing pre-J2 terminal jobs are deliberately not enrolled.
        """
        from .job_completion import JOB_COMPLETION_BATCH, compact_job

        limit = max(1, min(int(limit), JOB_COMPLETION_BATCH))
        rows = (
            self._conn()
            .execute(
                "SELECT id, session_id, substr(node_id,1,128) AS node_id, "
                "substr(label,1,512) AS label, status, exit_code, "
                "substr(COALESCE(tail,''),-1500) AS tail, notify, notify_agent "
                f"FROM jobs WHERE completion_enrolled=1 AND {JOB_TERMINAL_SQL} "
                "AND (notify=1 OR notify_agent=1) AND id > ? ORDER BY id LIMIT ?",
                (after_id, limit),
            )
            .fetchall()
        )
        return {
            "jobs": [compact_job(dict(r)).model_dump(mode="json") for r in rows],
            "next_cursor": str(rows[-1]["id"]) if len(rows) == limit else None,
        }

    def stage_job_completion(self, job: dict[str, JsonValue], source: str = "local") -> None:
        """Immutable delivery intent, separate from either effect's acknowledgement."""
        self.stage_job_completions([job], source)

    def stage_job_completions(
        self, jobs: list[dict[str, JsonValue]], source: str = "local"
    ) -> None:
        from .job_completion import JOB_COMPLETION_BATCH, compact_job

        if source not in ("local", "remote") or len(jobs) > JOB_COMPLETION_BATCH:
            raise ValueError("invalid job completion batch")
        snapshots = [compact_job(job) for job in jobs]
        if not snapshots:
            return
        with self._managed_write("stage_job_completion") as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO job_completion_effects "
                "(job_id, source, payload, notification_state, action_state, updated_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                [
                    (j.id, source, j.model_dump_json(), "pending" if j.notify else "done", _now())
                    for j in snapshots
                    if j.notify or j.notify_agent
                ],
            )

    def stage_local_job_completions(self, limit: int = 25) -> int:
        """One bounded discovery SELECT plus batched inserts; no timestamp cursor."""
        from .job_completion import JOB_COMPLETION_BATCH

        rows = (
            self._conn()
            .execute(
                "SELECT id, session_id, substr(node_id,1,128) AS node_id, "
                "substr(label,1,512) AS label, status, exit_code, "
                "substr(COALESCE(tail,''),-1500) AS tail, notify, notify_agent "
                f"FROM jobs j WHERE completion_enrolled=1 AND {JOB_TERMINAL_SQL} "
                "AND (notify=1 OR notify_agent=1) AND NOT EXISTS "
                "(SELECT 1 FROM job_completion_effects e WHERE e.job_id=j.id) "
                "ORDER BY id LIMIT ?",
                (max(1, min(int(limit), JOB_COMPLETION_BATCH)),),
            )
            .fetchall()
        )
        if not rows:
            return 0
        self.stage_job_completions([dict(r) for r in rows])
        return len(rows)

    def pending_job_completions(
        self, *, include_remote: bool = False, unattempted_only: bool = False, limit: int = 25
    ) -> list[str]:
        from .job_completion import JOB_COMPLETION_BATCH

        rows = (
            self._conn()
            .execute(
                "SELECT e.job_id FROM job_completion_effects e "
                "LEFT JOIN jobs j ON j.id=e.job_id "
                "LEFT JOIN delegated_assignments a ON a.assignment_id=j.assignment_id "
                "LEFT JOIN mesh_tasks t ON t.id=a.active_turn_id "
                "LEFT JOIN flow_runs f ON f.flow_run_id=a.case_id "
                "WHERE (e.notification_state='pending' OR e.action_state='pending') "
                "AND (e.lease_until IS NULL OR e.lease_until <= ?) AND (e.source='local' OR ?) "
                "AND (NOT ? OR (e.notification_attempts=0 AND e.action_attempts=0)) "
                "AND (a.assignment_id IS NULL OR j.assignment_result_turn_id IS NOT NULL "
                "OR f.status IN ('closed','cancelled') "
                "OR (a.state='waiting' AND a.job_id=j.id AND t.status='completed')) "
                "ORDER BY e.updated_at, e.job_id LIMIT ?",
                (
                    time.time(),
                    int(include_remote),
                    int(unattempted_only),
                    max(1, min(int(limit), JOB_COMPLETION_BATCH)),
                ),
            )
            .fetchall()
        )
        return [str(r[0]) for r in rows]

    def get_job_completion(self, job_id: str) -> dict[str, JsonValue] | None:
        row = (
            self._conn()
            .execute(
                "SELECT * FROM job_completion_effects WHERE job_id=?",
                (job_id,),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def consume_job_result(
        self,
        job_id: str,
        session_id: str,
        node_id: str,
        *,
        turn_id: str | None = None,
        turn_proof: str | None = None,
    ) -> dict[str, JsonValue]:
        """Read bounded evidence and consume a terminal result in one transaction.

        A running job is only observed. A terminal read retires an unstarted wake
        atomically with acknowledgment. Start and consumption serialize on the
        same SQLite writer: an already-started wake wins and is never cancelled.
        """
        from .job_completion import compact_job

        now = _now()
        with self._managed_write("consume_job_result") as conn:
            row = conn.execute(
                "SELECT id, session_id, node_id, substr(label,1,512) AS label, "
                "status, exit_code, substr(COALESCE(tail,''),-1500) AS tail, "
                "substr(COALESCE(log_path,''),1,1000) AS log_path, notify, notify_agent, "
                "assignment_id, timeout_sec, cancel_requested_at, last_checked_at "
                "FROM jobs WHERE id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise TurnNotFoundError("job not found", job_id=job_id)
            self._require_job_owner(conn, row, session_id, node_id, turn_id, turn_proof)
            result: dict[str, JsonValue] = dict(row)
            result["consumed"] = False
            if row["assignment_id"] is not None:
                # Observing an assigned result cannot retire its continuation.
                return result
            if row["status"] == "running":
                return result
            snapshot = compact_job(result)
            wake_id = producer_turn_id(f"watched:{job_id}", session_id, 1, prefix="jturn")
            wake = conn.execute(
                "SELECT status, revision, started_at FROM mesh_tasks WHERE id=?",
                (wake_id,),
            ).fetchone()
            if wake is not None and (
                wake["status"] in ("running", "recovery_required")
                or (
                    wake["status"] in ("queued", "pending", "claimed")
                    and wake["started_at"] is not None
                )
            ):
                raise OwnershipConflictError(
                    "job result is already being delivered by a running continuation",
                    task_id=wake_id,
                )
            conn.execute(
                "INSERT OR IGNORE INTO job_completion_effects "
                "(job_id,source,payload,notification_state,action_state,updated_at) "
                "VALUES (?,'local',?,?,'done',?)",
                (job_id, snapshot.model_dump_json(), "pending" if snapshot.notify else "done", now),
            )
            conn.execute(
                "UPDATE job_completion_effects SET consumed_at=COALESCE(consumed_at,?), "
                "action_state='done', action_error=NULL, updated_at=? WHERE job_id=?",
                (now, now, job_id),
            )
            if wake is not None and wake["status"] in ("queued", "pending", "claimed"):
                conn.execute(
                    "UPDATE mesh_tasks SET status='withdrawn', revision=revision+1, "
                    "completed_at=?,updated_at=?,effects_state='telemetry',lineage_state='void', "
                    "lineage_token=NULL,lineage_lease_until=CASE WHEN lineage_state='pending' "
                    "THEN lineage_lease_until ELSE NULL END "
                    "WHERE id=? AND status IN ('queued','pending','claimed') AND started_at IS NULL",
                    (now, now, wake_id),
                )
                conn.execute(
                    "INSERT INTO mesh_turn_revisions(task_id,revision,actor,change_kind,created_at) "
                    "VALUES (?,?,?,'withdraw',?)",
                    (wake_id, int(wake["revision"]) + 1, f"job_consumed:{session_id}", now),
                )
                _insert_watched_job_withdrawal_audit(conn, wake_id, "job_consumed", now)
            result["consumed"] = True
            return result

    def claim_job_completion(self, job_id: str) -> dict[str, JsonValue] | None:
        from .job_completion import JOB_EFFECT_LEASE_SEC

        token = uuid.uuid4().hex
        with self._managed_write("claim_job_completion") as conn:
            conn.execute(
                "UPDATE job_completion_effects SET lease_token=?, lease_until=? "
                "WHERE job_id=? AND (notification_state='pending' OR action_state='pending') "
                "AND (lease_until IS NULL OR lease_until <= ?)",
                (token, time.time() + JOB_EFFECT_LEASE_SEC, job_id, time.time()),
            )
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                return None
            return dict(
                conn.execute(
                    "SELECT * FROM job_completion_effects WHERE job_id=?", (job_id,)
                ).fetchone()
            )

    def _assignment_job_unavailable(self, conn: sqlite3.Connection, job_id: str, now: str) -> None:
        assignment = self._watched_assignment(conn, job_id)
        if (
            assignment is None
            or assignment["state"] != "waiting"
            or assignment["job_id"] != job_id
            or assignment["case_status"] in self._CLOSED_STATUSES
        ):
            return
        conn.execute(
            "UPDATE delegated_assignments SET state='unresolved', issue='job_continuation_unavailable', "
            "updated_at=? WHERE assignment_id=?",
            (now, assignment["assignment_id"]),
        )
        _agent_inbox.enqueue_assignment(
            conn,
            assignment,
            _assignment.PROGRESS,
            f"{job_id}-unavailable",
            "job_continuation_unavailable",
            now,
        )

    def begin_job_effect(self, job_id: str, token: str, effect: str) -> bool:
        from .job_completion import JOB_EFFECT_ATTEMPTS

        if effect not in ("notification", "action"):
            raise ValueError("invalid job effect")
        with self._managed_write("begin_job_effect") as conn:
            now = _now()
            # A crash on the last attempt leaves pending+attempts=max. Finalize
            # that unknown outcome durably, rather than silently retry forever.
            conn.execute(
                f"UPDATE job_completion_effects SET {effect}_state='dead', "
                f"{effect}_error='attempts_exhausted_or_outcome_unknown', updated_at=? "
                f"WHERE job_id=? AND lease_token=? AND {effect}_state='pending' "
                f"AND lease_until > ? AND {effect}_attempts >= ?",
                (now, job_id, token, time.time(), JOB_EFFECT_ATTEMPTS),
            )
            if effect == "action" and conn.execute("SELECT changes()").fetchone()[0]:
                self._assignment_job_unavailable(conn, job_id, now)
            conn.execute(
                f"UPDATE job_completion_effects SET {effect}_attempts={effect}_attempts+1 "
                f"WHERE job_id=? AND lease_token=? AND lease_until > ? "
                f"AND {effect}_state='pending' AND {effect}_attempts < ?",
                (job_id, token, time.time(), JOB_EFFECT_ATTEMPTS),
            )
            return conn.execute("SELECT changes()").fetchone()[0] == 1

    def finish_job_effect(
        self, job_id: str, token: str, effect: str, state: str, error: str = ""
    ) -> bool:
        if effect not in ("notification", "action") or state not in ("pending", "done", "dead"):
            raise ValueError("invalid job effect transition")
        state_expr: str = (
            "CASE WHEN consumed_at IS NOT NULL THEN 'done' ELSE ? END"
            if effect == "action"
            else "?"
        )
        error_expr: str = (
            "CASE WHEN consumed_at IS NOT NULL THEN NULL ELSE ? END" if effect == "action" else "?"
        )
        with self._managed_write("finish_job_effect") as conn:
            now = _now()
            changed = (
                conn.execute(
                    f"UPDATE job_completion_effects SET {effect}_state={state_expr}, "
                    f"{effect}_error={error_expr}, updated_at=? "
                    "WHERE job_id=? AND lease_token=? AND lease_until > ?",
                    (state, error[:500] or None, now, job_id, token, time.time()),
                ).rowcount
                == 1
            )
            if changed and effect == "action" and state == "dead":
                self._assignment_job_unavailable(conn, job_id, now)
            return changed

    def refund_job_effect(self, job_id: str, token: str, effect: str) -> None:
        if effect not in ("notification", "action"):
            raise ValueError("invalid job effect")
        with self._managed_write("refund_job_effect") as conn:
            conn.execute(
                f"UPDATE job_completion_effects SET {effect}_attempts=MAX(0,{effect}_attempts-1) "
                "WHERE job_id=? AND lease_token=? AND lease_until > ?",
                (job_id, token, time.time()),
            )

    def release_job_completion(self, job_id: str, token: str) -> None:
        with self._managed_write("release_job_completion") as conn:
            conn.execute(
                "UPDATE job_completion_effects SET lease_until=NULL, lease_token=NULL "
                "WHERE job_id=? AND lease_token=?",
                (job_id, token),
            )

    def get_running_jobs_for_node(self, node_id: str) -> list[dict[str, Any]]:
        rows = (
            self._conn()
            .execute(
                "SELECT * FROM jobs WHERE node_id = ? AND status = 'running'",
                (node_id,),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Mesh health samples (M5)
    # ------------------------------------------------------------------

    def record_mesh_health_sample(self, source: str = "manual") -> dict[str, Any]:
        """Append one aggregate mesh health sample and enforce retention."""
        snapshot = self.stats()
        mesh_load = snapshot.get("mesh_load") or {}
        sampled_at: str = _now()
        row: dict[str, Any] = {
            "sampled_at": sampled_at,
            "source": source,
            "sessions_busy": int(snapshot.get("sessions_busy") or 0),
            "tasks_pending": int(snapshot.get("tasks_pending") or 0),
            "tasks_claimed": int(snapshot.get("tasks_claimed") or 0),
            "nodes_online": int(snapshot.get("nodes_online") or 0),
            "nodes_total": int(snapshot.get("nodes_total") or 0),
            "slots_used": int(mesh_load.get("slots_used") or 0),
            "slots_total": int(mesh_load.get("slots_total") or 0),
            "slots_available": int(mesh_load.get("slots_available") or 0),
            "active_tasks": int(mesh_load.get("active_tasks") or 0),
            "stale_busy_sessions": int(mesh_load.get("stale_busy_sessions") or 0),
            "nodes_with_live_state": int(mesh_load.get("nodes_with_live_state") or 0),
            "nodes_without_live_state": int(mesh_load.get("nodes_without_live_state") or 0),
            "stale_live_state_nodes_json": json.dumps(
                mesh_load.get("stale_live_state_nodes") or []
            ),
        }
        try:
            with self._write() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO mesh_health_samples (
                        sampled_at, source, sessions_busy, tasks_pending,
                        tasks_claimed, nodes_online, nodes_total, slots_used,
                        slots_total, slots_available, active_tasks,
                        stale_busy_sessions, nodes_with_live_state,
                        nodes_without_live_state, stale_live_state_nodes_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["sampled_at"],
                        row["source"],
                        row["sessions_busy"],
                        row["tasks_pending"],
                        row["tasks_claimed"],
                        row["nodes_online"],
                        row["nodes_total"],
                        row["slots_used"],
                        row["slots_total"],
                        row["slots_available"],
                        row["active_tasks"],
                        row["stale_busy_sessions"],
                        row["nodes_with_live_state"],
                        row["nodes_without_live_state"],
                        row["stale_live_state_nodes_json"],
                    ),
                )
                row["id"] = int(cur.lastrowid)
            self.prune_mesh_health_samples()
        except Exception as e:
            logger.warning("event=db_record_mesh_health_sample_failed err=%s", e)
        return self._decode_mesh_health_sample(row)

    def maybe_record_mesh_health_sample(
        self,
        source: str = "manual",
        *,
        min_interval_seconds: float = 30.0,
    ) -> dict[str, Any] | None:
        """Append a sample at most once per source interval."""
        now = time.monotonic()
        with _mesh_health_sample_lock:
            last = _mesh_health_last_sample.get(source)
            if last is not None and now - last < max(1.0, min_interval_seconds):
                return None
            _mesh_health_last_sample[source] = now
        return self.record_mesh_health_sample(source=source)

    def list_mesh_health_samples(
        self,
        *,
        since: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 1000))
        params: list[Any] = []
        where = ""
        if since:
            where = "WHERE sampled_at >= ?"
            params.append(since)
        params.append(bounded_limit)
        rows = (
            self._conn()
            .execute(
                f"""
            SELECT * FROM mesh_health_samples
            {where}
            ORDER BY sampled_at DESC
            LIMIT ?
            """,
                params,
            )
            .fetchall()
        )
        return [self._decode_mesh_health_sample(dict(r)) for r in rows]

    def prune_mesh_health_samples(
        self,
        *,
        retention_hours: int = 48,
        max_rows: int = 10000,
    ) -> None:
        cutoff = (datetime.now(tz=UTC) - timedelta(hours=max(1, retention_hours))).isoformat()
        try:
            with self._write() as conn:
                conn.execute("DELETE FROM mesh_health_samples WHERE sampled_at < ?", (cutoff,))
                conn.execute(
                    """
                    DELETE FROM mesh_health_samples
                    WHERE id NOT IN (
                        SELECT id FROM mesh_health_samples
                        ORDER BY sampled_at DESC
                        LIMIT ?
                    )
                    """,
                    (max(1, max_rows),),
                )
        except Exception as e:
            logger.debug("event=db_prune_mesh_health_samples_failed err=%s", e)

    def _decode_mesh_health_sample(self, row: dict[str, Any]) -> dict[str, Any]:
        raw_nodes = row.pop("stale_live_state_nodes_json", "[]")
        try:
            stale_nodes = json.loads(raw_nodes) if isinstance(raw_nodes, str) else raw_nodes
        except Exception:
            stale_nodes = []
        row["stale_live_state_nodes"] = stale_nodes if isinstance(stale_nodes, list) else []
        return row

    # ------------------------------------------------------------------
    # Web Push subscriptions (#21)
    # ------------------------------------------------------------------

    def upsert_push_subscription(
        self,
        endpoint: str,
        p256dh_key: str,
        auth_key: str,
        label: str | None = None,
    ) -> None:
        """Insert or refresh a browser push subscription (idempotent by endpoint).

        Re-subscribing from the same browser re-enables and refreshes keys/label.
        """
        now = _now()
        try:
            with self._write() as conn:
                conn.execute(
                    """
                    INSERT INTO push_subscriptions
                        (endpoint, p256dh_key, auth_key, enabled, label,
                         last_error, created_at, updated_at)
                    VALUES (?, ?, ?, 1, ?, NULL, ?, ?)
                    ON CONFLICT(endpoint) DO UPDATE SET
                        p256dh_key = excluded.p256dh_key,
                        auth_key   = excluded.auth_key,
                        enabled    = 1,
                        label      = excluded.label,
                        last_error = NULL,
                        updated_at = excluded.updated_at
                    """,
                    (endpoint, p256dh_key, auth_key, label, now, now),
                )
        except Exception as e:
            logger.warning("event=db_upsert_push_subscription_failed err=%s", e)

    def list_push_subscriptions(self, enabled_only: bool = True) -> list[dict[str, Any]]:
        try:
            if enabled_only:
                rows = (
                    self._conn()
                    .execute(
                        "SELECT * FROM push_subscriptions WHERE enabled = 1 ORDER BY created_at"
                    )
                    .fetchall()
                )
            else:
                rows = (
                    self._conn()
                    .execute("SELECT * FROM push_subscriptions ORDER BY created_at")
                    .fetchall()
                )
            return [dict(r) for r in rows]
        except Exception as e:
            logger.debug("event=db_list_push_subscriptions_failed err=%s", e)
            return []

    def disable_push_subscription(self, endpoint: str) -> None:
        """Disable a subscription (unsubscribe or after a permanent send error)."""
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE push_subscriptions SET enabled = 0, updated_at = ? WHERE endpoint = ?",
                    (_now(), endpoint),
                )
        except Exception as e:
            logger.warning("event=db_disable_push_subscription_failed err=%s", e)

    def mark_push_error(self, endpoint: str, error: str) -> None:
        """Record the last transient send error without disabling the subscription."""
        try:
            with self._write() as conn:
                conn.execute(
                    "UPDATE push_subscriptions SET last_error = ?, updated_at = ? WHERE endpoint = ?",
                    (str(error)[:500], _now(), endpoint),
                )
        except Exception as e:
            logger.debug("event=db_mark_push_error_failed err=%s", e)

    def list_recent_system_alerts(self, limit: int = 20) -> list[dict[str, Any]]:
        """Read-only surface for ``system_alerts`` — written by the external
        ``aiteam-healthcheck.sh`` liveness probe, which runs OUTSIDE this
        process on purpose (it must still work when the gateway itself is
        unresponsive). This process never writes the table, only reads it."""
        try:
            rows = (
                self._conn()
                .execute(
                    "SELECT id, source, kind, message, detail, opened_at, resolved_at "
                    "FROM system_alerts ORDER BY opened_at DESC LIMIT ?",
                    (max(1, int(limit)),),
                )
                .fetchall()
            )
            return [dict(r) for r in rows]
        except Exception as e:
            logger.debug("event=db_list_system_alerts_failed err=%s", e)
            return []

    # ------------------------------------------------------------------
    # Session cache heartbeats (A80)
    # ------------------------------------------------------------------

    def recent_cache_evidence(self, session_id: str, turns: int = 5) -> dict[str, Any] | None:
        """Newest bounded cache-token evidence for one session.

        Returns the strongest cache-bearing request from the last ``turns`` turns:
        ``{cache_read_tokens, cache_creation_tokens, observed_at, task_id, model}``.
        Read-only and bounded by a small turn subquery so scheduler ticks do not
        scan the telemetry table.
        """
        rows = (
            self._conn()
            .execute(
                """
            SELECT r.cache_read_tokens, r.cache_creation_tokens, r.model,
                   COALESCE(t.ended_at, t.created_at) AS observed_at,
                   t.task_id
            FROM (
                SELECT turn_id, task_id, ended_at, created_at FROM llm_turns
                WHERE session_id = ?
                ORDER BY COALESCE(ended_at, created_at) DESC
                LIMIT ?
            ) t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE r.is_duplicate = 0
            """,
                (session_id, max(1, int(turns))),
            )
            .fetchall()
        )
        if not rows:
            return None
        best = max(
            rows,
            key=lambda r: int(r["cache_read_tokens"] or 0) + int(r["cache_creation_tokens"] or 0),
        )
        return dict(best)

    def latest_cache_evidence(self, session_id: str, turns: int = 5) -> dict[str, Any] | None:
        """Latest successful cache-token evidence for one session.

        ``recent_cache_evidence`` intentionally returns the strongest request in
        a bounded window. Heartbeat scheduling needs freshness instead: the most
        recent successful turn that actually touched prompt-cache accounting.
        Quota refusals are not useful cache-preservation work: when quota is
        exhausted, heartbeat delivery must be blocked by quota state instead of
        pretending the refusal refreshed the session.
        """
        rows = (
            self._conn()
            .execute(
                """
            SELECT t.task_id, t.observed_at, MAX(r.model) AS model,
                   COALESCE(SUM(r.cache_read_tokens), 0) AS cache_read_tokens,
                   COALESCE(SUM(r.cache_creation_tokens), 0) AS cache_creation_tokens
            FROM (
                SELECT turn_id, task_id, ended_at, created_at,
                       COALESCE(ended_at, created_at) AS observed_at
                FROM llm_turns
                WHERE session_id = ?
                  AND COALESCE(final_status, 'success') IN ('success', 'completed')
                ORDER BY COALESCE(ended_at, created_at) DESC
                LIMIT ?
            ) t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE r.is_duplicate = 0
            GROUP BY t.turn_id, t.task_id, t.observed_at
            ORDER BY observed_at DESC
            """,
                (session_id, max(1, int(turns))),
            )
            .fetchall()
        )
        for row in rows:
            token_sum = int(row["cache_read_tokens"] or 0) + int(row["cache_creation_tokens"] or 0)
            if token_sum > 0:
                return dict(row)
        return None

    def cache_evidence_for_task(self, session_id: str, task_id: str) -> dict[str, Any] | None:
        """Cache-token evidence for one task in one session, if telemetry landed."""
        sid = str(session_id or "").strip()
        tid = str(task_id or "").strip()
        if not sid or not tid:
            return None
        row = (
            self._conn()
            .execute(
                """
            SELECT t.task_id, COALESCE(t.ended_at, t.created_at) AS observed_at,
                   MAX(r.model) AS model,
                   COALESCE(SUM(r.cache_read_tokens), 0) AS cache_read_tokens,
                   COALESCE(SUM(r.cache_creation_tokens), 0) AS cache_creation_tokens
            FROM llm_turns t
            JOIN llm_model_requests r ON r.turn_id = t.turn_id
            WHERE t.session_id = ?
              AND t.task_id = ?
              AND r.is_duplicate = 0
            GROUP BY t.task_id, COALESCE(t.ended_at, t.created_at)
            ORDER BY observed_at DESC
            LIMIT 1
            """,
                (sid, tid),
            )
            .fetchone()
        )
        if row is None:
            return None
        out = dict(row)
        token_sum = int(out.get("cache_read_tokens") or 0) + int(
            out.get("cache_creation_tokens") or 0
        )
        return out if token_sum > 0 else None

    def _cache_heartbeat_next_due(self, last_touch: str | None, interval_sec: int) -> str:
        base = _parse_datetime_utc(last_touch) or datetime.now(UTC)
        return (base + timedelta(seconds=max(60, int(interval_sec)))).isoformat()

    def refresh_cache_heartbeat_from_recent_evidence(self, session_id: str) -> bool:
        """Advance an active heartbeat controller from authoritative turn data."""
        sid = str(session_id or "").strip()
        if not sid:
            return False
        evidence = self.latest_cache_evidence(sid)
        observed_at = str((evidence or {}).get("observed_at") or "").strip()
        observed_dt = _parse_datetime_utc(observed_at)
        if evidence is None or observed_dt is None:
            return False
        read_tokens = int(evidence.get("cache_read_tokens") or 0)
        creation_tokens = int(evidence.get("cache_creation_tokens") or 0)
        now = _now()
        changed = False
        with self._write() as conn:
            rows = conn.execute(
                """
                SELECT id, last_cache_touch_at, interval_sec
                FROM session_cache_heartbeats
                WHERE session_id = ? AND status IN ('observe_only', 'active')
                """,
                (sid,),
            ).fetchall()
            for row in rows:
                last_dt = _parse_datetime_utc(row["last_cache_touch_at"])
                if last_dt is not None and observed_dt <= last_dt:
                    continue
                next_due = self._cache_heartbeat_next_due(
                    observed_at,
                    int(row["interval_sec"] or cache_heartbeat_interval_sec()),
                )
                conn.execute(
                    """
                    UPDATE session_cache_heartbeats
                    SET last_cache_touch_at = ?, last_cache_read_tokens = ?,
                        last_cache_creation_tokens = ?, next_due_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (observed_at, read_tokens, creation_tokens, next_due, now, row["id"]),
                )
                changed = True
        return changed

    def refresh_cache_heartbeats_from_recent_evidence(self, limit: int = 100) -> int:
        """Refresh active heartbeat clocks before evaluating due work."""
        rows = (
            self._conn()
            .execute(
                """
            SELECT session_id FROM session_cache_heartbeats
            WHERE status IN ('observe_only', 'active')
            ORDER BY
                CASE
                    WHEN next_due_at IS NOT NULL AND next_due_at <= ? THEN 0
                    ELSE 1
                END,
                COALESCE(next_due_at, updated_at) ASC,
                updated_at DESC
            LIMIT ?
            """,
                (_now(), max(1, min(int(limit), 500))),
            )
            .fetchall()
        )
        changed = 0
        seen: set[str] = set()
        for row in rows:
            session_id = str(row["session_id"] or "")
            if not session_id or session_id in seen:
                continue
            seen.add(session_id)
            changed += 1 if self.refresh_cache_heartbeat_from_recent_evidence(session_id) else 0
        return changed

    def ensure_cache_heartbeat_owner(
        self,
        session_id: str,
        *,
        reason: str,
        owner_type: str,
        owner_id: str,
        expected_runtime_sec: int | None = None,
        expires_at: str | None = None,
        max_beats: int | None = None,
    ) -> dict[str, Any] | None:
        """Create/update a heartbeat controller owner.

        Observe-only is default-on; paid active mode requires
        ``CACHE_HEARTBEAT_ACTIVE``. Adding a second owner to an active episode
        reuses the controller and does not reset its beat count.
        """
        sid = str(session_id or "").strip()
        oid = str(owner_id or "").strip()
        if not sid or not oid:
            return None
        reason_s = str(reason or "").strip()[:64]
        owner_type_s = str(owner_type or "").strip()[:64]
        if reason_s not in ("case_wait_group", "watched_job", "manual", "agent_requested"):
            return None
        if not owner_type_s:
            return None
        now = _now()
        ttl = cache_heartbeat_ttl_sec()
        interval = cache_heartbeat_interval_sec()
        hard = cache_heartbeat_hard_max_beats()
        maxb = min(max(1, int(max_beats or cache_heartbeat_max_beats_default())), hard)
        default_exp = (datetime.now(UTC) + timedelta(seconds=(interval * maxb) + ttl)).isoformat()
        exp = expires_at or default_exp
        evidence = self.latest_cache_evidence(sid)
        last_touch = (evidence or {}).get("observed_at") or now
        status = "active" if cache_heartbeat_active_enabled() else "observe_only"
        heartbeat_id = ""
        try:
            with self._write() as conn:
                row = conn.execute(
                    """
                    SELECT * FROM session_cache_heartbeats
                    WHERE session_id = ? AND status IN ('observe_only', 'active')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (sid,),
                ).fetchone()
                if row is None:
                    heartbeat_id = f"schb_{uuid.uuid4().hex[:12]}"
                    conn.execute(
                        """
                        INSERT INTO session_cache_heartbeats (
                            id, session_id, status, ttl_sec, interval_sec,
                            next_due_at, expires_at, beat_count, max_beats,
                            hard_max_beats, last_cache_touch_at,
                            last_cache_read_tokens, last_cache_creation_tokens,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            heartbeat_id,
                            sid,
                            status,
                            ttl,
                            interval,
                            self._cache_heartbeat_next_due(str(last_touch), interval),
                            exp,
                            maxb,
                            hard,
                            str(last_touch),
                            int((evidence or {}).get("cache_read_tokens") or 0),
                            int((evidence or {}).get("cache_creation_tokens") or 0),
                            now,
                            now,
                        ),
                    )
                else:
                    current = dict(row)
                    heartbeat_id = str(current["id"])
                    next_status = (
                        "active" if cache_heartbeat_active_enabled() else current["status"]
                    )
                    current_touch = _parse_datetime_utc(current.get("last_cache_touch_at"))
                    evidence_touch = _parse_datetime_utc(str(last_touch))
                    should_refresh_touch = evidence_touch is not None and (
                        current_touch is None or evidence_touch > current_touch
                    )
                    next_due = (
                        self._cache_heartbeat_next_due(str(last_touch), interval)
                        if should_refresh_touch
                        else current.get("next_due_at")
                    )
                    conn.execute(
                        """
                        UPDATE session_cache_heartbeats
                        SET status = ?, ttl_sec = ?, interval_sec = ?,
                            expires_at = MAX(COALESCE(expires_at, ''), ?),
                            max_beats = MAX(max_beats, ?),
                            hard_max_beats = MAX(hard_max_beats, ?),
                            last_cache_touch_at = CASE WHEN ? THEN ? ELSE last_cache_touch_at END,
                            last_cache_read_tokens = CASE WHEN ? THEN ? ELSE last_cache_read_tokens END,
                            last_cache_creation_tokens = CASE WHEN ? THEN ? ELSE last_cache_creation_tokens END,
                            next_due_at = COALESCE(?, next_due_at), updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            next_status,
                            ttl,
                            interval,
                            exp,
                            maxb,
                            hard,
                            1 if should_refresh_touch else 0,
                            str(last_touch),
                            1 if should_refresh_touch else 0,
                            int((evidence or {}).get("cache_read_tokens") or 0),
                            1 if should_refresh_touch else 0,
                            int((evidence or {}).get("cache_creation_tokens") or 0),
                            next_due,
                            now,
                            heartbeat_id,
                        ),
                    )
                owner_row = conn.execute(
                    """
                    SELECT * FROM session_cache_heartbeat_owners
                    WHERE session_id = ? AND reason = ? AND owner_type = ?
                      AND owner_id = ? AND status = 'active'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (sid, reason_s, owner_type_s, oid),
                ).fetchone()
                if owner_row is None:
                    conn.execute(
                        """
                        INSERT INTO session_cache_heartbeat_owners (
                            id, heartbeat_id, session_id, reason, owner_type,
                            owner_id, status, expected_runtime_sec, started_at,
                            expires_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                        """,
                        (
                            f"schbo_{uuid.uuid4().hex[:12]}",
                            heartbeat_id,
                            sid,
                            reason_s,
                            owner_type_s,
                            oid,
                            int(expected_runtime_sec) if expected_runtime_sec is not None else None,
                            now,
                            expires_at,
                            now,
                            now,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE session_cache_heartbeat_owners
                        SET heartbeat_id = ?, expected_runtime_sec = COALESCE(?, expected_runtime_sec),
                            expires_at = COALESCE(?, expires_at), updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            heartbeat_id,
                            int(expected_runtime_sec) if expected_runtime_sec is not None else None,
                            expires_at,
                            now,
                            owner_row["id"],
                        ),
                    )
            return self.get_cache_heartbeat(heartbeat_id)
        except Exception as e:
            logger.warning("event=db_cache_heartbeat_owner_failed session_id=%s err=%s", sid, e)
            return None

    def get_cache_heartbeat(self, heartbeat_id: str) -> dict[str, Any] | None:
        row = (
            self._conn()
            .execute(
                "SELECT * FROM session_cache_heartbeats WHERE id = ?",
                (heartbeat_id,),
            )
            .fetchone()
        )
        if row is None:
            return None
        out = dict(row)
        out["owners"] = self.list_cache_heartbeat_owners(str(out["id"]))
        return out

    def list_cache_heartbeat_owners(
        self,
        heartbeat_id: str,
        *,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        where = "WHERE heartbeat_id = ?"
        params: list[Any] = [heartbeat_id]
        if active_only:
            where += " AND status = 'active'"
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM session_cache_heartbeat_owners {where} ORDER BY created_at ASC",
                params,
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def list_cache_heartbeats(
        self,
        *,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        rows = (
            self._conn()
            .execute(
                f"SELECT * FROM session_cache_heartbeats {where} ORDER BY updated_at DESC LIMIT ?",
                params,
            )
            .fetchall()
        )
        out = [dict(r) for r in rows]
        if out and len(out) <= 50:
            ids = [str(hb["id"]) for hb in out]
            placeholders = ",".join("?" for _ in ids)
            owner_rows = (
                self._conn()
                .execute(
                    f"SELECT * FROM session_cache_heartbeat_owners WHERE heartbeat_id IN ({placeholders}) ORDER BY created_at ASC",
                    ids,
                )
                .fetchall()
            )
            owners_by_hb: dict[str, list[dict[str, Any]]] = {hb_id: [] for hb_id in ids}
            for r in owner_rows:
                owners_by_hb.setdefault(str(r["heartbeat_id"]), []).append(dict(r))
            for hb in out:
                hb["owners"] = owners_by_hb.get(str(hb["id"]), [])
        return out

    def due_cache_heartbeats(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = (
            self._conn()
            .execute(
                """
            SELECT * FROM session_cache_heartbeats
            WHERE status = 'active'
              AND next_due_at IS NOT NULL
              AND next_due_at <= ?
            ORDER BY next_due_at ASC LIMIT ?
            """,
                (_now(), max(1, min(int(limit), 100))),
            )
            .fetchall()
        )
        return [dict(r) for r in rows]

    def stop_cache_heartbeat_owner(
        self,
        session_id: str,
        *,
        reason: str,
        owner_type: str,
        owner_id: str,
        stop_reason: str,
    ) -> int:
        now = _now()
        with self._write() as conn:
            conn.execute(
                """
                UPDATE session_cache_heartbeat_owners
                SET status = 'stopped', stop_reason = ?, updated_at = ?
                WHERE session_id = ? AND reason = ? AND owner_type = ?
                  AND owner_id = ? AND status = 'active'
                """,
                (stop_reason[:256], now, session_id, reason, owner_type, owner_id),
            )
            changed = int(conn.execute("SELECT changes()").fetchone()[0])
        self.stop_cache_heartbeats_without_owners()
        return changed

    def stop_cache_heartbeat(self, heartbeat_id: str, stop_reason: str) -> bool:
        now = _now()
        with self._write() as conn:
            conn.execute(
                """
                UPDATE session_cache_heartbeats
                SET status = 'stopped', circuit_reason = COALESCE(?, circuit_reason),
                    updated_at = ?
                WHERE id = ? AND status IN ('observe_only', 'active')
                """,
                (stop_reason[:256], now, heartbeat_id),
            )
            changed = int(conn.execute("SELECT changes()").fetchone()[0])
            conn.execute(
                """
                UPDATE session_cache_heartbeat_owners
                SET status = 'stopped', stop_reason = ?, updated_at = ?
                WHERE heartbeat_id = ? AND status = 'active'
                """,
                (stop_reason[:256], now, heartbeat_id),
            )
        return changed > 0

    def stop_cache_heartbeats_without_owners(self) -> int:
        now = _now()
        with self._write() as conn:
            rows = conn.execute(
                """
                SELECT h.id FROM session_cache_heartbeats h
                WHERE h.status IN ('observe_only', 'active')
                  AND NOT EXISTS (
                    SELECT 1 FROM session_cache_heartbeat_owners o
                    WHERE o.heartbeat_id = h.id AND o.status = 'active'
                  )
                """
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            for heartbeat_id in ids:
                conn.execute(
                    """
                    UPDATE session_cache_heartbeats
                    SET status = 'stopped', circuit_reason = COALESCE(circuit_reason, 'no_active_owners'),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, heartbeat_id),
                )
        return len(ids)

    def record_cache_heartbeat_sent(self, heartbeat_id: str, task_id: str) -> None:
        now = _now()
        with self._write() as conn:
            conn.execute(
                """
                UPDATE session_cache_heartbeats
                SET last_beat_task_id = ?, updated_at = ?
                WHERE id = ?
                """,
                (task_id, now, heartbeat_id),
            )

    def record_cache_heartbeat_result(
        self,
        heartbeat_id: str,
        task_id: str,
        *,
        success: bool,
        output: str = "",
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        error_class: str = "",
    ) -> None:
        """Record one heartbeat turn outcome and advance/stop the controller."""
        row = self.get_cache_heartbeat(heartbeat_id)
        if row is None:
            return
        with self._write() as conn:
            self._apply_cache_heartbeat_result(
                conn,
                row,
                task_id,
                success=success,
                output=output,
                cache_read_tokens=cache_read_tokens,
                cache_creation_tokens=cache_creation_tokens,
                error_class=error_class,
            )

    def _apply_cache_heartbeat_result(
        self,
        conn: sqlite3.Connection,
        row: dict[str, Any],
        task_id: str,
        *,
        success: bool,
        output: str = "",
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        error_class: str = "",
    ) -> None:
        """The controller transition of one heartbeat outcome, written INSIDE
        the caller's transaction (legacy ``record_cache_heartbeat_result`` and
        the A82 Stage 4d durable finalizer share it)."""
        heartbeat_id = str(row["id"])
        now = _now()
        read_tokens = max(0, int(cache_read_tokens or 0))
        creation_tokens = max(0, int(cache_creation_tokens or 0))
        out_s = str(output or "")
        beat_count = int(row.get("beat_count") or 0) + 1
        status = str(row.get("status") or "active")
        circuit: str | None = None
        max_cap = min(int(row.get("max_beats") or 0), int(row.get("hard_max_beats") or 0))
        renew_expires: str | None = None
        if "STOP_CACHE_HEARTBEAT" in out_s or "CONCLUDE_SUPERVISION" in out_s:
            status = "stopped"
            circuit = (
                "agent_concluded" if "CONCLUDE_SUPERVISION" in out_s else "agent_requested_stop"
            )
        elif error_class in ("usage_limit", "rate_limit", "upstream_error"):
            status = "stopped"
            circuit = f"heartbeat_{error_class}"
        elif not success:
            status = "stopped"
            circuit = "heartbeat_failed"
        elif (
            creation_tokens >= cache_heartbeat_min_cache_tokens() and read_tokens < creation_tokens
        ):
            status = "circuit_open"
            circuit = "cache_miss_rewrite"
        elif "CONTINUE_SUPERVISION" in out_s and beat_count >= max(1, max_cap - 1):
            # Deliberate renewal — the ONLY path that extends the budget. At the
            # decision checkpoint the Manager chose to keep supervising the work,
            # so reset the idle-beat budget and push the controller expiry out by
            # another full window. There is NO automatic renewal on real turns.
            beat_count = 0
            ttl = cache_heartbeat_ttl_sec()
            interval_sec = int(row.get("interval_sec") or cache_heartbeat_interval_sec())
            renew_expires = (
                datetime.now(UTC) + timedelta(seconds=(interval_sec * max(1, max_cap)) + ttl)
            ).isoformat()
        elif beat_count >= max_cap:
            status = "stopped"
            circuit = "max_beats_reached"
        next_due = self._cache_heartbeat_next_due(now, int(row.get("interval_sec") or 2700))
        if status not in ("active", "observe_only"):
            next_due = None
        conn.execute(
            """
            UPDATE session_cache_heartbeats
            SET beat_count = ?, last_beat_task_id = ?,
                last_cache_touch_at = CASE WHEN ? > 0 THEN ? ELSE last_cache_touch_at END,
                last_cache_read_tokens = ?, last_cache_creation_tokens = ?,
                next_due_at = ?, status = ?,
                circuit_reason = CASE WHEN ? THEN NULL ELSE COALESCE(?, circuit_reason) END,
                expires_at = COALESCE(?, expires_at),
                updated_at = ?
            WHERE id = ?
            """,
            (
                beat_count,
                task_id,
                read_tokens,
                now,
                read_tokens,
                creation_tokens,
                next_due,
                status,
                1 if renew_expires else 0,
                circuit,
                renew_expires,
                now,
                heartbeat_id,
            ),
        )
        if renew_expires is not None:
            # Keep active owners alive across the renewed window so the expiry
            # sweep (``expire_cache_heartbeat_state``) does not stop the controller.
            conn.execute(
                """
                UPDATE session_cache_heartbeat_owners
                SET expires_at = ?, updated_at = ?
                WHERE heartbeat_id = ? AND status = 'active'
                """,
                (renew_expires, now, heartbeat_id),
            )
        if status not in ("active", "observe_only"):
            conn.execute(
                """
                UPDATE session_cache_heartbeat_owners
                SET status = 'stopped', stop_reason = ?, updated_at = ?
                WHERE heartbeat_id = ? AND status = 'active'
                """,
                (circuit or status, now, heartbeat_id),
            )

    def expire_cache_heartbeat_state(self) -> int:
        """Stop expired owners/controllers and return changed rows count."""
        now = _now()
        changed = 0
        with self._write() as conn:
            conn.execute(
                """
                UPDATE session_cache_heartbeat_owners
                SET status = 'stopped', stop_reason = 'expired', updated_at = ?
                WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (now, now),
            )
            changed += int(conn.execute("SELECT changes()").fetchone()[0])
            conn.execute(
                """
                UPDATE session_cache_heartbeats
                SET status = 'stopped', circuit_reason = COALESCE(circuit_reason, 'expired'),
                    updated_at = ?
                WHERE status IN ('observe_only', 'active')
                  AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (now, now),
            )
            changed += int(conn.execute("SELECT changes()").fetchone()[0])
        changed += self.stop_cache_heartbeats_without_owners()
        return changed

    # ------------------------------------------------------------------
    # Utility
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Close the per-thread connection if open."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def stats(self) -> dict[str, Any]:
        """Quick health snapshot — useful for /status Telegram command."""
        conn = self._conn()
        # Exclude the gateway's own liveness-only self-node (empty backends, no
        # tailscale IP) from every operator-facing counter derived here — it is
        # infra plumbing, not fleet capacity. Registration/reaping still see it
        # via list_nodes(); this filter is presentation-only.
        nodes = [n for n in self.list_nodes() if not _is_gateway_self_node(n)]
        mesh_load = _mesh_load_stats(nodes, self.list_stale_busy_sessions(limit=10000))
        return {
            "sessions_total": conn.execute(
                f"SELECT COUNT(*) FROM sessions WHERE {NOT_APP_RUN_SQL}"
            ).fetchone()[0],
            "sessions_busy": conn.execute(
                f"SELECT COUNT(*) FROM sessions WHERE status='busy' AND {NOT_APP_RUN_SQL}"
            ).fetchone()[0],
            "tasks_pending": conn.execute(
                "SELECT COUNT(*) FROM mesh_tasks WHERE status='pending'"
            ).fetchone()[0],
            # [#177] Of the pending rows above, how many can never be claimed
            # (closed session / unknown-or-offline pinned node / past the age
            # ceiling). Surfaces orphans that would otherwise silently inflate
            # ``tasks_pending`` — mirrors the "stale busy" honesty figure.
            "tasks_stale_pending": len(self.list_stale_pending_tasks(limit=10000)),
            "tasks_claimed": conn.execute(
                "SELECT COUNT(*) FROM mesh_tasks WHERE status='claimed'"
            ).fetchone()[0],
            "tasks_completed": conn.execute(
                "SELECT COUNT(*) FROM mesh_tasks WHERE status='completed'"
            ).fetchone()[0],
            "tasks_failed": conn.execute(
                "SELECT COUNT(*) FROM mesh_tasks WHERE status IN ('failed','failed_node_offline')"
            ).fetchone()[0],
            # Derived from the same `nodes` snapshot as mesh_load (consistent view).
            # nodes_total is the current fleet, not every row ever registered, so
            # long-dead test/canary inventory no longer inflates "N/M online".
            "nodes_online": sum(1 for n in nodes if n.get("status") == "online"),
            "nodes_total": _count_fleet_nodes(nodes),
            "schema_version": conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            or 0,
            "db_path": str(self._path),
            "mesh_load": mesh_load,
        }


# ---------------------------------------------------------------------------
# Migrations — add future ALTER TABLE statements here
# ---------------------------------------------------------------------------


def _get_migrations() -> list[tuple]:
    """Return list of (version, sql) tuples in ascending version order.

    Version 1 is the baseline — it's recorded after the initial _DDL runs
    so the migration framework has a clean starting point.

    To add a migration:
        1. Append (N, "ALTER TABLE ...") to this list.
    _CURRENT_VERSION is derived from this list automatically (below) — there is
    no separate constant to bump.
    """
    return [
        (1, ""),  # baseline marker — DDL already applied above
        (2, "ALTER TABLE nodes ADD COLUMN projects_root TEXT NOT NULL DEFAULT ''"),
        (3, "ALTER TABLE nodes ADD COLUMN repos TEXT NOT NULL DEFAULT '[]'"),
        (4, ""),  # jobs table added to _DDL; marker for clean version tracking
        (5, "ALTER TABLE jobs ADD COLUMN cwd TEXT"),  # working directory for spawn mode
        (
            6,
            "ALTER TABLE nodes ADD COLUMN incarnation_id TEXT",
        ),  # per-restart UUID for orphan detection
        (
            7,
            "ALTER TABLE mesh_tasks ADD COLUMN claimer_incarnation TEXT",
        ),  # matched against nodes.incarnation_id by reaper
        (
            8,
            "ALTER TABLE nodes ADD COLUMN live_state TEXT",
        ),  # JSON snapshot sent with each heartbeat (slots, active tasks)
        (
            9,
            "ALTER TABLE nodes ADD COLUMN live_state_updated_at TEXT",
        ),  # timestamp of last live_state update; NULL = never received
        (
            10,
            """
            ALTER TABLE jobs ADD COLUMN last_checked_at TEXT;
            ALTER TABLE jobs ADD COLUMN last_probe_error TEXT;
            ALTER TABLE jobs ADD COLUMN last_seen_command TEXT;
            ALTER TABLE jobs ADD COLUMN last_seen_started_epoch REAL
        """,
        ),  # durable watched-job process identity probes
        (
            11,
            "ALTER TABLE sessions ADD COLUMN model TEXT",
        ),  # per-session picked model; NULL = backend default
        (
            12,
            'ALTER TABLE sessions ADD COLUMN origin TEXT NOT NULL DEFAULT \'{"channel":"telegram","kind":"user"}\'',
        ),  # transport-neutral origin tag {channel, kind}; old rows default to telegram/user
        (13, _APPROVALS_SCHEMA_SQL),  # Web UI lineage: durable approval gate
        (14, _LLM_TELEMETRY_SCHEMA_SQL),  # main lineage: durable LLM telemetry
        (15, ""),  # marker retained for main telemetry history compatibility
        (16, ""),  # merged-lineage marker; _ensure_merged_schema repairs both paths
        (
            17,
            """
            ALTER TABLE mesh_tasks ADD COLUMN prompt TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN reply_text TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN parsed_output_json TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN file_changes_json TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN files_modified_json TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN usage_json TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN error_class TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN return_code INTEGER
        """,
        ),  # artifact-complete task rows: full reply + structured fields so
        # the DB is self-sufficient and results/task_*.json can be dropped.
        # reply_text holds the FULL untruncated assistant reply (the chat
        # source); the legacy `result` JSON keeps output[:2000] for back-compat.
        (
            18,
            """
            ALTER TABLE sessions ADD COLUMN driver_type TEXT NOT NULL DEFAULT '';
            ALTER TABLE sessions ADD COLUMN driver_status TEXT NOT NULL DEFAULT '';
            ALTER TABLE sessions ADD COLUMN cache_health TEXT NOT NULL DEFAULT 'unknown';
            ALTER TABLE sessions ADD COLUMN cache_unhealthy_count INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE sessions ADD COLUMN previous_backend_session_ids TEXT NOT NULL DEFAULT '[]'
        """,
        ),  # P0 replacement-engine driver state: persisted so the
        # cache_unhealthy_count>=2 guard and driver_status=lost guard
        # survive across turns and gateway restarts.
        (
            19,
            """
            CREATE TABLE IF NOT EXISTS mesh_health_samples (
                id                          INTEGER PRIMARY KEY AUTOINCREMENT,
                sampled_at                  TEXT NOT NULL,
                source                      TEXT NOT NULL,
                sessions_busy               INTEGER NOT NULL DEFAULT 0,
                tasks_pending               INTEGER NOT NULL DEFAULT 0,
                tasks_claimed               INTEGER NOT NULL DEFAULT 0,
                nodes_online                INTEGER NOT NULL DEFAULT 0,
                nodes_total                 INTEGER NOT NULL DEFAULT 0,
                slots_used                  INTEGER NOT NULL DEFAULT 0,
                slots_total                 INTEGER NOT NULL DEFAULT 0,
                slots_available             INTEGER NOT NULL DEFAULT 0,
                active_tasks                INTEGER NOT NULL DEFAULT 0,
                stale_busy_sessions         INTEGER NOT NULL DEFAULT 0,
                nodes_with_live_state       INTEGER NOT NULL DEFAULT 0,
                nodes_without_live_state    INTEGER NOT NULL DEFAULT 0,
                stale_live_state_nodes_json TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS idx_mesh_health_samples_sampled_at
                ON mesh_health_samples(sampled_at)
        """,
        ),  # M5 operational mesh health trend ledger.
        (
            20,
            """
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                endpoint    TEXT PRIMARY KEY,
                p256dh_key  TEXT NOT NULL,
                auth_key    TEXT NOT NULL,
                enabled     INTEGER NOT NULL DEFAULT 1,
                label       TEXT,
                last_error  TEXT,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
        """,
        ),  # #21 Web Push: durable browser push subscriptions. endpoint is the
        # natural key (unique per browser/device); re-subscribe is an upsert.
        (
            21,
            """
            CREATE TABLE IF NOT EXISTS flow_runs (
                flow_run_id     TEXT PRIMARY KEY,
                task_id         TEXT,
                current_stage   TEXT,
                objective_lock  TEXT,
                created_at      TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_flow_runs_task
                ON flow_runs(task_id)
        """,
        ),  # A19 v0.4 §13 item 1: FlowRun RECORD (not a stage machine). One row
        # per dispatch flow; nothing reads current_stage to drive behavior.
        (
            22,
            """
            ALTER TABLE flow_runs ADD COLUMN approved_plan TEXT;
            ALTER TABLE flow_runs ADD COLUMN plan_review TEXT;
            ALTER TABLE flow_runs ADD COLUMN burn_down_items TEXT;
            ALTER TABLE flow_runs ADD COLUMN execution_result TEXT;
            ALTER TABLE flow_runs ADD COLUMN implementation_review TEXT;
            ALTER TABLE flow_runs ADD COLUMN waived_findings TEXT;
            ALTER TABLE flow_runs ADD COLUMN closure_summary TEXT;
            ALTER TABLE flow_runs ADD COLUMN role_assignments TEXT;
            ALTER TABLE flow_runs ADD COLUMN artifact_links TEXT;
            ALTER TABLE flow_runs ADD COLUMN status TEXT;
            ALTER TABLE flow_runs ADD COLUMN updated_at TEXT;
            ALTER TABLE flow_runs ADD COLUMN parent_flow_run_id TEXT;
            ALTER TABLE flow_runs ADD COLUMN dispatched_by TEXT;
            ALTER TABLE flow_runs ADD COLUMN dispatch_file TEXT
        """,
        ),  # A21 v0.4 §11: promote the 5-column FlowRun RECORD to the full
        # state model + dispatch lineage. All ADDITIVE + NULLable so A19's
        # byte-identical write stays valid and existing rows are untouched.
        # Still a RECORD: nothing reads these to drive execution. Structured
        # fields (plan_review, burn_down_items, execution_result,
        # implementation_review, waived_findings, role_assignments,
        # artifact_links) are JSON-encoded TEXT. parent_flow_run_id is the
        # lineage back-reference (child→parent recovered by reverse-lookup;
        # no redundant worker_task_ids column).
        (
            23,
            """
            CREATE TABLE IF NOT EXISTS flow_links (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                flow_run_id   TEXT NOT NULL,
                entity_type   TEXT NOT NULL,
                entity_id     TEXT NOT NULL,
                role          TEXT NOT NULL,
                created_at    TEXT NOT NULL,
                created_by    TEXT,
                metadata_json TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_flow_links_unique
                ON flow_links(flow_run_id, entity_type, entity_id, role);
            CREATE INDEX IF NOT EXISTS idx_flow_links_flow
                ON flow_links(flow_run_id);
            CREATE INDEX IF NOT EXISTS idx_flow_links_entity
                ON flow_links(entity_type, entity_id);
            CREATE TABLE IF NOT EXISTS flow_events (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                flow_run_id   TEXT NOT NULL,
                event_type    TEXT NOT NULL,
                actor         TEXT NOT NULL,
                from_state    TEXT,
                to_state      TEXT,
                entity_type   TEXT,
                entity_id     TEXT,
                payload_json  TEXT,
                created_at    TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_flow_events_flow
                ON flow_events(flow_run_id, id)
        """,
        ),  # A25 Work Control Substrate: authoritative case↔entity relationship
        # ledger (flow_links) + append-only case audit trail (flow_events).
        # ADDITIVE + NULLable; a RECORD/relationship layer — nothing here is
        # read to DRIVE execution. flow_links relate EXISTING entities only
        # (not a second task ledger); flow_events store compact references,
        # not bulk evidence. The unique index makes link writes idempotent.
        # The optional convenience columns (mesh_tasks/approvals.flow_run_id)
        # are added defensively in _ensure_substrate_columns (below) so a
        # DB missing an optional table can never abort this migration.
        (
            24,
            """
            ALTER TABLE flow_runs ADD COLUMN completion_criteria TEXT;
            ALTER TABLE sessions ADD COLUMN current_case_id TEXT;
            ALTER TABLE sessions ADD COLUMN case_role TEXT
        """,
        ),  # A36 M2.5 Case admission: `completion_criteria` is the checkable
        # "done" condition a Case is opened with (demanded by close_case in
        # A37). `current_case_id`/`case_role` give a Session a DURABLE Case
        # affiliation that survives across turns (set on attach/open, cleared
        # on close in A37) — replacing the per-read most-recent-link derive.
        # All ADDITIVE + NULLable ⇒ existing rows/writers untouched.
        (
            25,
            "ALTER TABLE sessions ADD COLUMN effort TEXT",
        ),  # per-session thinking effort; NULL = backend default
        (
            26,
            "ALTER TABLE sessions ADD COLUMN role_boot TEXT",
        ),  # [Worker role] explicit opt-in role-boot signal; NULL = tier-0 default
        (
            27,
            "ALTER TABLE sessions ADD COLUMN continued_from TEXT",
        ),  # [Session-fork] session→session lineage; NULL = not a continuation
        (
            28,
            """
            CREATE TABLE IF NOT EXISTS runtime_flags (
                flag_name TEXT PRIMARY KEY,
                value     TEXT NOT NULL,
                source    TEXT NOT NULL DEFAULT 'api',
                set_at    TEXT NOT NULL,
                set_by    TEXT NOT NULL DEFAULT ''
            )
        """,
        ),  # Agent-operable feature flag overrides. Missing row => env/default fallback.
        (
            29,
            """
            ALTER TABLE sessions ADD COLUMN keep_pinned INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE sessions ADD COLUMN keep_note TEXT NOT NULL DEFAULT ''
        """,
        ),  # Operator keep marker + note. Distinct from machine_id affinity pinning.
        (
            30,
            """
            CREATE TABLE IF NOT EXISTS system_alerts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                source      TEXT NOT NULL DEFAULT 'healthcheck',
                kind        TEXT NOT NULL,
                message     TEXT NOT NULL,
                detail      TEXT NOT NULL DEFAULT '',
                opened_at   TEXT NOT NULL,
                resolved_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_system_alerts_opened_at
                ON system_alerts(opened_at DESC)
        """,
        ),  # Durable liveness-outage log. Written by ~/scripts/aiteam-healthcheck.sh
        # (a process OUTSIDE the gateway, deliberately — it must record an
        # outage even when the gateway itself is unresponsive), not by this
        # process. The gateway only ever reads it, for the Web UI banner and
        # Telegram alert history. Schema is duplicated defensively in the
        # healthcheck script's own CREATE TABLE IF NOT EXISTS so a fresh host
        # can alert before its first post-migration gateway boot.
        (
            31,
            """
            CREATE TABLE IF NOT EXISTS session_cache_heartbeats (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                status TEXT NOT NULL,
                ttl_sec INTEGER NOT NULL,
                interval_sec INTEGER NOT NULL,
                next_due_at TEXT,
                expires_at TEXT,
                beat_count INTEGER NOT NULL DEFAULT 0,
                max_beats INTEGER NOT NULL,
                hard_max_beats INTEGER NOT NULL,
                last_beat_task_id TEXT,
                last_cache_touch_at TEXT,
                last_cache_read_tokens INTEGER,
                last_cache_creation_tokens INTEGER,
                circuit_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_session_cache_heartbeats_active
                ON session_cache_heartbeats(session_id)
                WHERE status IN ('observe_only', 'active');
            CREATE INDEX IF NOT EXISTS idx_session_cache_heartbeats_due
                ON session_cache_heartbeats(status, next_due_at);
            CREATE TABLE IF NOT EXISTS session_cache_heartbeat_owners (
                id TEXT PRIMARY KEY,
                heartbeat_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                owner_type TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                status TEXT NOT NULL,
                expected_runtime_sec INTEGER,
                started_at TEXT NOT NULL,
                expires_at TEXT,
                stop_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_session_cache_heartbeat_owners_active
                ON session_cache_heartbeat_owners(session_id, reason, owner_type, owner_id)
                WHERE status = 'active';
            CREATE INDEX IF NOT EXISTS idx_session_cache_heartbeat_owners_hb
                ON session_cache_heartbeat_owners(heartbeat_id, status)
        """,
        ),  # A80 session-cache heartbeat controllers and owner records.
        (32, "ALTER TABLE nodes ADD COLUMN model_capabilities TEXT NOT NULL DEFAULT '{}'"),
        (
            33,
            """
            CREATE INDEX IF NOT EXISTS idx_mesh_tasks_session_created
                ON mesh_tasks(session_id, created_at)
        """,
        ),  # A81: composite index for the transcript read
        # (WHERE session_id=? ORDER BY created_at ASC) — covered range scan.
        (
            34,
            """
            ALTER TABLE mesh_tasks ADD COLUMN queue_protocol INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE mesh_tasks ADD COLUMN queue_sequence INTEGER;
            ALTER TABLE mesh_tasks ADD COLUMN turn_source TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN sender_session_id TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN turn_kind TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN idempotency_scope TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN idempotency_key TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN admission_hash TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN revision INTEGER NOT NULL DEFAULT 1;
            ALTER TABLE mesh_tasks ADD COLUMN not_before TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN expires_at TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN activated_at TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN started_at TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN claim_token TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN claim_carrier_kind TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN claim_incarnation TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN coalesce_key TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN blocked_reason TEXT;
            ALTER TABLE sessions ADD COLUMN turn_queue_enrolled INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE sessions ADD COLUMN turn_queue_paused INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE sessions ADD COLUMN config_revision INTEGER NOT NULL DEFAULT 1;
            CREATE TABLE IF NOT EXISTS mesh_turn_revisions (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id       TEXT NOT NULL,
                revision      INTEGER NOT NULL,
                actor         TEXT NOT NULL DEFAULT '',
                change_kind   TEXT NOT NULL,
                body          TEXT,
                attachments_json TEXT,
                created_at    TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_mesh_turn_revisions_unique
                ON mesh_turn_revisions(task_id, revision);
            CREATE INDEX IF NOT EXISTS idx_mesh_turn_revisions_task
                ON mesh_turn_revisions(task_id, revision);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_mesh_turns_one_active_session
                ON mesh_tasks(session_id)
                WHERE queue_protocol = 1 AND session_id IS NOT NULL
                  AND status IN ('pending', 'claimed', 'running', 'recovery_required');
            CREATE UNIQUE INDEX IF NOT EXISTS idx_mesh_turns_session_sequence
                ON mesh_tasks(session_id, queue_sequence)
                WHERE queue_protocol = 1 AND queue_sequence IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_mesh_turns_waiting
                ON mesh_tasks(created_at, id)
                WHERE queue_protocol = 1 AND status = 'queued';
            CREATE INDEX IF NOT EXISTS idx_mesh_turns_session_open
                ON mesh_tasks(session_id, queue_sequence)
                WHERE queue_protocol = 1
                  AND status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required');
            CREATE UNIQUE INDEX IF NOT EXISTS idx_mesh_turns_idempotency
                ON mesh_tasks(idempotency_scope, idempotency_key)
                WHERE queue_protocol = 1 AND idempotency_key IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS idx_mesh_turns_active_coalesce
                ON mesh_tasks(coalesce_key)
                WHERE queue_protocol = 1 AND coalesce_key IS NOT NULL
                  AND status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required')
        """,
        ),  # A82 Stage 2: managed session turn queue (design §§3-4). All
        # mesh_tasks columns are ADDITIVE + NULLable/DEFAULT-safe so legacy
        # protocol-0 writers (queue_protocol defaults 0) are byte-identical
        # and existing rows are untouched. The unique indexes are ALL
        # partial on `queue_protocol = 1`, so they can NEVER fire on legacy
        # data — a fixture with duplicate legacy active rows, cancellation
        # rows and NULL-session sentinel/scheduling tokens installs cleanly
        # (design §2 P0, §12). The one-active-session /
        # idempotency / coalesce / sequence indexes match design §3 exactly.
        # `mesh_turn_revisions` is the append-only edit audit (design §3);
        # sessions.turn_queue_enrolled/paused/config_revision are the
        # per-session enrollment + queue-pause + activation-config markers.
        (
            35,
            """
            ALTER TABLE mesh_tasks ADD COLUMN intent_bytes INTEGER;
            ALTER TABLE mesh_tasks ADD COLUMN blocked_until TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN blocked_attempts INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE nodes ADD COLUMN managed_backends TEXT NOT NULL DEFAULT '[]';
            ALTER TABLE mesh_tasks ADD COLUMN lineage_state TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN lineage_token TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN lineage_lease_until TEXT
        """,
        ),  # A82 Stage 4a: persisted stored-intent byte accounting for the
        # managed waiting budget (design §8) + blocked-head retry backoff
        # (design §5.2). NULL/0 on every legacy row. Unreleased (branch-only).
        (
            36,
            """
            ALTER TABLE mesh_tasks ADD COLUMN cancel_token TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN cancel_requested_at TEXT;
            CREATE INDEX IF NOT EXISTS idx_mesh_turns_lineage_void
                ON mesh_tasks(created_at, id)
                WHERE queue_protocol = 1 AND lineage_state = 'void'
        """,
        ),  # A82 Stage 4b: operator cancel recorded against the attempt token
        # (cancel_token) + a small partial index over withdrawn rows whose
        # Case lineage still needs voiding. NULL on every legacy row.
        (
            37,
            """
            ALTER TABLE sessions ADD COLUMN turn_queue_hold TEXT
        """,
        ),  # A82 Stage 4b rework 2: durable operator-stop hold record
        # ('operator_stop' | NULL) — distinguishes "stopped by the operator"
        # from dead/crashed, for activation and Case automation.
        (
            38,
            """
            ALTER TABLE mesh_tasks ADD COLUMN producer_turn_id TEXT;
            CREATE INDEX IF NOT EXISTS idx_mesh_tasks_producer_link
                ON mesh_tasks(producer_turn_id)
                WHERE producer_turn_id IS NOT NULL AND status = 'claimed'
        """,
        ),  # A82 Stage 4c: durable producer-token → managed-turn link (a Case
        # continuation token names the deterministic protocol-1 turn it
        # admitted, in the admission txn). NULL on every legacy row; the
        # partial index holds only linked tokens awaiting finalization.
        (
            39,
            """
            ALTER TABLE mesh_tasks ADD COLUMN retry_pause_state TEXT;
            CREATE INDEX IF NOT EXISTS idx_mesh_tasks_retry_pause
                ON mesh_tasks(id) WHERE retry_pause_state = 'pending'
        """,
        ),  # A82 Stage 4e: a FAILED managed Case turn whose error class can
        # pause its Case (quota / transient 5xx) is marked 'pending' in
        # its completion txn; the gateway records the pause from it and
        # marks it 'done'. NULL on every legacy row; the partial index
        # holds only the marks awaiting the pause recorder.
        (
            40,
            """
            CREATE TABLE IF NOT EXISTS mesh_sender_capabilities (
                token_hash TEXT PRIMARY KEY,
                sender_session_id TEXT NOT NULL,
                case_id TEXT NOT NULL,
                role TEXT NOT NULL,
                node_id TEXT NOT NULL,
                incarnation_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_mesh_sender_caps_session
                ON mesh_sender_capabilities(sender_session_id, case_id)
                WHERE revoked_at IS NULL;
        """,
        ),  # A82 Stage 5: hashed sender-only credentials and bounded fanout.
        (
            41,
            """
            ALTER TABLE mesh_sender_capabilities ADD COLUMN generation INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE mesh_sender_capabilities ADD COLUMN issued_task_id TEXT;
            CREATE INDEX IF NOT EXISTS idx_mesh_sender_caps_node
                ON mesh_sender_capabilities(node_id, incarnation_id)
                WHERE revoked_at IS NULL
        """,
        ),  # A82 Stage 5: per-session credential generation (the carrier's
        # held-generation handshake at claim; monotonic per session) +
        # the managed claim that minted it (audit), and a partial index
        # so carrier replacement revokes by node without a table scan.
        # Additive; 40 stays unchanged (it may already be applied).
        (
            42,
            """
            ALTER TABLE mesh_tasks ADD COLUMN effects_state TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN effects_attempts INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE mesh_tasks ADD COLUMN effects_error TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN effects_fence TEXT;
            CREATE INDEX IF NOT EXISTS idx_mesh_tasks_turn_effects
                ON mesh_tasks(completed_at)
                WHERE effects_state IN ('pending', 'notifying', 'notified', 'telemetry')
        """,
        ),  # A84: post-commit effects outbox of a terminal managed turn —
        # 'pending' (it ran: notification, telemetry reconcile, session
        # summary/history, Case task.finished) or 'telemetry' (it never
        # ran: telemetry close only), marked in its terminal txn and
        # drained by the gateway consumer; ``effects_fence`` is the
        # notify fence ("<epoch>:<nonce>"). NULL on every legacy row;
        # the partial index holds only rows with effects outstanding.
        (
            43,
            """
            UPDATE sessions SET turn_queue_enrolled = 1 WHERE turn_queue_enrolled = 0;
            UPDATE mesh_tasks
               SET status = 'failed',
                   error = 'legacy_execution_retired: protocol-0 session execution was retired at the managed-queue cutover (A82 Stage 8a) before this row was claimed - resend the message',
                   completed_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'),
                   updated_at = strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
             WHERE status = 'pending' AND queue_protocol = 0
               AND session_id IS NOT NULL AND session_id != ''
               AND action IN ('create_session', 'resume_session', 'compact_session');
            CREATE INDEX IF NOT EXISTS idx_mesh_tasks_legacy_exec_live
                ON mesh_tasks(session_id)
                WHERE queue_protocol = 0 AND status IN ('claimed', 'running')
                  AND action IN ('create_session', 'resume_session', 'compact_session');
            CREATE INDEX IF NOT EXISTS idx_mesh_tasks_effects_failed
                ON mesh_tasks(session_id) WHERE effects_state = 'failed'
        """,
        ),  # A82 Stage 8a cutover, ONE txn (the runner's BEGIN IMMEDIATE):
        # every session enrolled (closed ones too: restore_session reopens
        # a closed session, and every new row is born enrolled); every
        # PENDING protocol-0 session EXECUTION row failed — its gateway
        # waiter died with the restart that applied this, and protocol-0
        # session execution is refused at insert/claim from now on.
        # CLAIMED/RUNNING legacy rows are left to finish: the partial
        # index serves the activation drain predicate (no managed head
        # activates while its session still has one). Control rows and
        # one-offs are untouched. The second index serves the operator
        # surface for managed turns whose post-commit effects failed.
        (
            44,
            """
            CREATE TABLE IF NOT EXISTS completion_outbox (
                child_task_id   TEXT PRIMARY KEY,
                case_id         TEXT NOT NULL,
                outcome         TEXT NOT NULL,
                created_at      TEXT NOT NULL,
                delivered_at    TEXT,
                delivery_reason TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_completion_outbox_pending
                ON completion_outbox(case_id)
                WHERE delivered_at IS NULL;
            ALTER TABLE flow_runs ADD COLUMN continuation_mode TEXT
        """,
        ),  # A84 carry (o): the durable, Case-scoped worker-completion outbox.
        # ``completion_outbox`` holds EXACTLY ONE row per terminal managed
        # Case worker child (``child_task_id`` PK ⇒ a duplicate terminal
        # report can never create a second row), written in the SAME
        # terminal txn as the task's status flip (complete_turn /
        # resolve_recovery) so the invariant holds atomically: a managed
        # outbox-mode Case child recorded terminal has one outbox row, or
        # neither write commits. ``delivered_at`` NULL = pending; it is set
        # only at the crash-safe continuation-ACK point (the Wake-Dispatcher
        # finalizer), so a crash before the wake returns redelivers rather
        # than strands. The partial index serves the per-Case pending drain
        # without a table scan. ``flow_runs.continuation_mode`` is the
        # IMMUTABLE per-Case cutover marker (R3): 'outbox' (born under the
        # CASE_COMPLETION_OUTBOX_ENABLED flag) routes the Case's
        # continuation through the outbox drain; NULL (every pre-existing
        # row + every Case born with the flag OFF) keeps the legacy
        # wait-group path. It is write-once at open_case and never updated,
        # so the old-vs-new ownership predicate is a persisted fact, not a
        # live-flag read. Additive + NULLable ⇒ legacy/control tasks and
        # pre-A84 Cases are byte-identical.
        (
            45,
            """
            CREATE TABLE IF NOT EXISTS agent_inbox (
                message_id           TEXT PRIMARY KEY,
                recipient_session_id TEXT NOT NULL,
                sender_session_id    TEXT,
                about_task_id        TEXT,
                case_id              TEXT,
                kind                 TEXT NOT NULL,
                outcome              TEXT,
                state                TEXT NOT NULL DEFAULT 'pending',
                attempts             INTEGER NOT NULL DEFAULT 0,
                next_attempt_at      TEXT,
                delivery_turn_id     TEXT,
                last_error           TEXT,
                resolution           TEXT,
                created_at           TEXT NOT NULL,
                updated_at           TEXT NOT NULL,
                delivered_at         TEXT,
                acked_at             TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_agent_inbox_pending
                ON agent_inbox(recipient_session_id, state)
                WHERE state IN ('pending', 'delivered');
            CREATE INDEX IF NOT EXISTS idx_agent_inbox_turn
                ON agent_inbox(delivery_turn_id) WHERE delivery_turn_id IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_agent_inbox_about ON agent_inbox(about_task_id);
            CREATE INDEX IF NOT EXISTS idx_agent_inbox_case ON agent_inbox(case_id, state);
            CREATE TABLE IF NOT EXISTS inbox_wait_filters (
                case_id         TEXT NOT NULL,
                filter_id       TEXT NOT NULL,
                condition       TEXT NOT NULL,
                member_task_ids TEXT NOT NULL,
                created_at      TEXT NOT NULL,
                PRIMARY KEY (case_id, filter_id)
            );
            CREATE INDEX IF NOT EXISTS idx_mesh_tasks_requester_open
                ON mesh_tasks(sender_session_id, created_at)
                WHERE status IN ('queued', 'pending', 'claimed', 'running', 'recovery_required');
            CREATE INDEX IF NOT EXISTS idx_sessions_continued_from
                ON sessions(continued_from, created_at) WHERE continued_from IS NOT NULL;
            INSERT OR IGNORE INTO agent_inbox (
                message_id, recipient_session_id, sender_session_id, about_task_id, case_id,
                kind, outcome, state, attempts, last_error, resolution,
                created_at, updated_at, delivered_at, acked_at)
            SELECT 'completion:' || o.child_task_id, COALESCE(t.sender_session_id, ''), t.session_id,
                   o.child_task_id, o.case_id, 'completion', o.outcome,
                   CASE WHEN o.delivered_at IS NULL THEN 'dead' ELSE 'acked' END, 0,
                   CASE WHEN o.delivered_at IS NULL THEN 'unaddressed_pre_inbox' END,
                   o.delivery_reason, o.created_at, COALESCE(o.delivered_at, o.created_at),
                   o.delivered_at, o.delivered_at
              FROM completion_outbox o LEFT JOIN mesh_tasks t ON t.id = o.child_task_id
        """,
        ),  # A104: the agent inbox — ONE store answering "what is waiting for
        # this agent". Addressed to the REQUESTER session (the child's
        # ``mesh_tasks.sender_session_id``), Case id = provenance only.
        # ``state`` pending → delivered (a wake carrying it was admitted,
        # attempts+1) → acked (that wake completed, or a tagged review) |
        # dead (reason in ``last_error``). The partial pending index serves
        # ``pending_for``; the turn index serves settlement. Every
        # ``completion_outbox`` row is carried over: delivered ⇒ acked;
        # undelivered ⇒ dead('unaddressed_pre_inbox') because A84 rows were
        # addressed to a Case, not an agent — the A104 Phase 4 migration
        # re-seeds the genuine ones from the ledger. ``inbox_wait_filters``
        # holds the D2 ALL conditions; ``idx_mesh_tasks_requester_open``
        # serves outstanding requests; ``idx_sessions_continued_from``
        # serves the D4 successor lookup. ``completion_outbox`` itself is
        # left in place until A104 Phase 5.
        (
            46,
            """
            ALTER TABLE agent_inbox ADD COLUMN alerted_at TEXT;
            UPDATE agent_inbox SET alerted_at = updated_at WHERE state = 'dead';
            CREATE INDEX IF NOT EXISTS idx_agent_inbox_dead_unalerted
                ON agent_inbox(updated_at) WHERE state = 'dead' AND alerted_at IS NULL
        """,
        ),  # A104 I5: a message that goes dead (attempts exhausted, recipient
        # gone) raises ONE operator-visible alert; ``alerted_at`` records it
        # (rows already dead at this migration — carried-over A84 rows — are
        # not alertable). The partial index keeps the per-tick scan empty
        # in the steady state.
        (
            47,
            """
            ALTER TABLE jobs ADD COLUMN completion_enrolled INTEGER NOT NULL DEFAULT 1;
            UPDATE jobs SET completion_enrolled=0 WHERE status IN ('done','failed','lost');
            CREATE INDEX idx_jobs_completions ON jobs(id)
                WHERE completion_enrolled=1 AND status IN ('done','failed','lost')
                  AND (notify=1 OR notify_agent=1);
            CREATE TABLE job_completion_effects (
                job_id TEXT PRIMARY KEY,
                source TEXT NOT NULL CHECK(source IN ('local','remote')),
                payload TEXT NOT NULL CHECK(length(CAST(payload AS BLOB)) <= 16384),
                notification_state TEXT NOT NULL CHECK(notification_state IN ('pending','done','dead')),
                action_state TEXT NOT NULL CHECK(action_state IN ('pending','done','dead')),
                notification_attempts INTEGER NOT NULL DEFAULT 0,
                action_attempts INTEGER NOT NULL DEFAULT 0,
                notification_error TEXT,
                action_error TEXT,
                lease_token TEXT,
                lease_until REAL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX idx_job_completion_pending ON job_completion_effects(updated_at)
                WHERE notification_state='pending' OR action_state='pending';
        """,
        ),  # J2: terminal eligibility survives delayed commits; independent
        # durable side-effect receipts, no replay of historical terminals.
        (
            48,
            """
            CREATE INDEX IF NOT EXISTS idx_sessions_updated_at
                ON sessions(updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_sessions_pinned_updated_at
                ON sessions(COALESCE(keep_pinned,0), updated_at DESC);
        """,
        ),  # J4: measured list/pinned shapes avoid a temporary ordering sort.
        (
            49,
            """
            ALTER TABLE job_completion_effects ADD COLUMN consumed_at TEXT;
        """,
        ),  # A109: consumption fences admission and retires unstarted job wakes.
        (
            50,
            """
            ALTER TABLE jobs ADD COLUMN launch_case_id TEXT;
            ALTER TABLE agent_inbox ADD COLUMN about_job_id TEXT;
            CREATE INDEX idx_agent_inbox_watching ON agent_inbox(recipient_session_id, created_at)
                WHERE state = 'watching';
            CREATE TRIGGER bind_watched_job_launch_case
            AFTER INSERT ON jobs
            WHEN NEW.session_id IS NOT NULL
            BEGIN
                UPDATE jobs SET launch_case_id = (
                    SELECT CASE WHEN status = 'running' THEN flow_run_id END FROM mesh_tasks
                     WHERE session_id = NEW.session_id AND claimed_by = NEW.node_id
                       AND queue_protocol = 1
                       AND status IN ('pending', 'claimed', 'running', 'recovery_required')
                ) WHERE id = NEW.id;
            END;
            CREATE TRIGGER promote_watched_job_inbox
            AFTER UPDATE OF status ON jobs
            WHEN OLD.status = 'running' AND NEW.status IN ('done', 'failed', 'lost')
            BEGIN
                UPDATE agent_inbox
                   SET state = 'pending', outcome = NEW.status,
                       created_at = NEW.updated_at, updated_at = NEW.updated_at
                 WHERE message_id = 'watched_job:' || NEW.id AND state = 'watching';
            END;
        """,
        ),  # #228: publish job exit to the same inbox in the terminal transaction.
        (
            51,
            """
            ALTER TABLE mesh_tasks ADD COLUMN assignment_id TEXT;
            ALTER TABLE jobs ADD COLUMN assignment_id TEXT;
            ALTER TABLE jobs ADD COLUMN launch_turn_id TEXT;
            ALTER TABLE jobs ADD COLUMN assignment_request_hash TEXT;
            ALTER TABLE jobs ADD COLUMN assignment_result_turn_id TEXT;
            CREATE UNIQUE INDEX idx_assignment_outstanding_job ON jobs(assignment_id)
                WHERE assignment_id IS NOT NULL AND assignment_result_turn_id IS NULL;
            CREATE INDEX idx_assignment_tasks ON mesh_tasks(assignment_id)
                WHERE assignment_id IS NOT NULL;
            CREATE TABLE delegated_assignments (
                assignment_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                requester_session_id TEXT NOT NULL,
                worker_session_id TEXT NOT NULL,
                expected_deliverable TEXT NOT NULL,
                active_turn_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN (
                    'active','waiting','continuing','unresolved','completed','failed','decision_needed','cancelled'
                )),
                job_id TEXT,
                checkpoint TEXT,
                issue TEXT,
                recovery_used INTEGER NOT NULL DEFAULT 0,
                report TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX idx_assignments_case ON delegated_assignments(case_id, updated_at);
            CREATE INDEX idx_assignments_requester ON delegated_assignments(requester_session_id, updated_at);
            CREATE INDEX idx_assignment_review ON flow_events(flow_run_id, entity_id, id)
                WHERE entity_type='task' AND event_type IN ('review.accepted','review.waived','review.rework_requested');
            CREATE TABLE assignment_dispositions (
                turn_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
        """,
        ),
        (
            52,
            """
            ALTER TABLE flow_runs ADD COLUMN protected_case INTEGER NOT NULL DEFAULT 0
                CHECK(protected_case IN (0, 1));
            ALTER TABLE flow_runs ADD COLUMN active_revision INTEGER;
            ALTER TABLE flow_runs ADD COLUMN disposition TEXT;
            ALTER TABLE mesh_tasks ADD COLUMN actor_identity TEXT;

            CREATE TABLE case_intakes (
                case_id TEXT PRIMARY KEY,
                source_kind TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                source_task_id TEXT,
                owner_input TEXT NOT NULL CHECK(length(CAST(owner_input AS BLOB)) <= 65536),
                owner_digest TEXT NOT NULL,
                request_digest TEXT NOT NULL,
                actor_identity TEXT NOT NULL,
                invocation_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE case_contract_revisions (
                case_id TEXT NOT NULL,
                revision INTEGER NOT NULL CHECK(revision > 0),
                interpretation TEXT NOT NULL CHECK(length(CAST(interpretation AS BLOB)) <= 65536),
                criteria_json TEXT NOT NULL CHECK(length(CAST(criteria_json AS BLOB)) <= 65536),
                obligations_json TEXT NOT NULL DEFAULT '[]'
                    CHECK(length(CAST(obligations_json AS BLOB)) <= 65536),
                creator_identity TEXT NOT NULL,
                authorization_ref TEXT,
                base_revision INTEGER,
                created_at TEXT NOT NULL,
                PRIMARY KEY(case_id, revision)
            );
            CREATE TABLE case_obligations (
                case_id TEXT NOT NULL,
                obligation_id TEXT NOT NULL,
                current_revision INTEGER NOT NULL,
                requirement TEXT NOT NULL CHECK(length(CAST(requirement AS BLOB)) <= 4096),
                required INTEGER NOT NULL CHECK(required IN (0, 1)),
                state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN (
                    'pending','awaiting_review','rework_requested','accepted','waived'
                )),
                current_submission_id TEXT,
                current_receipt_id TEXT,
                PRIMARY KEY(case_id, obligation_id)
            );
            CREATE INDEX idx_case_obligations_current
                ON case_obligations(case_id, current_revision, required, state);
            CREATE TABLE case_submissions (
                submission_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                obligation_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                assignment_id TEXT,
                task_id TEXT,
                submitter_id TEXT NOT NULL,
                claims_json TEXT NOT NULL CHECK(length(CAST(claims_json AS BLOB)) <= 65536),
                evidence_refs_json TEXT NOT NULL CHECK(length(CAST(evidence_refs_json AS BLOB)) <= 65536),
                request_hash TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(case_id, idempotency_key)
            );
            CREATE INDEX idx_case_submissions_obligation
                ON case_submissions(case_id, obligation_id, revision, created_at);
            CREATE TABLE case_review_receipts (
                receipt_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                submission_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                reviewer_id TEXT NOT NULL,
                verdict TEXT NOT NULL CHECK(verdict IN (
                    'accept','accept_with_qualifications','rework_requested','reject','waived'
                )),
                inspected_digests_json TEXT NOT NULL
                    CHECK(length(CAST(inspected_digests_json AS BLOB)) <= 65536),
                challenge_json TEXT NOT NULL DEFAULT '{}'
                    CHECK(length(CAST(challenge_json AS BLOB)) <= 65536),
                created_at TEXT NOT NULL
            );
            CREATE INDEX idx_case_receipts_submission
                ON case_review_receipts(case_id, submission_id, revision, created_at);
            CREATE UNIQUE INDEX idx_case_receipt_once
                ON case_review_receipts(submission_id, revision);
            CREATE TABLE case_evidence_reads (
                read_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                submission_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                session_id TEXT NOT NULL,
                ref_id TEXT NOT NULL,
                digest TEXT NOT NULL,
                read_at TEXT NOT NULL,
                UNIQUE(case_id, submission_id, revision, session_id, ref_id, digest)
            );
            CREATE INDEX idx_case_evidence_reads_review
                ON case_evidence_reads(case_id, submission_id, revision, session_id);
            CREATE TABLE case_closure_receipts (
                receipt_id TEXT PRIMARY KEY,
                case_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                reviewer_id TEXT NOT NULL,
                verdict TEXT NOT NULL CHECK(verdict IN (
                    'accept','accept_with_qualifications','rework_requested','insufficient'
                )),
                acceptance_digest TEXT NOT NULL,
                challenge_json TEXT NOT NULL CHECK(length(CAST(challenge_json AS BLOB)) <= 65536),
                created_at TEXT NOT NULL
            );
            CREATE INDEX idx_case_closure_receipts_current
                ON case_closure_receipts(case_id, revision, created_at DESC);
            CREATE TABLE case_capabilities (
                capability_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL UNIQUE,
                case_id TEXT,
                session_id TEXT,
                principal_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('operator','manager','worker','reviewer')),
                actions_json TEXT NOT NULL CHECK(length(CAST(actions_json AS BLOB)) <= 4096),
                assignment_id TEXT,
                submission_id TEXT,
                revision INTEGER,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE INDEX idx_case_capabilities_session
                ON case_capabilities(session_id, case_id, expires_at);

            CREATE TRIGGER case_intakes_no_update BEFORE UPDATE ON case_intakes
                WHEN NOT (
                    OLD.source_task_id IS NULL AND NEW.source_task_id IS NOT NULL
                    AND OLD.case_id=NEW.case_id AND OLD.source_kind=NEW.source_kind
                    AND OLD.source_ref=NEW.source_ref AND OLD.owner_input=NEW.owner_input
                    AND OLD.owner_digest=NEW.owner_digest AND OLD.request_digest=NEW.request_digest
                    AND OLD.actor_identity=NEW.actor_identity
                    AND OLD.invocation_id=NEW.invocation_id AND OLD.created_at=NEW.created_at
                )
                BEGIN SELECT RAISE(ABORT, 'case intake is immutable except source-task attachment'); END;
            CREATE TRIGGER case_intakes_no_delete BEFORE DELETE ON case_intakes
                BEGIN SELECT RAISE(ABORT, 'case intake is immutable'); END;
            CREATE TRIGGER case_contract_revisions_no_update BEFORE UPDATE ON case_contract_revisions
                BEGIN SELECT RAISE(ABORT, 'case contract revision is immutable'); END;
            CREATE TRIGGER case_contract_revisions_no_delete BEFORE DELETE ON case_contract_revisions
                BEGIN SELECT RAISE(ABORT, 'case contract revision is immutable'); END;
            CREATE TRIGGER case_submissions_no_update BEFORE UPDATE ON case_submissions
                BEGIN SELECT RAISE(ABORT, 'case submission is immutable'); END;
            CREATE TRIGGER case_submissions_no_delete BEFORE DELETE ON case_submissions
                BEGIN SELECT RAISE(ABORT, 'case submission is immutable'); END;
            CREATE TRIGGER case_review_receipts_no_update BEFORE UPDATE ON case_review_receipts
                BEGIN SELECT RAISE(ABORT, 'case review receipt is immutable'); END;
            CREATE TRIGGER case_review_receipts_no_delete BEFORE DELETE ON case_review_receipts
                BEGIN SELECT RAISE(ABORT, 'case review receipt is immutable'); END;
            CREATE TRIGGER case_evidence_reads_no_update BEFORE UPDATE ON case_evidence_reads
                BEGIN SELECT RAISE(ABORT, 'case evidence read is immutable'); END;
            CREATE TRIGGER case_evidence_reads_no_delete BEFORE DELETE ON case_evidence_reads
                BEGIN SELECT RAISE(ABORT, 'case evidence read is immutable'); END;
            CREATE TRIGGER case_closure_receipts_no_update BEFORE UPDATE ON case_closure_receipts
                BEGIN SELECT RAISE(ABORT, 'case closure receipt is immutable'); END;
            CREATE TRIGGER case_closure_receipts_no_delete BEFORE DELETE ON case_closure_receipts
                BEGIN SELECT RAISE(ABORT, 'case closure receipt is immutable'); END;
        """,
        ),  # A111 P1: additive protected intent/evidence/authority substrate.
        (
            53,
            """
            CREATE TABLE case_birth_authorities (
                capability_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL UNIQUE,
                session_id TEXT NOT NULL,
                source_task_id TEXT NOT NULL,
                actor_identity TEXT NOT NULL,
                case_id TEXT,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                revoked_at TEXT,
                UNIQUE(session_id, source_task_id)
            );
            CREATE INDEX idx_case_birth_authorities_session
                ON case_birth_authorities(session_id, expires_at);
        """,
        ),  # A111 P1: claim-bound authority to birth a Case from a trusted owner turn.
        (
            54,
            """
            CREATE TABLE native_turn_recoveries (
                task_id TEXT PRIMARY KEY REFERENCES mesh_tasks(id),
                native_id TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'waiting',
                mode TEXT NOT NULL,
                observation_kind TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0,
                next_at REAL NOT NULL DEFAULT 0,
                observer_incarnation TEXT,
                native_state TEXT NOT NULL DEFAULT 'unknown',
                reason TEXT NOT NULL,
                partial TEXT NOT NULL DEFAULT '',
                observed_at TEXT,
                approved_at TEXT,
                decision TEXT,
                requested_decision TEXT,
                requested_note TEXT,
                resolved_at TEXT,
                resolved_by TEXT,
                result_preview TEXT,
                late_result TEXT,
                late_preview TEXT
            );
            CREATE INDEX idx_native_turn_recovery_resolved ON native_turn_recoveries(resolved_at DESC)
                WHERE resolved_at IS NOT NULL;
            CREATE INDEX idx_mesh_tasks_recovery_attention ON mesh_tasks(id)
                WHERE queue_protocol=1 AND status='recovery_required';
        """,
        ),
        (
            55,
            """
            CREATE TABLE session_metadata (
                session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
                session_created TEXT NOT NULL,
                parent_id TEXT,
                historical INTEGER NOT NULL,
                queued_at REAL NOT NULL,
                due_at REAL NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'pending',
                generation INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                failure TEXT,
                source_id TEXT,
                source_revision INTEGER,
                source_hash TEXT,
                source_policy TEXT,
                model TEXT,
                prompt_sha256 TEXT,
                finished_at TEXT,
                manual_title TEXT,
                generated_title TEXT,
                generated_summary TEXT,
                candidate_title TEXT,
                candidate_summary TEXT,
                promoted_by_backfill INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE session_metadata_backfill (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO session_metadata_backfill(id) VALUES (1);
            CREATE INDEX idx_session_metadata_queue
                ON session_metadata(historical, due_at, queued_at, session_id)
                WHERE state IN ('pending', 'running');
            CREATE INDEX idx_sessions_metadata_created ON sessions(created_at, session_id);
        """,
        ),
        (
            56,
            """
            UPDATE session_metadata SET state = 'pending', due_at = 0
            WHERE historical = 0 AND (state = failure OR state = 'pending')
              AND failure IN ('timeout', 'provider_unavailable', 'provider_loading');
        """,
        ),
        (
            57,
            """
            ALTER TABLE mesh_sender_capabilities ADD COLUMN scope TEXT NOT NULL DEFAULT 'case';
            ALTER TABLE mesh_tasks ADD COLUMN mesh_depth INTEGER NOT NULL DEFAULT 0;
            CREATE INDEX idx_mesh_turns_agent_rate ON mesh_tasks(sender_session_id, created_at)
                WHERE queue_protocol = 1 AND turn_source = 'agent';
            CREATE INDEX idx_sessions_mesh_peers ON sessions(owner_user_id, session_id)
                WHERE turn_queue_enrolled = 1 AND status NOT IN ('closed', 'cancelled');
        """,
        ),
        (
            58,
            # A database from main's own migration 13 has no approvals table yet:
            # _ensure_merged_schema only repairs that after this list has run.
            _APPROVALS_SCHEMA_SQL
            + """;
            ALTER TABLE approvals ADD COLUMN effect_state TEXT;
            ALTER TABLE approvals ADD COLUMN effect_error TEXT;
            ALTER TABLE approvals ADD COLUMN effect_attempts INTEGER NOT NULL DEFAULT 0;
            CREATE INDEX idx_approvals_effect ON approvals(resolved_at)
                WHERE effect_state = 'pending';
            CREATE INDEX idx_approvals_capacity ON approvals(session_id, created_at)
                WHERE action = 'agent_capacity';
        """,
        ),
        (
            59,
            """
            ALTER TABLE jobs ADD COLUMN timeout_sec INTEGER;
            ALTER TABLE jobs ADD COLUMN cancel_requested_at TEXT;
            DROP INDEX idx_jobs_completions;
            CREATE INDEX idx_jobs_completions ON jobs(id)
                WHERE completion_enrolled=1
                  AND status IN ('done','failed','lost','cancelled','timed_out')
                  AND (notify=1 OR notify_agent=1);
            DROP TRIGGER promote_watched_job_inbox;
            CREATE TRIGGER promote_watched_job_inbox
            AFTER UPDATE OF status ON jobs
            WHEN OLD.status = 'running'
             AND NEW.status IN ('done', 'failed', 'lost', 'cancelled', 'timed_out')
            BEGIN
                UPDATE agent_inbox
                   SET state = 'pending', outcome = NEW.status,
                       created_at = NEW.updated_at, updated_at = NEW.updated_at
                 WHERE message_id = 'watched_job:' || NEW.id AND state = 'watching';
            END;
        """,
        ),  # A127: two more ways a watched job can end, for the same readers.
        (
            60,
            """
            CREATE INDEX idx_sessions_search ON sessions(
                updated_at DESC, session_id, created_at, status, continued_from, repo_path,
                backend, model, machine_id, keep_pinned, keep_note, turn_queue_enrolled
            );
        """,
        ),  # Covers session search, so it never reads the large history columns.
        (
            61,
            """
            CREATE TABLE IF NOT EXISTS request_keys (
                scope        TEXT NOT NULL,
                key          TEXT NOT NULL,
                body_digest  TEXT NOT NULL,
                state        TEXT NOT NULL CHECK (state IN ('reserved', 'completed')),
                resource_id  TEXT,
                answer_json  TEXT,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                PRIMARY KEY (scope, key)
            );
            CREATE INDEX IF NOT EXISTS idx_request_keys_completed
                ON request_keys(updated_at) WHERE state = 'completed'
        """,
        ),  # #452: Idempotency-Key answers that survive a gateway restart. Additive.
        (
            62,
            """
            CREATE TABLE IF NOT EXISTS caller_names (
                kind       TEXT NOT NULL CHECK (kind IN ('owner', 'agent')),
                subject_id TEXT NOT NULL,
                name       TEXT NOT NULL COLLATE NOCASE UNIQUE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (kind, subject_id)
            );
            CREATE TABLE IF NOT EXISTS caller_audit (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                at          TEXT NOT NULL,
                caller_kind TEXT NOT NULL,
                caller_id   TEXT NOT NULL,
                caller_name TEXT NOT NULL,
                device      TEXT NOT NULL,
                component   TEXT NOT NULL,
                method      TEXT NOT NULL,
                route       TEXT NOT NULL,
                target      TEXT NOT NULL,
                status      INTEGER NOT NULL,
                peer        TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_caller_audit_at ON caller_audit(at);
            CREATE TABLE IF NOT EXISTS owner_token_uses (
                source        TEXT PRIMARY KEY,
                peer          TEXT NOT NULL,
                client        TEXT NOT NULL,
                session_claim TEXT NOT NULL,
                route         TEXT NOT NULL,
                refused       INTEGER NOT NULL,
                first_seen    TEXT NOT NULL,
                last_seen     TEXT NOT NULL,
                uses          INTEGER NOT NULL,
                reported_at   TEXT
            );
            CREATE TABLE IF NOT EXISTS owner_token_watch (
                id          INTEGER PRIMARY KEY CHECK (id = 1),
                started_at  TEXT NOT NULL,
                notified_at TEXT,
                retired_at  TEXT,
                quiet_seconds REAL NOT NULL DEFAULT 0,
                last_pass_at  TEXT,
                uses_seen     INTEGER NOT NULL DEFAULT 0
            )
        """,
        ),  # Who calls the APIs, and where the raw owner token is still used. Additive.
        (
            63,
            """
            ALTER TABLE sessions ADD COLUMN access TEXT;
            ALTER TABLE sessions ADD COLUMN access_read_root TEXT;
            ALTER TABLE nodes ADD COLUMN access_levels TEXT NOT NULL DEFAULT '{}'
        """,
        ),  # #475 access levels. NULL access = ordinary session; '{}' = none offered.
        (
            64,
            """
            CREATE TABLE IF NOT EXISTS app_keys (
                key_id      TEXT PRIMARY KEY,
                app         TEXT NOT NULL,
                key_hash    TEXT NOT NULL UNIQUE,
                scope       TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                revoked_at  TEXT
            );
            CREATE TABLE IF NOT EXISTS inference_runs (
                run_id              TEXT PRIMARY KEY,
                app                 TEXT NOT NULL,
                key_id              TEXT NOT NULL,
                idempotency_key     TEXT NOT NULL,
                body_digest         TEXT NOT NULL,
                access              TEXT NOT NULL,
                backend             TEXT NOT NULL,
                model               TEXT NOT NULL,
                read_root           TEXT,
                max_parallel        INTEGER NOT NULL,
                status              TEXT NOT NULL CHECK (status IN
                    ('queued','running','completed','failed','cancelled')),
                error_code          TEXT,
                content             TEXT,
                output              TEXT,
                model_used          TEXT,
                usage               TEXT,
                created_at          TEXT NOT NULL,
                updated_at          TEXT NOT NULL,
                completed_at        TEXT,
                cancel_requested_at TEXT,
                content_cleared_at  TEXT,
                UNIQUE (app, idempotency_key)
            );
            CREATE INDEX IF NOT EXISTS idx_inference_runs_app_created
                ON inference_runs(app, created_at);
            CREATE INDEX IF NOT EXISTS idx_inference_runs_status
                ON inference_runs(status, app);
            CREATE INDEX IF NOT EXISTS idx_inference_runs_uncleared
                ON inference_runs(completed_at) WHERE content_cleared_at IS NULL;
            CREATE TABLE IF NOT EXISTS inference_run_attempts (
                run_id      TEXT NOT NULL REFERENCES inference_runs(run_id),
                attempt     INTEGER NOT NULL,
                session_id  TEXT NOT NULL UNIQUE,
                task_id     TEXT NOT NULL UNIQUE,
                node_id     TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                ended_at    TEXT,
                outcome     TEXT,
                PRIMARY KEY (run_id, attempt)
            );
            ALTER TABLE nodes ADD COLUMN app_runs INTEGER NOT NULL DEFAULT 0
        """,
        ),  # #475 app keys and runs. app_runs 0 = the worker takes no run.
    ]


# Single source of truth for the current schema version: the highest migration.
_CURRENT_VERSION = max(v for v, _ in _get_migrations())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _compose_completion_criteria(
    raw: str | None,
    round_cap: int | None,
) -> str | None:
    """[M3.4/A52] The value to PERSIST in ``completion_criteria`` given an optional
    human criteria string and an optional continuation ``round_cap``.

    Without a positive ``round_cap`` the human ``raw`` is stored verbatim
    (byte-identical to the pre-A52 behaviour ⇒ the flag/feature is a no-op).
    With one, the two are folded into a single JSON object
    ``{"round_cap": N, "criteria": <raw>}`` — the object shape
    :func:`case_round_cap` already reads and :func:`_parse_completion_criteria`
    now unpacks — so no new column is introduced. A ``raw`` that is itself a JSON
    list/string is embedded as its parsed value so the array shape survives the
    round-trip. Pure; never raises."""
    if not isinstance(round_cap, int) or round_cap <= 0:
        return raw
    obj: dict[str, Any] = {"round_cap": round_cap}
    if raw is not None and str(raw).strip():
        criteria_val: Any = str(raw)
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, (list, str)):
                criteria_val = parsed
        except Exception:
            pass
        obj["criteria"] = criteria_val
    return json.dumps(obj)


def _parse_completion_criteria(raw: str | None) -> list[str]:
    """[A37] A Case's ``completion_criteria`` → a list of criterion strings.

    A JSON array yields its (non-blank) items; a JSON object (the [A52] dual-shape
    that also carries ``round_cap``) yields its ``criteria`` member unpacked the
    same way; any other non-blank value is a single-criterion list; None/blank
    yields an empty list (⇒ no criteria to reconcile). Pure; never raises."""
    if raw is None:
        return []
    try:
        v = json.loads(raw)
        if isinstance(v, dict):
            inner = v.get("criteria")
            if isinstance(inner, list):
                return [str(x).strip() for x in inner if str(x).strip()]
            if isinstance(inner, str):
                return [inner.strip()] if inner.strip() else []
            return []
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        if isinstance(v, str):
            return [v.strip()] if v.strip() else []
    except Exception:
        pass
    s = str(raw).strip()
    return [s] if s else []


def _criterion_resolved(entry: Any) -> bool:
    """[A37] A reconciliation entry resolves its criterion iff it is recorded
    ``met``, or explicitly ``waived`` with a non-empty reason (mirrors the
    ``waived_findings`` honesty contract). Anything else is unresolved.

    [A39] Liberal-in-what-we-accept on the Decision surface: the canonical shape is
    ``{"status": "met"}`` / ``{"status": "waived", "reason": ...}``, but a Manager
    (or its LLM) commonly emits the boolean shorthand ``{"met": true}`` /
    ``{"waived": true, "reason": ...}``. Both are honored so a slightly-off format
    guess cannot produce a perpetually-unclosable Case. Safety is preserved:
    ``met`` must be exactly ``True`` (``{"met": false}`` does NOT resolve) and a
    waiver still requires a non-empty reason."""
    if not isinstance(entry, dict):
        return False
    status = str(entry.get("status") or "").strip().lower()
    if status == "met" or entry.get("met") is True:
        return True
    waived = status == "waived" or entry.get("waived") is True
    if waived and str(entry.get("reason") or "").strip():
        return True
    return False


def _cancel_pending_approvals(
    conn: sqlite3.Connection, flow_run_id: str, resolved_by: str, now: str
) -> int:
    """Inside an open write transaction: cancel a Case's pending approvals and record
    one ``approval.cancelled`` event. Returns the count."""
    ids = [
        str(r["entity_id"])
        for r in conn.execute(
            """
            SELECT fl.entity_id FROM flow_links fl
            JOIN approvals a ON a.id = fl.entity_id
            WHERE fl.flow_run_id = ? AND fl.entity_type = 'approval'
              AND a.status = 'pending'
            """,
            (flow_run_id,),
        ).fetchall()
    ]
    if not ids:
        return 0
    conn.execute(
        f"""
        UPDATE approvals
        SET status = 'cancelled', resolved_by = ?, resolved_at = ?
        WHERE id IN ({",".join("?" * len(ids))}) AND status = 'pending'
        """,
        (resolved_by, now, *ids),
    )
    conn.execute(
        "INSERT INTO flow_events (flow_run_id, event_type, actor, to_state, entity_type, "
        "payload_json, created_at) VALUES (?, 'approval.cancelled', ?, 'cancelled', 'approval', ?, ?)",
        (
            flow_run_id,
            resolved_by,
            json.dumps({"cancelled_ids": ids, "reason": "case_terminal"}),
            now,
        ),
    )
    return len(ids)


def _cancel_dispatch_tokens(conn: sqlite3.Connection, flow_run_id: str, now: str) -> int:
    """[#177] Inside an open write transaction: cancel a Case's pending
    continuation/respawn/resume lease rows. Returns the count.

    Scoped to rows that (a) are still ``pending``, (b) ride the reserved
    ``CONTINUATION_MACHINE_SENTINEL`` (every case-scoped single-flight token
    does), and (c) carry ``:<case_id>:`` in their deterministic id. Case ids
    are hex ⇒ no LIKE wildcard escaping needed."""
    cur = conn.execute(
        """
        UPDATE mesh_tasks
        SET status = 'cancelled', error = 'case closed', completed_at = ?, updated_at = ?
        WHERE status = 'pending'
          AND COALESCE(queue_protocol, 0) = 0
          AND machine_id = ?
          AND id LIKE '%' || ? || '%'
        """,
        (now, now, CONTINUATION_MACHINE_SENTINEL, f":{flow_run_id}:"),
    )
    return int(cur.rowcount or 0)


def _unreconciled_criteria(
    raw: str | None,
    reconciliation: list[dict[str, Any]] | None,
) -> list[str]:
    """[A37] The criterion strings NOT resolved by ``reconciliation``.

    Each reconciliation entry claims a criterion by its ``criterion`` text and is
    honored only when :func:`_criterion_resolved`. An empty list means every
    criterion is met/waived ⇒ the Case may close. Pure; never raises."""
    criteria = _parse_completion_criteria(raw)
    if not criteria:
        return []
    resolved = {
        str(e.get("criterion") or "").strip()
        for e in (reconciliation or [])
        if _criterion_resolved(e)
    }
    return [c for c in criteria if c not in resolved]


def _event_payload(event: dict[str, Any]) -> dict[str, Any] | None:
    """[A46] Decode a flow_event's ``payload_json`` to a dict (or None). Pure; the
    row stores JSON as text, so a str is parsed and anything unparseable ⇒ None."""
    payload = event.get("payload_json")
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            parsed = json.loads(payload)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def _event_outcome(event: dict[str, Any]) -> str | None:
    """[A46] The ``outcome`` recorded in a flow_event's payload, or None."""
    pl = _event_payload(event)
    return str(pl["outcome"]) if isinstance(pl, dict) and pl.get("outcome") else None


_TURN_BLOCK_BACKOFF_BASE_SEC = 3.0
_TURN_BLOCK_BACKOFF_CAP_SEC = 300.0


def _apply_turn_block(
    conn: sqlite3.Connection,
    task_id: str,
    reason: str,
    cap_sec: float | None = None,
) -> bool:
    """[A82 Stage 4a rework] Inside an open write txn: record a bounded
    `blocked_reason`, bump `blocked_attempts` and set `blocked_until` =
    now + min(3 s * 2^(attempts-1), cap) — cap 300 s unless ``cap_sec`` is
    given. Returns True if the reason changed."""
    row = conn.execute(
        "SELECT blocked_reason, blocked_attempts FROM mesh_tasks "
        "WHERE id = ? AND queue_protocol = 1 AND status = 'queued'",
        (task_id,),
    ).fetchone()
    if row is None:
        return False
    bounded = (reason or "blocked")[:500]
    attempts = int(row["blocked_attempts"] or 0) + 1
    delay = min(
        _TURN_BLOCK_BACKOFF_BASE_SEC * (2 ** min(attempts - 1, 16)),
        _TURN_BLOCK_BACKOFF_CAP_SEC if cap_sec is None else cap_sec,
    )
    until = (datetime.now(tz=UTC) + timedelta(seconds=delay)).isoformat()
    conn.execute(
        "UPDATE mesh_tasks SET blocked_reason = ?, blocked_attempts = ?, blocked_until = ?, "
        "updated_at = ? WHERE id = ? AND queue_protocol = 1 AND status = 'queued'",
        (bounded, attempts, until, _now(), task_id),
    )
    return row["blocked_reason"] != bounded


# [A82 step 4 rework, m2] Consecutive pre-submit backend refusals of one row
# retried at once before it backs off in `queued`.
_BACKEND_CONFLICT_BACKOFF_AFTER = 3

# A session still running native work (an agent continuing on its own, or its
# background jobs) frees up without notice: re-check at most every 15 s so the
# waiting message starts soon after, not after the generic 300 s cap.
_SESSION_BUSY_CONFLICT = "backend_conflict: session_not_quiescent"
# Refusals the operator should see by name instead of as a generic backoff.
_CONFLICT_PAUSE_REASON: dict[str, str] = {
    _SESSION_BUSY_CONFLICT: "agent_busy",
    "backend_conflict: manager_tools_unavailable": "manager_tools",
    "backend_conflict: case_capability_unavailable": "manager_tools",
}
_SESSION_BUSY_BACKOFF_CAP_SEC = 15.0


def _apply_backend_conflict(
    conn: sqlite3.Connection, task_id: str, reason: str, previous: sqlite3.Row | None = None
) -> None:
    """[A82 step 4 rework, m2] Inside the not-invoked release txn (row already
    back to `pending`): a backend that refused BEFORE submit (native busy, an
    identity-less legacy owner, a held turn) must never be requeued silently
    forever. The refusal is an operator-visible ``blocked_reason`` and is
    counted; the N-th consecutive refusal returns the row to `queued` under the
    blocked-head backoff — the ``carrier_offline`` pattern: visible, bounded,
    operator-withdrawable; activation re-offers it after ``blocked_until``.

    [A82 pre-cutover, m2] ``previous`` = the row's (blocked_reason,
    blocked_attempts) before this release. The count continues only for the
    SAME refusal reason (claim and activation keep a ``backend_conflict:``
    record, so the backoff grows across re-activation cycles); a different
    reason restarts it, and a completed turn clears it.

    [A82 pre-cutover rework, F3] "Same" compares the reason CLASS (the token
    before the backend detail, e.g. ``session_not_quiescent``), so a detail
    that flaps (``native_status:active``/``unknown``) still backs off; the
    visible ``blocked_reason`` is always the latest full reason."""
    bounded = f"backend_conflict: {reason}"[:500]
    same = previous is not None and _conflict_class(previous["blocked_reason"]) == _conflict_class(
        bounded
    )
    attempts = (int(previous["blocked_attempts"] or 0) if same else 0) + 1
    if attempts < _BACKEND_CONFLICT_BACKOFF_AFTER:
        conn.execute(
            "UPDATE mesh_tasks SET blocked_reason = ?, blocked_attempts = ? "
            "WHERE id = ? AND queue_protocol = 1 AND status = 'pending'",
            (bounded, attempts, task_id),
        )
        return
    conn.execute(
        "UPDATE mesh_tasks SET status = 'queued', activated_at = NULL, blocked_attempts = ?, "
        "updated_at = ? WHERE id = ? AND queue_protocol = 1 AND status = 'pending'",
        (attempts - 1, _now(), task_id),
    )
    busy = _conflict_class(bounded) == _SESSION_BUSY_CONFLICT
    _apply_turn_block(
        conn, task_id, bounded, cap_sec=_SESSION_BUSY_BACKOFF_CAP_SEC if busy else None
    )


def _conflict_class(blocked_reason: str | None) -> str:
    """``backend_conflict: <class>[: detail]`` → ``backend_conflict: <class>``."""
    return ":".join((blocked_reason or "").split(":", 2)[:2])


def _carrier_fresh_cutoff() -> str:
    """Oldest heartbeat that still counts as a live carrier."""
    try:
        from config import config as _cfg

        timeout = float(_cfg.mesh.node_heartbeat_timeout_sec)
    except Exception:
        timeout = 90.0
    return (datetime.now(tz=UTC) - timedelta(seconds=timeout)).isoformat()


def _iso_in(seconds: float) -> str:
    return (datetime.now(tz=UTC) + timedelta(seconds=float(seconds))).isoformat()


def _canonical_admission_hash(request: dict[str, Any]) -> str:
    """[A82 Stage 4a] Stable hash of the ORIGINAL admission request (design §4:
    target, body, attachments, relevant options). Canonical JSON (sorted keys,
    no whitespace variance) so a byte-identical retry hashes identically."""
    blob = json.dumps(request, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _sender_cap_hash(raw: str) -> str:
    """Stored form of a sender capability (never the raw secret)."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _mesh_sender_principal(conn: sqlite3.Connection, capability_hash: str) -> sqlite3.Row:
    sender = conn.execute(
        "SELECT c.sender_session_id, c.node_id, c.incarnation_id, s.owner_user_id "
        "FROM mesh_sender_capabilities c "
        "JOIN sessions s ON s.session_id = c.sender_session_id "
        "JOIN nodes n ON n.node_id = c.node_id AND n.incarnation_id = c.incarnation_id "
        "WHERE c.token_hash = ? AND c.revoked_at IS NULL AND c.scope = 'mesh' "
        "AND s.turn_queue_enrolled = 1 AND s.status NOT IN ('closed', 'cancelled')",
        (capability_hash,),
    ).fetchone()
    if sender is None:
        raise InvalidCredentialError("sender capability revoked or unknown")
    return sender


# A held OpenCode attempt that never recorded a native session, looked at since by a
# later worker process than the one that ran it. No observation can say more.
_NO_NATIVE_SESSION = (
    "(r.native_id='' AND r.state='attention' AND r.native_state='unknown' "
    "AND r.observer_incarnation != t.claim_incarnation)"
)


def _next_mesh_depth(conn: sqlite3.Connection, sender: sqlite3.Row) -> int:
    """Depth of work the sender starts now. Only a session executing a managed turn
    on the carrier that holds its credential may start any."""
    active = conn.execute(
        "SELECT mesh_depth FROM mesh_tasks "
        "INDEXED BY idx_mesh_turns_one_active_session "
        "WHERE session_id = ? AND queue_protocol = 1 "
        "AND status IN ('pending', 'claimed', 'running', 'recovery_required') "
        "AND status IN ('claimed', 'running') "
        "AND claimed_by = ? AND claim_incarnation = ?",
        (sender["sender_session_id"], sender["node_id"], sender["incarnation_id"]),
    ).fetchone()
    if active is None:
        raise ScopeForbiddenError("agent instructions require an active managed turn")
    return int(active["mesh_depth"]) + 1


def _require_mesh_peer(
    sender: sqlite3.Row, target_session_id: str, target: sqlite3.Row | None
) -> None:
    if (
        target is None
        or target_session_id == sender["sender_session_id"]
        or target["owner_user_id"] != sender["owner_user_id"]
        or target["status"] in ("closed", "cancelled")
    ):
        raise ScopeForbiddenError("recipient is not an eligible mesh peer")


def _case_latest_manager(conn: sqlite3.Connection, case_id: str | None) -> str | None:
    """[A82 Stage 5 rework] The Case's CURRENT Manager: the newest
    ``flow_links`` session link with role manager (``case_manager_session_id``
    semantics), or None."""
    if not case_id:
        return None
    row = conn.execute(
        "SELECT entity_id FROM flow_links WHERE flow_run_id = ? "
        "AND entity_type = 'session' AND role = 'manager' "
        "ORDER BY id DESC LIMIT 1",
        (case_id,),
    ).fetchone()
    return str(row["entity_id"]) if row is not None else None


def _revoke_sender_caps(conn: sqlite3.Connection, now: str, session_id: str) -> None:
    """Revoke live credentials inside the session lifecycle transaction."""
    conn.execute(
        "UPDATE mesh_sender_capabilities SET revoked_at = ? "
        "WHERE sender_session_id = ? AND revoked_at IS NULL",
        (now, session_id),
    )


_COMMIT_OUTCOME_UNKNOWN = "the COMMIT failed: the write may or may not be stored"


def _commit(conn: sqlite3.Connection) -> None:
    """COMMIT, and mark a failure that leaves the outcome open. A busy or constraint
    error does not: the transaction is still active and the caller rolls it back."""
    try:
        conn.execute("COMMIT;")
    except sqlite3.Error as e:
        primary = getattr(e, "sqlite_errorcode", 0) & 0xFF
        if primary not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_CONSTRAINT):
            e.add_note(_COMMIT_OUTCOME_UNKNOWN)
        raise


def _turn_backing_error(op: str, err: Exception, **ctx: Any) -> BackingStoreError:
    """Wrap an unexpected DB failure inside a strict managed helper as a typed
    503 (design §6/§8: managed admission/consumption fails CLOSED). Logged once;
    the typed error is raised to the caller so no swallowed write returns as a
    silent success (the exact legacy anti-pattern the managed path avoids)."""
    logger.warning("event=db_turn_%s_failed err=%s ctx=%s", op, err, ctx)
    unknown = _COMMIT_OUTCOME_UNKNOWN in getattr(err, "__notes__", ())
    return (OutcomeUnknownError if unknown else BackingStoreError)(
        f"managed {op} failed: {err}", op=op, **ctx
    )


def _recovery_result_preview(result: dict, error: str | None) -> str:
    output = str(result.get("output") or "")
    return "\n\n".join(filter(None, ((error or "")[:500], output)))[:2048]


def _is_quiescence_evidence(evidence: Any) -> bool:
    """A recorded authenticated quiescence observation is a dict carrying a
    terminal/stop signal bound to an execution attempt (design §6). A bare
    boolean, None, free text, or a mere offline label is NOT evidence.

    Minimum shape: a mapping with either a durable terminal `result`, or a
    `quiescent` marker accompanied by attempt-identifying + terminal fields
    (e.g. task/token/native execution identity + terminal/stop evidence)."""
    if not isinstance(evidence, dict):
        return False
    if evidence.get("result") is not None:
        return True
    if not evidence.get("quiescent"):
        return False
    # A quiescence claim must be backed by attempt identity + a terminal/stop
    # observation — not just `{"quiescent": true}` (which is a bare boolean in
    # disguise). Node offline/registration status alone is explicitly rejected.
    has_attempt = bool(
        evidence.get("claim_token") or evidence.get("native_session_id") or evidence.get("task_id")
    )
    has_terminal = bool(
        evidence.get("terminal") or evidence.get("stopped") or evidence.get("terminal_status")
    )
    return has_attempt and has_terminal


def _release_stop_hold(conn: sqlite3.Connection, session_id: str, now: str) -> None:
    """[A82 Stage 4b rework 2] An operator action releases the operator-stop
    hold inside the caller's transaction: clears the durable record and turns a
    `cancelled` status back to `idle` (any other live status is kept)."""
    conn.execute(
        "UPDATE sessions SET status = CASE WHEN status = 'cancelled' "
        "THEN 'idle' ELSE status END, turn_queue_hold = NULL, "
        "updated_at = ? WHERE session_id = ? "
        "AND (status = 'cancelled' OR turn_queue_hold IS NOT NULL)",
        (now, session_id),
    )


def _broke_access_level(error_class: str | None, result: dict[str, Any]) -> bool:
    """[#475] The engine itself broke a restricted session's level."""
    return (error_class or "") == "policy_not_enforced" and any(
        str(e).startswith(REVOKED_PREFIX) for e in result.get("errors") or []
    )


def _app_turn_result(status: str, error_class: str | None, sent: dict[str, Any]) -> dict[str, Any]:
    """What a run's turn keeps of the carrier's result: codes and numbers only."""
    code = ""
    errors: list[str] = []
    if status != "completed":
        code = error_class or ""
        if code not in app_limits.WORKER_ERROR_CODES | app_limits.LOST_ERROR_CLASSES:
            code = "engine_error"
        errors = [code]
        reasons = sent.get("errors") or []
        if len(reasons) > 1 and reasons[1] in app_limits.ENGINE_REASONS:
            errors.append(reasons[1])
    usage = sent.get("usage")
    numbers = {
        str(k)[:64]: v
        for k, v in (usage.items() if isinstance(usage, dict) else ())
        if isinstance(v, (int, float))
    }
    elapsed = sent.get("execution_time")
    return {
        "success": status == "completed",
        "output": "",
        "errors": errors,
        "execution_time": elapsed if isinstance(elapsed, (int, float)) else 0.0,
        "return_code": int(status != "completed"),
        "usage": numbers or None,
    }


def _stored_output(result: AppRunResult) -> str | None:
    """The output as stored JSON, or None when it is not storable (too large, not
    JSON): the run then ends ``invalid_output``."""
    try:
        text = json.dumps(result.output, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        size = len(text.encode("utf-8"))
    except (ValueError, TypeError, RecursionError):
        return None
    return text if size <= app_limits.MAX_OUTPUT_BYTES else None


def _added_usage(total: str | None, turn: str | None) -> str | None:
    """The usage of all attempts of a run, key by key."""
    added: dict[str, int | float] = {}
    for raw in (total, turn):
        try:
            usage = json.loads(raw) if raw else {}
        except ValueError:
            continue
        for name, value in usage.items() if isinstance(usage, dict) else ():
            if isinstance(value, (int, float)):
                added[name] = added.get(name, 0) + value
    return json.dumps(added) if added else None


@contextmanager
def _wiping(conn: sqlite3.Connection) -> Generator[None]:
    """Around every write of ``inference_runs``, whose rows hold content. A rewritten
    row frees pages that still hold it unless ``secure_delete`` zeroes them. Restored
    afterwards: on for the whole connection it made large deletes take seconds."""
    previous = conn.execute("PRAGMA secure_delete").fetchone()[0]
    conn.execute("PRAGMA secure_delete = ON")
    try:
        yield
    finally:
        conn.execute(f"PRAGMA secure_delete = {int(previous)}")


# A run ``r`` whose key no longer opens anything.
_KEY_REVOKED_SQL = (
    "NOT EXISTS (SELECT 1 FROM app_keys k WHERE k.key_id = r.key_id AND k.revoked_at IS NULL)"
)


def _claim_app_run(
    conn: sqlite3.Connection, task_id: str, node_id: str, restricted: bool
) -> tuple[dict[str, Any] | None, str | None]:
    """``(content to send, refusal)`` for a turn being claimed; ``(None, None)``
    for an ordinary turn."""
    run = conn.execute(
        "SELECT r.run_id, r.status, r.content, r.cancel_requested_at, a.attempt, a.ended_at, "
        f"{_KEY_REVOKED_SQL} AS key_revoked "
        "FROM inference_run_attempts a JOIN inference_runs r ON r.run_id = a.run_id "
        "WHERE a.task_id = ?",
        (task_id,),
    ).fetchone()
    if run is None:
        return None, None
    if run["key_revoked"]:
        return None, "the run's key is revoked"
    if (
        run["ended_at"] is not None
        or run["cancel_requested_at"] is not None
        or run["status"] in app_limits.TERMINAL_STATUSES
        or run["content"] is None
    ):
        return None, "the run takes no further attempt"
    node = conn.execute("SELECT app_runs FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
    if not restricted or node is None or int(node["app_runs"] or 0) < APP_RUN_PROTOCOL:
        return None, f"carrier {node_id} does not take app runs"
    return {
        **json.loads(run["content"]),
        "run_id": run["run_id"],
        "attempt": run["attempt"],
    }, None


class _RunSlots:
    """The free slots for app runs, read on one connection. Runs leave one slot of a
    node for people (a one-slot node takes one run), and an app runs at most its
    key's ``max_parallel`` at once."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.nodes: dict[str, int] = {
            str(r["node_id"]): int(r["max_concurrent"] or 1)
            for r in conn.execute("SELECT node_id, max_concurrent FROM nodes")
        }
        self.turns: dict[str, int] = {}
        self.runs: dict[str, int] = {}
        self.apps: dict[str, int] = {}
        for r in conn.execute(
            "SELECT t.machine_id, t.turn_source, ir.app FROM mesh_tasks t "
            "LEFT JOIN inference_run_attempts a ON a.task_id = t.id "
            "LEFT JOIN inference_runs ir ON ir.run_id = a.run_id "
            "WHERE t.queue_protocol = 1 "
            "AND t.status IN ('pending', 'claimed', 'running', 'recovery_required') "
            # A person's turn parked for the owner's decision runs nothing and may
            # wait for days.
            "AND (t.status <> 'recovery_required' OR a.task_id IS NOT NULL)"
        ):
            self._count(str(r["machine_id"] or ""), r["app"])

    def _count(self, node: str, app: str | None) -> None:
        self.turns[node] = self.turns.get(node, 0) + 1
        if app is not None:
            self.runs[node] = self.runs.get(node, 0) + 1
            self.apps[app] = self.apps.get(app, 0) + 1

    def take(self, node: str | None, app: str, max_parallel: int) -> bool:
        """Count a run in, if it fits. An unknown node is left to the carrier checks,
        which withdraw the turn."""
        if self.apps.get(app, 0) >= max_parallel or not self.has_room(node or ""):
            return False
        self._count(node or "", app)
        return True

    def has_room(self, node: str) -> bool:
        """A run could start on this node now."""
        slots = self.nodes.get(node)
        return slots is None or (
            self.turns.get(node, 0) < slots and self.runs.get(node, 0) < max(1, slots - 1)
        )


def _fitting_runs(conn: sqlite3.Connection, heads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The run heads (oldest first) that fit now, one app after the other, so one
    app's queue cannot keep another app's run from being selected."""
    owners = {
        str(r["task_id"]): (str(r["app"]), int(r["max_parallel"]))
        for r in conn.execute(
            "SELECT a.task_id, r.app, r.max_parallel FROM inference_runs r "
            "JOIN inference_run_attempts a ON a.run_id = r.run_id AND a.ended_at IS NULL "
            "WHERE r.status IN ('queued', 'running')"
        )
    }
    turn: dict[str, int] = {}
    ranked: list[tuple[int, int, dict[str, Any]]] = []
    for position, head in enumerate(heads):
        app = owners.get(str(head["id"]), ("", 0))[0]
        turn[app] = turn.get(app, 0) + 1
        ranked.append((turn[app], position, head))
    slots = _RunSlots(conn)
    return [
        head
        for _, _, head in sorted(ranked, key=lambda item: item[:2])
        if slots.take(head["machine_id"], *owners.get(str(head["id"]), ("", 0)))
    ]


def _choose_run_node(
    conn: sqlite3.Connection, access: AccessLevel, backend: str, read_nodes: tuple[str, ...]
) -> str:
    """The online carrier that takes runs and offers the level: first one where a
    run could start now, then the fewest open runs, then the name. Level ``read``
    only on a node where the key allows the folder. A run that waits is not moved."""
    load = {
        str(r["node_id"]): int(r["n"])
        for r in conn.execute(
            "SELECT a.node_id, COUNT(*) AS n FROM inference_runs r "
            "JOIN inference_run_attempts a ON a.run_id = r.run_id AND a.ended_at IS NULL "
            "WHERE r.status IN ('queued', 'running') GROUP BY a.node_id"
        )
    }
    offering: list[str] = []
    for node in conn.execute(
        "SELECT node_id, managed_backends, access_levels FROM nodes "
        "WHERE status = 'online' AND last_heartbeat >= ? AND app_runs >= ?",
        (_carrier_fresh_cutoff(), APP_RUN_PROTOCOL),
    ):
        node_id = str(node["node_id"])
        if access == AccessLevel.READ and node_id not in read_nodes:
            continue
        try:
            managed = json.loads(node["managed_backends"] or "[]")
        except ValueError:
            continue
        if backend in managed and _offers_access(node["access_levels"], backend, access.value):
            offering.append(node_id)
    if not offering:
        raise RunRefused(
            409,
            "access_unavailable",
            f"no online worker offers {access.value!r} for {backend}",
        )
    slots = _RunSlots(conn)
    return min(
        offering,
        key=lambda node_id: (not slots.has_room(node_id), load.get(node_id, 0), node_id),
    )


def _read_app_run(conn: sqlite3.Connection, app: str, run_id: str) -> AppRunRecord | None:
    """One app's run. Another app's run reads exactly like one that does not exist."""
    row = conn.execute(
        "SELECT * FROM inference_runs WHERE run_id = ? AND app = ?", (run_id, app)
    ).fetchone()
    if row is None:
        return None
    attempts = conn.execute(
        "SELECT a.*, t.status AS turn_status FROM inference_run_attempts a "
        "LEFT JOIN mesh_tasks t ON t.id = a.task_id WHERE a.run_id = ? ORDER BY a.attempt",
        (run_id,),
    ).fetchall()
    record = dict(row)
    if record["status"] == "queued" and attempts:
        # Also an ended turn that is not settled yet.
        if attempts[-1]["turn_status"] not in ("queued", "pending"):
            record["status"] = "running"
    if record["status"] != "completed":
        record["output"] = record["model_used"] = None
    for name in ("output", "usage"):
        record[name] = None if record[name] is None else json.loads(record[name])
    return AppRunRecord.model_validate(
        {
            **{k: v for k, v in record.items() if k in AppRunRecord.model_fields},
            "attempts": [
                {k: v for k, v in dict(a).items() if k in AppRunAttempt.model_fields}
                for a in attempts
            ],
        }
    )


def _app_key(row: sqlite3.Row) -> AppKey:
    return AppKey(
        key_id=row["key_id"],
        app=row["app"],
        scope=AppKeyScope.model_validate_json(row["scope"]),
        created_at=row["created_at"],
        revoked_at=row["revoked_at"],
    )


def _refuse_restricted_manager(conn: sqlite3.Connection, session_id: str) -> None:
    """[#475] A restricted session is never made a Case Manager."""
    from .turn_queue import ScopeForbiddenError

    row = conn.execute("SELECT access FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if row is not None and row[0] is not None:
        raise ScopeForbiddenError("a restricted session takes no Case", session_id=session_id)


def _offers_access(recorded: object, backend: str, level: str) -> bool:
    """Whether a node's ``access_levels`` column lists ``level`` for ``backend``.
    Anything unreadable offers nothing."""
    try:
        offered = json.loads(str(recorded or "{}")).get(backend)
    except (TypeError, ValueError, AttributeError):
        return False
    return isinstance(offered, list) and level in offered


def _claim_access(
    conn: sqlite3.Connection, row: sqlite3.Row, node_id: str
) -> tuple[bool, str | None]:
    """[#475] ``(restricted, refusal)`` for a turn being claimed. The session row
    is the authority; the frozen payload must carry the same level, and the
    claiming carrier must currently offer it."""
    session = conn.execute(
        "SELECT access, access_read_root FROM sessions WHERE session_id = ?",
        (row["session_id"],),
    ).fetchone()
    level, root = (session["access"], session["access_read_root"]) if session else (None, None)
    try:
        sent = json.loads(row["payload"] or "{}").get("session") or {}
        sent_level, sent_root = sent.get("access"), sent.get("access_read_root")
    except (TypeError, ValueError, AttributeError):
        sent_level, sent_root = None, None
    if level is None and root is None and sent_level is None and sent_root is None:
        return False, None
    try:
        policy = parse_access(level, root)
        if policy is None or parse_access(sent_level, sent_root) != policy:
            return True, "the turn's payload does not carry the session's access level"
    except AccessError as e:
        return True, str(e)
    node = conn.execute("SELECT access_levels FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
    if node is None or not _offers_access(node[0], str(row["backend"] or ""), policy.level.value):
        return True, (
            f"carrier {node_id} does not enforce {policy.level.value!r} "
            f"for backend {row['backend']}"
        )
    return True, None


def _withdraw_unenforceable_turn(
    conn: sqlite3.Connection, row: sqlite3.Row, detail: str | None, now: str
) -> None:
    """[#475] A turn whose level cannot be enforced never runs and does not wait:
    it ends ``withdrawn`` with a visible reason, in the claim's transaction."""
    task_id: str = row["id"]
    new_rev = int(row["revision"] or 1) + 1
    conn.execute(
        """
        UPDATE mesh_tasks
        SET status = 'withdrawn', revision = ?, completed_at = ?, updated_at = ?,
            effects_state = 'telemetry', blocked_reason = ?
        WHERE id = ? AND queue_protocol = 1 AND status IN ('pending', 'claimed')
        """,
        (new_rev, now, now, f"access_unavailable: {detail or ''}"[:500], task_id),
    )
    conn.execute(
        """
        INSERT INTO mesh_turn_revisions
            (task_id, revision, actor, change_kind, body, attachments_json, created_at)
        VALUES (?, ?, 'claim:access_unavailable', 'withdraw', NULL, NULL, ?)
        """,
        (task_id, new_rev, now),
    )
    _assignment.settle_turn(conn, task_id, "withdrawn", now)
    _agent_inbox.settle_turn(conn, task_id, "withdrawn", now)


def _require_registered_incarnation(
    conn: sqlite3.Connection,
    node_id: str | None,
    presented: str | None,
    task_id: str,
) -> None:
    """[A82 Stage 4e review F3] Inside the caller's claim/start transaction:
    refuse (409) a managed claim or start whose presented incarnation is not
    the node's CURRENT registered incarnation — a zombie process of a restarted
    carrier can neither claim a fresh row nor start a grant. A node with no
    registered incarnation (unregistered / pre-incarnation registration) is not
    fenced here; the route's registered-capability check covers it."""
    from .turn_queue import OwnershipConflictError

    if not node_id:
        return
    reg = conn.execute(
        "SELECT incarnation_id FROM nodes WHERE node_id = ?",
        (node_id,),
    ).fetchone()
    current = (reg["incarnation_id"] if reg is not None else None) or None
    if current is not None and presented != current:
        raise OwnershipConflictError(
            "carrier incarnation is not the node's registered incarnation",
            task_id=task_id,
            node_id=node_id,
            reason="incarnation_superseded",
        )


def _insert_watched_job_withdrawal_audit(
    conn: sqlite3.Connection,
    task_id: str,
    reason: str,
    now: str,
) -> None:
    """[A82 Stage 4d] Inside the caller's WITHDRAWAL transaction: a withdrawn
    ``watched_job`` notification turn leaves its terminal audit record (the
    job-id row carrying the notification text + the reason) — both commit or
    neither. No-op for any other turn kind. Idempotent on the job id."""
    row = conn.execute(
        "SELECT turn_kind, payload, prompt, session_id, machine_id, backend "
        "FROM mesh_tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None or (row["turn_kind"] or "") != "watched_job":
        return
    intent = _token_payload(row["payload"])
    job_id = str((intent.get("metadata") or {}).get("job_id") or "")
    if not job_id:
        return
    text = str(row["prompt"] or "")
    reply = f"(agent notification withdrawn: {reason})\n\n{text}"
    conn.execute(
        """
        INSERT OR IGNORE INTO mesh_tasks (
            id, session_id, machine_id, backend, action, payload, prompt, status,
            result, reply_text, parsed_output_json, created_at, updated_at, completed_at
        ) VALUES (?, ?, ?, ?, 'watched_job', ?, ?, 'completed', ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            row["session_id"],
            row["machine_id"],
            row["backend"] or "unknown",
            json.dumps(
                {
                    "task": {"id": job_id, "title": "Watched job finished", "prompt": text},
                    "job": {"id": job_id},
                    "withdrawn_turn_id": task_id,
                    "withdrawn_reason": reason,
                }
            ),
            text,
            json.dumps(
                {
                    "success": True,
                    "output": reply,
                    "errors": [],
                    "files_modified": [],
                    "execution_time": 0.0,
                    "timestamp": now,
                    "withdrawn_reason": reason,
                }
            ),
            reply,
            json.dumps({"type": "watched_job", "withdrawn_reason": reason}),
            now,
            now,
            now,
        ),
    )


# [A82 Stage 4d] Session states in which OPTIONAL automation (a cache
# heartbeat) must not run: dead, operator-stopped, or errored.
_NOT_IDLE_SESSION_STATUSES = ("closed", "cancelled", "error")


def _session_idle_for_optional_turn(
    conn: sqlite3.Connection,
    session_id: str,
    exclude_turn_id: str | None = None,
) -> bool:
    """[A82 Stage 4d] Idle-only eligibility of OPTIONAL automation (cache
    heartbeat, design §7) read from the ledger, never from BUSY/IDLE display
    (packet §3.5): the session exists, is not closed / held / paused /
    cancelled / errored, and has NO open work — no managed queued / pending /
    claimed / running / recovery_required turn and no legacy nonterminal row —
    other than ``exclude_turn_id`` (the heartbeat itself, at activation).
    Bounded: one PK read + two ``LIMIT 1`` probes (the managed one on the
    partial open-subset index)."""
    srow = conn.execute(
        "SELECT status, turn_queue_hold, turn_queue_paused FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if srow is None or (srow["status"] or "") in _NOT_IDLE_SESSION_STATUSES:
        return False
    if srow["turn_queue_hold"] or int(srow["turn_queue_paused"] or 0):
        return False
    return not _session_has_open_work(conn, session_id, exclude_turn_id)


def _session_has_open_work(
    conn: sqlite3.Connection,
    session_id: str,
    exclude_turn_id: str | None = None,
) -> bool:
    """Any open managed turn or nonterminal legacy row of the session, other than
    ``exclude_turn_id``."""
    managed = conn.execute(
        f"SELECT 1 FROM mesh_tasks INDEXED BY idx_mesh_turns_session_open "
        f"WHERE session_id = ? AND {_MANAGED_OPEN_PREDICATE} AND id IS NOT ? LIMIT 1",
        (session_id, exclude_turn_id),
    ).fetchone()
    if managed is not None:
        return True
    legacy = conn.execute(
        "SELECT 1 FROM mesh_tasks WHERE session_id = ? "
        "AND COALESCE(queue_protocol, 0) = 0 "
        "AND status IN ('pending', 'claimed', 'running') AND id IS NOT ? LIMIT 1",
        (session_id, exclude_turn_id),
    ).fetchone()
    return legacy is not None


def _token_payload(raw: Any) -> dict[str, Any]:
    """[A82 Stage 4c] Decoded producer-token payload ({} when absent/garbled)."""
    if isinstance(raw, dict):
        return dict(raw)
    try:
        val = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return val if isinstance(val, dict) else {}


def _token_attempt(raw: Any) -> int:
    """[A82 Stage 4c] The token's durable attempt counter (>= 1)."""
    try:
        return max(1, int(_token_payload(raw).get("attempt") or 1))
    except (TypeError, ValueError):
        return 1


def _link_producer_token(
    conn: sqlite3.Connection,
    token_id: str,
    turn_id: str,
    turn_status: str,
    meta: dict[str, Any] | None,
    now: str,
) -> None:
    """[A82 Stage 4c] Link a Case continuation token to its managed turn INSIDE
    the admission transaction (design §7: "in one transaction link token/trigger
    to its deterministic protocol-1 turn"). Converges when already linked to the
    same turn; raises (rolling the admission back) when the token is missing,
    already finalized, linked elsewhere, or the turn is no longer open. The
    linked token is `claimed` with ``claimed_at`` NULL: its owner is the linked
    turn, so the legacy lease reaper (claimed_at IS NOT NULL) never re-offers
    it."""
    from .turn_queue import OPEN_STATUSES

    row = conn.execute(
        "SELECT status, queue_protocol, action, payload, producer_turn_id "
        "FROM mesh_tasks WHERE id = ?",
        (token_id,),
    ).fetchone()
    if (
        row is None
        or int(row["queue_protocol"] or 0) != 0
        or row["action"] not in PRODUCER_TOKEN_SENTINELS
    ):
        raise TurnNotFoundError("no producer token to link", task_id=token_id)
    if row["producer_turn_id"] == turn_id:
        return
    if row["producer_turn_id"] is not None or row["status"] != "pending":
        raise OwnershipConflictError(
            "producer token already linked or finalized",
            task_id=token_id,
            linked=row["producer_turn_id"],
            status=row["status"],
        )
    if turn_status not in OPEN_STATUSES:
        raise OwnershipConflictError(
            "producer token cannot link a terminal turn",
            task_id=turn_id,
            status=turn_status,
        )
    try:
        payload = json.loads(row["payload"]) if row["payload"] else {}
    except (TypeError, ValueError):
        payload = {}
    payload.update(meta or {})
    payload["turn_id"] = turn_id
    conn.execute(
        """
        UPDATE mesh_tasks
        SET status = 'claimed', claimed_by = ?, claimed_at = NULL,
            claimer_incarnation = NULL, producer_turn_id = ?, payload = ?,
            updated_at = ?
        WHERE id = ? AND status = 'pending' AND producer_turn_id IS NULL
          AND COALESCE(queue_protocol, 0) = 0
        """,
        (PRODUCER_TOKEN_SENTINELS[row["action"]], turn_id, json.dumps(payload), now, token_id),
    )
    if conn.execute("SELECT changes()").fetchone()[0] == 0:
        raise OwnershipConflictError("producer token link lost the race", task_id=token_id)


def _turn_case_binding_current(
    conn: sqlite3.Connection,
    case_id: str | None,
    session_id: str | None,
) -> bool:
    """False only when this turn's former Manager seat was rebound to another.

    Workers and turns without a Case Manager link are unaffected. The check
    runs under claim/start's write transaction, fencing a rebind after queue
    activation but before backend start."""
    if not case_id or not session_id:
        return True
    old = conn.execute(
        "SELECT id FROM flow_links WHERE flow_run_id = ? AND entity_type = 'session' "
        "AND entity_id = ? AND role = 'manager' LIMIT 1",
        (case_id, session_id),
    ).fetchone()
    if old is None:
        return True
    latest = conn.execute(
        "SELECT entity_id FROM flow_links WHERE flow_run_id = ? "
        "AND entity_type = 'session' AND role = 'manager' "
        "ORDER BY id DESC LIMIT 1",
        (case_id,),
    ).fetchone()
    return latest is not None and latest["entity_id"] == session_id


def _cancel_requested_for(row: Any, claim_token: str) -> bool:
    """[A82 Stage 4b] True iff an operator cancel was recorded against the
    attempt presenting ``claim_token`` (cancel_token is set from the claim token
    at request time, so a superseded attempt never inherits it)."""
    import hmac

    recorded = row["cancel_token"] if "cancel_token" in row.keys() else None
    return bool(recorded) and hmac.compare_digest(str(recorded), str(claim_token or ""))


#: [A84] Session columns a managed completion may set from the carrier's
#: driver state (the same fields legacy ``_dispatch_to_node`` applied).
_COMPLETION_DRIVER_COLUMNS = frozenset(
    {
        "driver_type",
        "driver_status",
        "cache_health",
        "cache_unhealthy_count",
        "previous_backend_session_ids",
    }
)


def _reported_driver_state(
    action: str | None,
    driver_state: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """[A84 review F1] The carrier reports real driver state only for a
    conversational action (``create_session`` / ``resume_session``); every
    other action (compaction, ...) — and a carrier that sent none
    (``driver_type`` empty) — carries placeholder defaults that must never
    overwrite the session's real state (e.g. ``driver_status='lost'``)."""
    if str(action or "") not in ("create_session", "resume_session"):
        return None
    if not str((driver_state or {}).get("driver_type") or "").strip():
        return None
    return driver_state


def _apply_turn_enrichment(
    conn: sqlite3.Connection,
    task_id: str,
    enrichment: dict[str, Any],
    now: str,
) -> None:
    """[A84] The transcript enrichment of a managed completion, inside its
    transaction (``enrich_task`` semantics: COALESCE keeps existing values)."""
    files = enrichment.get("files_modified")
    usage = enrichment.get("usage")
    conn.execute(
        """
        UPDATE mesh_tasks SET
            reply_text          = COALESCE(?, reply_text),
            files_modified_json = COALESCE(?, files_modified_json),
            usage_json          = COALESCE(?, usage_json),
            return_code         = COALESCE(?, return_code),
            updated_at          = ?
        WHERE id = ?
        """,
        (
            enrichment.get("reply_text"),
            json.dumps(files) if files is not None else None,
            json.dumps(usage) if usage is not None else None,
            enrichment.get("return_code"),
            now,
            task_id,
        ),
    )


def _now() -> str:
    # Always produce a timezone-aware UTC string so the browser can correctly
    # convert to local time. datetime.utcnow() produced naive strings that JS
    # treated as local time, causing a 3-hour clock skew vs telemetry timestamps
    # (which are always UTC-aware).
    return datetime.now(tz=UTC).isoformat()


def _prune_case_capabilities(conn: sqlite3.Connection, now: str) -> None:
    """Bound expired/revoked capability retention without touching live grants."""
    conn.execute(
        "DELETE FROM case_capabilities WHERE capability_id IN ("
        "SELECT capability_id FROM case_capabilities "
        "WHERE revoked_at IS NOT NULL OR expires_at<=? "
        "ORDER BY COALESCE(revoked_at, expires_at) LIMIT ?)",
        (now, _CASE_CAPABILITY_PRUNE_BATCH),
    )


def _ensure_agent_name(conn: sqlite3.Connection, session_id: str) -> str:
    """The session's name, drawn once and kept after the session closes, so an old
    record never points at a newer agent. Runs inside the caller's transaction."""
    known = _caller_identity.agent_name(conn, session_id)
    if known is not None:
        return known
    for attempt in range(40):
        name = _caller_identity.draw_agent_name(attempt)
        try:
            conn.execute(
                "INSERT INTO caller_names (kind, subject_id, name, created_at) "
                "VALUES ('agent', ?, ?, ?)",
                (session_id, name, _now()),
            )
        except sqlite3.IntegrityError:
            continue
        return name
    raise RuntimeError("no free agent name")


def _claim_request_key(
    conn: sqlite3.Connection,
    request_key: RequestKey,
    *,
    state: str,
    resource_id: str | None,
    now: str,
) -> RequestKeyRecord | None:
    """Inside the caller's write transaction: the stored record of a repeat, or None
    after storing this key. Raises ``RequestKeyReused`` for a different body."""
    cutoff = (datetime.fromisoformat(now) - timedelta(days=RETENTION_DAYS)).isoformat()
    conn.execute(
        "DELETE FROM request_keys WHERE rowid IN ("
        "SELECT rowid FROM request_keys WHERE state = 'completed' AND updated_at < ? "
        "ORDER BY updated_at LIMIT ?)",
        (cutoff, PRUNE_BATCH),
    )
    row = conn.execute(
        "SELECT body_digest, state, resource_id, answer_json FROM request_keys "
        "WHERE scope = ? AND key = ?",
        (request_key.scope, request_key.key),
    ).fetchone()
    if row is not None:
        if row["body_digest"] != request_key.body_digest:
            raise RequestKeyReused(request_key.scope)
        return RequestKeyRecord(
            state=row["state"],
            resource_id=row["resource_id"],
            answer=json.loads(row["answer_json"]) if row["answer_json"] else None,
        )
    conn.execute(
        "INSERT INTO request_keys (scope, key, body_digest, state, resource_id, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            request_key.scope,
            request_key.key,
            request_key.body_digest,
            state,
            resource_id,
            now,
            now,
        ),
    )
    return None


def _origin_json(origin: Any) -> str:
    """Serialize a SessionOrigin (or None) to the stored {channel, kind} JSON.

    db.py stays free of core imports, so this reads attributes duck-typed and
    falls back to the telegram/user default when origin is missing.
    """
    channel = getattr(origin, "channel", None) or "telegram"
    kind = getattr(origin, "kind", None) or "user"
    return json.dumps({"channel": channel, "kind": kind})


# A node not seen within this window is decommissioned inventory (e.g. old
# test/canary rows never pruned), not part of the current fleet. Excluding it
# keeps "nodes online N/M" honest instead of counting long-dead ghosts.
_NODE_FLEET_RETENTION_SEC = 2 * 86400


def _is_gateway_self_node(row: dict[str, Any]) -> bool:
    """True for the gateway's OWN hostname self-registration.

    ``task_server._register_local_node()`` registers the gateway host under
    ``socket.gethostname()`` with *empty backends* and *no tailscale IP* (api_port
    = dashboard_port) purely so the gateway's in-process self-claims stay 'live'
    and aren't reaped as ``node_offline``. It is infrastructure plumbing, not a
    selectable worker, so it must not appear in operator-facing node listings, the
    session machine picker, or mesh-health counters. This predicate is
    presentation-only: the self-claim mechanism still sees the row via
    ``list_nodes()`` (registration/heartbeat/reaping are untouched).

    Identified precisely (never a real worker): node_id == this host's name AND
    empty backends AND empty tailscale_ip. A real worker always advertises at
    least one backend and a tailscale IP; dead canary/test rows carry a different
    node_id, so they are never matched here. Handles both the raw-DB shape
    (backends as a JSON string) and the registry shape (backends as a list).
    """
    try:
        if (row.get("node_id") or "") != socket.gethostname():
            return False
    except Exception:
        return False
    backends = row.get("backends")
    backends_empty = (
        backends is None
        or (isinstance(backends, str) and backends.strip() in ("", "[]"))
        or (isinstance(backends, (list, tuple)) and len(backends) == 0)
    )
    ip = row.get("tailscale_ip") or ""
    ip_empty = not (ip.strip() if isinstance(ip, str) else ip)
    return backends_empty and ip_empty


def _count_fleet_nodes(nodes: list[dict[str, Any]]) -> int:
    """Count nodes that belong to the *current* fleet: online, or offline but
    heartbeated within the retention window. Long-dead inventory is excluded."""
    now = datetime.now(UTC)
    count = 0
    for row in nodes:
        if row.get("status") == "online":
            count += 1
            continue
        hb = row.get("last_heartbeat")
        if not hb:
            continue
        try:
            ts = datetime.fromisoformat(str(hb))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
        except Exception:
            continue
        if (now - ts).total_seconds() <= _NODE_FLEET_RETENTION_SEC:
            count += 1
    return count


def _mesh_load_stats(
    nodes: list[dict[str, Any]], stale_busy: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    """Aggregate node live_state blobs into network-wide slot/task counters.

    Only ``online`` nodes contribute. An offline node holds no live capacity and
    is not "heartbeating but scheduler-invisible" — it is simply gone. Counting
    offline nodes here previously (a) inflated ``slots_total`` with dead-node
    capacity and (b) reported long-dead inventory in ``nodes_without_live_state``
    as if it were live-but-silent, producing the misleading
    "N nodes heartbeating but scheduler-invisible" banner.
    """
    slots_used = 0
    slots_total = 0
    active_tasks = 0
    nodes_with_state = 0
    nodes_without_state = 0
    stale_state_nodes: list[str] = []

    # tz-aware "now": live_state_updated_at is written tz-aware (+00:00) by the
    # registry heartbeat, so subtracting it from a naive utcnow() raised
    # TypeError — caught below — which silently marked EVERY fresh online node
    # stale (zeroing slots and dropping active tasks). Compare aware-to-aware.
    now = datetime.now(UTC)
    _live_state_max_age_s = 120
    for row in nodes:
        # Offline nodes are inventory, not live mesh — skip them entirely.
        if row.get("status") != "online":
            continue

        live_raw = row.get("live_state")
        live: dict[str, Any] = {}
        if isinstance(live_raw, dict):
            live = live_raw
        elif isinstance(live_raw, str) and live_raw.strip():
            try:
                parsed = json.loads(live_raw)
                if isinstance(parsed, dict):
                    live = parsed
            except Exception:
                live = {}

        # Check staleness before aggregating — stale live_state must not
        # contribute phantom slot/task counts to the mesh totals.
        live_is_fresh = False
        updated = row.get("live_state_updated_at")
        if live and updated:
            try:
                parsed_ts = datetime.fromisoformat(str(updated))
                if parsed_ts.tzinfo is None:
                    # Legacy naive timestamps are assumed UTC (that's how they
                    # were written before the registry moved to tz-aware).
                    parsed_ts = parsed_ts.replace(tzinfo=UTC)
                age_s = (now - parsed_ts).total_seconds()
                live_is_fresh = age_s <= _live_state_max_age_s
            except Exception:
                live_is_fresh = False
        elif live and not updated:
            live_is_fresh = False  # live_state present but timestamp missing — treat as stale

        if live and live_is_fresh:
            nodes_with_state += 1
            try:
                slots_used += int(live.get("slots_used") or 0)
            except Exception:
                pass
            try:
                slots_total += int(live.get("slots_total") or row.get("max_concurrent") or 0)
            except Exception:
                pass
            tasks = live.get("active_tasks")
            if isinstance(tasks, list):
                active_tasks += len(tasks)
        else:
            nodes_without_state += 1
            try:
                slots_total += int(row.get("max_concurrent") or 0)
            except Exception:
                pass

        # Reached only for online nodes (offline skipped above): an online node
        # with missing/stale live_state is genuinely reporting-silent.
        if not updated or not live_is_fresh:
            stale_state_nodes.append(row.get("node_id", ""))

    return {
        "slots_used": slots_used,
        "slots_total": slots_total,
        "slots_available": max(slots_total - slots_used, 0),
        "active_tasks": active_tasks,
        "nodes_with_live_state": nodes_with_state,
        "nodes_without_live_state": nodes_without_state,
        "stale_live_state_nodes": [n for n in stale_state_nodes if n],
        "stale_busy_sessions": len(stale_busy or []),
    }


# ---------------------------------------------------------------------------
# Module-level singleton factory
# ---------------------------------------------------------------------------

_db_instance: MeshDB | None = None
_db_open_failed: bool = False
_db_lock = threading.Lock()


def db_open_failed() -> bool:
    """True when a database is configured but ``get_db`` could not open it. ``get_db``
    returns None both then and in file-only mode; a session save must tell them apart."""
    return _db_open_failed


def get_db() -> MeshDB | None:
    """Return the singleton MeshDB if shadow_write is enabled, else None.

    The first call initialises the DB.  Subsequent calls return the cached
    instance.  Returns None when mesh.shadow_write is False so callers can
    guard with a simple `if db:` check.
    """
    global _db_instance, _db_open_failed
    from src.control import controller_state

    if controller_state.active() is not None:
        # [A88] Controller state lives only in the controller's database; a
        # process with an installed controller-state client never opens one.
        return None
    if _db_instance is not None:
        return _db_instance
    with _db_lock:
        if _db_instance is not None:
            return _db_instance
        try:
            from config import config as _cfg

            if not _cfg.mesh.shadow_write:
                _db_open_failed = False
                return None
            project_root = Path(__file__).resolve().parent.parent.parent
            db_path = Path(_cfg.mesh.db_path)
            if not db_path.is_absolute():
                db_path = project_root / db_path
            _db_open_failed = True
            _db_instance = MeshDB(str(db_path))
            _db_open_failed = False
            logger.info("event=mesh_db_ready path=%s", db_path)
        except Exception as e:
            logger.warning("event=mesh_db_init_failed err=%s — shadow writes disabled", e)
            return None
    return _db_instance
