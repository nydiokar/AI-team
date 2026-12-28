"""Session navigation queue and model contract regressions."""

from hashlib import sha256
from pathlib import Path
from time import time

import httpx
import pytest

from src.control.db import MeshDB, _now
from src.core.interfaces import Session, SessionStatus
from src.services.session_metadata import (
    _source,
    claim,
    complete,
    discover,
    display_metadata,
    update_metadata,
)
from src.services.session_metadata_provider import (
    CONTEXT,
    CORRECTIVE_PROMPT_SHA256,
    ORDINARY_CORRECTIVE_SHA256,
    ORDINARY_PROMPT_SHA256,
    OUTPUT_TOKENS,
    TARGETED_PROMPT_SHA256,
    LlamaMetadataProvider,
    Metadata,
    MetadataFailure,
    validate_completion,
)


def add_session(db: MeshDB, session_id: str, *, prompt: str = "Find the correct strategy") -> None:
    db.upsert_session(
        Session(
            session_id, "codex", "/repo", SessionStatus.IDLE, created_at=_now(), updated_at=_now()
        )
    )
    db.enqueue_task(
        "task_" + session_id,
        session_id,
        None,
        "codex",
        "create_session",
        {"prompt": prompt},
        status="completed",
    )


def test_late_result_fencing_and_manual_title(tmp_path: Path) -> None:
    db = MeshDB(str(tmp_path / "test.db"))
    add_session(db, "s")
    assert discover(db, historical=False) == 1
    assert discover(db, historical=False) == 0
    job = claim(db, historical=False)
    assert job is not None
    assert claim(db, historical=False) is None
    source = _source(db._conn(), "s")
    assert update_metadata(db, "s", title="Owner title", regenerate=False)
    result = Metadata(title="Generated title", summary="Compare the strategy options.")
    complete(db, job, source=source, result=result, model="qwen35-4b")
    assert display_metadata(db, ["s"])["s"] == {
        "title": "Owner title",
        "summary": result.summary,
        "manual": True,
    }
    assert update_metadata(db, "s", title=None, regenerate=True)
    job = claim(db, historical=False)
    assert job is not None
    assert update_metadata(db, "s", title=None, regenerate=True)
    complete(db, job, source=source, result=Metadata(title="Stale", summary="Stale result."))
    assert display_metadata(db, ["s"])["s"]["summary"] == result.summary
    job = claim(db, historical=False)
    assert job is not None
    with db._write() as conn:
        conn.execute("DELETE FROM sessions WHERE session_id='s'")
    complete(db, job, source=source, result=result)
    assert not display_metadata(db, ["s"])


def test_manager_source_preserves_full_structured_objective(tmp_path: Path) -> None:
    db = MeshDB(str(tmp_path / "test.db"))
    objective = "Validate trading economics and resolve the engine gaps.\nKeep the deployed strategy in paper mode."
    case_id = "case-a"
    add_session(
        db,
        "manager",
        prompt=(
            f"You are being invoked as the Manager for a new objective.\nCase: {case_id}\n"
            f"Objective: {objective}\nYour session: manager"
        ),
    )
    with db._write() as conn:
        conn.execute(
            """
            UPDATE mesh_tasks SET queue_protocol=1, queue_sequence=1, action='resume_session',
                turn_kind='instruction', turn_source='system',
                idempotency_scope='automation:manager:instruction'
            WHERE id='task_manager'
            """
        )
        conn.execute(
            "INSERT INTO flow_runs(flow_run_id,current_stage,objective_lock,created_at) VALUES (?, ?, ?, ?)",
            (case_id, "objective_lock", objective, _now()),
        )
        conn.execute(
            "INSERT INTO flow_links(flow_run_id,entity_type,entity_id,role,created_at) VALUES (?, 'session', 'manager', 'manager', ?)",
            (case_id, _now()),
        )
    source = _source(db._conn(), "manager")
    assert source.text == objective and source.manager
    assert display_metadata(db, ["manager"])["manager"]["summary"].startswith(
        "Validate trading economics"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [0, 1])
async def test_context_limit_and_decoding_contract(extra: int) -> None:
    n_tokens = CONTEXT - OUTPUT_TOKENS + extra
    provider = LlamaMetadataProvider("http://inference.invalid/v1", "metadata-test", "test-key")
    payloads: list[dict] = []

    async def request(path: str, payload: dict | None = None) -> dict:
        if path == "/models":
            return {"data": [{"id": provider.model, "meta": {"n_ctx": CONTEXT}}]}
        if path == "/apply-template":
            assert payload["messages"][1]["content"].endswith("Leave it read-only.")
            assert "sensitive_value_123" not in payload["messages"][1]["content"]
            return {"prompt": "templated"}
        if path == "/tokenize":
            return {"tokens": [1] * n_tokens}
        payloads.append(payload)
        return {
            "model": provider.model,
            "usage": {"prompt_tokens": n_tokens},
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": '{"title":"Inspect dependencies","summary":"Evaluate upgrades without changing files."}',
                    },
                }
            ],
        }

    provider._request = request
    source = "Read the dependency tree. Password: sensitive_value_123\nLeave it read-only."
    try:
        if extra:
            with pytest.raises(MetadataFailure, match="capacity"):
                await provider.generate(source)
            assert not payloads
        else:
            assert (await provider.generate(source)).title == "Inspect dependencies"
            assert payloads[0]["cache_prompt"] is False
            assert payloads[0]["max_tokens"] == 192
    finally:
        await provider.close()


@pytest.mark.parametrize(
    "value",
    [
        '{"title":"abc","title":"def","summary":"ok"}',
        '{"title":"<script>alert(1)</script>","summary":"ok"}',
        '{"title":"abc","summary":"Bearer confidential123"}',
        '{"title":"abc","summary":"unsafe\\u0000text"}',
        '{"title":"abc","summary":"ok","extra":3}',
        '{"title":"Review","summary":"Assess the dependency changes without"}',
    ],
)
def test_bad_output(value: str) -> None:
    with pytest.raises(MetadataFailure):
        validate_completion(
            {
                "model": "qwen35-4b",
                "choices": [{"finish_reason": "stop", "message": {"content": value}}],
            },
            "qwen35-4b",
            manager_objective=False,
        )


@pytest.mark.asyncio
async def test_auth_failure_does_not_send_prompt() -> None:
    provider = LlamaMetadataProvider("http://inference.invalid/v1", "metadata-test", "test-key")
    await provider.client.aclose()

    def reject(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/models"
        return httpx.Response(401, json={"error": "must not propagate"})

    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(reject))
    try:
        with pytest.raises(MetadataFailure, match="^authentication$") as caught:
            await provider.generate("Private message")
        assert not caught.value.transient
    finally:
        await provider.close()


def test_staging_lease_and_metadata_only_rollback(tmp_path: Path) -> None:
    from scripts.session_metadata.backfill import control, promote

    db_path = str(tmp_path / "test.db")
    db = MeshDB(db_path)
    add_session(db, "old")
    with db._write() as conn:
        conn.execute(
            "UPDATE sessions SET created_at='2026-01-01T00:00:00+00:00' WHERE session_id='old'"
        )
    assert discover(db, historical=True) == 1
    assert claim(db, historical=True) is None
    control(db, "resume")
    abandoned = claim(db, historical=True)
    assert abandoned is not None
    with db._write() as conn:
        conn.execute("UPDATE session_metadata SET due_at=0 WHERE session_id='old'")
    db.close()

    db = MeshDB(db_path)
    job = claim(db, historical=True)
    assert job is not None and job["generation"] > abandoned["generation"]
    control(db, "pause")
    assert claim(db, historical=True) is None
    source = _source(db._conn(), "old")
    metadata = Metadata(
        title="Trading validation",
        summary="Compare current results against the live entry criteria.",
    )
    complete(db, abandoned, source=source, result=metadata)
    assert db._conn().execute("SELECT state FROM session_metadata").fetchone()[0] == "running"
    complete(db, job, source=source, result=metadata)
    assert display_metadata(db, ["old"])["old"]["kind"] == "fallback"
    review = [{"session_id": "old", "generation": job["generation"], "decision": "approve"}]
    assert promote(db, review, 1).applied == 0
    control(db, "resume")
    assert promote(db, review, 1).applied == 1
    assert display_metadata(db, ["old"])["old"]["title"] == metadata.title
    assert update_metadata(db, "old", title="Owner title", regenerate=False)
    control(db, "rollback")
    assert display_metadata(db, ["old"])["old"] == {
        "title": "Owner title",
        "summary": source.text,
        "manual": True,
        "kind": "fallback",
    }
    assert _source(db._conn(), "old") == source


def test_fork_with_no_prompt_inherits_parent(tmp_path: Path) -> None:
    from src.services.session_metadata import _load_source

    db = MeshDB(str(tmp_path / "test.db"))
    add_session(db, "parent")
    assert discover(db, historical=False) == 1
    parent = claim(db, historical=False)
    assert parent is not None
    metadata = Metadata(
        title="Parent trading tests", summary="Validate the trading fixture before release."
    )
    complete(db, parent, source=_source(db._conn(), "parent"), result=metadata)
    db.upsert_session(
        Session(
            "child",
            "codex",
            "/repo",
            SessionStatus.IDLE,
            created_at=_now(),
            updated_at=_now(),
            continued_from="parent",
        )
    )
    assert discover(db, historical=False) == 1
    assert display_metadata(db, ["child"])["child"]["title"] == metadata.title
    assert update_metadata(db, "child", regenerate=True, title=None)
    child = claim(db, historical=False)
    assert child is not None and _load_source(db, child) == metadata


@pytest.mark.asyncio
async def test_stalled_metadata_request_does_not_hold_session_write_lock(tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from src.services.session_metadata import MetadataWorker

    db = MeshDB(str(tmp_path / "test.db"))
    add_session(db, "original")
    assert discover(db, historical=False) == 1
    job = claim(db, historical=False)
    assert job is not None
    blocked = asyncio.Event()
    entered = asyncio.Event()

    async def hold(*args, **kwargs) -> Metadata:
        entered.set()
        await blocked.wait()
        return Metadata(title="Original session", summary="Identify the first substantive request.")

    provider = AsyncMock(spec=LlamaMetadataProvider)
    provider.model = "qwen35-4b"
    provider.generate.side_effect = hold
    worker = MetadataWorker(db, provider, historical=False, interval=1)
    pending = asyncio.create_task(worker.process(job))
    try:
        await asyncio.wait_for(entered.wait(), 15)
        async with asyncio.timeout(20):
            for number in range(10):
                await asyncio.to_thread(add_session, db, f"primary-{number}")
        assert db._conn().execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 11
        assert not pending.done()
    finally:
        blocked.set()
        await pending


def test_legacy_task_payload_recovers_original_prompt(tmp_path: Path) -> None:
    db = MeshDB(str(tmp_path / "test.db"))
    original = "Review the dependency graph. Leave the repository read-only."
    add_session(db, "legacy", prompt=original)
    with db._write() as conn:
        conn.execute("UPDATE mesh_tasks SET prompt=NULL WHERE id='task_legacy'")
        conn.execute("UPDATE sessions SET last_user_message='Thanks' WHERE session_id='legacy'")
    assert discover(db, historical=False) == 1
    assert _source(db._conn(), "legacy").text == original


@pytest.mark.asyncio
async def test_targeted_prompt_keeps_source_and_unconstrained_schema() -> None:
    provider = LlamaMetadataProvider("http://inference.invalid/v1", "metadata-test", "test-key")
    text = "Verify corrected policy without activating live deployment."
    try:
        for manager, corrective, expected in (
            (False, False, ORDINARY_PROMPT_SHA256),
            (True, False, TARGETED_PROMPT_SHA256),
            (False, True, ORDINARY_CORRECTIVE_SHA256),
            (True, True, CORRECTIVE_PROMPT_SHA256),
        ):
            payload = provider.payload(text, manager_objective=manager, corrective=corrective)
            system, user = payload["messages"]
            assert sha256(system["content"].encode()).hexdigest() == expected
            assert user == {"role": "user", "content": text}
            assert payload["response_format"]["schema"]["properties"]["summary"] == {
                "type": "string"
            }
    finally:
        await provider.close()


def test_legacy_display_label_requires_proven_full_source(tmp_path: Path) -> None:
    db = MeshDB(str(tmp_path / "test.db"))
    add_session(db, "short")
    add_session(db, "clipped")
    original = "Investigate the cache performance regression before changing production."
    title = f"Task: {original[:50]}..."
    with db._write() as conn:
        conn.execute(
            "UPDATE mesh_tasks SET prompt=NULL, payload=? WHERE id='task_short'",
            (
                '{"prompt":"Task: Are you there?...","metadata":{"title":"Task: Are you there?..."}}',
            ),
        )
        conn.execute(
            """
            UPDATE mesh_tasks SET prompt=NULL,
                payload=json_object('prompt', ?, 'metadata', json_object('title', ?))
            WHERE id='task_clipped'
            """,
            (title, title),
        )
    assert _source(db._conn(), "short").text == "Are you there?"
    with pytest.raises(MetadataFailure, match="source_incomplete"):
        _source(db._conn(), "clipped")
    with db._write() as conn:
        conn.execute(
            """
            UPDATE sessions SET task_history=json_array(json_object(
                'task_id', 'task_clipped', 'user_message', ?
            )) WHERE session_id='clipped'
            """,
            (original,),
        )
    assert _source(db._conn(), "clipped").text == original


def test_inline_reference_wrapper_is_removed_only_when_proven(tmp_path: Path) -> None:
    db = MeshDB(str(tmp_path / "test.db"))
    original = "Implement the cache repair without restarting production."
    wrapped = (
        '<prior_context source="marked messages">\nQuoted old work\n'
        "(Reference only. Your actual instruction follows.)\n</prior_context>\n\n"
        f"<current_instruction>\n{original}\n</current_instruction>"
    )
    add_session(db, "with-carry", prompt=wrapped)
    add_session(db, "literal", prompt=wrapped)
    with db._write() as conn:
        conn.execute(
            "UPDATE mesh_tasks SET payload=json_set(payload,'$.metadata.continue_inline','Quoted old work') "
            "WHERE session_id='with-carry'",
        )
    assert _source(db._conn(), "with-carry").text == original
    assert _source(db._conn(), "literal").text == wrapped


def test_prompt_secret_marker_is_redacted_before_transport() -> None:
    from src.services.session_metadata_provider import redact_source

    assert (
        redact_source("Reply with PROMPT_SECRET_EXPERIMENT_000000XYZ.") == "Reply with [redacted]."
    )


def test_immediate_fallback_redacts_source_and_respects_title(tmp_path: Path, monkeypatch) -> None:
    db = MeshDB(str(tmp_path / "test.db"))
    monkeypatch.setenv("SESSION_METADATA_API_KEY", "configured-test-key")
    add_session(
        db, "s", prompt="Review paper trading.\n\tpassword=hunter-42 <script> configured-test-key"
    )
    fallback = display_metadata(db, ["s"])["s"]
    assert fallback["kind"] == "fallback"
    assert fallback["summary"] == "Review paper trading. [redacted] [redacted]"
    assert db._conn().execute("SELECT COUNT(*) FROM session_metadata").fetchone()[0] == 0
    assert update_metadata(db, "s", title="Owner title", regenerate=False)
    assert display_metadata(db, ["s"])["s"]["title"] == "Owner title"


@pytest.mark.asyncio
async def test_live_jobs_recover_past_retry_budget_with_backfill_paused(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from src.services.session_metadata import MAX_PROVIDER_BACKOFF, MetadataWorker

    path = str(tmp_path / "test.db")
    db = MeshDB(path)
    add_session(db, "s")
    discover(db, historical=False)
    provider = AsyncMock(spec=LlamaMetadataProvider)
    provider.model = "qwen35-4b"
    provider.generate.side_effect = MetadataFailure("timeout", transient=True)
    worker = MetadataWorker(db, provider, historical=True, interval=1)
    for attempt in range(1, 10):
        job = claim(db, historical=False)
        assert job is not None and job["attempts"] == attempt
        await worker.process(job)
        retry = (
            db._conn().execute("SELECT state, due_at, queued_at FROM session_metadata").fetchone()
        )
        assert retry["state"] == "pending"
        assert 0 < retry["due_at"] - time() <= MAX_PROVIDER_BACKOFF
        assert claim(db, historical=False) is None
        with db._write() as conn:
            conn.execute("UPDATE session_metadata SET due_at = 0")
    db.close()

    db = MeshDB(path)
    provider.generate.side_effect = None
    provider.generate.return_value = Metadata(
        title="Trading strategy", summary="Compare paper trading strategies."
    )
    worker = MetadataWorker(db, provider, historical=True, interval=1)
    job = claim(db, historical=False)
    assert job is not None and job["attempts"] == 10
    await worker.process(job)
    assert display_metadata(db, ["s"])["s"]["title"] == "Trading strategy"
    assert update_metadata(db, "s", title=None, regenerate=True)
    job = claim(db, historical=False)
    assert job is not None
    provider.generate.side_effect = MetadataFailure("authentication")
    await worker.process(job)
    assert display_metadata(db, ["s"])["s"]["summary"] == "Compare paper trading strategies."
    assert (
        db._conn().execute("SELECT failure FROM session_metadata").fetchone()[0] == "authentication"
    )


def test_repair_migration_requeues_only_transient_live_terminals(tmp_path: Path) -> None:
    from src.control.db import _get_migrations

    db = MeshDB(str(tmp_path / "test.db"))
    for session_id in ("live", "historical", "capacity", "delayed"):
        add_session(db, session_id)
    discover(db, historical=False)
    with db._write() as conn:
        conn.execute(
            "UPDATE session_metadata SET state = 'timeout', failure = 'timeout', attempts = 5, due_at = 10"
        )
        conn.execute("UPDATE session_metadata SET historical = 1 WHERE session_id = 'historical'")
        conn.execute("UPDATE session_metadata SET state = 'pending' WHERE session_id = 'delayed'")
        conn.execute(
            "UPDATE session_metadata SET state = 'capacity', failure = 'capacity' WHERE session_id = 'capacity'"
        )
        conn.execute(dict(_get_migrations())[56])
    rows = (
        db._conn()
        .execute("SELECT session_id, state, attempts, due_at FROM session_metadata")
        .fetchall()
    )
    assert {row[0]: tuple(row)[1:] for row in rows} == {
        "live": ("pending", 5, 0),
        "delayed": ("pending", 5, 0),
        "historical": ("timeout", 5, 10),
        "capacity": ("capacity", 5, 10),
    }


def test_provider_has_no_default_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.services.session_metadata import provider_from_environment

    monkeypatch.setenv("SESSION_METADATA_API_KEY", "configured-test-key")
    monkeypatch.delenv("SESSION_METADATA_BASE_URL", raising=False)
    with pytest.raises(MetadataFailure, match="invalid_configuration"):
        provider_from_environment(LlamaMetadataProvider)

    monkeypatch.setenv("SESSION_METADATA_BASE_URL", "http://127.0.0.1:8085/v1")
    provider = provider_from_environment(LlamaMetadataProvider)
    assert provider.base_url == "http://127.0.0.1:8085/v1"
