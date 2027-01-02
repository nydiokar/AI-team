"""Read-side view models (Cockpit Move C / Milestone M2).

One read shape for "what the operator sees about a session", consumed by
Telegram lists today and a Web UI dashboard later. Derived from ``Session``,
never persisted. The DTO carries the raw ``backend`` string only — rendering
(icons/labels) is each surface's concern, NOT this DTO's.

See docs/COCKPIT_REFACTOR_SPEC.md §4 (Move C) and docs/backend/CONTROL_CONTRACT.md §6.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from src.core.interfaces import Session, SessionStatus
from src.core.native_session_status import NativeSessionView
from src.core.session_projection import SessionListProjection
from src.core.session_reason import SessionReason


@dataclass(frozen=True)
class SessionTurnQueueState:
    """[A82 Stage 6] Managed turn-queue overlay of an ENROLLED session, read
    from the ledger (never from ``status``): waiting count, the active slot
    holder and the operator pause/hold. Queued work is NOT busy — only an
    ``active_status`` means a turn is in flight (or held for recovery)."""

    queued: int
    active_turn_id: str | None
    active_status: str | None
    paused: bool
    hold: str | None


@dataclass(frozen=True)
class SessionView:
    """Operator-facing read model for a session. Derived, never persisted.

    Maps 1:1 to existing Session fields plus the few *derived booleans* every
    surface re-computes today (``needs_input``, ``is_active``). Both Telegram
    lists and a future Web UI consume this instead of re-deriving status logic
    from Session ad hoc.
    """

    session_id: str
    backend: str  # raw name; surface decides how to display it
    repo_path: str
    status: str  # SessionStatus value
    machine_id: str
    backend_session_id: str  # native session ID the backend returned (resume key)
    last_backend_session_id: str  # backend_session_id, or the last known one after close
    model: str | None
    effort: str | None
    default_model: str | None  # the backend's default model (shown when model is None)
    last_task_id: str
    last_summary: str
    last_files_modified: list[str]
    needs_input: bool  # status == AWAITING_INPUT
    is_active: bool  # status not in {CLOSED, ERROR, PINNED_NODE_OFFLINE}
    origin_channel: str  # where the session came from (SessionOrigin.channel)
    origin_kind: str  # SessionOrigin.kind
    updated_at: str
    continued_from: str | None  # [Session-fork] session this one continues, or None
    keep_pinned: bool  # operator kept this session for later
    keep_note: str  # operator note explaining why it was kept
    # [A83] Derived, non-authoritative *secondary reason* refining the primary
    # `status` (spec docs/TBD/SESSION_WAIT_STATE_GRANULARITY.md). Computed on the
    # READ path, attached here as a sibling — the enum stays authoritative and
    # `needs_input`/`is_active` are unchanged. None ⇒ no reason derived (BUSY,
    # terminal, or db unavailable); serializes to null. Populate via
    # `with_reason` from the batched `derive_session_reasons`; the plain
    # `from_session` leaves it None so every existing caller is byte-identical.
    reason: SessionReason | None = None
    # [A82 Stage 6] Ledger-derived queue overlay; None ⇒ not enrolled (or no db).
    turn_queue: SessionTurnQueueState | None = None
    agent_name: str | None = None  # how records name this session (caller_identity)
    native_status: NativeSessionView | None = None
    # [#475] Set only when ``model`` is a stored name the catalog lacks: the model
    # that actually runs instead of it.
    model_replacement: str | None = None

    @classmethod
    def from_session(cls, s: Session | SessionListProjection) -> SessionView:
        origin = s.origin
        model_replacement: str | None = None
        try:
            # The default the DRIVER will actually run (config default → catalog
            # default), not a static catalog guess — so the UI's "(default)"
            # label matches what really executes. Mirrors resolve_model().
            from config.models import replacement_model, resolved_default_model

            resolved_default = resolved_default_model(s.backend)
            model_replacement = replacement_model(s.backend, s.model)
        except Exception:
            resolved_default = None
        return cls(
            session_id=s.session_id,
            backend=s.backend,
            repo_path=s.repo_path,
            status=s.status.value,
            machine_id=s.machine_id,
            backend_session_id=s.backend_session_id or "",
            # After close, the active id is cleared but the last-known native
            # session id survives in previous_backend_session_ids — expose it so
            # the Info panel still shows the Claude Code session id.
            last_backend_session_id=(
                s.backend_session_id
                or (s.previous_backend_session_ids[-1] if s.previous_backend_session_ids else "")
            ),
            model=s.model,
            effort=getattr(s, "effort", None),
            default_model=resolved_default,
            model_replacement=model_replacement,
            last_task_id=s.last_task_id,
            last_summary=s.last_result_summary or s.last_summary,
            last_files_modified=list(s.last_files_modified or []),
            needs_input=(s.status == SessionStatus.AWAITING_INPUT),
            # A18: PINNED_NODE_OFFLINE is a needs-attention terminal, parallel to
            # ERROR (a turn that did not complete) — inactive but still resumable
            # via the normal path. PAUSED_PINNED_NODE_OFFLINE is an in-flight hold,
            # so it stays active like BUSY.
            is_active=s.status
            not in (
                SessionStatus.CLOSED,
                SessionStatus.ERROR,
                SessionStatus.PINNED_NODE_OFFLINE,
            ),
            origin_channel=origin.channel if origin else "telegram",
            origin_kind=origin.kind if origin else "user",
            updated_at=s.updated_at,
            continued_from=getattr(s, "continued_from", None),
            keep_pinned=bool(getattr(s, "keep_pinned", False)),
            keep_note=getattr(s, "keep_note", "") or "",
        )

    def with_reason(self, reason: SessionReason | None) -> SessionView:
        """Return a copy carrying the derived secondary reason (A83).

        Frozen DTO ⇒ ``replace`` a fresh instance. Presentational only — no other
        field changes, so ``needs_input``/``is_active`` stay byte-identical."""
        from dataclasses import replace

        return replace(self, reason=reason)

    def with_turn_queue(self, state: dict[str, Any] | None) -> SessionView:
        """[A82 Stage 6] Copy carrying the managed queue overlay (presentational;
        ``status`` stays the persisted enum)."""
        from dataclasses import replace

        return replace(self, turn_queue=SessionTurnQueueState(**state) if state else None)

    def with_agent_name(self, name: str | None) -> SessionView:
        from dataclasses import replace

        return replace(self, agent_name=name)

    def with_native_status(self, status: NativeSessionView | None) -> SessionView:
        from dataclasses import replace

        return replace(
            self,
            native_status=status,
            needs_input=status.state == "needs_input" if status else self.needs_input,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = asdict(self)  # JSON-ready for a future Web UI / WebSocket
        if self.agent_name is None:
            del out["agent_name"]
        if self.turn_queue is None:
            # [A82 Stage 6 F5a] unenrolled ⇒ the legacy payload stays byte-identical.
            del out["turn_queue"]
        if self.native_status is None:
            del out["native_status"]
        else:
            out["native_status"] = self.native_status.model_dump(mode="json")
        return out
