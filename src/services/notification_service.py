"""
Notification dispatcher — single call site for all outbound notifications.

The orchestrator calls ``self.notifier.notify_*()`` instead of reaching into
``self.telegram_interface`` directly.  Each method:

1. emits a structured NDJSON event (observability / future Web UI stream)
2. forwards to Telegram if the TelegramInterface is configured

Adding a second delivery channel (e.g. WebSocket -> Web UI) means adding
one more handler call in the relevant ``notify_*`` method — **zero** changes
to the orchestrator or any other domain code.

Design rules (same as the rest of the codebase):
- best-effort by default; watched-job receipts opt into Telegram error propagation
- best-effort delivery per channel
- all formatting lives here or in ``result_text``, not in the orchestrator
"""

import asyncio
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

from src.services.result_text import (
    format_file_change_lines,
    session_reply_text,
    short_failure_reason,
    trim_reply_for_chat,
)

logger = logging.getLogger(__name__)


def _send_admin_telegram(token: str, chat_id: int, message: str) -> int:
    body = urlencode({"chat_id": chat_id, "text": message}).encode("utf-8")
    with urlopen(
        f"https://api.telegram.org/bot{token}/sendMessage", data=body, timeout=10
    ) as response:
        payload = json.loads(response.read(16385))
    result = (
        payload.get("result") if isinstance(payload, dict) and payload.get("ok") is True else None
    )
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if type(message_id) is not int or message_id <= 0:
        raise RuntimeError("telegram_acceptance_receipt_unavailable")
    return message_id


class NotificationService:
    """Central notification dispatcher owned by TaskOrchestrator.

    Accesses the orchestrator's ``telegram_interface`` dynamically so
    the interface can be swapped after construction (e.g. in tests).
    """

    # A65 P3 budget-alert push: at most one cost read-model check per this many
    # seconds per process, however many terminal outcomes arrive. A completion
    # that lands inside the window arms ONE trailing check at its end, so the
    # turn that crossed the budget is still checked.
    _COST_ALERT_CHECK_INTERVAL_SEC = 60.0
    # Each check waits this long first so the finishing turn's telemetry has been
    # projected into llm_model_requests (the task server flushes every ~1 s).
    _COST_ALERT_SETTLE_SEC = 5.0

    def __init__(self, orchestrator: Any):
        self._orchestrator = orchestrator
        # A65 P3 budget-alert push state — in-process only (no table, no
        # migration). A gateway restart forgets it, so an alert already pushed
        # today can repeat at most once per restart; accepted, documented.
        self._cost_alert_last_check = float("-inf")
        self._cost_alert_inflight = False
        self._cost_alert_rerun = False  # a completion arrived mid-check
        self._cost_alert_trailing_armed = False
        self._cost_alert_sent: set = set()  # {(utc_day, rule, scope)}

    @property
    def _telegram(self) -> Any | None:
        return getattr(self._orchestrator, "telegram_interface", None)

    # ------------------------------------------------------------------
    # Task outcome
    # ------------------------------------------------------------------

    async def notify_task_outcome(
        self,
        task_id: str,
        result: Any,
        *,
        session: Any | None = None,
        chat_id: int | None = None,
        prefix: str = "",
        reliable: bool = False,
    ) -> None:
        """Deliver a task completion or failure notification.

        Builds the user-facing text from ``result``, emits a structured
        event, then sends via Telegram if a chat target is available. Watched-job
        receipts opt into raising Telegram failures; other callers retain best
        effort. Push remains best-effort and may repeat on a notice retry.
        """
        from src.core.observability import emit_event

        success = bool(getattr(result, "success", False))
        text = self._build_outcome_text(result, success=success, prefix=prefix)

        session_id = getattr(session, "session_id", None) if session else None

        emit_event(
            "task_notification",
            task_id=task_id,
            session_id=session_id,
            status="success" if success else "failed",
        )

        # Web Push fan-out — a SECOND channel, independent of Telegram. It runs on
        # this unconditional path (NOT under the chat_id/telegram guard below) so
        # Web-only sessions, which have no chat_id, still get notified. Fire-and-
        # forget so a slow/absent push service never blocks task completion.
        self._maybe_push_outcome(task_id, session_id, result, session, success=success)
        # A65 P3: a budget crossed by this turn's spend reaches the operator on the
        # same channel. Detached + throttled; never awaited here.
        self._maybe_push_cost_alerts()

        tg = self._telegram
        if chat_id and tg:
            try:
                await tg.notify_completion(
                    task_id,
                    text,
                    success=success,
                    chat_id=chat_id,
                    **({"reliable": True} if reliable else {}),
                )
            except Exception as e:
                if reliable:
                    raise
                logger.warning("notify_task_outcome failed task=%s err=%s", task_id, e)

    # ------------------------------------------------------------------
    # Web Push (#21) — best-effort second channel
    # ------------------------------------------------------------------

    def _maybe_push_outcome(
        self,
        task_id: str,
        session_id: str | None,
        result: Any,
        session: Any | None,
        *,
        success: bool,
    ) -> None:
        """Schedule a best-effort Web Push for a terminal outcome.

        Never raises, never blocks: the actual fan-out runs as a detached task
        bounded by concurrency + per-send timeout inside PushService.
        """
        import asyncio

        try:
            from config import config as _cfg
            from src.control.db import get_db
            from src.services.push_service import PushService, build_task_payload

            db = get_db()
            svc = PushService(_cfg, db)
            ok, _reason = svc.available()
            if not ok:
                return

            repo_path = getattr(session, "repo_path", None) if session else None
            project = self._project_name(repo_path)
            emoji = "✅" if success else "❌"
            title = (
                f"{emoji} {project}" if project else ("Task complete" if success else "Task failed")
            )

            if success:
                snippet = session_reply_text(result)
            else:
                snippet = short_failure_reason(result) or "Task failed"
            snippet = " ".join(
                snippet.split()
            )  # chat-preview style: single line, no markdown/newlines

            machine_id = getattr(session, "machine_id", None) if session else None
            model = getattr(session, "model", None) if session else None
            node_model = "/".join(part for part in (machine_id, model) if part)
            body = f"[{node_model}] {snippet}" if node_model else snippet

            url = f"/sessions/{session_id}" if session_id else "/"
            payload = build_task_payload(
                title=title,
                body=body,
                task_id=task_id,
                session_id=session_id,
                url=url,
            )

            async def _run() -> None:
                try:
                    await svc.fanout(payload)
                except Exception as e:  # defensive: fanout already swallows
                    logger.debug("push fanout task=%s err=%s", task_id, e)

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(_run())
            except RuntimeError:
                # No running loop (e.g. sync test context) — skip; push is best-effort.
                logger.debug("no running loop for push fanout task=%s", task_id)
        except Exception as e:
            logger.debug("maybe_push_outcome failed task=%s err=%s", task_id, e)

    def _maybe_push_cost_alerts(self) -> None:
        """A65 P3: schedule a detached, best-effort budget-alert Web Push.

        No budget knob set, or push unavailable → nothing happens. A check
        already running, or one in the last ``_COST_ALERT_CHECK_INTERVAL_SEC``,
        means this call arms (at most) one trailing check for the end of the
        window instead of being dropped. A check waits
        ``_COST_ALERT_SETTLE_SEC``, runs ``check_cost_alerts`` (SQL) via
        ``asyncio.to_thread`` so it never blocks the event loop, and pushes
        each newly crossed alert once per (rule, scope, UTC day) through the
        same bounded ``PushService.fanout``. Read-only: no kill path.
        """
        import asyncio
        import time

        try:
            from src.services.cost_alerts import check_cost_alerts, read_budget_knobs

            if not any(v > 0 for v in read_budget_knobs().values()):
                return

            from config import config as _cfg
            from src.control.db import get_db
            from src.services.push_service import PushService

            db = get_db()
            svc = PushService(_cfg, db)
            ok, _reason = svc.available()
            if not ok:
                return
            loop = asyncio.get_running_loop()
            if self._cost_alert_inflight:
                self._cost_alert_rerun = True  # re-armed when the running check ends
                return
            now_mono = time.monotonic()
            wait = self._cost_alert_last_check + self._COST_ALERT_CHECK_INTERVAL_SEC - now_mono
            if wait > 0:
                self._arm_cost_alert_trailing(loop, wait)
                return
            self._cost_alert_last_check = now_mono
            self._cost_alert_inflight = True

            async def _run() -> None:
                try:
                    await asyncio.sleep(self._COST_ALERT_SETTLE_SEC)
                    now = _utc_now()
                    result = await asyncio.to_thread(check_cost_alerts, db, now=now)
                    day = now.date().isoformat()
                    # UTC-day rollover: yesterday's keys no longer dedupe.
                    self._cost_alert_sent = {k for k in self._cost_alert_sent if k[0] == day}
                    for alert in result.get("alerts") or []:
                        key = (day, alert.get("rule"), alert.get("scope"))
                        if key in self._cost_alert_sent:
                            continue
                        # Marked before fan-out: a failed or skipped send is not
                        # retried today (best-effort, never a spam loop).
                        self._cost_alert_sent.add(key)
                        await svc.fanout(self._cost_alert_payload(alert))
                except Exception as e:
                    logger.debug("cost alert push failed err=%s", e)
                finally:
                    self._cost_alert_inflight = False
                    if self._cost_alert_rerun:
                        self._cost_alert_rerun = False
                        self._arm_cost_alert_trailing(
                            loop,
                            self._cost_alert_last_check
                            + self._COST_ALERT_CHECK_INTERVAL_SEC
                            - time.monotonic(),
                        )

            loop.create_task(_run())
        except RuntimeError:
            # No running loop (e.g. sync test context) — skip; push is best-effort.
            logger.debug("no running loop for cost alert push")
        except Exception as e:
            logger.debug("maybe_push_cost_alerts failed err=%s", e)

    def _arm_cost_alert_trailing(self, loop: Any, delay: float) -> None:
        """Arm at most one deferred re-entry into ``_maybe_push_cost_alerts``."""
        if self._cost_alert_trailing_armed:
            return
        self._cost_alert_trailing_armed = True

        def _fire() -> None:
            self._cost_alert_trailing_armed = False
            self._maybe_push_cost_alerts()

        loop.call_later(max(delay, 0.0), _fire)

    @staticmethod
    def _cost_alert_payload(alert: dict) -> dict:
        from src.services.push_service import build_task_payload

        rule = alert.get("rule")
        scope = str(alert.get("scope") or "")
        if rule == "daily_budget":
            what = "Daily spend"
        elif rule == "session_burn":
            what = f"Session {scope[:12]}"
        elif rule == "case_total":
            what = f"Case {scope[:8]}"
        else:
            what = str(rule)
        body = (
            f"{what}: ${float(alert.get('value_usd') or 0):.2f} of "
            f"${float(alert.get('budget_usd') or 0):.2f} budget "
            f"({alert.get('pct')}%) · today (UTC)"
        )
        return build_task_payload(
            title="💸 Budget alert",
            body=body,
            task_id=None,
            session_id=None,
            url="/cost",
        )

    @staticmethod
    def _project_name(repo_path: str | None) -> str | None:
        """Last path segment, splitting on both ``/`` and ``\\`` — worker nodes may
        report Windows paths (e.g. ``C:\\Users\\...\\AI-team``) to this Linux
        gateway, where ``os.path.basename`` only recognizes ``/``."""
        if not repo_path:
            return None
        parts = [p for p in re.split(r"[/\\]", str(repo_path)) if p]
        return parts[-1] if parts else None

    # ------------------------------------------------------------------
    # Heartbeat (progress update for long-running work)
    # ------------------------------------------------------------------

    async def notify_heartbeat(
        self,
        task_id: str,
        *,
        session: Any | None = None,
        chat_id: int | None = None,
        elapsed_min: int = 0,
        remaining_min: int = 0,
    ) -> None:
        """Send a progress heartbeat for a long-running task."""
        tg = self._telegram
        if not chat_id or not tg:
            return

        from src.core.observability import emit_event

        session_ref = f"`{getattr(session, 'session_id', '')}`" if session else ""
        task_ref = f"`{task_id}`"
        limit_note = (
            f" ({remaining_min}m left before gateway timeout)"
            if remaining_min > 2
            else " (approaching timeout)"
        )
        msg = (
            f"\U000023f3 Still working\u2026 {elapsed_min}m elapsed{limit_note}\n"
            f"Session {session_ref} / task {task_ref}"
        )

        emit_event("heartbeat", task_id=task_id)

        try:
            await tg.app.bot.send_message(chat_id=chat_id, text=msg)
        except Exception as e:
            logger.debug("heartbeat send failed task=%s err=%s", task_id, e)

    # ------------------------------------------------------------------
    # Error notification
    # ------------------------------------------------------------------

    async def notify_error(
        self,
        message: str,
        *,
        task_id: str | None = None,
        chat_id: int | None = None,
    ) -> None:
        """Notify about a system-level error."""
        from src.core.observability import emit_event

        emit_event("error_notification", task_id=task_id)

        tg = self._telegram
        if chat_id and tg:
            try:
                await tg.notify_completion(
                    task_id or "unknown",
                    message,
                    success=False,
                    chat_id=chat_id,
                )
            except Exception as e:
                logger.warning("notify_error failed err=%s", e)

    async def notify_case_resume_proposal(
        self,
        *,
        case_id: str,
        mode: str,
        estimate_usd: float | None,
        estimate_known: bool,
        reset_at: str | None = None,
        objective: str = "",
        auto: bool = False,
        chat_id: int | None = None,
        session_id: str | None = None,
    ) -> None:
        """[quota-resume] Tell the operator their quota came back and a Case is
        waiting on a decision — on BOTH channels, because this is the one moment
        the harness genuinely needs a human and it usually arrives hours later,
        when nobody is looking at the dashboard.

        [A101] ``session_id`` deep-links the push/Telegram to the SESSION window
        (``/sessions/{id}``) where the resume decision now lives, instead of the
        Work/Case view it used to live in. Falls back to ``/work/{case}`` when the
        pause carries no session (e.g. the Manager session is gone). Same channels,
        same message — only the destination of the link moves.

        Channel split is deliberate:
          * **Web Push** — a real browser notification (works with the tab
            closed), deep-linking to where the decision lives.
          * **Telegram** — notification ONLY. It carries no approve/decline
            affordance on purpose: approving spends real money and the decision
            surface stays the authenticated Web UI, which is where the estimate,
            the mode choice and the Case evidence are.

        Best-effort on both: a notification failure must never block or alter the
        proposal that was already recorded.
        """
        from src.core.observability import emit_event

        emit_event("case_resume_notification", session_id=None)

        cost = (
            f"~${estimate_usd:.2f}"
            if estimate_known and isinstance(estimate_usd, (int, float))
            else "cost unknown"
        )
        short_case = case_id[:8]
        # AUTO mode still notifies — louder, if anything: money was spent without
        # being asked, so the operator learns about it at the moment it happens
        # rather than from a bill.
        title = (
            "▶ Quota restored — Case resumed automatically"
            if auto
            else "⏸ Quota restored — resume this Case?"
        )
        summary = " ".join((objective or "").split())[:120]
        body = f"[{short_case}] {mode} · {cost}" + (f" · {summary}" if summary else "")

        self._maybe_push_case_resume(
            case_id=case_id,
            title=title,
            body=body,
            session_id=session_id,
        )

        tg = self._telegram
        target = chat_id
        if target is None:
            try:
                from config import config as _cfg

                target = getattr(getattr(_cfg, "telegram", None), "notification_chat_id", None)
            except Exception:
                target = None
        if target and tg:
            head = (
                f"▶ *Quota restored* — Case `{short_case}` was resumed automatically."
                if auto
                else f"⏸ *Quota restored* — Case `{short_case}` is paused and waiting."
            )
            # [A101] Link to the session window (where the decision now lives)
            # when the pause carries one; else fall back to the Case view.
            link = f"/sessions/{session_id}" if session_id else f"/work/{case_id}"
            link_target = session_id if session_id else case_id
            tail = (
                "\n\nCASE_QUOTA_RESUME_AUTO is ON — no approval was asked. Open the "
                f"Web UI to watch it → {link}"
                if auto
                else f"\n\nApprove or decline in the Web UI → {link}"
            )
            text = (
                head
                + "\n"
                + (
                    f"Mode: `{mode}` · estimated {cost}"
                    if auto
                    else f"Recommended: `{mode}` · estimated {cost}"
                )
                + (f"\nReset: {reset_at}" if reset_at else "")
                + (f"\n{summary}" if summary else "")
                + tail
                + (f" ({link_target})" if link.endswith("/") else "")
            )
            try:
                await tg.notify_completion(
                    f"case-resume-{short_case}",
                    text,
                    success=True,
                    chat_id=target,
                )
            except Exception as e:
                logger.warning(
                    "notify_case_resume_proposal telegram failed case=%s err=%s", case_id, e
                )

    async def notify_inbox_dead_letter(
        self,
        *,
        message_id: str,
        recipient_session_id: str,
        about_task_id: str | None,
        case_id: str | None,
        reason: str,
        attempts: int,
    ) -> None:
        """[A104 I5] An agent-inbox message could not be delivered (attempts
        exhausted / recipient gone) and is now dead: the operator must learn it,
        once, on the same two channels as a resume proposal (Web Push deep-linked
        to the recipient session + Telegram notification). Best-effort."""
        from src.core.observability import emit_event

        emit_event("inbox_dead_letter", session_id=recipient_session_id)
        title = "⚠ Agent message not delivered"
        body = (
            f"[{(case_id or 'no case')[:8]}] completion of {about_task_id or message_id} "
            f"→ session {recipient_session_id[:12]}: {reason} after {attempts} attempt(s)"
        )
        self._maybe_push_case_resume(
            case_id=case_id or "",
            title=title,
            body=body,
            session_id=recipient_session_id,
        )
        tg = self._telegram
        try:
            from config import config as _cfg

            target = getattr(getattr(_cfg, "telegram", None), "notification_chat_id", None)
        except Exception:
            target = None
        if target and tg:
            try:
                await tg.notify_completion(
                    f"inbox-dead-{message_id[:24]}",
                    f"{title}\n{body}\n\nOpen the session → /sessions/{recipient_session_id}",
                    success=False,
                    chat_id=target,
                )
            except Exception as e:
                logger.warning(
                    "notify_inbox_dead_letter telegram failed msg=%s err=%s", message_id, e
                )

    def _maybe_push_case_resume(
        self,
        *,
        case_id: str,
        title: str,
        body: str,
        session_id: str | None = None,
    ) -> None:
        """Detached Web Push for a resume proposal. Mirrors ``_maybe_push_outcome``
        (same bounded fan-out, same never-raise contract); only the deep link and
        the payload identity differ — the Case, not a task.

        [A101] Deep-link to the SESSION window (``/sessions/{id}``) when the pause
        carries a session — that is where the resume decision now surfaces; else
        fall back to the Case view (``/work/{case}``)."""
        import asyncio

        try:
            from config import config as _cfg
            from src.control.db import get_db
            from src.services.push_service import PushService, build_task_payload

            svc = PushService(_cfg, get_db())
            ok, _reason = svc.available()
            if not ok:
                return
            payload = build_task_payload(
                title=title,
                body=body,
                task_id=None,
                session_id=session_id,
                url=(f"/sessions/{session_id}" if session_id else f"/work/{case_id}"),
            )

            async def _run() -> None:
                try:
                    await svc.fanout(payload)
                except Exception as e:
                    logger.debug("push fanout case_resume case=%s err=%s", case_id, e)

            try:
                asyncio.get_running_loop().create_task(_run())
            except RuntimeError:
                logger.debug("no running loop for case_resume push case=%s", case_id)
        except Exception as e:
            logger.debug("maybe_push_case_resume failed case=%s err=%s", case_id, e)

    def quota_acceptance_channel_ready(self) -> bool:
        from config import config

        return bool(config.telegram.bot_token and config.telegram.notification_chat_id)

    async def notify_quota_acceptance(self, verdict: str) -> int:
        from config import config

        chat_id = config.telegram.notification_chat_id
        tg = self._telegram
        if tg and tg.app:
            message = await tg.app.bot.send_message(
                chat_id=chat_id,
                text=verdict,
                read_timeout=10,
                write_timeout=10,
                connect_timeout=5,
                pool_timeout=5,
            )
            return message.message_id
        # The production gateway omits the optional polling package. Outbound
        # notification uses the same Bot API identity and admin chat.
        return await asyncio.to_thread(
            _send_admin_telegram, config.telegram.bot_token, chat_id, verdict
        )

    async def notify_owner(self, title: str, text: str, *, url: str = "/") -> bool:
        """One message to the owner by Telegram, and by app push when it is set up.
        True when at least one channel took it."""
        from config import config
        from src.control.db import get_db
        from src.services.push_service import PushService, build_task_payload

        async def telegram() -> bool:
            if not self.quota_acceptance_channel_ready():
                return False
            await self.notify_quota_acceptance(f"{title}\n\n{text}")
            return True

        async def app_push() -> bool:
            push = PushService(config, get_db())
            if not push.available()[0] or not await asyncio.to_thread(push._enabled_sub_count):
                return False
            payload = build_task_payload(
                title=title, body=text, task_id=None, session_id=None, url=url
            )
            return await push.fanout(payload) > 0

        # One channel failing must not stop or hide the other.
        results = await asyncio.gather(telegram(), app_push(), return_exceptions=True)
        for channel, result in zip(("telegram", "push"), results, strict=True):
            if isinstance(result, BaseException):
                # Telegram's URL holds the bot token, so the error text is not logged.
                logger.warning(
                    "event=notify_owner_failed channel=%s err=%s", channel, type(result).__name__
                )
        return True in results

    async def notify_restart(
        self,
        *,
        node_id: str,
        lost_sessions: int,
        old_incarnation: str = "",
        new_incarnation: str = "",
        chat_id: int | None = None,
    ) -> None:
        """[A98 O5] Tell the operator a worker/node restarted and how many sessions
        it touched — the signal that was MISSING in the 2026-10-07 incident (the
        operator never got a Telegram ping when Horse restarted). Best-effort on both
        channels: a notification failure never blocks the reconcile that already ran.
        """
        from src.core.observability import emit_event

        emit_event("node_restart_notification", session_id=None)

        title = f"🔄 Worker restarted — {node_id}"
        impact = (
            f"{lost_sessions} idle Claude session(s) lost their agent process. Nothing is "
            f"respawned now; each starts a new process on its next message or wake."
            if lost_sessions
            else "No idle Claude session lost its agent process."
        )
        body = f"[{node_id}] restarted. {impact}"
        self._maybe_push_restart(node_id=node_id, title=title, body=body)

        tg = self._telegram
        target = chat_id
        if target is None:
            try:
                from config import config as _cfg

                target = getattr(getattr(_cfg, "telegram", None), "notification_chat_id", None)
            except Exception:
                target = None
        if target and tg:
            text = (
                f"🔄 *Worker restarted* — `{node_id}`\n"
                f"{impact}\n"
                f"Incarnation `{(old_incarnation or '?')[:8]}` → `{(new_incarnation or '?')[:8]}`."
            )
            try:
                await tg.notify_completion(
                    f"node-restart-{node_id}",
                    text,
                    success=True,
                    chat_id=target,
                )
            except Exception as e:
                logger.warning("notify_restart telegram failed node=%s err=%s", node_id, e)

    def _maybe_push_restart(self, *, node_id: str, title: str, body: str) -> None:
        """Detached Web Push for a detected node restart. Mirrors
        ``_maybe_push_case_resume`` (same bounded fan-out, same never-raise)."""
        import asyncio

        try:
            from config import config as _cfg
            from src.control.db import get_db
            from src.services.push_service import PushService, build_task_payload

            svc = PushService(_cfg, get_db())
            ok, _reason = svc.available()
            if not ok:
                return
            payload = build_task_payload(
                title=title,
                body=body,
                task_id=None,
                session_id=None,
                url="/sessions",
            )

            async def _run() -> None:
                try:
                    await svc.fanout(payload)
                except Exception as e:
                    logger.debug("push fanout node_restart node=%s err=%s", node_id, e)

            try:
                asyncio.get_running_loop().create_task(_run())
            except RuntimeError:
                logger.debug("no running loop for node_restart push node=%s", node_id)
        except Exception as e:
            logger.debug("maybe_push_restart failed node=%s err=%s", node_id, e)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _build_outcome_text(result: Any, *, success: bool, prefix: str = "") -> str:
        """Produce user-facing text from a TaskResult-like object.

        Assembly order matters:
          1. Extract and trim the reply body (the only thing that gets long).
          2. Append the file-change summary — always in full; it's small and
             high-signal. Including it inside the trim would silently cut it when
             the reply is large.
          3. Prepend the prefix last so it is never consumed by the cap.
        """
        if success:
            reply = session_reply_text(result)

            # Trim the reply body only — read the cap from config so it's
            # tunable without a deploy (TG_REPLY_MAX_CHARS env var; 0 = off).
            try:
                from config import config as _cfg

                max_chars = getattr(_cfg.system, "telegram_reply_max_chars", 0)
            except Exception:
                max_chars = 0
            reply = trim_reply_for_chat(reply, max_chars)

            # File summary always appended after the trim so it is never eaten.
            files = getattr(result, "files_modified", None) or []
            if files:
                lines = format_file_change_lines(result, limit=20)
                reply = reply + "\n\n**Changed files:**\n" + "\n".join(lines)

            return (prefix + reply) if prefix else reply

        reason = short_failure_reason(result)
        return f"Task failed: {reason}" if reason else "Task failed"


def _utc_now() -> datetime:
    """Clock seam for the budget-alert dedupe day (patched in tests)."""
    return datetime.now(UTC)
