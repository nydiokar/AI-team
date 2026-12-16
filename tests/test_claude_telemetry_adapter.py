"""Tests for the Claude stream-json telemetry adapter (M3).

All tests use sanitised fixtures or inline NDJSON strings — no real Claude CLI
is spawned and no paid API is called.  The test cost guard (AI_TEAM_TEST_MODE)
is always active.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.core.telemetry import TelemetryContext
from src.core.telemetry_adapters.claude_stream_json import (
    ADAPTER_VERSION,
    ClaudeStreamJsonAdapter,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "telemetry" / "claude"


def _ctx(**kwargs) -> TelemetryContext:
    defaults = dict(
        turn_id="turn_claude_test",
        invocation_id="inv_claude_test",
        node_id="node-a",
        session_id="session-a",
        backend="claude",
        model="claude-opus-4",
    )
    defaults.update(kwargs)
    return TelemetryContext(**defaults)


def _adapter(**kwargs) -> ClaudeStreamJsonAdapter:
    return ClaudeStreamJsonAdapter(
        _ctx(**kwargs),
        emitter_process_instance_id="proc_test",
    )


def _events_from_ndjson(ndjson: str, **kwargs) -> list:
    adapter = _adapter(**kwargs)
    events = adapter.coverage_events()
    for line in ndjson.splitlines():
        events.extend(adapter.consume_line(line))
    events.extend(adapter.flush_pending_usage())
    return events


def _events_from_fixture(name: str) -> list:
    return _events_from_ndjson((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def test_live_usage_replaces_message_snapshots_and_final_aggregate():
    from src.core.telemetry_projection import project_turn

    adapter = _adapter()
    events = adapter.observe_assistant_usage({"input_tokens": 100, "output_tokens": 5}, "m1")
    assert events[0].attributes["usage_coverage"] == "partial"
    events += adapter.observe_assistant_usage({"input_tokens": 100, "output_tokens": 8}, "m1")
    events += adapter.observe_assistant_usage({"input_tokens": 200, "output_tokens": 10}, "m2")
    projection = project_turn(events)
    assert len(projection["model_requests"]) == 1
    assert projection["model_requests"][0]["input_tokens"] == 300
    assert projection["model_requests"][0]["output_tokens"] == 18
    events += adapter.consume_line(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 310,
                    "output_tokens": 20,
                },
            }
        )
    )
    final = project_turn(events)
    assert len(final["model_requests"]) == 1
    assert final["model_requests"][0]["input_tokens"] == 310
    assert final["model_requests"][0]["output_tokens"] == 20


def test_live_usage_requires_bounded_identity_and_valid_counters():
    adapter = _adapter()
    assert adapter.observe_assistant_usage({"input_tokens": 10}, "") == []
    assert adapter.observe_assistant_usage({"input_tokens": 10}, "x" * 513) == []
    assert adapter.observe_assistant_usage({"input_tokens": -1}, "bad") == []
    assert adapter.observe_assistant_usage({"input_tokens": True}, "bad") == []
    assert adapter.observe_assistant_usage({"input_tokens": "secret"}, "bad") == []
    assert adapter.observe_assistant_usage({"input_tokens": 2**63 - 1}, "max")
    assert adapter.observe_assistant_usage({"input_tokens": 1}, "overflow") == []


def test_truncated_stream_keeps_all_identified_assistant_usage():
    events = _events_from_ndjson(
        "\n".join(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "id": message_id,
                        "usage": {
                            "input_tokens": count,
                            "output_tokens": 2,
                        },
                    },
                }
            )
            for message_id, count in [("m1", 100), ("m1", 100), ("m2", 200)]
        )
    )
    usage = [e for e in events if e.event_name == "model.request.usage"]
    assert len(usage) == 1
    assert usage[0].attributes["input_tokens"] == 300
    assert usage[0].attributes["output_tokens"] == 4
    assert usage[0].attributes["context_tokens"] == 200
    assert usage[0].attributes["usage_coverage"] == "partial"


def test_live_usage_persists_and_late_replay_cannot_double_final_totals(tmp_path):
    from src.control.db import MeshDB
    from src.control.telemetry_store import TelemetryStore

    db = MeshDB(str(tmp_path / "usage.db"))
    store = TelemetryStore(db)
    adapter = _adapter()
    interim = adapter.observe_assistant_usage({"input_tokens": 100, "output_tokens": 5}, "m1")
    store.insert_events(interim)
    assert db.get_session_token_totals(["session-a"])["session-a"]["total"] == 105
    final = adapter.consume_line(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 300,
                    "output_tokens": 20,
                },
            }
        )
    )
    store.insert_events(final)
    # Simulate a late upload/replay arriving after the authoritative result.
    store.insert_events(interim)
    assert len(store.get_model_requests("turn_claude_test")) == 1
    assert db.get_session_token_totals(["session-a"])["session-a"]["total"] == 320


def test_backend_wires_interim_usage_into_driver_before_return(monkeypatch):
    from types import SimpleNamespace

    from src.backends.claude_code import ClaudeCodeBackend
    from src.backends.claude_driver import TurnOutcome
    from src.core.interfaces import Session, SessionStatus
    from src.core.turn_liveness import turn_control

    monkeypatch.setattr("src.core.test_guard.assert_live_calls_allowed", lambda *_: None)
    backend = ClaudeCodeBackend()
    sink = MagicMock()
    session = Session(
        session_id="session-a",
        backend="claude",
        repo_path="",
        status=SessionStatus.IDLE,
        created_at="",
        updated_at="",
        last_user_message="work",
    )

    def send(message, **kwargs):
        kwargs["usage_cb"]({"input_tokens": 100, "output_tokens": 5}, "m1")
        assert sink.emit_deferred.call_count == 1
        return TurnOutcome(output="done", backend_session_id="native", raw_ndjson="")

    monkeypatch.setattr(
        backend._driver, "_get_or_create", lambda *a, **kw: SimpleNamespace(send=send)
    )
    result = backend.create_session(
        session, turn=turn_control("wire-test"), telemetry_context=_ctx(), telemetry_sink=sink
    )
    assert result.success
    assert sink.emit_deferred.call_args.args[0].attributes["input_tokens"] == 100


# ---------------------------------------------------------------------------
# Coverage declarations
# ---------------------------------------------------------------------------


def test_coverage_events_declare_correct_areas():
    events = _adapter().coverage_events()
    areas = {e.attributes["area"] for e in events if e.event_name == "telemetry.coverage"}
    assert "usage" in areas
    assert "tools" in areas
    assert "subagents" in areas
    assert "hook_integration" in areas


def test_coverage_usage_is_aggregate_only():
    events = _adapter().coverage_events()
    usage_cov = next(e for e in events if e.attributes.get("area") == "usage")
    assert usage_cov.attributes["coverage"] == "aggregate_only"
    assert usage_cov.attributes["adapter_version"] == ADAPTER_VERSION


# ---------------------------------------------------------------------------
# Plain answer fixture
# ---------------------------------------------------------------------------


def test_plain_answer_usage_extracted():
    events = _events_from_fixture("plain_answer.ndjson")

    usage_events = [e for e in events if e.event_name == "model.request.usage"]
    assert len(usage_events) == 1, "Exactly one usage event expected"
    attrs = usage_events[0].attributes
    assert attrs["input_tokens"] == 5000
    assert attrs["output_tokens"] == 150
    assert attrs["cache_read_tokens"] == 4200
    assert attrs["input_token_semantics"] == "excludes_cache"
    assert attrs["usage_granularity"] == "invocation_total"


def test_result_aggregate_without_assistant_context_is_unknown():
    events = _events_from_fixture("plain_answer.ndjson")
    usage = next(e for e in events if e.event_name == "model.request.usage")
    assert "context_tokens" not in usage.attributes


# ---------------------------------------------------------------------------
# Double-count guard: type=result supersedes type=assistant
# ---------------------------------------------------------------------------


def test_result_usage_supersedes_assistant_usage():
    """When both assistant and result carry usage, only ONE event is emitted (result wins)."""
    ndjson = "\n".join(
        [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "usage": {
                            "input_tokens": 1000,
                            "output_tokens": 50,
                            "cache_read_input_tokens": 800,
                            "cache_creation_input_tokens": 0,
                        }
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "usage": {
                        "input_tokens": 2000,
                        "output_tokens": 100,
                        "cache_read_input_tokens": 1600,
                        "cache_creation_input_tokens": 0,
                    },
                    "result": "<SANITIZED>",
                }
            ),
        ]
    )
    events = _events_from_ndjson(ndjson)
    usage_events = [e for e in events if e.event_name == "model.request.usage"]
    assert len(usage_events) == 1
    # result usage wins (2000 input tokens), not assistant's (1000)
    assert usage_events[0].attributes["input_tokens"] == 2000
    assert usage_events[0].attributes["usage_source"] == "claude.result.usage"


def test_assistant_usage_emitted_when_no_result_follows():
    """Truncated stream (killed before result): flush_pending emits the assistant usage."""
    ndjson = json.dumps(
        {
            "type": "assistant",
            "message": {
                "usage": {
                    "input_tokens": 3000,
                    "output_tokens": 75,
                    "cache_read_input_tokens": 2500,
                    "cache_creation_input_tokens": 0,
                }
            },
        }
    )
    events = _events_from_ndjson(ndjson)
    usage_events = [e for e in events if e.event_name == "model.request.usage"]
    assert len(usage_events) == 1
    assert usage_events[0].attributes["input_tokens"] == 3000
    assert usage_events[0].attributes["usage_source"] == "claude.assistant.message.usage"


# ---------------------------------------------------------------------------
# Cache semantics (result aggregate does not measure request context)
# ---------------------------------------------------------------------------


def test_cache_heavy_fixture_keeps_cost_buckets_but_context_unknown():
    events = _events_from_fixture("cache_heavy.ndjson")
    usage = next(e for e in events if e.event_name == "model.request.usage")
    assert "context_tokens" not in usage.attributes
    assert usage.attributes["cache_read_tokens"] == 98000
    assert usage.attributes["cache_creation_tokens"] == 1500


# ---------------------------------------------------------------------------
# Tool calls — sanitised (no input/content stored)
# ---------------------------------------------------------------------------


def test_tool_call_fixture_maps_to_started_and_completed():
    events = _events_from_fixture("tool_call.ndjson")
    started = [e for e in events if e.event_name == "tool.call.started"]
    completed = [e for e in events if e.event_name == "tool.call.completed"]
    assert len(started) == 1
    assert len(completed) == 1
    # name must be sanitised, category must be set
    assert started[0].attributes["tool_name"] == "Bash"
    assert started[0].attributes["tool_category"] == "shell"


def test_tool_call_arguments_not_stored():
    """TOOL_ARG_SECRET must not appear anywhere in the emitted events."""
    ndjson = json.dumps(
        {
            "type": "tool_use",
            "id": "toolu_01",
            "name": "Bash",
            "input": {"command": "TOOL_ARG_SECRET_DO_NOT_STORE"},
        }
    )
    events = _events_from_ndjson(ndjson)
    payload = "\n".join(e.model_dump_json() for e in events)
    assert "TOOL_ARG_SECRET_DO_NOT_STORE" not in payload


def test_tool_result_content_not_stored():
    """TOOL_RESULT_SECRET must not appear anywhere in the emitted events."""
    ndjson = json.dumps(
        {
            "type": "tool_result",
            "tool_use_id": "toolu_01",
            "content": "TOOL_RESULT_SECRET_DO_NOT_STORE",
        }
    )
    events = _events_from_ndjson(ndjson)
    payload = "\n".join(e.model_dump_json() for e in events)
    assert "TOOL_RESULT_SECRET_DO_NOT_STORE" not in payload


# ---------------------------------------------------------------------------
# Unknown type → coverage marker, not a crash
# ---------------------------------------------------------------------------


def test_unknown_type_emits_coverage_unsupported():
    ndjson = json.dumps({"type": "some_future_event", "payload": "SHOULD_NOT_STORE"})
    events = _events_from_ndjson(ndjson)
    coverage = [
        e
        for e in events
        if e.event_name == "telemetry.coverage"
        and e.attributes.get("reason_code") == "unknown_stream_json_type"
    ]
    assert len(coverage) == 1
    assert coverage[0].attributes["coverage"] == "unsupported"
    payload = "\n".join(e.model_dump_json() for e in events)
    assert "SHOULD_NOT_STORE" not in payload


# ---------------------------------------------------------------------------
# Invalid JSON → parse_error
# ---------------------------------------------------------------------------


def test_invalid_json_emits_parse_error():
    events = _events_from_ndjson("not-json-at-all")
    parse_errors = [e for e in events if e.event_name == "telemetry.parse_error"]
    assert len(parse_errors) == 1
    assert parse_errors[0].attributes["error_code"] == "invalid_json"


# ---------------------------------------------------------------------------
# Privacy — sentinel test across all fixture scenarios
# ---------------------------------------------------------------------------

PRIVACY_SENTINELS = [
    "TOOL_ARG_SECRET_DO_NOT_STORE",
    "TOOL_RESULT_SECRET_DO_NOT_STORE",
    "MODEL_RESPONSE_SECRET_DO_NOT_STORE",
    "SOURCE_SECRET_DO_NOT_STORE",
    "PROMPT_SECRET_DO_NOT_STORE",
]


def test_privacy_no_sentinel_in_fixture_events():
    """No known-secret sentinel must appear in any telemetry event from the fixtures."""
    all_events = []
    for fixture in FIXTURE_DIR.glob("*.ndjson"):
        all_events.extend(_events_from_fixture(fixture.name))

    payload = "\n".join(e.model_dump_json() for e in all_events)
    for sentinel in PRIVACY_SENTINELS:
        assert sentinel not in payload, f"Privacy leak: {sentinel!r} found in telemetry"


def test_privacy_result_text_not_stored():
    """The result text in type=result must not appear in events."""
    ndjson = json.dumps(
        {
            "type": "result",
            "usage": {
                "input_tokens": 100,
                "output_tokens": 10,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
            "result": "MODEL_RESPONSE_SECRET_DO_NOT_STORE",
        }
    )
    events = _events_from_ndjson(ndjson)
    payload = "\n".join(e.model_dump_json() for e in events)
    assert "MODEL_RESPONSE_SECRET_DO_NOT_STORE" not in payload


# ---------------------------------------------------------------------------
# Wire smoke: ClaudeCodeBackend._maybe_emit_telemetry
# ---------------------------------------------------------------------------


def test_wire_smoke_sends_events_to_sink():
    """_maybe_emit_telemetry processes raw_stdout and calls sink.emit_many."""
    from src.backends.claude_code import ClaudeCodeBackend
    from src.core.interfaces import ExecutionResult

    raw_stdout = "\n".join(
        [
            json.dumps(
                {
                    "type": "result",
                    "usage": {
                        "input_tokens": 500,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 400,
                        "cache_creation_input_tokens": 0,
                    },
                    "result": "<SANITIZED>",
                }
            ),
        ]
    )
    result = ExecutionResult(success=True, output="<SANITIZED>", raw_stdout=raw_stdout)
    ctx = _ctx()
    sink = MagicMock()

    backend = ClaudeCodeBackend.__new__(ClaudeCodeBackend)  # skip __init__
    backend._maybe_emit_telemetry(result, ctx, sink)

    sink.emit_many.assert_called_once()
    events = sink.emit_many.call_args[0][0]
    usage_events = [e for e in events if e.event_name == "model.request.usage"]
    assert len(usage_events) == 1
    assert usage_events[0].attributes["input_tokens"] == 500


def test_wire_smoke_no_op_when_context_is_none():
    """No sink call when telemetry_context is None."""
    from src.backends.claude_code import ClaudeCodeBackend
    from src.core.interfaces import ExecutionResult

    result = ExecutionResult(success=True, output="x", raw_stdout='{"type":"result"}')
    sink = MagicMock()
    backend = ClaudeCodeBackend.__new__(ClaudeCodeBackend)
    backend._maybe_emit_telemetry(result, None, sink)
    sink.emit_many.assert_not_called()


def test_wire_smoke_no_op_when_raw_stdout_empty():
    """No sink call when raw_stdout is empty (e.g. failed SDK turn)."""
    from src.backends.claude_code import ClaudeCodeBackend
    from src.core.interfaces import ExecutionResult

    result = ExecutionResult(success=False, output="", errors=["timeout"])
    sink = MagicMock()
    backend = ClaudeCodeBackend.__new__(ClaudeCodeBackend)
    backend._maybe_emit_telemetry(result, _ctx(), sink)
    sink.emit_many.assert_not_called()


def test_wire_smoke_sink_exception_does_not_propagate():
    """Even if sink.emit_many raises, _maybe_emit_telemetry must not raise."""
    from src.backends.claude_code import ClaudeCodeBackend
    from src.core.interfaces import ExecutionResult

    result = ExecutionResult(
        success=True,
        output="x",
        raw_stdout='{"type":"result","usage":{"input_tokens":1,"output_tokens":1},"result":"x"}',
    )
    sink = MagicMock()
    sink.emit_many.side_effect = RuntimeError("sink exploded")
    backend = ClaudeCodeBackend.__new__(ClaudeCodeBackend)
    # Must not raise — telemetry errors are swallowed (spec §8.2)
    backend._maybe_emit_telemetry(result, _ctx(), sink)


def test_context_uses_last_request_while_cost_uses_invocation_total():
    from src.core.telemetry_projection import project_turn

    adapter = _adapter()
    events = adapter.observe_assistant_usage(
        {
            "input_tokens": 100,
            "cache_read_input_tokens": 150000,
            "cache_creation_input_tokens": 10000,
            "output_tokens": 10,
        },
        "m1",
    )
    events += adapter.observe_assistant_usage(
        {
            "input_tokens": 200,
            "cache_read_input_tokens": 160000,
            "cache_creation_input_tokens": 5000,
            "output_tokens": 20,
        },
        "m2",
    )
    events += adapter.consume_line(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 300,
                    "cache_read_input_tokens": 310000,
                    "cache_creation_input_tokens": 15000,
                    "output_tokens": 30,
                },
                "modelUsage": {"claude-opus-4": {"contextWindow": 200000}},
            }
        )
    )
    metrics = project_turn(events)["turn"]["metrics"]
    assert metrics["turn_entry_context_tokens"] == 160100
    assert metrics["turn_exit_context_tokens"] == 165200
    assert metrics["context_used_ratio"] == 0.826
    assert metrics["input_tokens"] == 300
    assert metrics["uncached_input_tokens"] == 300
    assert metrics["total_token_work"] == 325330
    assert metrics["token_work_by_category"] == {"primary": 325330}


def test_result_only_aggregate_does_not_fabricate_context():
    from src.core.telemetry_projection import project_turn

    events = _events_from_ndjson(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 200,
                    "cache_read_input_tokens": 900000,
                },
            }
        )
    )
    metrics = project_turn(events)["turn"]["metrics"]
    assert metrics["turn_exit_context_tokens"] is None
    assert metrics["context_used_ratio"] is None


def test_context_economics_threshold_and_cache_write_premium():
    from src.services.context_economics import compaction_outcome, context_economics

    assert context_economics(159999, 200000, "opus").recommendation == "continue"
    advice = context_economics(160000, 200000, "opus")
    assert advice.recommendation == "compact"
    assert advice.cold_write_usd == 1.0
    assert advice.warm_read_usd == 0.08
    assert advice.cold_premium_usd == 0.92
    outcome = compaction_outcome("compact-1", "completed", 160000, 40000, "opus", 0.30)
    assert outcome.reclaimed_tokens == 120000
    assert outcome.reclaimed_ratio == 0.75
    assert outcome.avoided_read_usd_per_request == 0.06
    assert outcome.break_even_warm_requests == 9
    assert (
        compaction_outcome("pending", "running", 160000, None, "opus", None).reclaimed_tokens
        is None
    )
    assert context_economics(None, 200000, "opus").recommendation == "unavailable"
    assert context_economics(160000, None, "opus").recommendation == "unavailable"
    assert context_economics(160000, 200000, "unpriced").cold_write_usd is None


def test_native_auto_compaction_keeps_boundary_without_content():
    from src.core.telemetry_projection import project_turn

    events = _events_from_ndjson(
        "\n".join(
            json.dumps(item)
            for item in [
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "compact_metadata": {
                        "pre_tokens": 180000,
                        "trigger": "auto",
                        "secret": "DO_NOT_RECORD",
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "id": "after",
                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 39900},
                    },
                },
                {
                    "type": "result",
                    "usage": {"input_tokens": 100, "cache_read_input_tokens": 39900},
                },
            ]
        )
    )
    boundaries = project_turn(events)["turn"]["metrics"]["compactions"]
    assert len(boundaries) == 1
    assert boundaries[0]["before_tokens"] == 180000
    assert boundaries[0]["after_tokens"] == 40000
    assert "DO_NOT_RECORD" not in str(events)


@pytest.mark.parametrize("cost", [-1, "secret", True, float("inf"), 10**400, 1e308])
def test_invalid_provider_cost_is_not_a_recorded_price(cost):
    from src.core.telemetry_projection import project_turn

    events = _events_from_ndjson(
        json.dumps({"type": "result", "turn_cost_usd": cost, "usage": {"input_tokens": 100}})
    )
    assert project_turn(events)["turn"]["metrics"]["provider_reported_cost_usd"] is None


def test_provider_cost_survives_projection_and_deduplication():
    from src.core.telemetry_projection import project_turn
    from src.services.context_economics import observed_turn_cost

    events = _events_from_ndjson(
        json.dumps({"type": "result", "turn_cost_usd": 1.27, "usage": {"input_tokens": 100}})
    )
    turn = project_turn(events + events)["turn"]
    assert observed_turn_cost(turn) == 1.27


def test_natural_compaction_replay_measures_capacity_and_exact_model_scenario():
    from src.core.telemetry_projection import project_turn
    from src.services.context_economics import compaction_outcome

    events = _events_from_ndjson(
        (FIXTURE_DIR.parent.parent / "context_economics" / "natural_compaction.ndjson").read_text(),
        model="claude-opus-5-5",
    )
    metrics = project_turn(events)["turn"]["metrics"]
    boundary = metrics["compactions"][0]
    outcome = compaction_outcome(
        "natural",
        "completed",
        boundary["before_tokens"],
        boundary["after_tokens"],
        "claude-opus-5-5",
        None,
    )
    assert outcome.before_tokens == 206931
    assert outcome.after_tokens == 57016
    assert outcome.reclaimed_tokens == 149915
    assert outcome.reclaimed_ratio == 0.724469
    assert outcome.avoided_read_usd_per_request == 0.029983
    assert outcome.avoided_write_usd_per_request == 0.749575
    assert metrics["context_used_ratio"] is None  # source never reported the window
    assert outcome.break_even_warm_requests is None  # no invented compaction cost


def test_cost_only_result_keeps_explicit_recorded_zero():
    from src.core.telemetry_projection import project_turn
    from src.services.context_economics import observed_turn_cost

    turn = project_turn(_events_from_ndjson('{"type":"result","turn_cost_usd":0,"usage":{}}'))[
        "turn"
    ]
    assert observed_turn_cost(turn) == 0


def test_zero_cache_counters_survive_final_receipt() -> None:
    from src.core.telemetry_projection import project_turn

    events = _events_from_ndjson(
        json.dumps(
            {
                "type": "result",
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            }
        )
    )
    metrics = project_turn(events)["turn"]["metrics"]
    assert metrics["cache_read_tokens"] == 0
    assert metrics["cache_creation_tokens"] == 0


@pytest.mark.parametrize(
    "message_id,usage",
    [
        ("", {"input_tokens": 200}),
        ("x" * 513, {"input_tokens": 200}),
        ("overflow", {"input_tokens": 2**63 - 1}),
    ],
)
def test_rejected_latest_sample_cannot_reuse_previous_context(message_id, usage) -> None:
    from src.core.telemetry_projection import project_turn

    adapter = _adapter()
    events = adapter.observe_assistant_usage({"input_tokens": 100}, "first")
    events += adapter.observe_assistant_usage(usage, message_id)
    events += adapter.consume_line('{"type":"result","usage":{"input_tokens":200}}')
    assert project_turn(events)["turn"]["metrics"]["turn_exit_context_tokens"] is None


def test_cost_only_compaction_keeps_boundary_and_invalidates_old_context() -> None:
    from src.core.telemetry_projection import project_turn

    events = _events_from_ndjson(
        "\n".join(
            json.dumps(item)
            for item in [
                {
                    "type": "assistant",
                    "message": {"id": "before", "usage": {"input_tokens": 180000}},
                },
                {
                    "type": "system",
                    "subtype": "compact_boundary",
                    "compact_metadata": {"pre_tokens": 180000, "trigger": "manual"},
                },
                {"type": "result", "turn_cost_usd": 0, "usage": {}},
            ]
        )
    )
    metrics = project_turn(events)["turn"]["metrics"]
    assert metrics["turn_exit_context_tokens"] is None
    assert len(metrics["compactions"]) == 1
    assert metrics["compactions"][0]["before_tokens"] == 180000
    assert metrics["compactions"][0]["after_tokens"] is None


def test_child_stream_message_cannot_replace_parent_context_or_model() -> None:
    from src.core.telemetry_projection import project_turn

    events = _events_from_ndjson(
        "\n".join(
            json.dumps(item)
            for item in [
                {
                    "type": "assistant",
                    "message": {"id": "parent", "model": "opus", "usage": {"input_tokens": 100}},
                },
                {
                    "type": "assistant",
                    "parent_tool_use_id": "tool",
                    "message": {"id": "child", "model": "haiku", "usage": {"input_tokens": 1000}},
                },
                {"type": "result", "usage": {"input_tokens": 1100}},
            ]
        )
    )
    turn = project_turn(events)["turn"]
    assert turn["observed_models"] == ["opus"]
    assert turn["metrics"]["turn_exit_context_tokens"] == 100


def test_raw_cumulative_sdk_cost_is_retained_without_becoming_a_turn_receipt() -> None:
    from src.core.telemetry_projection import project_turn

    events = _events_from_ndjson('{"type":"result","total_cost_usd":5.47,"usage":{}}')
    metrics = project_turn(events)["turn"]["metrics"]
    assert metrics["sdk_cumulative_cost_usd"] == 5.47
    assert metrics["provider_reported_cost_usd"] is None
