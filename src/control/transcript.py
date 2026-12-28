"""Session transcript reader — the real conversation, full-text.

The conversation comes from ONE authoritative source: the session record's
``task_history`` (``state/sessions/<id>.json``). Each entry is one turn and holds
the COMPLETE, untruncated user message + the result summary + a real timestamp +
the task id. This is what the orchestrator records per turn and what the agent's
own memory is keyed to — so it reads top-to-bottom like a normal chat app.

We deliberately do NOT use:
  * ``results/task_*.json`` artifact ``task.title`` — that is a truncated display
    label (``f"Task: {description[:50]}..."``), an execution/debug record, never
    the conversation. Reading it clipped every historical message to ~50 chars.
  * ``state/summaries/<id>.md`` — a Telegram-era SINGLE-turn snapshot that could
    only describe the latest turn and corrupted earlier turns when overlaid.

The artifact is consulted ONLY as a degraded fallback for *old* turns whose
``task_history`` entry predates the rich schema (no ``user_message``) — purely so
ancient turns aren't blank. New turns never touch it.

SECURITY: ``session_id`` is an opaque hex slug — a ``..`` or path separator
resolves to None, never an arbitrary read (same as the SPA resolver).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from src.backends.codex_failures import LEGACY_TURN_FAILURE, MISSING_TURN_REASON
from src.control.turn_queue import staged_file_refs
from src.core.failure_markers import user_failure_message

logger = logging.getLogger(__name__)

_INDEX_NAME = "index.json"
_MAX_ENROLLED_SNAPSHOT_BYTES = 1_048_576


class TranscriptRecoveryUnavailable(Exception):
    """The retained session snapshot could not be safely served."""


def _shift_iso(ts: str, delta_seconds: float) -> str:
    """Return ``ts`` shifted by ``delta_seconds`` (ISO in, ISO out).

    Used to derive a turn's *start* time from its completion timestamp minus the
    measured execution time when a distinct start isn't stored. Best-effort: an
    unparseable timestamp is returned unchanged rather than raising."""
    if not ts or not delta_seconds:
        return ts
    try:
        return (datetime.fromisoformat(ts) + timedelta(seconds=delta_seconds)).isoformat()
    except Exception:
        return ts


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug("transcript_read_failed path=%s err=%s", path, e)
        return None


def _confined(base_dir: Path, name: str, suffix: str) -> Path | None:
    """Resolve ``base_dir/<name><suffix>`` confined to ``base_dir`` (no traversal).

    A session id is an opaque token (hex slug) — it must never contain a path
    separator or ``..``. Reject those outright, then verify the resolved path is
    still under ``base_dir`` (defense in depth, same as the SPA resolver)."""
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    base = base_dir.resolve()
    candidate = (base_dir / f"{name}{suffix}").resolve()
    if base in candidate.parents:
        return candidate
    return None


def _clean_result(text: str, success: bool, errors: list[str] | None = None) -> str:
    """Normalize a stored result string; be honest about empty/failed turns."""
    t = (text or "").strip()
    if t:
        return t
    if not success:
        if errors:
            return f"(no output — {errors[0]})"
        return "(task failed — no output)"
    return ""


# ── Artifact fallback (old turns only) ────────────────────────────────────────


def _extract_result_from_ndjson(raw_stdout: str) -> str:
    """Extract full assistant reply text from backend NDJSON raw_stdout.

    Handles two backend formats:

    claude-code: emits ``{"type":"result","result":"<full text>"}`` as the last line.

    codex: emits multiple ``{"type":"item.completed","item":{"type":"agent_message",
    "text":"..."}}`` lines — each is one paragraph/thought; join them to get the
    full reply. The ``turn.completed`` line has usage but no text.
    """
    result_text = ""
    codex_parts: list[str] = []

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        t = obj.get("type")
        # claude-code: single result line wins immediately
        if t == "result":
            r = obj.get("result") or ""
            if r:
                result_text = r
        # codex: accumulate agent_message items
        elif t == "item.completed":
            item = obj.get("item") or {}
            if item.get("type") == "agent_message":
                txt = item.get("text") or ""
                if txt:
                    codex_parts.append(txt)

    if result_text:
        return result_text
    if codex_parts:
        return "\n\n".join(codex_parts)
    return ""


def _result_text_from_artifact(art: dict[str, Any]) -> str:
    """Full untruncated result text from an artifact file.

    Priority:
    1. NDJSON raw_stdout result line — always the complete claude-code reply.
    2. extract_text_from_payload on parsed_output — works for some backends.
    3. Empty string (caller decides fallback).
    """
    # 1. raw_stdout result line (claude-code backend — most sessions)
    raw_stdout = art.get("raw_stdout") or ""
    if raw_stdout:
        text = _extract_result_from_ndjson(raw_stdout)
        if text:
            return _clean_result(text, bool(art.get("success")), art.get("errors") or [])

    # 2. parsed_output via extract_text_from_payload (other backends / old schema)
    try:
        from src.services.result_text import extract_text_from_payload
    except Exception:
        extract_text_from_payload = None  # type: ignore

    text = ""
    if extract_text_from_payload is not None:
        parsed = art.get("parsed_output")
        for src in (parsed, art.get("result")):
            if src:
                text = extract_text_from_payload(src) or ""
                if text:
                    break

    return _clean_result(text, bool(art.get("success")), art.get("errors") or [])


def _usage_from_artifact(art: dict[str, Any]) -> dict[str, Any] | None:
    """Token usage for the turn (codex turn.completed), from parsed_output or the
    raw NDJSON stdout. None when the backend didn't report usage."""
    parsed = art.get("parsed_output")
    if isinstance(parsed, dict) and parsed.get("type") == "turn.completed":
        usage = parsed.get("usage")
        if isinstance(usage, dict):
            return usage
    try:
        from src.services.result_text import extract_usage_from_ndjson

        return extract_usage_from_ndjson(art.get("raw_stdout") or "")
    except Exception:
        return None


def _instruction_from_artifact(art: dict[str, Any]) -> str:
    """Best-effort instruction text from an artifact (FALLBACK only).

    Prefers ``task.prompt`` (full, written for turns created after the fix); falls
    back to the truncated ``task.title`` so an ancient turn shows *something*
    rather than blank."""
    task = art.get("task") or {}
    prompt = task.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return prompt.strip()
    title = (task.get("title") or "").strip()
    if title.lower().startswith("task:"):
        title = title[5:].strip()
    return title


def _load_artifact_index(results_dir: Path, session_id: str) -> dict[str, dict[str, Any]]:
    """Map task_id → artifact dict for this session (used only as a fallback for
    old turns). Read lazily/once; tolerant of a missing results dir."""
    index: dict[str, dict[str, Any]] = {}
    if not results_dir.is_dir():
        return index
    for p in results_dir.glob("*.json"):
        if p.name == _INDEX_NAME or not p.is_file():
            continue
        art = _read_json(p)
        if art is None:
            continue
        art_sid = (art.get("session") or {}).get("session_id") or art.get("session_id")
        if art_sid != session_id:
            continue
        tid = art.get("task_id") or p.stem
        index[tid] = art
    return index


# ── Primary source: mesh.db task ledger ───────────────────────────────────────


# [A82 Stage 6] Managed (protocol-1-only) statuses whose prompt the model never
# saw: still waiting in the queue, or withdrawn while waiting.
_UNCONSUMED_TURN_STATUSES = frozenset({"queued", "withdrawn"})

_FAILED_TURN_STATUSES = frozenset({"failed", "failed_node_offline"})
_NO_RECORDED_REASON = "The turn failed without a recorded reason."
_GENERIC_REASONS = {"(failed)", "failed", "task failed", "worker reported failure"}
_NO_OUTPUT_PLACEHOLDERS = {"(failed)", "(task failed — no output)", LEGACY_TURN_FAILURE}


def _failed_turn(row: dict, reply: str) -> tuple[str, dict]:
    """Keep the compatibility result while distinguishing a real reply."""
    stored_output = row.get("has_stored_output")
    result_error, recorded_error = row.get("result_error"), row.get("error")
    reason = user_failure_message(result_error) or user_failure_message(recorded_error)
    if stored_output is None:
        has_reply = bool(reply) and reply not in (result_error, recorded_error, reason)
        has_reply = has_reply and reply not in _NO_OUTPUT_PLACEHOLDERS
    else:
        has_reply = bool(reply and stored_output)
    if row.get("error_class") == "cancelled" or reason == "cancelled":
        reason = "The backend interrupted the turn."
    elif row.get("status") == "failed_node_offline":
        reason = "The worker went offline before returning the turn result."
    elif row.get("backend") == "codex" and reason == LEGACY_TURN_FAILURE:
        reason = MISSING_TURN_REASON
        if stored_output is None and reply == "Claude failed":
            has_reply = False
    elif reason.startswith("backend error result (context_overflow)"):
        # The existing ingestion guard recognized a legacy false success.
        reason = "Session context full — use /compact or start a new session."
        has_reply = False
    elif row.get("backend") == "claude" and stored_output == 0:
        # Preserve the existing Claude summary for a known reply-less result.
        summary = user_failure_message(reply)
        if summary and summary.casefold() not in (_GENERIC_REASONS | _NO_OUTPUT_PLACEHOLDERS):
            reason = summary
    if not reason or reason.casefold() in _GENERIC_REASONS:
        reason = _NO_RECORDED_REASON
    return (reply if has_reply else reason), {"message": reason, "has_reply": has_reply}


def _turns_from_db(
    session_id: str,
    limit: int,
) -> list[dict[str, Any]] | Literal["enrolled_empty"] | None:
    """Project the session's task ledger into conversation turns.

    Returns a turn list when the DB can serve the conversation, or ``None`` to
    signal the caller to fall back to the file-stitching path (DB unavailable or
    no task rows for this session).

    A dispatched task is itself a durable conversation fact: its prompt must be
    visible before a worker returns a reply. Completed rows add the assistant
    side once ``reply_text`` is populated.
    """
    try:
        from src.control.db import get_db

        db = get_db()
        if db is None:
            return None
        with db.read_snapshot():
            rows = db.get_session_turns(session_id, limit=limit)
            notices = db.session_job_notices(session_id, limit=limit)
    except Exception as e:
        logger.debug("transcript_db_read_failed session_id=%s err=%s", session_id, e)
        return None

    if not rows and not notices:
        session = db.get_session(session_id)
        if session and session.get("turn_queue_enrolled"):
            return "enrolled_empty"
        return None
    # Rows created before prompt-at-enqueue was added can still be in flight. The
    # session snapshot holds the exact current prompt, keyed by last_task_id; use
    # it only for that row so an older blank legacy row cannot borrow a newer
    # instruction. This is a read-only compatibility bridge.
    missing_prompt_task_ids: set[str] = {
        str(row.get("task_id") or "") for row in rows if not (row.get("prompt") or "").strip()
    }
    if missing_prompt_task_ids:
        try:
            session_row = db.get_session(session_id)
            last_task_id = str((session_row or {}).get("last_task_id") or "")
            last_user_message = str((session_row or {}).get("last_user_message") or "").strip()
            if last_task_id in missing_prompt_task_ids and last_user_message:
                for row in rows:
                    if row.get("task_id") == last_task_id and not (row.get("prompt") or "").strip():
                        row["prompt"] = last_user_message
                        break
        except Exception as exc:
            logger.debug(
                "transcript_session_snapshot_read_failed session_id=%s err=%s", session_id, exc
            )

    turns: list[dict[str, Any]] = []
    for r in rows:
        status = str(r.get("status") or "")
        # [A82 Stage 6] A managed turn still WAITING in the session queue (or
        # withdrawn before it ever ran) was never consumed by the model: it
        # belongs to the queue card read model, never to the conversation.
        if status in _UNCONSUMED_TURN_STATUSES:
            continue
        success = status not in ("failed", "failed_node_offline", "cancelled")
        instruction = (r.get("prompt") or "").strip()
        result = (r.get("reply_text") or "").strip()
        # Back-compat: a row enriched only via the legacy `result` JSON.
        if not result and r.get("result"):
            try:
                payload = json.loads(r["result"])
                if isinstance(payload, dict) and isinstance(payload.get("output"), str):
                    result = payload["output"].strip()
            except (ValueError, TypeError, RecursionError):
                pass
        failure = None
        if status in _FAILED_TURN_STATUSES:
            result, failure = _failed_turn(r, result)
        if status == "cancelled":
            from src.backends.claude_driver import SALVAGE_ERROR_BANNER, _build_salvaged_reply

            # Older carriers produced a generic error banner for an operator
            # interrupt. Project canonical cancellation honestly without
            # rewriting historical diagnostic evidence or provider failures.
            if result.startswith(SALVAGE_ERROR_BANNER):
                progress = result[len(SALVAGE_ERROR_BANNER) :].removeprefix("\n\n---\n\n")
                result = _build_salvaged_reply("cancelled", progress)
            elif not result:
                result = "Stopped by you."
        result = _clean_result(result, success, None)
        if not instruction and not result:
            continue
        # A failed task with no captured prompt is a ghost dispatch (e.g. a
        # dispatch-timeout that never ran) — task_history never recorded it, so the
        # chat never showed it. Skip it here too rather than render a blank user
        # turn with just a failure string. A FAILED turn that DOES have a prompt is
        # a real turn (user asked, it failed) and is kept.
        if (
            not instruction
            and not success
            and not (failure and r.get("action") == "proactive_turn")
        ):
            continue

        files = []
        fc = r.get("files_modified_json")
        if fc:
            try:
                files = json.loads(fc) or []
            except Exception:
                files = []
        usage = None
        if r.get("usage_json"):
            try:
                usage = json.loads(r["usage_json"])
            except Exception:
                usage = None

        attachments = staged_file_refs(r.get("staged_files"))
        created = r.get("created_at") or ""
        completed = r.get("completed_at") or ""
        # A proactive turn is an autonomous message the agent produced after a
        # background job finished — no user prompt. Flag it so the UI can render
        # it as an assistant-only bubble rather than a turn with a blank user side.
        proactive = r.get("action") == "proactive_turn"
        turns.append(
            {
                "task_id": r.get("task_id") or "",
                "proactive": proactive,
                # Back-compat single timestamp (completion-preferred, used for sort).
                "timestamp": completed or created or "",
                # Distinct anchors so the UI can stamp the USER bubble with when the
                # turn started and the ASSISTANT bubble with when the reply landed.
                "started_at": created or completed or "",
                "completed_at": completed or created or "",
                "success": success,
                # [A82 Stage 6] ledger status, so the UI can tell an in-flight
                # exchange from a finished one and dedupe it against queue cards.
                "status": status,
                "instruction": "" if r.get("turn_kind") == "watched_job" else instruction,
                **({"attachments": attachments} if attachments else {}),
                "result": result,
                **({"failure": failure} if failure else {}),
                "file_count": len(files) if isinstance(files, (list, tuple)) else 0,
                "usage": usage,
            }
        )

    for notice in notices:
        ended = str(notice["status"]).replace("_", " ")
        text = f"Watched job {notice['label'] or notice['id']} {ended}."
        if notice.get("exit_code") is not None:
            text += f" Exit code: {notice['exit_code']}."
        if notice.get("consumed_at"):
            text += " Result consumed; no pending continuation."
        timestamp = notice.get("finished_at") or ""
        turns.append(
            {
                "task_id": notice["id"],
                "kind": "system_notice",
                "timestamp": timestamp,
                "started_at": timestamp,
                "completed_at": timestamp,
                "success": notice["status"] == "done",
                "instruction": "",
                "result": text,
                "status": notice["status"],
                "file_count": 0,
                "usage": None,
            }
        )

    # Conversation order = when each turn STARTED (the user sent it), never when it
    # completed. Sorting completion-preferred made a slow turn sent first appear
    # below a fast turn sent later, and — under the 3s poll — visibly reshuffle as
    # completions landed. task_id is a deterministic tiebreaker for equal/missing
    # timestamps so the order is stable across every fetch.
    turns.sort(key=lambda t: (t.get("started_at") or "", t.get("task_id") or ""))
    if limit and len(turns) > limit:
        turns = turns[-limit:]
    return turns


# ── Fallback source: session task_history (files) ─────────────────────────────


def _turn_from_history(
    entry: dict[str, Any],
    artifacts: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """One conversation turn from a session ``task_history`` entry.

    Full ``user_message`` and ``result_summary`` when present (the rich schema);
    otherwise fall back to the artifact for that ``task_id`` so old turns aren't
    blank."""
    task_id = entry.get("task_id") or ""
    success = bool(entry.get("success", True))
    instruction = (entry.get("user_message") or "").strip()
    result = (entry.get("result_summary") or "").strip()
    files = entry.get("files_modified") or []

    art = artifacts.get(task_id) if task_id else None
    if not instruction and art is not None:
        instruction = _instruction_from_artifact(art)
    result = _clean_result(result, success, None)
    if art is not None:
        # Always try the artifact — it has the full untruncated text. Only keep
        # the task_history summary if it's longer (i.e. artifact fallback failed).
        artifact_result = _result_text_from_artifact(art)
        if artifact_result and len(artifact_result) > len(result):
            result = artifact_result
    if not result:
        result = _clean_result("", success, None)

    # task_history records ONE timestamp — the completion time — plus the measured
    # execution_time. Derive the start (user-message time) as completion minus
    # duration so the two bubbles get honest, distinct anchors.
    completed_at = entry.get("timestamp") or ""
    try:
        exec_secs = float(entry.get("execution_time") or 0.0)
    except (TypeError, ValueError):
        exec_secs = 0.0
    started_at = _shift_iso(completed_at, -exec_secs) if exec_secs > 0 else completed_at

    return {
        "task_id": task_id,
        "timestamp": completed_at,
        "started_at": started_at,
        "completed_at": completed_at,
        "success": success,
        "instruction": instruction,
        "result": result,
        "proactive": bool(entry.get("proactive", False)),
        "file_count": len(files) if isinstance(files, (list, tuple)) else 0,
        "usage": _usage_from_artifact(art) if art is not None else None,
    }


def _recover_enrolled_transcript(
    session_path: Path,
    session_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    """Use bounded, positive completion evidence from this session's snapshot."""
    from src.control.db import get_db

    try:
        with session_path.open("rb") as snapshot:
            raw = snapshot.read(_MAX_ENROLLED_SNAPSHOT_BYTES + 1)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise TranscriptRecoveryUnavailable from exc
    if len(raw) > _MAX_ENROLLED_SNAPSHOT_BYTES:
        raise TranscriptRecoveryUnavailable
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise TranscriptRecoveryUnavailable from exc
    if not isinstance(record, dict) or not isinstance(record.get("task_history", []), list):
        raise TranscriptRecoveryUnavailable
    entries = [
        entry
        for entry in record.get("task_history", [])
        if isinstance(entry, dict)
        and all(
            isinstance(entry.get(key), str) and entry[key].strip()
            for key in ("task_id", "timestamp", "result_summary")
        )
        and isinstance(entry.get("user_message") or "", str)
    ]
    if not entries:
        return []
    try:
        db = get_db()
        if db is None:
            raise TranscriptRecoveryUnavailable
        blocked = db.unconsumed_transcript_task_ids(
            session_id, list(dict.fromkeys(e["task_id"] for e in entries))
        )
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        raise TranscriptRecoveryUnavailable from exc
    turns = [_turn_from_history(entry, {}) for entry in entries if entry["task_id"] not in blocked]
    turns.sort(key=lambda turn: (turn["started_at"], turn["task_id"]))
    return turns[-limit:] if limit else turns


def get_transcript(
    results_dir: Path,
    sessions_dir: Path,
    session_id: str,
    limit: int = 50,
) -> list[dict[str, Any]] | None:
    """Reconstruct a session's conversation, oldest→newest, full-text.

    Source of truth is ``sessions_dir/<id>.json`` → ``task_history``. ``results_dir``
    is used only to backfill text for old turns whose history entry predates the
    rich schema.

    Returns None on a path-traversal attempt (endpoint → 404). A session with no
    history yet returns ``[]``. Each turn:
    ``{task_id, timestamp, success, instruction, result, file_count, usage}``.
    """
    session_path = _confined(sessions_dir, session_id, ".json")
    if session_path is None:
        return None  # traversal attempt

    # Primary source: the task ledger in mesh.db. The conversation is a projection
    # of mesh_tasks — each task row carries the full prompt + untruncated reply_text
    # (written by orchestrator._mesh_complete_task / backfilled). No file I/O, no
    # NDJSON parsing. Falls through to the file-stitching path only when the DB has
    # no usable rows for this session (old sessions not yet backfilled, or DB off).
    db_turns = _turns_from_db(session_id, limit)
    if db_turns == "enrolled_empty":
        return _recover_enrolled_transcript(session_path, session_id, limit)
    if db_turns is not None:
        return db_turns

    if not session_path.is_file():
        return []

    record = _read_json(session_path)
    if record is None:
        return []

    history = record.get("task_history") or []
    if not isinstance(history, list) or not history:
        return []

    # Always load artifacts — they hold the full untruncated result text and are
    # needed both as a fallback for old turns (no user_message) and to override
    # any task_history result_summary that was written truncated (pre-fix turns).
    artifacts = _load_artifact_index(results_dir, session_id)

    turns: list[dict[str, Any]] = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        turn = _turn_from_history(entry, artifacts)
        # Skip a fully-empty turn (no instruction and no result) — it's noise.
        if not turn["instruction"] and not turn["result"]:
            continue
        turns.append(turn)

    # Oldest→newest (a conversation reads top-to-bottom). Stable on equal ts.
    # Conversation order = when each turn STARTED (the user sent it), never when it
    # completed. Sorting completion-preferred made a slow turn sent first appear
    # below a fast turn sent later, and — under the 3s poll — visibly reshuffle as
    # completions landed. task_id is a deterministic tiebreaker for equal/missing
    # timestamps so the order is stable across every fetch.
    turns.sort(key=lambda t: (t.get("started_at") or "", t.get("task_id") or ""))
    if limit and len(turns) > limit:
        turns = turns[-limit:]
    return turns
