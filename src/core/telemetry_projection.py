"""Deterministic event-to-summary projection and token-accounting formulas."""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from src.core.telemetry import TelemetryEvent

PROJECTION_VERSION = 4


def _as_dict(event: TelemetryEvent | dict[str, Any]) -> dict[str, Any]:
    if isinstance(event, TelemetryEvent):
        return event.model_dump(mode="json")
    return dict(event)


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _duration_ms(start: Any, end: Any, *, flags: list[str] | None = None) -> int | None:
    start_dt = _timestamp(start)
    end_dt = _timestamp(end)
    if start_dt is None or end_dt is None:
        return None
    duration = (end_dt - start_dt).total_seconds() * 1000
    if duration < 0:
        if flags is not None:
            flags.append("clock_skew")
        return None
    return round(duration)


def _non_negative_int(value: Any, flags: list[str], field: str) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        flags.append(f"invalid_{field}")
        return None
    if parsed < 0:
        flags.append(f"negative_{field}")
        return None
    return parsed


def normalize_context_tokens(
    *,
    input_tokens: int | None,
    cache_read_tokens: int | None,
    cache_creation_tokens: int | None,
    input_token_semantics: str,
) -> int | None:
    """Normalize provider input semantics without double-counting cache tokens."""
    if input_tokens is None:
        return None
    if input_token_semantics == "includes_cache":  # noqa: S105 — accounting mode
        return input_tokens
    if input_token_semantics == "excludes_cache":  # noqa: S105 — accounting mode
        return input_tokens + (cache_read_tokens or 0) + (cache_creation_tokens or 0)
    return None


def _input_work(row: dict[str, Any]) -> int | None:
    if str(row.get("usage_source") or "").startswith("claude."):
        semantics = "excludes_cache"
    else:
        semantics = row.get("input_token_semantics") or "unknown"
    return normalize_context_tokens(
        input_tokens=row.get("input_tokens"),
        cache_read_tokens=row.get("cache_read_tokens"),
        cache_creation_tokens=row.get("cache_creation_tokens"),
        input_token_semantics=semantics,
    )


def _event_sort_key(event: dict[str, Any]) -> tuple:
    return (
        str(event.get("event_time") or ""),
        str(event.get("source") or ""),
        int(event.get("source_sequence") or 0),
        str(event.get("event_id") or ""),
    )


def project_turn(events: Iterable[TelemetryEvent | dict[str, Any]]) -> dict[str, Any]:
    """Build a deterministic turn projection from an unordered event set."""
    ordered = sorted((_as_dict(event) for event in events), key=_event_sort_key)
    if not ordered:
        raise ValueError("cannot project an empty turn")

    turn_ids = {str(event.get("turn_id") or "") for event in ordered}
    if len(turn_ids) != 1 or "" in turn_ids:
        raise ValueError("all events must have one non-empty turn_id")
    turn_id = next(iter(turn_ids))

    turn: dict[str, Any] = {
        "turn_id": turn_id,
        "session_id": next((e.get("session_id") for e in ordered if e.get("session_id")), None),
        "task_id": turn_id,
        "gateway_node_id": next(
            (e.get("node_id") for e in ordered if e.get("source") == "gateway"), None
        ),
        "execution_node_id": next(
            (
                e.get("node_id")
                for e in ordered
                if e.get("event_name") in ("invocation.started", "process.spawned")
            ),
            None,
        ),
        "backend": next((e.get("backend") for e in ordered if e.get("backend")), None),
        "backend_session_id_start": None,
        "backend_session_id_end": None,
        "requested_model": None,
        "observed_models": sorted({e["model"] for e in ordered if e.get("model")}),
        "started_at": None,
        "ended_at": None,
        "final_status": "queued",
        "timeout_status": "none",
        "final_exit_code": None,
        "final_invocation_id": None,
        "metrics": {},
        "coverage": {},
        "data_quality": [],
        "projection_version": PROJECTION_VERSION,
    }
    invocations: dict[str, dict[str, Any]] = {}
    processes: dict[str, dict[str, Any]] = {}
    process_links: set[tuple[str, str, str]] = set()
    model_requests: dict[str, dict[str, Any]] = {}
    tool_ids: dict[str, set[str]] = {}
    tool_events: list[dict[str, Any]] = []
    subagent_ids: dict[str, set[str]] = {}
    session_usage_events: list[dict[str, Any]] = []
    turn_flags: list[str] = []
    timeout_kinds: list[str] = []

    for event in ordered:
        name = event.get("event_name")
        attrs = event.get("attributes") or {}
        invocation_id = event.get("invocation_id")
        event_time = event.get("event_time")

        if name == "turn.accepted":
            turn["task_id"] = attrs.get("task_id") or turn_id
        elif name == "turn.started" and turn["started_at"] is None:
            turn["started_at"] = event_time
            turn["backend_session_id_start"] = attrs.get("backend_session_id_start")
        elif name == "turn.timeout_requested":
            timeout_kinds.append(str(attrs.get("timeout_kind") or "gateway_timeout"))
        elif name == "turn.completed":
            turn["ended_at"] = event_time
            turn["final_status"] = attrs.get("status") or "unknown"
            turn["timeout_status"] = attrs.get("timeout_status") or (
                next(iter(timeout_kinds))
                if len(timeout_kinds) == 1
                else "multiple"
                if timeout_kinds
                else "none"
            )
            turn["final_exit_code"] = attrs.get("exit_code")
            turn["final_invocation_id"] = invocation_id
            turn["backend_session_id_end"] = attrs.get("backend_session_id_end")
        elif name == "telemetry.coverage":
            area = str(attrs.get("area") or "unknown")
            turn["coverage"][area] = {
                "coverage": attrs.get("coverage") or "unknown",
                "reason_code": attrs.get("reason_code"),
                "adapter_version": attrs.get("adapter_version"),
            }

        if invocation_id:
            invocation = invocations.setdefault(
                invocation_id,
                {
                    "invocation_id": invocation_id,
                    "turn_id": turn_id,
                    "parent_invocation_id": None,
                    "retry_of_invocation_id": None,
                    "duplicate_of_invocation_id": None,
                    "attempt": 1,
                    "spawn_reason": "unknown",
                    "action": "unknown",
                    "node_id": event.get("node_id"),
                    "backend": event.get("backend") or turn["backend"] or "unknown",
                    "requested_model": None,
                    "observed_model": event.get("model"),
                    "process_instance_id": None,
                    "pid": None,
                    "process_started_at": None,
                    "started_at": None,
                    "ended_at": None,
                    "status": "created",
                    "timeout_kind": None,
                    "exit_code": None,
                    "signal": None,
                    "retry_reason": None,
                    "model_request_count": None,
                    "tool_call_count": None,
                    "subagent_count": None,
                    "usage": {},
                    "coverage": {},
                    "data_quality": [],
                },
            )
            if event.get("model"):
                invocation["observed_model"] = event.get("model")
                # The model carried on our own launch events is the model we
                # REQUESTED for this invocation (resolve_model output). Record it
                # so a turn with no provider-reported model is still honest about
                # what was asked, instead of leaving the field dead-None.
                if name in ("invocation.created", "invocation.started"):
                    invocation["requested_model"] = event.get("model")
                    if turn["requested_model"] is None:
                        turn["requested_model"] = event.get("model")

            if name == "invocation.created":
                invocation.update(
                    {
                        "attempt": int(attrs.get("attempt") or 1),
                        "spawn_reason": attrs.get("spawn_reason") or "unknown",
                        "action": attrs.get("action") or "unknown",
                        "parent_invocation_id": attrs.get("parent_invocation_id"),
                        "retry_of_invocation_id": attrs.get("retry_of_invocation_id"),
                    }
                )
            elif name == "invocation.started":
                invocation["started_at"] = event_time
                invocation["status"] = "running"
            elif name == "invocation.retry_scheduled":
                invocation["retry_reason"] = attrs.get("retry_reason")
            elif name == "invocation.duplicate_detected":
                invocation["duplicate_of_invocation_id"] = attrs.get("duplicate_of_invocation_id")
            elif name == "invocation.completed":
                invocation["ended_at"] = event_time
                invocation["status"] = attrs.get("status") or "unknown"
                invocation["exit_code"] = attrs.get("exit_code")
            elif name in ("process.timeout_detected", "turn.timeout_requested"):
                invocation["timeout_kind"] = attrs.get("timeout_kind") or "unknown"

        if name == "process.spawned":
            process_instance_id = str(attrs.get("process_instance_id") or "")
            if process_instance_id:
                process = processes.setdefault(
                    process_instance_id,
                    {
                        "process_instance_id": process_instance_id,
                        "node_id": event.get("node_id"),
                        "pid": event.get("pid"),
                        "parent_process_instance_id": attrs.get("parent_process_instance_id"),
                        "process_role": attrs.get("process_role") or "unknown",
                        "backend": event.get("backend"),
                        "executable_name": attrs.get("executable_name"),
                        "started_at": event_time,
                        "ended_at": None,
                        "exit_code": None,
                        "signal": None,
                        "status": "running",
                        "data_quality": [],
                    },
                )
                if invocation_id:
                    process_links.add((invocation_id, process_instance_id, "owns"))
                    invocation = invocations[invocation_id]
                    if invocation["process_instance_id"] is None:
                        invocation["process_instance_id"] = process_instance_id
                        invocation["pid"] = event.get("pid")
                        invocation["process_started_at"] = event_time
        elif name in ("process.exited", "process.exit_unknown"):
            process_instance_id = str(attrs.get("process_instance_id") or "")
            if process_instance_id:
                process = processes.setdefault(
                    process_instance_id,
                    {
                        "process_instance_id": process_instance_id,
                        "node_id": event.get("node_id"),
                        "pid": event.get("pid"),
                        "parent_process_instance_id": None,
                        "process_role": "unknown",
                        "backend": event.get("backend"),
                        "executable_name": None,
                        "started_at": None,
                        "ended_at": None,
                        "exit_code": None,
                        "signal": None,
                        "status": "unknown",
                        "data_quality": ["missing_process_spawn"],
                    },
                )
                process["ended_at"] = event_time
                process["exit_code"] = attrs.get("exit_code")
                process["signal"] = attrs.get("signal")
                process["status"] = "exited" if name == "process.exited" else "unknown"

        if name.startswith("tool.call.") and invocation_id and event.get("tool_call_id"):
            tool_ids.setdefault(invocation_id, set()).add(str(event["tool_call_id"]))
            tool_events.append(
                {
                    "invocation_id": invocation_id,
                    "tool_call_id": str(event["tool_call_id"]),
                    "event_name": name,
                    "event_time": event_time,
                    "source_sequence": event.get("source_sequence"),
                }
            )
        if name.startswith("subagent.") and invocation_id and event.get("subagent_id"):
            subagent_ids.setdefault(invocation_id, set()).add(str(event["subagent_id"]))

        if (
            name
            in (
                "model.request.started",
                "model.request.usage",
                "model.request.completed",
                "model.request.failed",
            )
            and invocation_id
        ):
            granularity = attrs.get("usage_granularity") or "request"
            model_request_id = event.get("model_request_id")
            if not model_request_id and granularity != "request":
                model_request_id = f"{invocation_id}:usage:aggregate"
            if not model_request_id:
                turn_flags.append("model_request_id_missing")
                continue

            request = model_requests.setdefault(
                str(model_request_id),
                {
                    "model_request_id": str(model_request_id),
                    "invocation_id": invocation_id,
                    "turn_id": turn_id,
                    "sequence": int(attrs.get("sequence") or 0),
                    "provider_request_id": attrs.get("provider_request_id"),
                    "model": event.get("model"),
                    "work_category": attrs.get("work_category") or "unknown",
                    "started_at": None,
                    "ended_at": None,
                    "status": None,
                    "input_tokens": None,
                    "output_tokens": None,
                    "cache_read_tokens": None,
                    "cache_creation_tokens": None,
                    "reasoning_tokens": None,
                    "context_tokens": None,
                    "context_window_tokens": None,
                    "input_token_semantics": attrs.get("input_token_semantics") or "unknown",
                    "usage_granularity": granularity,
                    "usage_source": attrs.get("usage_source"),
                    "usage_coverage": attrs.get("usage_coverage") or "partial",
                    "is_duplicate": False,
                    "data_quality": [],
                },
            )
            flags = request["data_quality"]
            if name == "model.request.started":
                request["started_at"] = event_time
                request["status"] = "running"
            elif name == "model.request.usage":
                if attrs.get("usage_source") == "claude.assistant.live" and request[
                    "usage_source"
                ] in (
                    "claude.result.usage",
                    "claude.assistant.message.usage",
                ):
                    # Buffered live usage has lower authority, even with a later timestamp.
                    continue
                request["model"] = event.get("model") or request["model"]
                if request["started_at"] is None:
                    request["started_at"] = event_time
                for field in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_creation_tokens",
                    "reasoning_tokens",
                    "context_tokens",
                    "context_window_tokens",
                ):
                    request[field] = _non_negative_int(attrs.get(field), flags, field)
                request["input_token_semantics"] = (
                    attrs.get("input_token_semantics") or request["input_token_semantics"]
                )
                claude_aggregate = (
                    str(attrs.get("usage_source") or "").startswith("claude.")
                    and granularity != "request"
                )
                if claude_aggregate:
                    # v1 labels are wrong, and invocation sums cannot recover a
                    # request context. Never promote legacy aggregates to context.
                    if attrs.get("adapter_version") != "claude-stream-json-v2":
                        request["context_tokens"] = None
                    request["context_entry_tokens"] = _non_negative_int(
                        attrs.get("context_entry_tokens"), flags, "context_entry_tokens"
                    )
                if request["context_tokens"] is None and not claude_aggregate:
                    request["context_tokens"] = normalize_context_tokens(
                        input_tokens=request["input_tokens"],
                        cache_read_tokens=request["cache_read_tokens"],
                        cache_creation_tokens=request["cache_creation_tokens"],
                        input_token_semantics=request["input_token_semantics"],
                    )
                reported_cost = attrs.get("provider_reported_cost_usd")
                request["provider_reported_cost_usd"] = (
                    float(reported_cost)
                    if type(reported_cost) in (int, float)
                    and 0 <= reported_cost <= 2**63 - 1
                    and math.isfinite(reported_cost)
                    else None
                )
                cumulative = attrs.get("sdk_cumulative_cost_usd")
                request["sdk_cumulative_cost_usd"] = (
                    float(cumulative)
                    if type(cumulative) in (int, float)
                    and 0 <= cumulative <= 2**63 - 1
                    and math.isfinite(cumulative)
                    else None
                )
                request["usage_granularity"] = granularity
                request["usage_source"] = attrs.get("usage_source")
                request["usage_coverage"] = attrs.get("usage_coverage") or "partial"
            elif name == "model.request.completed":
                request["ended_at"] = event_time
                request["status"] = attrs.get("status") or "success"
            elif name == "model.request.failed":
                request["ended_at"] = event_time
                request["status"] = "failed"

        if name == "model.session_usage" and invocation_id:
            session_usage_events.append(
                {
                    "event_time": event_time,
                    "invocation_id": invocation_id,
                    "attributes": attrs,
                }
            )

        if name == "process.timeout_detected":
            timeout_kinds.append(str(attrs.get("timeout_kind") or "backend_timeout"))

    if turn["started_at"] is None:
        starts = [
            e.get("event_time")
            for e in ordered
            if e.get("event_name") in ("invocation.started", "process.spawned")
        ]
        if starts:
            turn["started_at"] = starts[0]
            turn_flags.append("turn_start_inferred")
    if turn["final_status"] == "queued" and turn["started_at"] is not None:
        turn["final_status"] = "running"
    if turn["ended_at"] is None and turn["final_status"] not in ("queued", "running"):
        turn["ended_at"] = ordered[-1].get("event_time")
        turn_flags.append("turn_end_inferred")
    if (
        turn["final_status"] not in ("queued", "running")
        and not turn["final_invocation_id"]
        and invocations
    ):
        latest = max(
            invocations.values(),
            key=lambda row: (
                row.get("ended_at") or row.get("started_at") or "",
                row.get("attempt") or 0,
                row["invocation_id"],
            ),
        )
        turn["final_invocation_id"] = latest["invocation_id"]
        if turn["final_exit_code"] is None:
            turn["final_exit_code"] = latest.get("exit_code")
        turn_flags.append("final_invocation_inferred")

    request_rows = [
        row
        for row in model_requests.values()
        if row["usage_granularity"] == "request" and not row["is_duplicate"]
    ]
    all_usage_rows = [row for row in model_requests.values() if not row["is_duplicate"]]
    usage_rows = request_rows if request_rows else all_usage_rows
    if all_usage_rows:
        turn["observed_models"] = sorted(
            {row["model"] for row in all_usage_rows if row.get("model")}
        )
    for invocation_id, invocation in invocations.items():
        _duration_ms(
            invocation.get("started_at"),
            invocation.get("ended_at"),
            flags=invocation["data_quality"],
        )
        request_count = sum(1 for row in request_rows if row["invocation_id"] == invocation_id)
        invocation["model_request_count"] = request_count if request_count else None
        if invocation_id in tool_ids:
            invocation["tool_call_count"] = len(tool_ids[invocation_id])
        if invocation_id in subagent_ids:
            invocation["subagent_count"] = len(subagent_ids[invocation_id])
        invocation_usage = [row for row in usage_rows if row["invocation_id"] == invocation_id]
        invocation["usage"] = _usage_totals(invocation_usage)

    metrics = _turn_metrics(
        turn=turn,
        invocations=list(invocations.values()),
        usage_rows=usage_rows,
        request_rows=request_rows,
        tool_ids=tool_ids,
        tool_events=tool_events,
        subagent_ids=subagent_ids,
        timeout_kinds=timeout_kinds,
        coverage=turn["coverage"],
        all_usage_rows=all_usage_rows,
        session_usage_events=session_usage_events,
        event_count=len(ordered),
        flags=turn_flags,
    )
    metrics["compactions"] = []
    for event in ordered:
        if event.get("event_name") != "context.compacted":
            continue
        attrs = event.get("attributes") or {}
        before, after = attrs.get("before_tokens"), attrs.get("after_tokens")
        if (
            type(before) is not int
            or not 0 <= before <= 2**63 - 1
            or (after is not None and (type(after) is not int or not 0 <= after <= 2**63 - 1))
        ):
            turn_flags.append("invalid_compaction_context")
            continue
        trigger = attrs.get("trigger")
        metrics["compactions"].append(
            {
                "event_id": event.get("event_id"),
                "before_tokens": before,
                "after_tokens": after,
                "trigger": trigger if trigger in ("auto", "manual") else "unknown",
                "observed_at": event.get("event_time"),
            }
        )
    metrics["compactions"] = metrics["compactions"][-32:]
    turn["metrics"] = metrics
    turn["data_quality"] = sorted(set(turn_flags))

    return {
        "turn": turn,
        "invocations": sorted(
            invocations.values(), key=lambda row: (row["attempt"], row["invocation_id"])
        ),
        "processes": sorted(processes.values(), key=lambda row: row["process_instance_id"]),
        "process_links": [
            {
                "invocation_id": invocation_id,
                "process_instance_id": process_instance_id,
                "relationship": relationship,
            }
            for invocation_id, process_instance_id, relationship in sorted(process_links)
        ],
        "model_requests": sorted(
            model_requests.values(),
            key=lambda row: (row["invocation_id"], row["sequence"], row["model_request_id"]),
        ),
    }


def _usage_totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    fields = (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "reasoning_tokens",
        "context_tokens",
        "context_window_tokens",
    )
    return {
        field: sum(row[field] or 0 for row in rows)
        if any(row[field] is not None for row in rows)
        else None
        for field in fields
    }


def _turn_metrics(
    *,
    turn: dict[str, Any],
    invocations: list[dict[str, Any]],
    usage_rows: list[dict[str, Any]],
    request_rows: list[dict[str, Any]],
    tool_ids: dict[str, set[str]],
    tool_events: list[dict[str, Any]],
    subagent_ids: dict[str, set[str]],
    timeout_kinds: list[str],
    coverage: dict[str, dict[str, Any]],
    all_usage_rows: list[dict[str, Any]],
    session_usage_events: list[dict[str, Any]],
    event_count: int,
    flags: list[str],
) -> dict[str, Any]:
    usage = _usage_totals(usage_rows)
    aggregate_rows = [row for row in all_usage_rows if row["usage_granularity"] != "request"]
    aggregate_usage = _usage_totals(aggregate_rows)
    request_work: list[int] = []
    all_work_known = bool(usage_rows)
    for row in usage_rows:
        if _input_work(row) is None:
            all_work_known = False
            continue
        request_work.append(
            (_input_work(row) or 0) + (row["output_tokens"] or 0) + (row["reasoning_tokens"] or 0)
        )
    total_token_work = sum(request_work) if all_work_known else None
    duplicate_invocation_ids = {
        invocation["invocation_id"]
        for invocation in invocations
        if invocation["duplicate_of_invocation_id"]
    }
    deduplicated_work_values: list[int] = []
    deduplicated_work_known = bool(usage_rows)
    for row in usage_rows:
        if row["invocation_id"] in duplicate_invocation_ids:
            continue
        if _input_work(row) is None:
            deduplicated_work_known = False
            continue
        deduplicated_work_values.append(
            (_input_work(row) or 0) + (row["output_tokens"] or 0) + (row["reasoning_tokens"] or 0)
        )
    deduplicated_total_token_work = (
        sum(deduplicated_work_values) if deduplicated_work_known else None
    )
    work_amplification = None
    if request_rows and total_token_work is not None and request_work:
        largest = max(request_work)
        work_amplification = round(total_token_work / largest, 4) if largest else None

    request_contexts = [
        row["context_tokens"] for row in request_rows if row.get("context_tokens") is not None
    ]
    ordered_usage = sorted(
        all_usage_rows, key=lambda row: (row["started_at"] or "", row["sequence"])
    )
    entry_context = None
    if ordered_usage:
        entry_context = ordered_usage[0].get("context_entry_tokens")
        if entry_context is None:
            entry_context = ordered_usage[0]["context_tokens"]
    final_invocation = turn.get("final_invocation_id")
    final_requests = (
        [row for row in ordered_usage if row["invocation_id"] == final_invocation]
        if final_invocation
        else ordered_usage
    )
    exit_context = final_requests[-1]["context_tokens"] if final_requests else None
    context_window = final_requests[-1].get("context_window_tokens") if final_requests else None

    cache_ratio = None
    context_total = sum(_input_work(row) or 0 for row in usage_rows) if usage_rows else None
    cache_total = usage.get("cache_read_tokens")
    if context_total and cache_total is not None:
        cache_ratio = cache_total / context_total
        if cache_ratio > 1:
            flags.append("cache_read_ratio_out_of_range")
            cache_ratio = None

    retry_reasons: dict[str, int] = {}
    invocations_by_id = {invocation["invocation_id"]: invocation for invocation in invocations}
    for invocation in invocations:
        if invocation["spawn_reason"] in ("retry", "session_recreate"):
            retry_source = invocations_by_id.get(invocation.get("retry_of_invocation_id") or "")
            reason = (
                invocation.get("retry_reason")
                or (retry_source or {}).get("retry_reason")
                or invocation["spawn_reason"]
            )
            retry_reasons[reason] = retry_reasons.get(reason, 0) + 1

    invocation_durations: list[int] = []
    for invocation in invocations:
        duration = _duration_ms(
            invocation.get("started_at"),
            invocation.get("ended_at"),
            flags=invocation["data_quality"],
        )
        if duration is not None:
            invocation_durations.append(duration)
    active_invocation_time_ms = sum(invocation_durations) if invocation_durations else None
    wall_time_ms = _duration_ms(turn.get("started_at"), turn.get("ended_at"), flags=flags)
    parallelism_factor = (
        round(active_invocation_time_ms / wall_time_ms, 6)
        if active_invocation_time_ms is not None and wall_time_ms
        else None
    )

    timeout_counts = {
        "gateway": 0,
        "inactivity": 0,
        "http": 0,
        "backend": 0,
    }
    for kind in timeout_kinds:
        lowered = kind.lower()
        if "gateway" in lowered:
            category = "gateway"
        elif "inactivity" in lowered:
            category = "inactivity"
        elif "http" in lowered:
            category = "http"
        else:
            category = "backend"
        timeout_counts[category] += 1

    request_times_by_invocation: dict[str, list[datetime]] = {}
    for request in request_rows:
        timestamp = _timestamp(request.get("started_at"))
        if timestamp is not None:
            request_times_by_invocation.setdefault(request["invocation_id"], []).append(timestamp)
    tool_times_by_invocation: dict[str, list[datetime]] = {}
    seen_tool_starts: set[tuple[str, str]] = set()
    for tool_event in tool_events:
        key = (tool_event["invocation_id"], tool_event["tool_call_id"])
        if tool_event["event_name"] == "tool.call.started":
            seen_tool_starts.add(key)
        elif key in seen_tool_starts:
            continue
        timestamp = _timestamp(tool_event.get("event_time"))
        if timestamp is not None:
            tool_times_by_invocation.setdefault(tool_event["invocation_id"], []).append(timestamp)
    tool_loop_rounds = 0
    for invocation_id, request_times in request_times_by_invocation.items():
        ordered_times = sorted(request_times)
        tool_times = tool_times_by_invocation.get(invocation_id, [])
        for left, right in zip(ordered_times, ordered_times[1:]):
            if any(left <= tool_time <= right for tool_time in tool_times):
                tool_loop_rounds += 1

    tools_coverage = (coverage.get("tools") or {}).get("coverage")
    tool_call_count = (
        len(set().union(*tool_ids.values()))
        if tool_ids
        else 0
        if tools_coverage == "complete"
        else None
    )
    subagents_coverage = (coverage.get("subagents") or {}).get("coverage")
    subagent_count = (
        len(set().union(*subagent_ids.values()))
        if subagent_ids
        else 0
        if subagents_coverage == "complete"
        else None
    )
    tokens_per_tool_call = (
        round(total_token_work / tool_call_count, 6)
        if total_token_work is not None and tool_call_count
        else None
    )
    cache_creation_ratio = (
        usage["cache_creation_tokens"] / context_total
        if context_total and usage.get("cache_creation_tokens") is not None
        else None
    )
    if cache_creation_ratio is not None and not 0 <= cache_creation_ratio <= 1:
        flags.append("cache_creation_ratio_out_of_range")
        cache_creation_ratio = None

    unattributed_token_count = sum(
        ((_input_work(row) or 0) + (row["output_tokens"] or 0) + (row["reasoning_tokens"] or 0))
        for row in aggregate_rows
        if any(
            row[field] is not None
            for field in ("context_tokens", "output_tokens", "reasoning_tokens")
        )
    )
    if not aggregate_rows:
        unattributed_token_count = 0 if usage_rows else None

    token_work_by_category: dict[str, int] = {}
    category_complete = True
    for row in usage_rows:
        if _input_work(row) is None:
            category_complete = False
            continue
        category = row.get("work_category") or "unknown"
        token_work_by_category[category] = (
            token_work_by_category.get(category, 0)
            + (_input_work(row) or 0)
            + (row["output_tokens"] or 0)
            + (row["reasoning_tokens"] or 0)
        )
    if not category_complete and not token_work_by_category:
        token_work_by_category = {}

    uncached_input_tokens = None
    if usage.get("input_tokens") is not None:
        uncached_input_tokens = max(
            0,
            sum(
                max(
                    0,
                    row["input_tokens"]
                    - (row.get("cache_read_tokens") or 0)
                    - (row.get("cache_creation_tokens") or 0),
                )
                if row.get("input_token_semantics") == "includes_cache"
                and not str(row.get("usage_source") or "").startswith("claude.")
                else (row.get("input_tokens") or 0)
                for row in usage_rows
                if row.get("input_tokens") is not None
            ),
        )

    latest_session_usage: dict[str, Any] = {}
    if session_usage_events:
        latest_session_usage = (
            max(
                session_usage_events,
                key=lambda row: (row.get("event_time") or "", row.get("invocation_id") or ""),
            ).get("attributes")
            or {}
        )

    def _session_int(key: str) -> int | None:
        return _non_negative_int(latest_session_usage.get(key), flags, key)

    session_cumulative_input = _session_int("input_tokens")
    session_cumulative_cache = _session_int("cache_read_tokens")
    session_cumulative_output = _session_int("output_tokens")
    session_cumulative_reasoning = _session_int("reasoning_tokens")
    session_cumulative_total = _session_int("total_tokens")
    if session_cumulative_total is None and session_cumulative_input is not None:
        session_cumulative_total = (
            session_cumulative_input
            + (session_cumulative_output or 0)
            + (session_cumulative_reasoning or 0)
        )
    if latest_session_usage.get("context_window_tokens") is not None:
        context_window = (
            _non_negative_int(
                latest_session_usage.get("context_window_tokens"),
                flags,
                "context_window_tokens",
            )
            or context_window
        )

    context_used_ratio = (
        round(exit_context / context_window, 6)
        if exit_context is not None and context_window
        else None
    )

    supported_coverage = [
        details for details in coverage.values() if details.get("coverage") != "unsupported"
    ]
    observed_coverage = [
        details
        for details in supported_coverage
        if details.get("coverage") in ("complete", "aggregate_only", "partial")
    ]
    coverage_score = (
        round(100 * len(observed_coverage) / len(supported_coverage), 2)
        if supported_coverage
        else None
    )

    return {
        **usage,
        "uncached_input_tokens": uncached_input_tokens,
        "provider_reported_cost_usd": (
            round(sum(row["provider_reported_cost_usd"] for row in usage_rows), 8)
            if usage_rows
            and all(row.get("provider_reported_cost_usd") is not None for row in usage_rows)
            else None
        ),
        "sdk_cumulative_cost_usd": final_requests[-1].get("sdk_cumulative_cost_usd")
        if final_requests
        else None,
        "aggregate_input_tokens": aggregate_usage.get("input_tokens"),
        "aggregate_output_tokens": aggregate_usage.get("output_tokens"),
        "aggregate_cache_read_tokens": aggregate_usage.get("cache_read_tokens"),
        "aggregate_reasoning_tokens": aggregate_usage.get("reasoning_tokens"),
        "session_cumulative_input_tokens": session_cumulative_input,
        "session_cumulative_output_tokens": session_cumulative_output,
        "session_cumulative_cache_read_tokens": session_cumulative_cache,
        "session_cumulative_reasoning_tokens": session_cumulative_reasoning,
        "session_cumulative_total_tokens": session_cumulative_total,
        "rate_limit_primary_used_percent": latest_session_usage.get(
            "rate_limit_primary_used_percent"
        ),
        "rate_limit_primary_window_minutes": latest_session_usage.get(
            "rate_limit_primary_window_minutes"
        ),
        "rate_limit_primary_resets_at": latest_session_usage.get("rate_limit_primary_resets_at"),
        "rate_limit_secondary_used_percent": latest_session_usage.get(
            "rate_limit_secondary_used_percent"
        ),
        "rate_limit_secondary_window_minutes": latest_session_usage.get(
            "rate_limit_secondary_window_minutes"
        ),
        "rate_limit_secondary_resets_at": latest_session_usage.get(
            "rate_limit_secondary_resets_at"
        ),
        "rate_limit_plan_type": latest_session_usage.get("rate_limit_plan_type"),
        "rate_limit_reached_type": latest_session_usage.get("rate_limit_reached_type"),
        "peak_context_tokens": max(request_contexts) if request_contexts else None,
        "context_window_tokens": context_window,
        "context_used_ratio": context_used_ratio,
        "context_remaining_tokens": (
            max(0, context_window - exit_context)
            if context_window is not None and exit_context is not None
            else None
        ),
        "total_token_work": total_token_work,
        "raw_total_token_work": total_token_work,
        "deduplicated_total_token_work": deduplicated_total_token_work,
        "work_amplification": work_amplification,
        "turn_entry_context_tokens": entry_context,
        "turn_exit_context_tokens": exit_context,
        "intra_turn_context_growth": (
            exit_context - entry_context
            if entry_context is not None and exit_context is not None
            else None
        ),
        "context_growth_between_turns": None,
        "context_discontinuity_reason": (
            "backend_session_identity_unavailable" if turn.get("session_id") else "no_session"
        ),
        "invocations_per_turn": sum(
            1 for invocation in invocations if not invocation["duplicate_of_invocation_id"]
        ),
        "model_request_count": len(request_rows) if request_rows else None,
        "tool_call_count": tool_call_count,
        "subagent_count": subagent_count,
        "retry_count": sum(retry_reasons.values()),
        "retry_reasons": dict(sorted(retry_reasons.items())),
        "failed_invocation_count": sum(
            1 for invocation in invocations if invocation["status"] == "failed"
        ),
        "duplicate_invocation_count": sum(
            1 for invocation in invocations if invocation["duplicate_of_invocation_id"]
        ),
        "active_invocation_time_ms": active_invocation_time_ms,
        "parallelism_factor": parallelism_factor,
        "timeout_count": sum(timeout_counts.values()),
        "timeout_counts": timeout_counts,
        "tool_loop_rounds": (
            tool_loop_rounds
            if request_rows and (tool_events or tools_coverage == "complete")
            else None
        ),
        "tokens_per_tool_call": tokens_per_tool_call,
        "cache_creation_ratio": (
            round(cache_creation_ratio, 6) if cache_creation_ratio is not None else None
        ),
        "unattributed_token_count": unattributed_token_count,
        "token_work_by_category": dict(sorted(token_work_by_category.items())),
        "coverage_score": coverage_score,
        "cache_read_ratio": round(cache_ratio, 6) if cache_ratio is not None else None,
        "output_to_input_ratio": (
            round(usage["output_tokens"] / context_total, 6)
            if context_total and usage.get("output_tokens") is not None
            else None
        ),
        "wall_time_ms": wall_time_ms,
        "telemetry_event_count": event_count,
        "metric_quality": (
            "request" if request_rows else "aggregate_only" if usage_rows else "unavailable"
        ),
    }
