"""Durable telemetry event storage and deterministic turn projections."""

from __future__ import annotations

import json
import logging
import socket
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from src.control.db import MeshDB
from src.core.telemetry import (
    EMITTER_PROCESS_INSTANCE_ID,
    TelemetryEvent,
    build_event,
)
from src.core.telemetry_projection import PROJECTION_VERSION, project_turn

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(tz=UTC).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class TelemetryStore:
    """Thin telemetry-specific repository over the existing MeshDB connection."""

    def __init__(self, db: MeshDB) -> None:
        self.db = db

    def insert_events(
        self, events: Iterable[TelemetryEvent | dict[str, Any]], *, rebuild: bool = True
    ) -> dict[str, Any]:
        validated = [
            event if isinstance(event, TelemetryEvent) else TelemetryEvent.model_validate(event)
            for event in events
        ]
        if not validated:
            return {"accepted": 0, "duplicates": 0, "rejected": 0, "turn_ids": []}

        accepted = 0
        duplicates = 0
        turn_ids = sorted({event.turn_id for event in validated})
        received_at = _now()
        with self.db._write() as conn:
            for event in validated:
                payload = event.model_dump(mode="json")
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO llm_events (
                        event_id, schema_version, event_name, event_time, observed_time,
                        node_id, emitter_process_instance_id, source, source_sequence,
                        clock_quality,
                        session_id, turn_id, invocation_id, model_request_id,
                        tool_call_id, subagent_id, backend, model, pid, attributes,
                        received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload["event_id"],
                        payload["schema_version"],
                        payload["event_name"],
                        payload["event_time"],
                        payload["observed_time"],
                        payload["node_id"],
                        payload["emitter_process_instance_id"],
                        payload["source"],
                        payload["source_sequence"],
                        payload["clock_quality"],
                        payload["session_id"],
                        payload["turn_id"],
                        payload["invocation_id"],
                        payload["model_request_id"],
                        payload["tool_call_id"],
                        payload["subagent_id"],
                        payload["backend"],
                        payload["model"],
                        payload["pid"],
                        _json(payload["attributes"]),
                        received_at,
                    ),
                )
                if cursor.rowcount:
                    accepted += 1
                else:
                    duplicates += 1

        if rebuild:
            session_ids = sorted(
                {event.session_id for event in validated if event.session_id is not None}
            )
            self.project_dirty(turn_ids, session_ids)
        return {
            "accepted": accepted,
            "duplicates": duplicates,
            "rejected": 0,
            "turn_ids": turn_ids,
        }

    def project_dirty(
        self,
        turn_ids: Iterable[str],
        session_ids: Iterable[str],
        *,
        isolate: bool = False,
    ) -> None:
        """Rebuild turn projections and refresh session context growth.

        This is the write-heavy, CPU-bound half of telemetry ingestion. It is
        deliberately separated from the raw ``INSERT`` so callers can defer it
        off the request hot path (see the task server's projection flusher):
        raw events land fast under the write lock, projections coalesce and
        run in the background.

        ``isolate=True`` wraps each turn/session so one bad row cannot abort a
        batch — used by the background flusher. The synchronous ingestion path
        keeps ``isolate=False`` to preserve fail-fast semantics.
        """
        for turn_id in turn_ids:
            if isolate:
                try:
                    self._project_one_turn(turn_id)
                except Exception:
                    logger.debug(
                        "event=telemetry_turn_projection_failed turn_id=%s",
                        turn_id,
                        exc_info=True,
                    )
            else:
                self._project_one_turn(turn_id)
        for session_id in session_ids:
            if isolate:
                try:
                    self._refresh_session_context_growth(session_id)
                except Exception:
                    logger.debug(
                        "event=telemetry_session_growth_failed session_id=%s",
                        session_id,
                        exc_info=True,
                    )
            else:
                self._refresh_session_context_growth(session_id)

    def _project_one_turn(self, turn_id: str) -> None:
        if self._turn_events_pruned(turn_id):
            self._flag_late_event_after_retention(turn_id)
        else:
            self.rebuild_turn(turn_id)

    def list_events(
        self, turn_id: str, *, after: str | None = None, limit: int = 1000
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 5000))
        if after:
            rows = (
                self.db._conn()
                .execute(
                    """
                SELECT * FROM llm_events
                WHERE turn_id = ? AND event_time > ?
                ORDER BY event_time, source, COALESCE(source_sequence, 0), event_id
                LIMIT ?
                """,
                    (turn_id, after, limit),
                )
                .fetchall()
            )
        else:
            rows = (
                self.db._conn()
                .execute(
                    """
                SELECT * FROM llm_events
                WHERE turn_id = ?
                ORDER BY event_time, source, COALESCE(source_sequence, 0), event_id
                LIMIT ?
                """,
                    (turn_id, limit),
                )
                .fetchall()
            )
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["attributes"] = json.loads(item.get("attributes") or "{}")
            except Exception:
                item["attributes"] = {}
            result.append(item)
        return result

    def repair_turn_lifecycle(self, *, limit: int = 5) -> int:
        """Incrementally repair old lifecycle projections from retained raw events.

        The partial index becomes empty after repair. Restart simply resumes the
        remaining batch; no synthetic events, provider calls or historical replay.
        """
        rows = (
            self.db._conn()
            .execute(
                "SELECT turn_id FROM llm_turns INDEXED BY idx_llm_turns_lifecycle_repair_v3 "
                "WHERE projection_version<3 AND events_pruned_at IS NULL "
                "ORDER BY updated_at DESC,turn_id DESC LIMIT ?",
                (max(1, min(limit, 25)),),
            )
            .fetchall()
        )
        for row in rows:
            tid = str(row["turn_id"])
            try:
                missing = self.rebuild_turn(tid) is None
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                self._mark_lifecycle_repair_unavailable(tid, "lifecycle_repair_invalid_events")
                continue
            if missing:
                self._mark_lifecycle_repair_unavailable(tid, "lifecycle_repair_missing_events")
        return len(rows)

    def _mark_lifecycle_repair_unavailable(self, turn_id: str, reason: str) -> None:
        """Preserve an unreadable summary with explicit quality evidence, once.

        Data errors cannot poison every later repair batch. Storage errors still
        propagate for retry; pruned summaries and concurrent repairs are untouched.
        """
        with self.db._write() as conn:
            row = conn.execute(
                "SELECT data_quality_json FROM llm_turns WHERE turn_id=? "
                "AND projection_version<3 AND events_pruned_at IS NULL",
                (turn_id,),
            ).fetchone()
            if row is None:
                return
            flags = self._decode_flags(row["data_quality_json"]) | {reason}
            conn.execute(
                "UPDATE llm_turns SET projection_version=?,data_quality_json=?,updated_at=? "
                "WHERE turn_id=? AND projection_version<3 AND events_pruned_at IS NULL",
                (PROJECTION_VERSION, _json(sorted(flags)), _now(), turn_id),
            )

    def rebuild_turn(self, turn_id: str) -> dict[str, Any] | None:
        events = self._all_events(turn_id)
        if not events:
            return None
        projection = project_turn(events)
        turn = projection["turn"]
        self._enrich_cross_turn_context(turn)
        now = _now()

        with self.db._write() as conn:
            previous = conn.execute(
                "SELECT events_pruned_at FROM llm_turns WHERE turn_id=?",
                (turn_id,),
            ).fetchone()
            if previous is not None and previous["events_pruned_at"]:
                # Retention can win after _all_events read its snapshot. Never
                # replace a retained summary/usage with a partial stale replay.
                return None
            canonical = conn.execute(
                "SELECT status,started_at FROM mesh_tasks WHERE id=? AND queue_protocol=1",
                (turn["task_id"],),
            ).fetchone()
            if canonical is not None and canonical["status"] == "withdrawn":
                # A104 reclassified never-executed turns after their immutable
                # telemetry had already recorded cancelled. The queue owns this
                # distinction; rebuilding must not resurrect those turn counts.
                turn["final_status"] = "withdrawn"
                if canonical["started_at"] is None:
                    turn["started_at"] = None
                    turn["metrics"]["wall_time_ms"] = None
            conn.execute(
                """
                INSERT INTO llm_turns (
                    turn_id, session_id, task_id, gateway_node_id, execution_node_id,
                    backend, backend_session_id_start, backend_session_id_end,
                    requested_model, observed_models, started_at, ended_at,
                    final_status, timeout_status, final_exit_code, final_invocation_id,
                    metrics_json, coverage_json, data_quality_json, projection_version,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(turn_id) DO UPDATE SET
                    session_id = excluded.session_id,
                    task_id = excluded.task_id,
                    gateway_node_id = excluded.gateway_node_id,
                    execution_node_id = excluded.execution_node_id,
                    backend = excluded.backend,
                    backend_session_id_start = excluded.backend_session_id_start,
                    backend_session_id_end = excluded.backend_session_id_end,
                    requested_model = excluded.requested_model,
                    observed_models = excluded.observed_models,
                    started_at = excluded.started_at,
                    ended_at = excluded.ended_at,
                    final_status = excluded.final_status,
                    timeout_status = excluded.timeout_status,
                    final_exit_code = excluded.final_exit_code,
                    final_invocation_id = excluded.final_invocation_id,
                    metrics_json = excluded.metrics_json,
                    coverage_json = excluded.coverage_json,
                    data_quality_json = excluded.data_quality_json,
                    projection_version = excluded.projection_version,
                    updated_at = excluded.updated_at
                """,
                (
                    turn["turn_id"],
                    turn["session_id"],
                    turn["task_id"],
                    turn["gateway_node_id"],
                    turn["execution_node_id"],
                    turn["backend"],
                    turn.get("backend_session_id_start"),
                    turn.get("backend_session_id_end"),
                    turn["requested_model"],
                    _json(turn["observed_models"]),
                    turn["started_at"],
                    turn["ended_at"],
                    turn["final_status"],
                    turn["timeout_status"],
                    turn["final_exit_code"],
                    turn["final_invocation_id"],
                    _json(turn["metrics"]),
                    _json(turn["coverage"]),
                    _json(turn["data_quality"]),
                    turn["projection_version"],
                    now,
                    now,
                ),
            )

            # Projections are disposable. Rebuild child rows from the append-only
            # event set so late events and adapter fixes cannot leave stale counts.
            conn.execute("DELETE FROM llm_model_requests WHERE turn_id = ?", (turn_id,))
            conn.execute(
                """
                DELETE FROM llm_invocation_processes
                WHERE invocation_id IN (
                    SELECT invocation_id FROM llm_invocations WHERE turn_id = ?
                )
                """,
                (turn_id,),
            )
            conn.execute("DELETE FROM llm_invocations WHERE turn_id = ?", (turn_id,))

            for process in projection["processes"]:
                conn.execute(
                    """
                    INSERT INTO llm_processes (
                        process_instance_id, node_id, pid, parent_process_instance_id,
                        process_role, backend, executable_name, started_at, ended_at,
                        exit_code, signal, status, data_quality_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(process_instance_id) DO UPDATE SET
                        node_id = excluded.node_id,
                        pid = excluded.pid,
                        parent_process_instance_id = excluded.parent_process_instance_id,
                        process_role = excluded.process_role,
                        backend = excluded.backend,
                        executable_name = excluded.executable_name,
                        started_at = excluded.started_at,
                        ended_at = excluded.ended_at,
                        exit_code = excluded.exit_code,
                        signal = excluded.signal,
                        status = excluded.status,
                        data_quality_json = excluded.data_quality_json
                    """,
                    (
                        process["process_instance_id"],
                        process["node_id"],
                        process["pid"],
                        process["parent_process_instance_id"],
                        process["process_role"],
                        process["backend"],
                        process["executable_name"],
                        process["started_at"],
                        process["ended_at"],
                        process["exit_code"],
                        process["signal"],
                        process["status"],
                        _json(process["data_quality"]),
                    ),
                )

            for invocation in projection["invocations"]:
                conn.execute(
                    """
                    INSERT INTO llm_invocations (
                        invocation_id, turn_id, parent_invocation_id,
                        retry_of_invocation_id, duplicate_of_invocation_id, attempt,
                        spawn_reason, action, node_id, backend, requested_model,
                        observed_model, process_instance_id, pid, process_started_at,
                        started_at, ended_at, status, timeout_kind, exit_code, signal,
                        retry_reason, model_request_count, tool_call_count,
                        subagent_count, usage_json, coverage_json, data_quality_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        invocation["invocation_id"],
                        invocation["turn_id"],
                        invocation["parent_invocation_id"],
                        invocation["retry_of_invocation_id"],
                        invocation["duplicate_of_invocation_id"],
                        invocation["attempt"],
                        invocation["spawn_reason"],
                        invocation["action"],
                        invocation["node_id"],
                        invocation["backend"],
                        invocation["requested_model"],
                        invocation["observed_model"],
                        invocation["process_instance_id"],
                        invocation["pid"],
                        invocation["process_started_at"],
                        invocation["started_at"],
                        invocation["ended_at"],
                        invocation["status"],
                        invocation["timeout_kind"],
                        invocation["exit_code"],
                        invocation["signal"],
                        invocation["retry_reason"],
                        invocation["model_request_count"],
                        invocation["tool_call_count"],
                        invocation["subagent_count"],
                        _json(invocation["usage"]),
                        _json(invocation["coverage"]),
                        _json(invocation["data_quality"]),
                    ),
                )

            for link in projection["process_links"]:
                conn.execute(
                    """
                    INSERT INTO llm_invocation_processes (
                        invocation_id, process_instance_id, relationship
                    ) VALUES (?, ?, ?)
                    """,
                    (
                        link["invocation_id"],
                        link["process_instance_id"],
                        link["relationship"],
                    ),
                )

            for request in projection["model_requests"]:
                conn.execute(
                    """
                    INSERT INTO llm_model_requests (
                        model_request_id, invocation_id, turn_id, sequence,
                        provider_request_id, model, work_category, started_at,
                        ended_at, status, input_tokens, output_tokens,
                        cache_read_tokens, cache_creation_tokens, reasoning_tokens,
                        context_tokens, input_token_semantics, usage_granularity,
                        usage_source, usage_coverage, is_duplicate, data_quality_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        request["model_request_id"],
                        request["invocation_id"],
                        request["turn_id"],
                        request["sequence"],
                        request["provider_request_id"],
                        request["model"],
                        request["work_category"],
                        request["started_at"],
                        request["ended_at"],
                        request["status"],
                        request["input_tokens"],
                        request["output_tokens"],
                        request["cache_read_tokens"],
                        request["cache_creation_tokens"],
                        request["reasoning_tokens"],
                        request["context_tokens"],
                        request["input_token_semantics"],
                        request["usage_granularity"],
                        request["usage_source"],
                        request["usage_coverage"],
                        1 if request["is_duplicate"] else 0,
                        _json(request["data_quality"]),
                    ),
                )
        return projection

    def _all_events(self, turn_id: str) -> list[dict[str, Any]]:
        """Internal unbounded read used for accounting; public APIs remain paged."""
        rows = (
            self.db._conn()
            .execute(
                """
            SELECT * FROM llm_events
            WHERE turn_id = ?
            ORDER BY event_time, source, COALESCE(source_sequence, 0), event_id
            """,
                (turn_id,),
            )
            .fetchall()
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                item["attributes"] = json.loads(item.get("attributes") or "{}")
            except Exception:
                item["attributes"] = {}
            result.append(item)
        return result

    def cleanup(
        self,
        *,
        event_retention_days: int,
        summary_retention_days: int,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Apply detailed-event and summary retention transactionally per turn."""
        current = now or datetime.now(tz=UTC)
        event_cutoff = current.timestamp() - max(1, event_retention_days) * 86400
        summary_cutoff = current.timestamp() - max(1, summary_retention_days) * 86400
        event_cutoff_text = datetime.fromtimestamp(event_cutoff, tz=UTC).isoformat()
        summary_cutoff_text = datetime.fromtimestamp(summary_cutoff, tz=UTC).isoformat()
        summary_rows = (
            self.db._conn()
            .execute(
                """
            SELECT turn_id
            FROM llm_turns
            WHERE COALESCE(ended_at, updated_at) < ?
            ORDER BY turn_id
            """,
                (summary_cutoff_text,),
            )
            .fetchall()
        )
        summary_turn_ids = [str(row["turn_id"]) for row in summary_rows]
        for expired_turn_id in summary_turn_ids:
            with self.db._write() as conn:
                conn.execute("DELETE FROM llm_events WHERE turn_id = ?", (expired_turn_id,))
                conn.execute(
                    "DELETE FROM llm_model_requests WHERE turn_id = ?",
                    (expired_turn_id,),
                )
                conn.execute(
                    """
                    DELETE FROM llm_invocation_processes
                    WHERE invocation_id IN (
                        SELECT invocation_id
                        FROM llm_invocations
                        WHERE turn_id = ?
                    )
                    """,
                    (expired_turn_id,),
                )
                conn.execute(
                    "DELETE FROM llm_invocations WHERE turn_id = ?",
                    (expired_turn_id,),
                )
                conn.execute("DELETE FROM llm_turns WHERE turn_id = ?", (expired_turn_id,))

        event_rows = (
            self.db._conn()
            .execute(
                """
            SELECT turn_id, data_quality_json
            FROM llm_turns
            WHERE final_status NOT IN ('queued', 'running')
              AND events_pruned_at IS NULL
              AND COALESCE(ended_at, updated_at) < ?
            ORDER BY turn_id
            """,
                (event_cutoff_text,),
            )
            .fetchall()
        )
        pruned_turn_ids: list[str] = []
        for row in event_rows:
            retained_turn_id = str(row["turn_id"])
            flags = self._decode_flags(row["data_quality_json"])
            flags.add("detailed_events_pruned")
            with self.db._write() as conn:
                conn.execute(
                    "DELETE FROM llm_events WHERE turn_id = ?",
                    (retained_turn_id,),
                )
                conn.execute(
                    """
                    UPDATE llm_turns
                    SET events_pruned_at = ?, data_quality_json = ?, updated_at = ?
                    WHERE turn_id = ?
                    """,
                    (
                        current.isoformat(),
                        _json(sorted(flags)),
                        current.isoformat(),
                        retained_turn_id,
                    ),
                )
            pruned_turn_ids.append(retained_turn_id)

        with self.db._write() as conn:
            orphaned = conn.execute(
                """
                DELETE FROM llm_processes
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM llm_invocation_processes ip
                    WHERE ip.process_instance_id = llm_processes.process_instance_id
                )
                """
            ).rowcount
        return {
            "summaries_deleted": len(summary_turn_ids),
            "event_turns_pruned": len(pruned_turn_ids),
            "orphan_processes_deleted": max(0, orphaned),
        }

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        row = (
            self.db._conn()
            .execute("SELECT * FROM llm_turns WHERE turn_id = ?", (turn_id,))
            .fetchone()
        )
        if not row:
            return None
        return self._decode_turn(dict(row))

    def list_turns(
        self,
        *,
        session_id: str | None = None,
        status: str | None = None,
        backend: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("session_id", session_id),
            ("final_status", status),
            ("backend", backend),
        ):
            if value:
                where.append(f"{column} = ?")
                params.append(value)
        if status != "withdrawn":
            # [A104 I6] Never-run (withdrawn) turns are not turns.
            where.append("COALESCE(final_status, '') != 'withdrawn'")
        sql = "SELECT * FROM llm_turns"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY COALESCE(started_at, created_at) DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        rows = self.db._conn().execute(sql, params).fetchall()
        return [self._decode_turn(dict(row)) for row in rows]

    def list_model_usage(
        self, *, backend: str, limit: int = 200, aggregation: str = "sum"
    ) -> list[dict[str, Any]]:
        """Return recent request usage grouped by model in one bounded query.

        The window is the backend's newest turns, matching ``list_turns``. First
        collapse multiple requests for a model within each turn, then sum turns
        for additive counters or take the per-model peak for cumulative counters.
        """
        if aggregation not in {"sum", "peak"}:
            raise ValueError(f"unsupported usage aggregation: {aggregation}")
        aggregate = "SUM" if aggregation == "sum" else "MAX"
        rows = (
            self.db._conn()
            .execute(
                f"""
            WITH recent_turns AS (
                SELECT turn_id
                FROM llm_turns
                WHERE backend = ? AND COALESCE(final_status, '') != 'withdrawn'
                ORDER BY COALESCE(started_at, created_at) DESC
                LIMIT ?
            ), per_turn_model AS (
                SELECT r.turn_id, r.model,
                       SUM(r.input_tokens) AS input_tokens,
                       SUM(r.output_tokens) AS output_tokens,
                       SUM(r.cache_read_tokens) AS cache_read_tokens,
                       SUM(r.cache_creation_tokens) AS cache_creation_tokens,
                       SUM(r.reasoning_tokens) AS reasoning_tokens,
                       SUM(r.context_tokens) AS context_tokens
                FROM recent_turns t
                JOIN llm_model_requests r ON r.turn_id = t.turn_id
                WHERE r.is_duplicate = 0
                  AND (
                    r.usage_granularity = 'request'
                    OR NOT EXISTS (
                        SELECT 1
                        FROM llm_model_requests request_row
                        WHERE request_row.turn_id = r.turn_id
                          AND request_row.is_duplicate = 0
                          AND request_row.usage_granularity = 'request'
                    )
                  )
                GROUP BY r.turn_id, r.model
            )
            SELECT model, COUNT(*) AS recent_turn_count,
                   {aggregate}(input_tokens) AS input_tokens,
                   {aggregate}(output_tokens) AS output_tokens,
                   {aggregate}(cache_read_tokens) AS cache_read_tokens,
                   {aggregate}(cache_creation_tokens) AS cache_creation_tokens,
                   {aggregate}(reasoning_tokens) AS reasoning_tokens,
                   {aggregate}(context_tokens) AS context_tokens
            FROM per_turn_model
            GROUP BY model
            ORDER BY model
            """,
                (backend, max(1, min(int(limit), 1000))),
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def get_invocations(self, turn_id: str) -> list[dict[str, Any]]:
        rows = (
            self.db._conn()
            .execute(
                """
            SELECT * FROM llm_invocations
            WHERE turn_id = ?
            ORDER BY attempt, COALESCE(started_at, ''), invocation_id
            """,
                (turn_id,),
            )
            .fetchall()
        )
        result = []
        for row in rows:
            item = dict(row)
            for key, default in (
                ("usage_json", {}),
                ("coverage_json", {}),
                ("data_quality_json", []),
            ):
                try:
                    item[key] = json.loads(item.get(key) or _json(default))
                except Exception:
                    item[key] = default
            item["usage"] = item.pop("usage_json")
            item["coverage"] = item.pop("coverage_json")
            item["data_quality"] = item.pop("data_quality_json")
            result.append(item)
        return result

    def get_model_requests(self, turn_id: str) -> list[dict[str, Any]]:
        rows = (
            self.db._conn()
            .execute(
                """
            SELECT * FROM llm_model_requests
            WHERE turn_id = ?
            ORDER BY invocation_id, sequence, model_request_id
            """,
                (turn_id,),
            )
            .fetchall()
        )
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["data_quality"] = json.loads(item.pop("data_quality_json") or "[]")
            except Exception:
                item["data_quality"] = []
            item["is_duplicate"] = bool(item["is_duplicate"])
            result.append(item)
        return result

    def get_processes(self, turn_id: str) -> list[dict[str, Any]]:
        rows = (
            self.db._conn()
            .execute(
                """
            SELECT p.*, ip.invocation_id, ip.relationship
            FROM llm_processes p
            JOIN llm_invocation_processes ip
              ON ip.process_instance_id = p.process_instance_id
            JOIN llm_invocations i ON i.invocation_id = ip.invocation_id
            WHERE i.turn_id = ?
            ORDER BY COALESCE(p.started_at, ''), p.process_instance_id
            """,
                (turn_id,),
            )
            .fetchall()
        )
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["data_quality"] = json.loads(item.pop("data_quality_json") or "[]")
            except Exception:
                item["data_quality"] = []
            result.append(item)
        return result

    def diagnostics(self, turn_id: str) -> dict[str, Any] | None:
        turn = self.get_turn(turn_id)
        if turn is None:
            return None
        return {
            "turn": turn,
            "invocations": self.get_invocations(turn_id),
            "model_requests": self.get_model_requests(turn_id),
            "processes": self.get_processes(turn_id),
        }

    def graph(self, turn_id: str, *, expand_tools: bool = False) -> dict[str, Any] | None:
        diagnostics = self.diagnostics(turn_id)
        if diagnostics is None:
            return None
        turn = diagnostics["turn"]
        nodes: list[dict[str, Any]] = [
            {
                "id": f"turn:{turn_id}",
                "kind": "turn",
                "label": turn_id,
                "status": turn["final_status"],
                "metrics": turn["metrics"],
            }
        ]
        edges: list[dict[str, str]] = []

        for invocation in diagnostics["invocations"]:
            invocation_id = invocation["invocation_id"]
            nodes.append(
                {
                    "id": invocation_id,
                    "kind": "invocation",
                    "label": (f"{invocation['backend']} attempt {invocation['attempt']}"),
                    "status": invocation["status"],
                    "started_at": invocation["started_at"],
                    "ended_at": invocation["ended_at"],
                    "metrics": invocation["usage"],
                }
            )
            edges.append({"from": f"turn:{turn_id}", "to": invocation_id, "kind": "contains"})
            if invocation["retry_of_invocation_id"]:
                edges.append(
                    {
                        "from": invocation["retry_of_invocation_id"],
                        "to": invocation_id,
                        "kind": "retry",
                    }
                )

        for process in diagnostics["processes"]:
            process_id = f"process:{process['process_instance_id']}"
            nodes.append(
                {
                    "id": process_id,
                    "kind": "process",
                    "label": f"{process['executable_name'] or 'process'} pid={process['pid']}",
                    "status": process["status"],
                    "started_at": process["started_at"],
                    "ended_at": process["ended_at"],
                    "metrics": {"exit_code": process["exit_code"]},
                }
            )
            edges.append(
                {
                    "from": process["invocation_id"],
                    "to": process_id,
                    "kind": process["relationship"],
                }
            )

        for request in diagnostics["model_requests"]:
            request_id = f"model:{request['model_request_id']}"
            nodes.append(
                {
                    "id": request_id,
                    "kind": (
                        "model_request"
                        if request["usage_granularity"] == "request"
                        else "aggregate_usage"
                    ),
                    "label": request["model"] or request["usage_granularity"],
                    "status": request["status"] or "observed",
                    "started_at": request["started_at"],
                    "ended_at": request["ended_at"],
                    "metrics": {
                        "input_tokens": request["input_tokens"],
                        "output_tokens": request["output_tokens"],
                        "cache_read_tokens": request["cache_read_tokens"],
                        "context_tokens": request["context_tokens"],
                    },
                }
            )
            edges.append(
                {
                    "from": request["invocation_id"],
                    "to": request_id,
                    "kind": "model_work",
                }
            )

        tool_events = [
            event
            for event in self.list_events(turn_id, limit=5000)
            if event["event_name"].startswith("tool.call.")
        ]
        completed_tools: dict[str, dict[str, Any]] = {}
        for event in tool_events:
            if event.get("tool_call_id"):
                completed_tools[event["tool_call_id"]] = event
        grouped: dict[str, list[dict[str, Any]]] = {}
        for event in completed_tools.values():
            grouped.setdefault(event.get("invocation_id") or "", []).append(event)
        for invocation_id, tools in grouped.items():
            if expand_tools and len(nodes) + len(tools) <= 500:
                for tool in tools:
                    node_id = f"tool:{tool['tool_call_id']}"
                    attrs = tool["attributes"]
                    nodes.append(
                        {
                            "id": node_id,
                            "kind": "tool_call",
                            "label": attrs.get("tool_name") or "tool",
                            "status": attrs.get("status") or "observed",
                            "started_at": None,
                            "ended_at": tool["event_time"],
                            "metrics": {"category": attrs.get("tool_category")},
                        }
                    )
                    edges.append({"from": invocation_id, "to": node_id, "kind": "tool"})
            else:
                node_id = f"tools:{invocation_id}"
                nodes.append(
                    {
                        "id": node_id,
                        "kind": "tool_group",
                        "label": f"{len(tools)} tool calls",
                        "status": "observed",
                        "metrics": {"tool_call_count": len(tools)},
                    }
                )
                edges.append({"from": invocation_id, "to": node_id, "kind": "tools"})

        return {
            "turn_id": turn_id,
            "nodes": nodes,
            "edges": edges,
            "coverage": turn["coverage"],
            "data_quality": turn["data_quality"],
        }

    def reconcile(
        self,
        *,
        turn_id: str | None = None,
        since_hours: float = 1.0,
    ) -> dict[str, Any]:
        """Close stale running turns from authoritative terminal mesh-task state."""
        params: list[Any] = []
        where = ["t.final_status IN ('queued', 'running')"]
        # [A84] A turn-scoped call aggregates only that turn's events (it runs
        # once per managed outcome); the unscoped form is unchanged.
        events_where = "WHERE turn_id = ?" if turn_id else ""
        if turn_id:
            params.append(turn_id)
            where.append("t.turn_id = ?")
            params.append(turn_id)
        if since_hours > 0:
            cutoff = datetime.now(tz=UTC).timestamp() - since_hours * 3600
            cutoff_text = datetime.fromtimestamp(cutoff, tz=UTC).isoformat()
            where.append("COALESCE(e.latest_received_at, t.updated_at) <= ?")
            params.append(cutoff_text)
        rows = (
            self.db._conn()
            .execute(
                f"""
            SELECT t.turn_id
            FROM llm_turns t
            LEFT JOIN (
                SELECT turn_id, MAX(received_at) AS latest_received_at
                FROM llm_events
                {events_where}
                GROUP BY turn_id
            ) e ON e.turn_id = t.turn_id
            WHERE {" AND ".join(where)}
            ORDER BY t.updated_at, t.turn_id
            """,
                params,
            )
            .fetchall()
        )

        reconciled: list[str] = []
        skipped: list[dict[str, str]] = []
        for row in rows:
            candidate_id = str(row["turn_id"])
            task = self.db.get_task(candidate_id)
            # [A84] A managed (protocol-1) turn also ends cancelled / withdrawn
            # (operator stop, withdrawal, session close) and nothing else ever
            # emits its turn.completed; legacy rows keep their semantics.
            managed_cancel = bool(
                task
                and int(task.get("queue_protocol") or 0) == 1
                and task.get("status") in ("cancelled", "withdrawn")
            )
            if not task or (
                not managed_cancel
                and task.get("status")
                not in (
                    "completed",
                    "failed",
                    "failed_node_offline",
                )
            ):
                skipped.append({"turn_id": candidate_id, "reason": "mesh_task_not_terminal"})
                continue

            result: dict[str, Any] = {}
            try:
                result = json.loads(task.get("result") or "{}")
            except (TypeError, json.JSONDecodeError):
                result = {}
            success = task.get("status") == "completed" and bool(result.get("success", True))
            # [A104 I6] A withdrawn turn never ran: it is recorded under its own
            # 'withdrawn' status, which no turn list / count includes.
            status = (
                ("withdrawn" if task.get("status") == "withdrawn" else "cancelled")
                if managed_cancel
                else ("success" if success else "failed")
            )
            invocation_id = result.get("telemetry_invocation_id") or self._latest_invocation_id(
                candidate_id
            )
            backend = task.get("backend") or None
            node_id = socket.gethostname()
            events: list[TelemetryEvent] = []

            for process in self.get_processes(candidate_id):
                if process.get("status") in ("spawned", "running"):
                    events.append(
                        build_event(
                            "process.exit_unknown",
                            turn_id=candidate_id,
                            session_id=task.get("session_id") or None,
                            node_id=node_id,
                            emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID,
                            source="reconciler",
                            invocation_id=process.get("invocation_id"),
                            backend=backend,
                            pid=process.get("pid"),
                            attributes={
                                "process_instance_id": process["process_instance_id"],
                                "reason_code": "reconciled_after_restart",
                            },
                        )
                    )

            events.extend(
                [
                    build_event(
                        "telemetry.reconciled",
                        turn_id=candidate_id,
                        session_id=task.get("session_id") or None,
                        node_id=node_id,
                        emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID,
                        source="reconciler",
                        invocation_id=invocation_id,
                        backend=backend,
                        attributes={
                            "reason_code": "terminal_mesh_task",
                            "status": status,
                        },
                    ),
                    build_event(
                        "turn.result_recorded",
                        turn_id=candidate_id,
                        session_id=task.get("session_id") or None,
                        node_id=node_id,
                        emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID,
                        source="reconciler",
                        invocation_id=invocation_id,
                        backend=backend,
                        attributes={
                            "status": status,
                            "error_code": (
                                None if success or managed_cancel else "reconciled_failure"
                            ),
                        },
                    ),
                    build_event(
                        "turn.completed",
                        turn_id=candidate_id,
                        session_id=task.get("session_id") or None,
                        node_id=node_id,
                        emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID,
                        source="reconciler",
                        invocation_id=invocation_id,
                        backend=backend,
                        attributes={
                            "status": status,
                            "timeout_status": "none",
                            "exit_code": result.get("return_code"),
                        },
                    ),
                ]
            )
            self.insert_events(events)
            reconciled.append(candidate_id)

        return {"reconciled": reconciled, "skipped": skipped}

    def _latest_invocation_id(self, turn_id: str) -> str | None:
        row = (
            self.db._conn()
            .execute(
                """
            SELECT invocation_id
            FROM llm_invocations
            WHERE turn_id = ?
            ORDER BY attempt DESC, COALESCE(started_at, '') DESC
            LIMIT 1
            """,
                (turn_id,),
            )
            .fetchone()
        )
        return str(row["invocation_id"]) if row else None

    def _turn_events_pruned(self, turn_id: str) -> bool:
        row = (
            self.db._conn()
            .execute(
                "SELECT events_pruned_at FROM llm_turns WHERE turn_id = ?",
                (turn_id,),
            )
            .fetchone()
        )
        return bool(row and row["events_pruned_at"])

    def _flag_late_event_after_retention(self, turn_id: str) -> None:
        row = (
            self.db._conn()
            .execute(
                "SELECT data_quality_json FROM llm_turns WHERE turn_id = ?",
                (turn_id,),
            )
            .fetchone()
        )
        if row is None:
            return
        flags = self._decode_flags(row["data_quality_json"])
        flags.add("late_event_after_retention")
        with self.db._write() as conn:
            conn.execute(
                """
                UPDATE llm_turns
                SET data_quality_json = ?, updated_at = ?
                WHERE turn_id = ?
                """,
                (_json(sorted(flags)), _now(), turn_id),
            )

    @staticmethod
    def _decode_flags(value: Any) -> set[str]:
        try:
            decoded = json.loads(value or "[]")
        except (TypeError, json.JSONDecodeError):
            decoded = []
        return {str(item) for item in decoded if item}

    def _enrich_cross_turn_context(self, turn: dict[str, Any]) -> None:
        """Compare context only when session and backend-session continuity is proven."""
        metrics = turn["metrics"]
        session_id = turn.get("session_id")
        if not session_id:
            metrics["context_growth_between_turns"] = None
            metrics["context_discontinuity_reason"] = "no_session"
            return

        current_backend_session = turn.get("backend_session_id_start")
        if not current_backend_session:
            metrics["context_growth_between_turns"] = None
            metrics["context_discontinuity_reason"] = "backend_session_identity_unavailable"
            return

        row = (
            self.db._conn()
            .execute(
                """
            SELECT backend_session_id_end, metrics_json
            FROM llm_turns
            WHERE session_id = ?
              AND turn_id != ?
              AND COALESCE(ended_at, '') <= COALESCE(?, '')
            ORDER BY COALESCE(ended_at, created_at) DESC
            LIMIT 1
            """,
                (session_id, turn["turn_id"], turn.get("started_at")),
            )
            .fetchone()
        )
        if row is None:
            metrics["context_growth_between_turns"] = None
            metrics["context_discontinuity_reason"] = "no_previous_turn"
            return
        if row["backend_session_id_end"] != current_backend_session:
            metrics["context_growth_between_turns"] = None
            metrics["context_discontinuity_reason"] = "backend_session_changed"
            return

        try:
            previous_metrics = json.loads(row["metrics_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            previous_metrics = {}
        current_entry = metrics.get("turn_entry_context_tokens")
        previous_exit = previous_metrics.get("turn_exit_context_tokens")
        if current_entry is None or previous_exit is None:
            metrics["context_growth_between_turns"] = None
            metrics["context_discontinuity_reason"] = "context_usage_unavailable"
            return
        metrics["context_growth_between_turns"] = current_entry - previous_exit
        metrics["context_discontinuity_reason"] = None

    def _refresh_session_context_growth(self, session_id: str) -> None:
        """Recompute continuity metrics in order after late events or rebuilds."""
        rows = (
            self.db._conn()
            .execute(
                """
            SELECT *
            FROM llm_turns
            WHERE session_id = ?
            ORDER BY COALESCE(started_at, created_at), turn_id
            """,
                (session_id,),
            )
            .fetchall()
        )
        for row in rows:
            turn = self._decode_turn(dict(row))
            self._enrich_cross_turn_context(turn)
            with self.db._write() as conn:
                conn.execute(
                    """
                    UPDATE llm_turns
                    SET metrics_json = ?, updated_at = ?
                    WHERE turn_id = ?
                    """,
                    (_json(turn["metrics"]), _now(), turn["turn_id"]),
                )

    @staticmethod
    def _decode_turn(row: dict[str, Any]) -> dict[str, Any]:
        from src.services.context_economics import context_metrics

        for key, default in (
            ("observed_models", []),
            ("metrics_json", {}),
            ("coverage_json", {}),
            ("data_quality_json", []),
        ):
            try:
                row[key] = json.loads(row.get(key) or _json(default))
            except Exception:
                row[key] = default
        row["metrics"] = row.pop("metrics_json")
        row["coverage"] = row.pop("coverage_json")
        row["data_quality"] = row.pop("data_quality_json")
        row["metrics"] = context_metrics(row)
        return row
