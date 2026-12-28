"""Gateway-owned session metadata queue over the controller database."""

import asyncio
import hashlib
import html
import json
import logging
import os
import random
import re
import sqlite3
import time
import unicodedata
from datetime import UTC, datetime

from pydantic import BaseModel

from src.control.db import MeshDB
from src.control.turn_queue import BackingStoreError
from src.core.observability import emit_event
from src.services.session_metadata_provider import (
    CORRECTIVE_PROMPT_SHA256,
    GENERATION_POLICY,
    MAX_SOURCE_BYTES,
    ORDINARY_CORRECTIVE_SHA256,
    ORDINARY_PROMPT_SHA256,
    PROMPT_SHA256,
    TARGETED_PROMPT_SHA256,
    LlamaMetadataProvider,
    Metadata,
    MetadataFailure,
    prompt_hash,
    redact_source,
    valid_display_text,
)

logger = logging.getLogger(__name__)
SOURCE_POLICY = "origin-v3"
LEASE_SECONDS = 360
MAX_PROVIDER_BACKOFF = 120
CONFIGURATION_RECHECK = 300
PREVIEW_CHARS = 4096
_INLINE_START = '<prior_context source="marked messages">\n'
_INLINE_BOUNDARY = "(Reference only. Your actual instruction follows.)\n</prior_context>\n\n<current_instruction>\n"
_INLINE_END = "\n</current_instruction>"
DISCOVERY_BATCH = 32


# Before prompt-at-admission, protocol-zero rows retained the original
# instruction in the canonical task payload.
_TASK_PROMPT = """
    COALESCE(NULLIF(t.prompt, ''), CASE
        WHEN t.queue_protocol = 0 AND json_valid(t.payload) THEN
            CASE WHEN json_type(t.payload, '$.prompt') = 'text'
                THEN NULLIF(json_extract(t.payload, '$.prompt'), '')
            END
    END)
"""

# Managed manager boots and worker dispatches are admitted as system
# instructions in the controller-owned automation scope.
_INTENT = f"""
    ({_TASK_PROMPT}) IS NOT NULL AND (
        (t.queue_protocol = 1 AND t.turn_kind = 'instruction' AND (
            t.turn_source IN ('human', 'operator', 'agent')
            OR t.action = 'create_session' OR t.idempotency_scope LIKE 'automation:%'
        ))
        OR (t.queue_protocol = 0 AND t.action IN ('create_session', 'resume_session'))
    )
"""


class MetadataRuntime(BaseModel):
    provider: str = "starting"
    model: str | None = None
    concurrency: int = 1
    backfill_enabled: bool = False
    requests: int = 0
    corrected: int = 0
    timeouts: int = 0
    last_latency_seconds: float | None = None
    max_latency_seconds: float = 0


class Source(BaseModel):
    ref: str
    revision: int
    text: str
    manager: bool = False


def _legacy_source_text(
    conn: sqlite3.Connection, session_id: str, task_id: str, label: str, prompt: str
) -> str:
    # Old transcript imports could copy task.title into a prompt. The writer
    # formatted that title as "Task: {description[:50]}..." even for short input.
    if not label.startswith("Task: ") or not label.endswith("...") or len(label) > 59:
        return prompt
    prefix = label[6:-3]
    if prompt not in (label, label[6:]):
        return prompt
    if len(prefix) < 50 and prefix.strip():
        return prefix
    original = conn.execute(
        """
        WITH history AS MATERIALIZED (
            SELECT h.value AS entry
            FROM sessions s JOIN json_each(CASE WHEN json_valid(s.task_history) THEN s.task_history ELSE '[]' END) h
            WHERE s.session_id = ? AND h.type = 'object'
        )
        SELECT json_extract(entry, '$.user_message')
        FROM history
        WHERE json_extract(entry, '$.task_id') = ?
          AND json_type(entry, '$.user_message') = 'text'
          AND length(CAST(json_extract(entry, '$.user_message') AS BLOB)) <= ?
        LIMIT 1
        """,
        (session_id, task_id, MAX_SOURCE_BYTES),
    ).fetchone()
    if original and original[0].startswith(prefix):
        return original[0]
    raise MetadataFailure("source_incomplete")


def _unwrap_inline_carry(prompt: str) -> str:
    if not prompt.startswith(_INLINE_START):
        return prompt
    _, separator, current = prompt.partition(_INLINE_BOUNDARY)
    if not separator or not current.endswith(_INLINE_END):
        return prompt
    return current.removesuffix(_INLINE_END)


def _source(conn: sqlite3.Connection, session_id: str) -> Source:
    row = conn.execute(
        f"""
        WITH source AS MATERIALIZED (
            SELECT id, revision, ({_TASK_PROMPT}) AS original,
                CASE WHEN t.queue_protocol = 0 AND json_valid(t.payload)
                     THEN json_extract(t.payload, '$.metadata.title') END AS legacy_title,
                CASE WHEN json_valid(t.payload)
                     THEN json_type(t.payload, '$.metadata.continue_inline') = 'text' END AS inline_carry
            FROM mesh_tasks t WHERE t.session_id = ? AND ({_INTENT})
            ORDER BY created_at, id LIMIT 1
        )
        SELECT id, revision, legacy_title, inline_carry, length(CAST(original AS BLOB)) AS bytes,
               CASE WHEN length(CAST(original AS BLOB)) <= ? THEN original END AS prompt
        FROM source
        """,
        (session_id, MAX_SOURCE_BYTES),
    ).fetchone()
    if row is None:
        raise MetadataFailure("missing_source")
    if row["bytes"] > MAX_SOURCE_BYTES:
        raise MetadataFailure("capacity")
    prompt = row["prompt"]
    if isinstance(row["legacy_title"], str):
        prompt = _legacy_source_text(conn, session_id, row["id"], row["legacy_title"], prompt)
    if row["inline_carry"]:
        prompt = _unwrap_inline_carry(prompt)
    if not prompt.strip():
        raise MetadataFailure("missing_source")
    first, _, rest = prompt.partition("\n")
    if first == "You are being invoked as the Manager for a new objective.":
        case_line, _, objective_part = rest.partition("\n")
        if not case_line.startswith("Case: "):
            raise MetadataFailure("ambiguous_source")
        case_id = case_line.removeprefix("Case: ")
        case = conn.execute(
            """
            SELECT f.objective_lock FROM flow_runs f JOIN flow_links l USING(flow_run_id)
            WHERE f.flow_run_id = ? AND l.entity_type = 'session'
              AND l.entity_id = ? AND l.role = 'manager'
              AND length(CAST(f.objective_lock AS BLOB)) <= ?
            """,
            (case_id, session_id, MAX_SOURCE_BYTES),
        ).fetchone()
        if case is None or not case[0] or not objective_part.startswith(f"Objective: {case[0]}\n"):
            raise MetadataFailure("ambiguous_source")
        return Source(ref=row["id"], revision=row["revision"], text=case[0], manager=True)
    return Source(ref=row["id"], revision=row["revision"], text=prompt)


def live_discovery_needed(db: MeshDB) -> bool:
    return (
        db._conn()
        .execute(
            f"""
        SELECT 1 FROM sessions s LEFT JOIN session_metadata m USING(session_id)
        WHERE s.created_at >= (SELECT applied_at FROM schema_version WHERE version = 55)
          AND (m.session_id IS NULL OR (m.state = 'awaiting_source' AND EXISTS (
              SELECT 1 FROM mesh_tasks t WHERE t.session_id = s.session_id
              AND ({_INTENT})
          )))
        LIMIT 1
        """
        )
        .fetchone()
        is not None
    )


def backfill_can_run(db: MeshDB) -> bool:
    return bool(
        db._conn()
        .execute(
            """
        SELECT enabled AND NOT EXISTS (
            SELECT 1 FROM mesh_tasks
            WHERE status = 'queued' AND (not_before IS NULL OR not_before <= ?)
            LIMIT 1 OFFSET 7
        ) FROM session_metadata_backfill WHERE id = 1
        """,
            (datetime.now(UTC).isoformat(),),
        )
        .fetchone()[0]
    )


def discover(db: MeshDB, *, historical: bool) -> int:
    with db._managed_write("session_metadata_discover") as conn:
        rows = conn.execute(
            f"""
            INSERT INTO session_metadata(session_id, session_created, parent_id, historical, queued_at, state)
            SELECT s.session_id, s.created_at, s.continued_from, ?, ?,
                CASE WHEN ? OR EXISTS (
                    SELECT 1 FROM mesh_tasks t WHERE t.session_id = s.session_id
                    AND ({_INTENT})
                ) THEN 'pending' ELSE 'awaiting_source' END
            FROM sessions s LEFT JOIN session_metadata m USING(session_id)
            WHERE (s.created_at < (SELECT applied_at FROM schema_version WHERE version = 55)) = ?
              AND (m.session_id IS NULL OR (m.state = 'awaiting_source' AND EXISTS (
                  SELECT 1 FROM mesh_tasks t WHERE t.session_id = s.session_id
                  AND ({_INTENT})
              )))
            ORDER BY s.created_at, s.session_id LIMIT ?
            ON CONFLICT(session_id) DO UPDATE SET state = excluded.state
            WHERE session_metadata.state = 'awaiting_source'
            RETURNING session_id, state
            """,
            (int(historical), time.time(), int(historical), int(historical), DISCOVERY_BATCH),
        ).fetchall()
    if not historical:
        for row in rows:
            if row["state"] == "pending":
                _publish(row["session_id"])
    return len(rows)


def claim(
    db: MeshDB,
    *,
    historical: bool,
    session_id: str | None = None,
    lease_seconds: float = LEASE_SECONDS,
    concurrency: int = 1,
) -> sqlite3.Row | None:
    now = time.time()
    candidate_sql = """
        SELECT session_id FROM session_metadata
        WHERE state IN ('pending', 'running') AND due_at <= ?
        AND (historical = 0 OR (? AND (SELECT enabled FROM session_metadata_backfill WHERE id = 1)))
        AND (? IS NULL OR session_id = ?)
        AND (SELECT COUNT(*) FROM session_metadata WHERE state = 'running' AND due_at > ?) < ?
        ORDER BY historical, due_at, queued_at, session_id LIMIT 1
    """
    params = (now, int(historical), session_id, session_id, now, concurrency)
    if db._conn().execute(candidate_sql, params).fetchone() is None:
        return None
    with db._managed_write("session_metadata_claim") as conn:
        return conn.execute(
            f"""
            UPDATE session_metadata SET state = 'running', generation = generation + 1,
                attempts = attempts + 1, due_at = ?
            WHERE session_id = ({candidate_sql})
            RETURNING *
            """,
            (now + lease_seconds, *params),
        ).fetchone()


def release_claim(db: MeshDB, job: sqlite3.Row) -> None:
    with db._managed_write("session_metadata_release") as conn:
        conn.execute(
            """
            UPDATE session_metadata SET state = 'pending', due_at = 0
            WHERE session_id = ? AND generation = ? AND state = 'running'
            """,
            (job["session_id"], job["generation"]),
        )


def _publish(session_id: str) -> None:
    emit_event("session_metadata_changed", session_id=session_id)


def complete(
    db: MeshDB,
    job: sqlite3.Row,
    *,
    source: Source | None = None,
    result: Metadata | None = None,
    model: str | None = None,
    failure: MetadataFailure | None = None,
    delay: float = 0,
    corrective: bool = False,
) -> None:
    historical = bool(job["historical"])
    state = "staged" if historical else "applied"
    if failure:
        state = "pending" if delay else failure.reason
        if not historical and failure.reason == "missing_source":
            state = "awaiting_source"
    digest = hashlib.sha256(source.text.encode()).hexdigest() if source else None
    with db._managed_write("session_metadata_complete") as conn:
        if result is not None and source is not None:
            try:
                current = _source(conn, job["session_id"])
            except MetadataFailure:
                current = None
            if current != source:
                state, result = "pending", None
        changed = conn.execute(
            """
            UPDATE session_metadata SET state = ?, due_at = ?, failure = ?,
                source_id = ?, source_revision = ?, source_hash = ?, source_policy = ?,
                model = ?, prompt_sha256 = ?, finished_at = ?,
                candidate_title = ?, candidate_summary = ?,
                generated_title = COALESCE(?, generated_title),
                generated_summary = COALESCE(?, generated_summary),
                promoted_by_backfill = CASE WHEN ? THEN 0 ELSE promoted_by_backfill END
            WHERE session_id = ? AND generation = ? AND state = 'running'
              AND EXISTS (
                SELECT 1 FROM sessions s WHERE s.session_id = session_metadata.session_id
                AND s.created_at = session_metadata.session_created
                AND s.continued_from IS session_metadata.parent_id
              )
            """,
            (
                state,
                time.time() + delay,
                failure.reason if failure else None,
                source.ref if source else None,
                source.revision if source else None,
                digest,
                SOURCE_POLICY,
                model,
                prompt_hash(targeted=bool(source and source.manager), corrective=corrective),
                datetime.now(UTC).isoformat(),
                result.title if result and historical else None,
                result.summary if result and historical else None,
                result.title if result and not historical else None,
                result.summary if result and not historical else None,
                int(result is not None and not historical),
                job["session_id"],
                job["generation"],
            ),
        ).rowcount
    if changed and state == "applied":
        _publish(job["session_id"])


def _load_source(db: MeshDB, job: sqlite3.Row) -> Source | Metadata:
    conn = db._conn()
    try:
        return _source(conn, job["session_id"])
    except MetadataFailure as exc:
        if exc.reason != "missing_source" or not job["parent_id"]:
            raise
        parent = conn.execute(
            "SELECT generated_title, generated_summary FROM session_metadata WHERE session_id = ?",
            (job["parent_id"],),
        ).fetchone()
        if parent is None or not parent[0] or not parent[1]:
            raise
        return Metadata(title=parent[0], summary=parent[1])


class MetadataWorker:
    def __init__(
        self,
        db: MeshDB,
        provider: LlamaMetadataProvider | None,
        *,
        historical: bool,
        interval: float,
        runtime: MetadataRuntime | None = None,
    ) -> None:
        self.db = db
        self.provider = provider
        self.historical = historical
        self.interval = interval
        self.circuit_until = 0.0
        self.failures = 0
        self.runtime = runtime or MetadataRuntime()
        self.runtime.model = provider.model if provider else None
        self.runtime.backfill_enabled = historical
        self.runtime.provider = "checking" if provider else "configuration_blocked"

    async def _generate(self, source: Source, *, corrective: bool) -> Metadata:
        if self.provider is None:
            raise MetadataFailure("invalid_configuration")
        start = time.monotonic()
        self.runtime.requests += 1
        try:
            result = await self.provider.generate(
                source.text, manager_objective=source.manager, corrective=corrective
            )
            self.runtime.corrected += int(corrective)
            return result
        except MetadataFailure as exc:
            self.runtime.timeouts += int(exc.reason == "timeout")
            raise
        finally:
            elapsed = time.monotonic() - start
            self.runtime.last_latency_seconds = elapsed
            self.runtime.max_latency_seconds = max(elapsed, self.runtime.max_latency_seconds)

    async def process(self, job: sqlite3.Row) -> None:
        source: Source | None = None
        corrective = False
        try:
            selected = await asyncio.to_thread(_load_source, self.db, job)
            if isinstance(selected, Metadata):
                result = selected
            else:
                source = selected
                try:
                    result = await self._generate(source, corrective=False)
                except MetadataFailure as exc:
                    if not exc.corrective:
                        raise
                    corrective = True
                    result = await self._generate(source, corrective=True)
                if time.monotonic() >= self.circuit_until:
                    self.failures = 0
                    self.runtime.provider = "available"
            await asyncio.to_thread(
                complete,
                self.db,
                job,
                source=source,
                result=result,
                model=self.provider.model if source and self.provider else None,
                corrective=corrective,
            )
        except MetadataFailure as exc:
            delay = 0.0
            if exc.transient:
                self.failures += 1
                backoff = min(
                    MAX_PROVIDER_BACKOFF, 2 ** min(5, self.failures) * 5 * random.uniform(0.8, 1.2)
                )
                self.circuit_until = max(self.circuit_until, time.monotonic() + backoff)
                self.runtime.provider = "backoff"
                delay = backoff
            elif exc.reason in {
                "authentication",
                "model_configuration",
                "runtime_context",
                "provider_contract",
                "token_count_mismatch",
            }:
                self.circuit_until = time.monotonic() + CONFIGURATION_RECHECK
                self.runtime.provider = exc.reason
                delay = CONFIGURATION_RECHECK
                logger.warning("session_metadata_provider_blocked reason=%s", exc.reason)
            await asyncio.to_thread(
                complete,
                self.db,
                job,
                source=source,
                failure=exc,
                delay=delay,
                corrective=corrective,
            )

    async def _process_claim(self, job: sqlite3.Row) -> None:
        try:
            await self.process(job)
        except asyncio.CancelledError:
            try:
                await asyncio.to_thread(release_claim, self.db, job)
            except (sqlite3.Error, OSError, BackingStoreError):
                logger.warning("session_metadata_store_unavailable")
            raise
        except (sqlite3.Error, OSError, BackingStoreError):
            logger.warning("session_metadata_store_unavailable")

    async def run(self) -> None:
        try:
            async with asyncio.TaskGroup() as work:
                while True:
                    try:
                        if await asyncio.to_thread(live_discovery_needed, self.db):
                            await asyncio.to_thread(discover, self.db, historical=False)
                        if self.provider and time.monotonic() >= self.circuit_until:
                            lease = max(LEASE_SECONDS, self.provider.timeout * 10 + 30)
                            limit = (
                                self.runtime.concurrency
                                if self.runtime.provider == "available"
                                else 1
                            )
                            job = await asyncio.to_thread(
                                claim,
                                self.db,
                                historical=False,
                                lease_seconds=lease,
                                concurrency=limit,
                            )
                            if (
                                job is None
                                and self.historical
                                and await asyncio.to_thread(backfill_can_run, self.db)
                            ):
                                await asyncio.to_thread(discover, self.db, historical=True)
                                job = await asyncio.to_thread(
                                    claim,
                                    self.db,
                                    historical=True,
                                    lease_seconds=lease,
                                    concurrency=limit,
                                )
                            if job is not None:
                                work.create_task(self._process_claim(job))
                    except (sqlite3.Error, OSError, BackingStoreError):
                        logger.warning("session_metadata_store_unavailable")
                    await asyncio.sleep(self.interval)
        finally:
            if self.provider is not None:
                await self.provider.close()


def provider_from_environment[Provider: LlamaMetadataProvider](
    provider_class: type[Provider],
) -> Provider:
    return provider_class(
        # No default: session text goes only to an endpoint the operator chose.
        os.getenv("SESSION_METADATA_BASE_URL", ""),
        os.getenv("SESSION_METADATA_MODEL", "qwen35-4b"),
        os.getenv("SESSION_METADATA_API_KEY", ""),
        float(os.getenv("SESSION_METADATA_TIMEOUT", "15")),
    )


async def run_metadata_worker(db: MeshDB, runtime: MetadataRuntime) -> None:
    interval = 1.0
    try:
        configured_interval = float(os.getenv("SESSION_METADATA_INTERVAL", "1"))
        concurrency = int(os.getenv("SESSION_METADATA_CONCURRENCY", "1"))
        if not 0.25 <= configured_interval <= 300 or not 1 <= concurrency <= 4:
            raise ValueError("invalid metadata scheduling configuration")
        interval = configured_interval
        runtime.concurrency = concurrency
        provider = provider_from_environment(LlamaMetadataProvider)
    except (ValueError, OSError, MetadataFailure):
        logger.warning("session_metadata_configuration_invalid")
        provider = None
    await MetadataWorker(
        db,
        provider,
        historical=os.getenv("SESSION_METADATA_BACKFILL") == "1",
        interval=interval,
        runtime=runtime,
    ).run()


def update_metadata(db: MeshDB, session_id: str, *, title: str | None, regenerate: bool) -> bool:
    with db._managed_write("session_metadata_update") as conn:
        session = conn.execute(
            "SELECT created_at, continued_from FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if session is None:
            return False
        conn.execute(
            """
            INSERT INTO session_metadata(session_id, session_created, parent_id, historical,
                                         queued_at, manual_title, state)
            VALUES (?, ?, ?, 0, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                manual_title = CASE WHEN ? THEN session_metadata.manual_title ELSE excluded.manual_title END,
                state = CASE WHEN ? THEN 'pending' ELSE session_metadata.state END,
                historical = CASE WHEN ? THEN 0 ELSE session_metadata.historical END,
                attempts = CASE WHEN ? THEN 0 ELSE session_metadata.attempts END,
                due_at = CASE WHEN ? THEN 0 ELSE session_metadata.due_at END,
                generation = session_metadata.generation + ?
            """,
            (
                session_id,
                session[0],
                session[1],
                time.time(),
                title,
                "pending",
                regenerate,
                regenerate,
                regenerate,
                regenerate,
                regenerate,
                int(regenerate),
            ),
        )
    _publish(session_id)
    return True


def _excerpt(text: str, limit: int, *, sentence: bool = False) -> str:
    if len(text) <= limit:
        return text
    if sentence:
        endings = list(re.finditer(r"[.!?](?= |$)", text[:limit]))
        if endings and endings[-1].end() >= limit // 2:
            return text[: endings[-1].end()]
    prefix = text[: limit - 1]
    return (prefix.rsplit(" ", 1)[0] if " " in prefix else prefix) + "…"


def _fallback_text(source: str) -> Metadata | None:
    source = html.unescape(source)
    source = "".join(
        " " if char.isspace() else char
        for char in source
        if char.isspace() or not unicodedata.category(char).startswith("C")
    )
    key = os.getenv("SESSION_METADATA_API_KEY")
    if key:
        source = source.replace(key, "[redacted]")
    source = redact_source(source)
    source = re.sub(r"<[^>]*(?:>|$)", " ", source)
    source = " ".join(source.split()).strip(" `#")
    if not source or not re.sub(r"\[(?:redacted|template marker)\]", "", source).strip():
        return None
    title = _excerpt(source, 60)
    summary = _excerpt(source, 160, sentence=True)
    if not valid_display_text(title, 60) or not valid_display_text(summary, 160):
        return None
    return Metadata(title=title, summary=summary)


def _fallback_sources(conn: sqlite3.Connection, ids: list[str]) -> dict[str, Metadata]:
    if not ids:
        return {}
    # The indexed first-turn lookup and structured joins stay inside one batched
    # read. SQLite returns at most PREVIEW_CHARS per session to the dashboard.
    rows = conn.execute(
        f"""
        WITH originals AS NOT MATERIALIZED (
            SELECT s.session_id, t.id, ({_TASK_PROMPT}) AS prompt,
                CASE WHEN t.queue_protocol = 0 AND json_valid(t.payload)
                     THEN json_extract(t.payload, '$.metadata.title') END AS legacy_title,
                CASE WHEN json_valid(t.payload)
                     THEN json_type(t.payload, '$.metadata.continue_inline') = 'text' END AS inline_carry,
                a.expected_deliverable, s.task_history
            FROM sessions s JOIN mesh_tasks t ON t.id = (
                SELECT t.id FROM mesh_tasks t WHERE t.session_id = s.session_id AND ({_INTENT})
                ORDER BY t.created_at, t.id LIMIT 1
            )
            LEFT JOIN delegated_assignments a ON a.assignment_id = t.assignment_id
                 AND a.worker_session_id = s.session_id
            WHERE s.session_id IN (SELECT value FROM json_each(:ids))
        ), sources AS (
            SELECT o.session_id, CASE
                WHEN o.expected_deliverable IS NOT NULL THEN o.expected_deliverable
                WHEN instr(o.prompt, 'You are being invoked as the Manager for a new objective.' || char(10)) = 1
                THEN (
                    SELECT f.objective_lock FROM flow_links l JOIN flow_runs f USING(flow_run_id)
                    WHERE l.entity_type = 'session' AND l.entity_id = o.session_id AND l.role = 'manager'
                    AND f.objective_lock <> '' AND instr(o.prompt,
                        'You are being invoked as the Manager for a new objective.' || char(10)
                        || 'Case: ' || f.flow_run_id || char(10) || 'Objective: '
                        || f.objective_lock || char(10)) = 1 LIMIT 1
                )
                WHEN o.legacy_title LIKE 'Task: %...' AND length(o.legacy_title) <= 59
                     AND o.prompt IN (o.legacy_title, substr(o.legacy_title, 7))
                THEN CASE WHEN length(o.legacy_title) < 59
                    THEN substr(o.legacy_title, 7, length(o.legacy_title) - 9)
                    ELSE (
                        SELECT json_extract(h.value, '$.user_message')
                        FROM json_each(CASE WHEN json_valid(o.task_history) THEN o.task_history ELSE '[]' END) h
                        WHERE CASE WHEN h.type = 'object' THEN
                            json_extract(h.value, '$.task_id') = o.id
                            AND json_type(h.value, '$.user_message') = 'text'
                            AND substr(json_extract(h.value, '$.user_message'), 1, 50)
                                = substr(o.legacy_title, 7, 50)
                        END LIMIT 1
                    )
                END
                WHEN o.inline_carry AND instr(o.prompt, :inline_start) = 1 THEN
                    CASE WHEN instr(o.prompt, :inline_boundary) > 0
                              AND substr(o.prompt, -length(:inline_end)) = :inline_end
                    THEN substr(o.prompt, instr(o.prompt, :inline_boundary) + length(:inline_boundary),
                         length(o.prompt) - length(:inline_end)
                         - instr(o.prompt, :inline_boundary) - length(:inline_boundary) + 1)
                    END
                ELSE o.prompt END AS source
            FROM originals o
        )
        SELECT session_id, substr(source, 1, :limit) AS excerpt
        FROM sources
        """,
        {
            "ids": json.dumps(ids),
            "limit": PREVIEW_CHARS,
            "inline_start": _INLINE_START,
            "inline_boundary": _INLINE_BOUNDARY,
            "inline_end": _INLINE_END,
        },
    )
    result: dict[str, Metadata] = {}
    for row in rows:
        source: str | None = row["excerpt"]
        if not source:
            continue
        if preview := _fallback_text(source):
            result[row["session_id"]] = preview
    return result


def display_metadata(db: MeshDB, ids: list[str]) -> dict[str, dict[str, object]]:
    if not ids:
        return {}
    rows = db._conn().execute(
        f"""
        SELECT s.session_id,
               COALESCE(m.manual_title, m.generated_title, p.generated_title) AS title,
               COALESCE(m.generated_summary, p.generated_summary) AS summary,
               m.manual_title IS NOT NULL AS manual
        FROM sessions s
        LEFT JOIN session_metadata m ON s.session_id = m.session_id
            AND m.session_created = s.created_at AND m.parent_id IS s.continued_from
        LEFT JOIN session_metadata p ON p.session_id = s.continued_from
            AND (m.state IS NULL OR m.state = 'awaiting_source')
            AND NOT EXISTS (
                SELECT 1 FROM mesh_tasks t WHERE t.session_id = s.session_id AND ({_INTENT})
            )
        WHERE s.session_id IN ({",".join("?" for _ in ids)})
        """,
        ids,
    )
    display = {
        row["session_id"]: {
            "title": row["title"],
            "summary": row["summary"],
            "manual": bool(row["manual"]),
        }
        for row in rows
    }
    missing = [session_id for session_id, item in display.items() if not item["summary"]]
    fallbacks = _fallback_sources(db._conn(), missing)
    for session_id in missing:
        item = display[session_id]
        if preview := fallbacks.get(session_id):
            item.update(
                title=item["title"] or preview.title, summary=preview.summary, kind="fallback"
            )
        elif item["title"]:
            item["kind"] = "missing"
        else:
            del display[session_id]
    return display


def queue_health(db: MeshDB) -> dict[str, object]:
    conn = db._conn()
    rows = conn.execute("SELECT state, COUNT(*) FROM session_metadata GROUP BY state")
    oldest = conn.execute(
        "SELECT MIN(queued_at) FROM session_metadata WHERE state IN ('pending', 'running')"
    ).fetchone()[0]
    return {
        "states": dict(rows.fetchall()),
        "oldest_pending_seconds": round(max(0, time.time() - oldest), 1)
        if oldest is not None
        else None,
        "backfill_can_run": backfill_can_run(db),
        "prompt_sha256": PROMPT_SHA256,
        "ordinary_prompt_sha256": ORDINARY_PROMPT_SHA256,
        "ordinary_corrective_sha256": ORDINARY_CORRECTIVE_SHA256,
        "targeted_prompt_sha256": TARGETED_PROMPT_SHA256,
        "corrective_prompt_sha256": CORRECTIVE_PROMPT_SHA256,
        "generation_policy": GENERATION_POLICY,
        "source_policy": SOURCE_POLICY,
    }
