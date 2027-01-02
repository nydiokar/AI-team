"""Web Push (#21) delivery helper.

Best-effort browser push for sanitized task/session terminal outcomes. This is a
*second* notification channel alongside Telegram (see NotificationService) and
follows the same rules:

- never raise into the caller
- best-effort per subscription
- fan-out is bounded (concurrency + per-send timeout) and MUST NOT block task
  completion — callers fire it via ``asyncio.create_task`` (see
  ``NotificationService.notify_task_outcome``).

Privacy: payloads are end-to-end encrypted per RFC 8291 with the browser's
subscription keys before leaving this process — the push relay (e.g. FCM) only
ever sees ciphertext. The body carries a short, single-line preview of the
actual reply/failure reason (like a chat notification), plus task/session IDs
and a session URL — never raw prompts, file contents, or command lines.

Transport: RFC 8291 encryption + VAPID signing is delegated to ``pywebpush``,
imported lazily so a missing package (or missing VAPID config) simply means push
is disabled — the gateway keeps running and Telegram delivery is unaffected.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from typing import Any

logger = logging.getLogger(__name__)

# HTTP status codes from a push service that mean the subscription is permanently
# gone and should be disabled rather than retried.
_GONE_STATUS = {404, 410}
# Key of a subscription row holding the DB write its failed send calls for.
_ERROR_WRITE = "error_write"


class _MalformedSubscription(Exception):
    """A stored subscription row is missing required fields — permanent, disable it
    rather than retrying it on every outcome."""


def _valid_vapid_public_key(key: str) -> bool:
    """A browser applicationServerKey must be a P-256 uncompressed EC point:
    65 bytes starting with 0x04, i.e. 87 base64url chars. A 32-byte key (a common
    wrong-format mistake) is rejected here instead of failing in the browser."""
    import base64

    try:
        pad = "=" * ((4 - len(key) % 4) % 4)
        raw = base64.urlsafe_b64decode(key + pad)
    except Exception:
        return False
    return len(raw) == 65 and raw[0] == 0x04


def push_available(cfg: Any, db: Any) -> tuple[bool, str | None]:
    """Return (available, reason). Available iff VAPID configured (and the public
    key is a valid EC point), pywebpush importable, and a DB is present. ``reason``
    explains why not, for the UI/operator."""
    push_cfg = getattr(cfg, "push", None)
    if push_cfg is None or not getattr(push_cfg, "configured", False):
        return False, "vapid_not_configured"
    if not _valid_vapid_public_key(getattr(push_cfg, "vapid_public_key", "") or ""):
        # Wrong-format key (e.g. 32-byte instead of the 65-byte uncompressed
        # point) — the browser would reject it as "applicationServerKey is not
        # valid". Surface it here so the operator sees the real cause.
        return False, "vapid_public_key_malformed"
    if db is None:
        return False, "db_unavailable"
    try:
        import pywebpush  # noqa: F401
    except Exception:
        return False, "pywebpush_not_installed"
    return True, None


def build_task_payload(
    *,
    title: str,
    body: str,
    task_id: str | None,
    session_id: str | None,
    url: str | None,
) -> dict:
    """Assemble the sanitized push payload consumed by the service worker.

    Caller is responsible for ensuring ``title``/``body`` contain no sensitive
    content; this helper only bounds their length.
    """
    return {
        "title": (title or "AI-Team")[:120],
        "body": (body or "")[:240],
        "task_id": task_id,
        "session_id": session_id,
        "url": url or "/",
    }


class PushService:
    """Bounded, best-effort Web Push fan-out."""

    def __init__(self, cfg: Any, db: Any):
        self._cfg = cfg
        self._db = db

    def available(self) -> tuple[bool, str | None]:
        return push_available(self._cfg, self._db)

    def _enabled_sub_count(self) -> int:
        try:
            return len(self._db.list_push_subscriptions(enabled_only=True))
        except Exception:
            return 0

    async def fanout(self, payload: dict) -> int:
        """Send ``payload`` to every enabled subscription, bounded by concurrency
        and per-send timeout. Never raises. Expired subscriptions are disabled;
        transient errors are recorded but the subscription is kept.
        Returns how many were sent."""
        ok, reason = self.available()
        if not ok:
            # If subscribers exist but we're skipping for a config reason, the
            # operator is EXPECTING notifications and getting silence — make that
            # visible (WARNING), naming the missing env vars. Otherwise stay quiet.
            sub_count = await asyncio.to_thread(self._enabled_sub_count)
            if sub_count > 0:
                missing = ""
                try:
                    push_cfg = getattr(self._cfg, "push", None)
                    if push_cfg is not None and hasattr(push_cfg, "missing_config"):
                        missing = ",".join(push_cfg.missing_config())
                except Exception:
                    pass
                logger.warning(
                    "event=push_fanout_skipped reason=%s subscribers=%d missing_env=%s",
                    reason,
                    sub_count,
                    missing or "-",
                )
            else:
                logger.debug("event=push_fanout_skipped reason=%s subscribers=0", reason)
            return 0

        try:
            subs = await asyncio.to_thread(self._db.list_push_subscriptions, enabled_only=True)
        except sqlite3.Error as e:
            logger.warning("event=push_fanout_list_failed err=%s", e)
            return 0
        if not subs:
            logger.debug("event=push_fanout_no_subscribers")
            return 0
        logger.info("event=push_fanout_start subscribers=%d", len(subs))
        if not subs:
            return 0

        push_cfg = self._cfg.push
        sem = asyncio.Semaphore(max(1, int(getattr(push_cfg, "fanout_concurrency", 8))))
        data = json.dumps(payload)

        async def _one(sub: dict) -> bool:
            async with sem:
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(self._send_blocking, sub, data),
                        timeout=float(getattr(push_cfg, "send_timeout_sec", 5.0)),
                    )
                    return True
                except TimeoutError:
                    await asyncio.to_thread(
                        self._safe, self._db.mark_push_error, sub.get("endpoint"), "timeout"
                    )
                except Exception as e:
                    self._handle_send_error(sub, e)
                # The write the classification asked for, off the event loop.
                write = sub.pop(_ERROR_WRITE, None)
                if write is not None:
                    await asyncio.to_thread(self._safe, *write)
                return False

        # Isolate every send; a single failure must not sink the batch.
        sent = await asyncio.gather(*(_one(s) for s in subs), return_exceptions=True)
        return sum(result is True for result in sent)

    # ------------------------------------------------------------------

    def _send_blocking(self, sub: dict, data: str) -> None:
        """Blocking pywebpush send. Runs in a thread; raises on failure so the
        async wrapper can classify the error."""
        push_cfg = self._cfg.push
        # Validate the row BEFORE importing/calling the transport: a junk row
        # should be classified permanent, not hidden behind an ImportError.
        try:
            subscription_info = {
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh_key"], "auth": sub["auth_key"]},
            }
        except KeyError as e:
            raise _MalformedSubscription(str(e)) from e

        from pywebpush import webpush  # lazy

        # vapid_claims MUST be a fresh dict per call: pywebpush mutates it (injects
        # `aud` and an `exp` expiry). Reusing one dict across sends would carry an
        # expired `exp` into the 2nd send and raise VapidException. Never hoist this.
        vapid_claims = {"sub": push_cfg.vapid_subject}
        webpush(
            subscription_info=subscription_info,
            data=data,
            vapid_private_key=push_cfg.vapid_private_key,
            vapid_claims=vapid_claims,
            timeout=float(getattr(push_cfg, "send_timeout_sec", 5.0)),
        )

    def _handle_send_error(self, sub: dict, err: Exception) -> None:
        """Classify a failed send and leave its DB write in ``sub`` for the caller."""
        endpoint = sub.get("endpoint")
        # Malformed row = permanent; disable so it stops retrying every outcome.
        if isinstance(err, _MalformedSubscription):
            logger.warning("event=push_subscription_malformed endpoint=%s err=%s", endpoint, err)
            sub[_ERROR_WRITE] = (self._db.disable_push_subscription, endpoint)
            return
        status = _status_of(err)
        if status in _GONE_STATUS:
            logger.info("event=push_subscription_gone endpoint=%s status=%s", endpoint, status)
            sub[_ERROR_WRITE] = (self._db.disable_push_subscription, endpoint)
        else:
            reason = f"{type(err).__name__}:{status or ''}"
            sub[_ERROR_WRITE] = (self._db.mark_push_error, endpoint, reason)

    @staticmethod
    def _safe(fn, *args) -> None:
        try:
            fn(*args)
        except Exception as e:
            logger.debug("event=push_db_side_effect_failed err=%s", e)


def _status_of(err: Exception) -> int | None:
    """Best-effort extraction of an HTTP status from a pywebpush error."""
    resp = getattr(err, "response", None)
    code = getattr(resp, "status_code", None)
    if isinstance(code, int):
        return code
    return None
