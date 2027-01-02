"""Transport-neutral session lifecycle service (M1 Move B).

The inbound symmetry to the outbound NotificationService: Telegram and a future
Web UI both call these methods instead of owning create/bind logic. Lifecycle
only — task dispatch stays on orchestrator.submit_instruction(); outbound
notifications stay on NotificationService.

Read-side (``list_views``/``active_view``) return SessionView DTOs (Move C / M2)
so every surface consumes one read shape instead of re-deriving status logic.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from src.backends.registry import DEFAULT_BACKEND, is_valid_backend, retired_backend_reason
from src.control.turn_queue import BackingStoreError, OutcomeUnknownError
from src.core.access import AccessError, parse_access
from src.core.interfaces import APP_RUN_ORIGIN_KIND, Session, SessionOrigin, SessionStatus
from src.core.view_models import SessionView
from src.services.native_session_status import native_session_views
from src.services.session_store import SessionEditRefused, SessionListRead, SessionStore

logger = logging.getLogger(__name__)


def session_turn_queue_overlay(
    db: Any, session_ids: list[str], *, strict: bool = False
) -> dict[str, dict[str, Any]]:
    """[A82 Stage 6] Batched ledger overlay ``{session_id: queue state}`` for
    enrolled sessions. No read while nothing is enrolled; a failed read
    degrades to no overlay (presentational — never a write, never BUSY)."""
    if db is None or not session_ids:
        return {}
    try:
        if db.any_session_enrolled() is False:
            return {}
        return db.session_turn_queue_states(session_ids)
    except Exception as e:
        if strict:
            raise
        logger.debug("session_turn_queue_overlay_failed err=%s", e)
        return {}


@dataclass(frozen=True)
class CommandResult:
    """Accepted/rejected envelope for inbound session commands.

    Carries the structured outcome ONLY — no user-facing text. ``reason`` is a
    stable machine code (e.g. "unknown_backend", "session_not_found"); each
    transport maps it to its own wording. ``session`` is the affected Session so
    a transport can render confirmation without a second lookup.
    """

    ok: bool
    reason: str = ""  # "" on success; stable code on reject
    session: Session | None = None
    detail: str = ""  # optional human-facing context (e.g. why a
    # repo_path was rejected); transports may show it


#: The session store failed: neither answer says anything about the command itself.
STORE_FAILURES: frozenset[str] = frozenset({"session_store_unavailable", OutcomeUnknownError.code})


def _not_stored(err: BackingStoreError) -> CommandResult:
    """The command did not reach the session store. Nothing was changed, unless the
    reason is ``outcome_unknown``: then read the session before repeating it."""
    logger.warning("event=session_command_not_stored err=%s", err)
    unknown = isinstance(err, OutcomeUnknownError)
    reason = err.code if unknown else "session_store_unavailable"
    return CommandResult(False, reason=reason, detail=str(err)[:300])


def _refuse_app_run(session: Session) -> None:
    """A run's session keeps the model and effort its app's key allows."""
    if session.origin and session.origin.kind == APP_RUN_ORIGIN_KIND:
        raise SessionEditRefused("app_run_session", session)


class SessionService:
    """Transport-neutral session lifecycle. Owns *session lifecycle only*."""

    def __init__(
        self,
        session_store: SessionStore,
        repo_path_validator: Callable[[str], CommandResult | None] | None = None,
        remote_close_dispatcher: Callable[[Session], None] | None = None,
        managed_close: Callable[..., str | None] | None = None,
    ):
        # Reuse the orchestrator's store — never construct a second one.
        self.store = session_store
        # Injectable so tests can supply a permissive validator and the real path
        # policy (PathResolver against the configured allowed_root) isn't reached
        # implicitly. Defaults to the real local-repo validator (Feature #38).
        self._repo_path_validator = repo_path_validator or self._validate_local_repo_path
        # Injected by the orchestrator: given a remote (mesh) session, enqueue a
        # close_session task pinned to its owning node so the worker tears down
        # the live backend process. Absent ⇒ legacy no-op (remote close skipped).
        self._remote_close_dispatcher = remote_close_dispatcher
        # [A82 Stage 4b] Injected by the orchestrator: for a session ENROLLED in
        # the managed turn queue, durably close it + withdraw queued turns +
        # cancel the active turn through the fenced path + dispatch the carrier
        # teardown. Returns None for an unenrolled session (legacy path below,
        # unchanged); raises a typed TurnQueueError when it cannot decide.
        self._managed_close = managed_close

    def create_session(
        self,
        *,
        backend: str,
        repo_path: str,
        chat_id: int | None = None,
        owner_user_id: int | None = None,
        node_id: str = "__local__",
        model: str | None = None,
        origin: SessionOrigin | None = None,
        role_boot: str | None = None,
        continued_from: str | None = None,
        bind_chat: bool = True,
        session_id: str | None = None,
        access: str | None = None,
        access_read_root: str | None = None,
    ) -> CommandResult:
        """Faithful extraction of TelegramInterface._create_and_bind_session.

        Preserves node pinning (machine_id), model pinning, and the
        single-save semantics of the original. Adds origin tagging (defaults to
        telegram/user so existing behavior is unchanged).
        """
        backend = (backend or DEFAULT_BACKEND).strip().lower()
        # [A102] Check retired BEFORE validity: a retired backend is no longer in
        # _FACTORIES, so is_valid_backend returns False for it — the old order
        # returned "unknown_backend" instead of the operator-friendly "backend_retired".
        if retired_backend_reason(backend):
            # [A82 Stage 8a] A retired backend takes no new session.
            return CommandResult(
                False, reason="backend_retired", detail=retired_backend_reason(backend)
            )
        if not is_valid_backend(backend):
            return CommandResult(False, reason="unknown_backend")
        from config.models import unknown_model_detail

        refused: str | None = unknown_model_detail(backend, model)
        if refused:
            return CommandResult(False, reason="unknown_model", detail=refused)
        # Fail early on a bad working directory (Move #38). For LOCAL sessions the
        # gateway host can stat the path, so validate it up front — a nonexistent /
        # not-a-dir / outside-allowed-root repo is rejected at create time instead
        # of silently surfacing only when the first instruction tries to cd into it.
        # Remote (mesh) sessions are skipped: their path lives on the owning node and
        # cannot be stat'd here. Telegram already passes a pre-resolved path, which
        # simply re-validates as ok — so this is transparent to the existing wizard.
        is_local = (not node_id) or node_id == "__local__"
        if is_local:
            invalid = self._repo_path_validator(repo_path)
            if invalid is not None:
                return invalid
        # A11: pass the pin into create() so the very first written row already
        # names the target node — no transient window where it says the local host.
        pin = node_id if (node_id and node_id != "__local__") else None
        # [#475] A level that cannot be read is refused, never dropped.
        try:
            policy = parse_access(access, access_read_root)
            if continued_from:
                source = self.store.get(continued_from, strict=True)
                if (
                    source is not None
                    and source.access is not None
                    and parse_access(source.access, source.access_read_root) != policy
                ):
                    # The continuation carries the source's untrusted context.
                    return CommandResult(False, reason="access_widening")
        except AccessError as e:
            return CommandResult(False, reason="invalid_access", detail=str(e))
        except BackingStoreError as e:
            return _not_stored(e)
        if policy is not None and role_boot:
            return CommandResult(
                False, reason="invalid_access", detail="a restricted session gets no role"
            )
        # One insert carries everything fixed at creation. role_boot (the explicit opt-in
        # role-boot signal, distinct from case_role) and continued_from (session→session
        # lineage of a fork) are never updated later.
        try:
            s = self.store.create(
                backend=backend,
                repo_path=repo_path,
                telegram_chat_id=chat_id,
                owner_user_id=owner_user_id,
                machine_id=pin,
                session_id=session_id,
                origin=origin or SessionOrigin(),
                model=model,
                role_boot=role_boot,
                continued_from=continued_from,
                access=access,
                access_read_root=access_read_root,
            )
        except BackingStoreError as e:
            return _not_stored(e)
        if bind_chat and chat_id is not None:
            self.store.bind(chat_id, s.session_id)
        return CommandResult(True, session=s)

    def _validate_local_repo_path(self, repo_path: str) -> CommandResult | None:
        """Reject a bad LOCAL repo_path up front. Returns a rejecting CommandResult
        (reason="invalid_repo_path", detail=<why>) or None when the path is fine.

        Uses the same PathResolver the Telegram wizard uses, so the rules (must
        exist, be a directory, live inside the allowed root) are identical across
        surfaces. If a resolver cannot be constructed (no workspace configured), we
        do NOT block — validation is best-effort and must not regress create().
        """
        try:
            from src.services.path_resolver import PathResolver

            resolver = PathResolver.from_config()
        except Exception as e:
            logger.warning("event=repo_path_validation_skipped err=%s", e)
            return None
        resolution = resolver.resolve_session_path(repo_path)
        if resolution.ok:
            return None
        return CommandResult(
            False,
            reason="invalid_repo_path",
            detail=resolution.error or "Invalid working directory.",
        )

    def bind_active(self, chat_id: int, session_id: str) -> CommandResult:
        try:
            s = self.store.get(session_id, strict=True)
        except BackingStoreError as e:
            return _not_stored(e)
        if not s:
            return CommandResult(False, reason="session_not_found")
        self.store.bind(chat_id, session_id)
        return CommandResult(True, session=s)

    def close_session(
        self,
        session_id: str,
        *,
        backends: dict[str, Any] | None = None,
        host: str | None = None,
        idle_worker_before: str | None = None,
    ) -> CommandResult:
        """Close durable session state and dispatch teardown to its carrier.
        ``idle_worker_before`` refuses, with nothing done, a managed session that
        is no longer a worker idle since then.

        The gateway never owns a native session process. Managed closure fences
        the active turn before dispatch; historical pinned sessions use the same
        remote control dispatcher. Native history remains available for audit.
        """
        try:
            s = self.store.get(session_id, strict=True)
        except BackingStoreError as e:
            return _not_stored(e)
        if not s:
            return CommandResult(False, reason="session_not_found")
        managed_carrier: str | None = None
        if self._managed_close is not None:
            try:
                managed_carrier = (
                    self._managed_close(s)
                    if idle_worker_before is None
                    else self._managed_close(s, idle_worker_before=idle_worker_before)
                )
            except Exception as e:  # typed TurnQueueError: fail closed, nothing half-done
                logger.warning(
                    "event=session_managed_close_failed session_id=%s err=%s",
                    s.session_id,
                    e,
                )
                return CommandResult(
                    False, reason="turn_queue_unavailable", session=s, detail=str(e)[:300]
                )
        # Enrolled (managed_carrier is not None): the managed close already
        # cancelled the active turn and dispatched the teardown to the carrier
        # that owns the process — skip the gateway-side backend close.
        if managed_carrier is None and s.backend_session_id and s.machine_id:
            if self._remote_close_dispatcher is not None:
                try:
                    self._remote_close_dispatcher(s)
                except Exception as e:
                    logger.warning(
                        "event=session_remote_close_dispatch_failed session_id=%s backend=%s node=%s err=%s",
                        s.session_id,
                        s.backend,
                        s.machine_id,
                        e,
                    )
                    return CommandResult(
                        False, reason="turn_queue_unavailable", session=s, detail=str(e)[:300]
                    )

        def close(current: Session) -> None:
            if current.backend_session_id:
                # Preserve the native (Claude Code) session id for the Info panel /
                # audit before clearing the *active* field. Clearing stays (so no
                # resume path picks up a closed backend session), but the value is
                # no longer lost from the UI — SessionView.last_backend_session_id
                # falls back to this history list.
                if current.backend_session_id not in current.previous_backend_session_ids:
                    current.previous_backend_session_ids.append(current.backend_session_id)
                current.backend_session_id = ""
            current.status = SessionStatus.CLOSED

        return self._command(session_id, close)

    def _command(
        self, session_id: str, edit: Callable[[Session], None], *, touch: bool = True
    ) -> CommandResult:
        """Run one operator command on the stored session and report what happened."""
        try:
            s = self.store.mutate(session_id, edit, touch=touch)
        except SessionEditRefused as e:
            return CommandResult(False, reason=e.reason, session=e.session)
        except BackingStoreError as e:
            return _not_stored(e)
        if s is None:
            return CommandResult(False, reason="session_not_found")
        return CommandResult(True, session=s)

    def mark_busy(self, session_id: str, *, last_user_message: str | None = None) -> CommandResult:
        """Set a session BUSY (and optionally record the user's message) before a
        send. The status write lives on the service, not the interface."""

        def edit(s: Session) -> None:
            if s.status == SessionStatus.CLOSED:
                raise SessionEditRefused("session_closed", s)
            if last_user_message is not None:
                s.last_user_message = last_user_message
            s.status = SessionStatus.BUSY

        return self._command(session_id, edit)

    def mark_cancelled(self, session_id: str) -> CommandResult:
        """Set a session CANCELLED after its task cancel was requested.

        The transport calls ``orchestrator.cancel_task`` (dispatch concern) and
        then this, so the status write lives on the service, not the interface.
        """

        def edit(s: Session) -> None:
            if s.status == SessionStatus.CLOSED:
                raise SessionEditRefused("session_closed", s)
            s.status = SessionStatus.CANCELLED

        return self._command(session_id, edit)

    def mark_idle(self, session_id: str) -> CommandResult:
        """Return a session to IDLE — the inverse of ``mark_busy``.

        Used when a send was optimistically marked BUSY but never actually
        dispatched (e.g. the task-harness Level-3 admission gate refuses the task
        at the queue choke point *after* ``mark_busy`` already ran). Without this
        the session would be stranded BUSY with no in-flight task. Idempotent: a
        session that is already IDLE stays IDLE. Does not touch CLOSED/CANCELLED
        sessions — only an active BUSY/IDLE session is reset.
        """

        def edit(s: Session) -> None:
            if s.status in (SessionStatus.CLOSED, SessionStatus.CANCELLED):
                raise SessionEditRefused("not_active", s)
            s.status = SessionStatus.IDLE

        return self._command(session_id, edit)

    def restore_session(self, session_id: str) -> CommandResult:
        """Reopen a CLOSED session (→ IDLE). Caller binds it to a chat if needed."""

        def edit(s: Session) -> None:
            if s.status != SessionStatus.CLOSED:
                raise SessionEditRefused("not_closed", s)
            s.status = SessionStatus.IDLE

        return self._command(session_id, edit)

    def set_model(self, session_id: str, model: str | None) -> CommandResult:
        """Pin (or clear) a session's model — extraction of the Telegram /model set path.

        Resolves ``model`` via ``config.models.validate(backend, model)``. For
        Claude rejects unresolved names (``unknown_model``); Codex and OpenCode
        pass the value through. A falsy ``model`` clears to default
        (None). Applies on the next turn. Picker UI / labels stay in the transport.
        """
        from config.models import is_advisory, unknown_model_detail, validate

        resolved: str | None = None
        if model:
            # Validation can run a CLI to read the catalog, so it stays outside the write.
            # A session's backend never changes.
            try:
                s = self.store.get(session_id, strict=True)
            except BackingStoreError as e:
                return _not_stored(e)
            if not s:
                return CommandResult(False, reason="session_not_found")
            resolved = validate(s.backend, model)
            if resolved is None and not is_advisory(s.backend):
                return CommandResult(
                    False,
                    reason="unknown_model",
                    session=s,
                    detail=unknown_model_detail(s.backend, model) or "",
                )

        def edit(s: Session) -> None:
            _refuse_app_run(s)
            s.model = resolved

        return self._command(session_id, edit)

    def set_effort(self, session_id: str, effort: str | None) -> CommandResult:
        """Pin or clear the backend thinking/reasoning effort for a session."""
        from config.models import validate_effort

        def edit(s: Session) -> None:
            _refuse_app_run(s)
            resolved = validate_effort(s.backend, effort)
            if effort and resolved is None:
                raise SessionEditRefused("unknown_effort", s)
            s.effort = resolved

        return self._command(session_id, edit)

    def set_keep(self, session_id: str, *, keep_pinned: bool, keep_note: str = "") -> CommandResult:
        """Set the operator keep marker and note for a session.

        This is intentionally separate from mesh affinity pinning (`machine_id`).
        It is a UI/operator retrieval marker only, and remains valid after close.
        """

        def edit(s: Session) -> None:
            s.keep_pinned = bool(keep_pinned)
            s.keep_note = (keep_note or "").strip() if s.keep_pinned else ""

        return self._command(session_id, edit, touch=False)

    # --- queries (read) — one read shape for every surface (Move C / M2) ---

    def list_views(
        self,
        limit: int = 200,
        *,
        keep_pinned: bool | None = None,
        db: Any = None,
        read_result: SessionListRead | None = None,
    ) -> list[SessionView]:
        """Sessions as operator-facing read models (DB-first, newest first).

        Bounded by ``limit`` so a polling surface doesn't scan the whole table on
        every request. Sessions come back ordered by ``updated_at`` desc from the
        store, so the bound keeps the most recently active ones.

        [A83] When ``db`` is supplied, attach the derived, non-authoritative
        *secondary reason* to each view in ONE batched pass
        (``derive_session_reasons`` — five data SELECTs per 500-ID chunk;
        no per-Case status/pause reads). ``db`` omitted ⇒ reasons stay None
        and the views are byte-identical to before (Telegram et al. unchanged).
        """
        sessions = (
            read_result.sessions
            if read_result is not None
            else self.store.list_summaries(limit=limit, keep_pinned=keep_pinned)
        )
        if db is None:
            return [SessionView.from_session(s) for s in sessions]
        from src.control.caller_identity import agent_names
        from src.core.session_reason import derive_session_reasons

        reasons = derive_session_reasons(db, sessions)
        queues = session_turn_queue_overlay(
            db, [s.session_id for s in sessions], strict=read_result is not None
        )
        native = native_session_views(db, sessions)
        names = agent_names(db._conn(), [s.session_id for s in sessions])
        return [
            SessionView.from_session(s)
            .with_native_status(native.get(s.session_id))
            .with_reason(reasons.get(s.session_id))
            .with_turn_queue(queues.get(s.session_id))
            .with_agent_name(names.get(s.session_id))
            for s in sessions
        ]

    def active_view(self, chat_id: int) -> SessionView | None:
        """The session currently bound to ``chat_id``, or None.

        Delegates to ``store.get_active`` so the existing stale-binding cleanup
        (a CLOSED session unbinds and reads as None) is preserved.
        """
        s = self.store.get_active(chat_id)
        return SessionView.from_session(s) if s else None
