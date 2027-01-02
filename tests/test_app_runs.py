"""#475 stage 3: app keys and the run API up to a run that waits in the queue.

Real pieces: a file-backed ``MeshDB``, both FastAPI apps, ``SessionService`` and managed
admission. No worker runs and no model is ever called.
"""

import asyncio
import base64
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount, WebSocketRoute

import src.control.db as db_mod
from scripts import app_keys as key_script
from src.control import app_keys, app_runs, control_api, task_server
from src.control import turn_admission as ta
from src.control import turn_queue as tq
from src.control.app_keys import AppKeyScope
from src.control.app_run_output import valid_output
from src.control.db import MeshDB
from src.control.home_status import node_activity
from src.control.routes import runs as run_routes
from src.control.turn_scheduler import notify_turn_queue_changed
from src.services.session_service import SessionService
from src.services.session_store import SessionStore

OWNER = "owner-token-for-tests"
SHARED = "worker-token-for-tests"
ACCESS = {"claude": ["none", "web", "read"], "codex": ["none"]}
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode()


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(ta, "ALLOWANCE", ta.SharedWaitingAllowance())
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: OWNER)
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: OWNER)
    monkeypatch.setattr(control_api, "_worker_token", lambda: SHARED)


def _register(db: MeshDB, node_id: str = "worker-a", *, app_runs: int = 1, **over: Any) -> None:
    db.upsert_node(
        **{
            "node_id": node_id,
            "tailscale_ip": "",
            "api_port": 9001,
            "backends": ["claude", "codex"],
            "max_concurrent": 2,
            "managed_backends": ["claude", "codex"],
            "access_levels": ACCESS,
            "app_runs": app_runs,
            **over,
        }
    )


def _key(db: MeshDB, app: str = "digest", **over: Any) -> dict[str, str]:
    scope = AppKeyScope(
        **{
            "access": ("none", "web", "read"),
            "engines": {"claude": ("sonnet", "haiku"), "codex": ("gpt-6-luna",)},
            "read_folders": ({"node": "worker-a", "path": "/srv/repo"},),
            "max_parallel": 2,
            "max_per_day": 100,
            **over,
        }
    )
    key_id, raw, digest = app_keys.new_key()
    db.create_app_key(key_id, app, digest, scope)
    return {"Authorization": f"Bearer {raw}"}


def _orchestrator() -> Any:
    orchestrator = MagicMock()
    orchestrator.session_service = SessionService(SessionStore())
    return orchestrator


@pytest.fixture
def w(tmp_path, monkeypatch):
    path = str(tmp_path / "mesh.db")
    db = MeshDB(path)
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    _register(db)
    orchestrator = _orchestrator()
    return SimpleNamespace(
        db=db,
        path=path,
        orchestrator=orchestrator,
        api=TestClient(control_api.build_control_api(orchestrator)),
        key=_key(db),
    )


def _body(**over: Any) -> dict[str, Any]:
    return {
        "engine": {"backend": "claude", "model": "sonnet"},
        "instructions": "Summarise.",
        "input": [{"type": "text", "text": "SECRET-INPUT"}],
        **over,
    }


def _create(w: Any, key: str = "k1", auth: dict[str, str] | None = None, **over: Any) -> Any:
    return w.api.post(
        "/api/runs", json=_body(**over), headers={**(auth or w.key), "Idempotency-Key": key}
    )


def _retried(w: Any, key: str = "k1", auth: dict[str, str] | None = None) -> Any:
    """``_create`` as a client does it when its app has too many requests at once."""
    while True:
        response = _create(w, key, auth)
        if response.status_code != 429 or _reason(response) != "too_many_admissions":
            return response
        time.sleep(0.01)


def _run_id(response: Any) -> str:
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


def _counts(db: MeshDB) -> tuple[int, ...]:
    return tuple(
        db._conn().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("inference_runs", "inference_run_attempts", "sessions", "mesh_tasks")
    )


def _attempt(db: MeshDB, run_id: str) -> sqlite3.Row:
    return (
        db._conn()
        .execute("SELECT * FROM inference_run_attempts WHERE run_id = ?", (run_id,))
        .fetchone()
    )


def _reason(response: Any) -> str:
    return response.json()["detail"]["reason"]


# --------------------------------------------------------------------------- #
# Admission
# --------------------------------------------------------------------------- #
def test_a_run_is_one_restricted_session_and_one_queued_turn(w):
    run_id = _run_id(_create(w))
    assert _counts(w.db) == (1, 1, 1, 1)
    attempt = _attempt(w.db, run_id)
    session = w.db.get_session(attempt["session_id"])
    assert (session["access"], session["machine_id"], session["model"]) == (
        "none",
        "worker-a",
        "sonnet",
    )
    assert json.loads(session["origin"]) == {"channel": "api", "kind": "app"}
    turn = w.db.get_task(attempt["task_id"])
    assert (turn["status"], turn["turn_source"]) == ("queued", "app")
    # The content is stored in the run row and nowhere else.
    assert "SECRET-INPUT" not in json.dumps(dict(turn), default=str)
    assert "SECRET-INPUT" not in json.dumps(session, default=str)
    assert (
        "SECRET-INPUT" in (w.db._conn().execute("SELECT content FROM inference_runs").fetchone()[0])
    )
    got = w.api.get(f"/api/runs/{run_id}", headers=w.key).json()
    assert (got["status"], got["output"], got["attempts"][0]["attempt"]) == ("queued", None, 1)


def test_read_runs_on_the_folders_node_and_works_in_it(w):
    _register(w.db, "worker-0")
    run_id = _run_id(_create(w, access="read", folder="/srv/repo"))
    session = w.db.get_session(_attempt(w.db, run_id)["session_id"])
    assert (session["machine_id"], session["repo_path"], session["access_read_root"]) == (
        "worker-a",
        "/srv/repo",
        "/srv/repo",
    )


def test_the_node_with_fewer_open_runs_is_chosen(w):
    _register(w.db, "worker-b")
    nodes = [_attempt(w.db, _run_id(_create(w, f"k{i}")))["node_id"] for i in range(4)]
    assert sorted(nodes) == ["worker-a", "worker-a", "worker-b", "worker-b"]


@pytest.mark.parametrize(
    "offer",
    [
        {"app_runs": 0},
        {"access_levels": {}},
        {"managed_backends": ["codex"]},
        {"status": "offline"},
    ],
)
def test_without_a_carrier_that_takes_runs_nothing_is_stored(w, offer):
    _register(w.db, **offer)
    response = _create(w)
    assert (response.status_code, _reason(response)) == (409, "access_unavailable")
    assert _counts(w.db) == (0, 0, 0, 0)


def test_a_worker_registers_the_run_protocol_and_an_older_one_none(w, monkeypatch):
    from src.control import node_registry

    monkeypatch.setattr(task_server, "get_db", lambda: w.db)
    monkeypatch.setattr(task_server, "_worker_token", lambda: "tok")
    monkeypatch.setattr(node_registry, "_registry", node_registry.NodeRegistry())
    client = TestClient(task_server.app)
    for node_id, extra, expected in (("new", {"app_runs": 1}, 1), ("old", {}, 0)):
        response = client.post(
            "/nodes/register",
            headers={"Authorization": "Bearer tok"},
            json={"node_id": node_id, "capabilities": {"queue_protocols": [0, 1], **extra}},
        )
        assert response.status_code == 200, response.text
        assert w.db.get_node(node_id)["app_runs"] == expected


def test_one_key_twenty_times_at_once_and_after_a_restart_is_one_run(w, monkeypatch):
    barrier = threading.Barrier(20)

    def send(_: int) -> Any:
        barrier.wait()
        return _retried(w)

    with ThreadPoolExecutor(20) as pool:
        responses = list(pool.map(send, range(20)))
    assert {r.status_code for r in responses} == {202}, [r.text for r in responses]
    assert len({r.json()["run_id"] for r in responses}) == 1
    assert _counts(w.db) == (1, 1, 1, 1)

    w.db.close()
    reopened = MeshDB(w.path)
    monkeypatch.setattr(db_mod, "get_db", lambda: reopened)
    again = TestClient(control_api.build_control_api(_orchestrator()))
    # Also when no worker is left: a repeat never needs one.
    _register(reopened, status="offline")
    repeat = again.post("/api/runs", json=_body(), headers={**w.key, "Idempotency-Key": "k1"})
    assert _run_id(repeat) == responses[0].json()["run_id"]
    assert _counts(reopened) == (1, 1, 1, 1)

    other = again.post(
        "/api/runs",
        json=_body(instructions="Something else."),
        headers={**w.key, "Idempotency-Key": "k1"},
    )
    assert (other.status_code, _reason(other)) == (409, "idempotency_key_reused")
    assert _counts(reopened) == (1, 1, 1, 1)


def test_the_same_key_in_two_processes_is_one_run(w):
    """The database, not a lock of this process, makes the repeat safe."""
    second = MeshDB(w.path)
    barrier = threading.Barrier(2)
    key = w.db.list_app_keys()[0]

    def admit(db: MeshDB) -> str:
        from src.control.app_run_admission import admit_run
        from src.control.app_runs import RunCreate

        barrier.wait()
        record, _ = admit_run(
            db,
            w.orchestrator.session_service.store,
            key,
            RunCreate.model_validate(_body()),
            "k1",
        )
        return record.run_id

    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(admit, (w.db, second)))
    assert len(set(ids)) == 1
    assert _counts(w.db) == (1, 1, 1, 1)


@pytest.mark.parametrize(
    "table", ["sessions", "mesh_tasks", "inference_runs", "inference_run_attempts", None]
)
def test_a_failure_at_any_write_of_the_admission_leaves_nothing(w, monkeypatch, table):
    if table is None:
        # Every row is written; the process dies before the commit.
        def die(conn: sqlite3.Connection) -> None:
            raise sqlite3.OperationalError("killed before commit")

        monkeypatch.setattr(db_mod, "_commit", die)
    else:
        w.db._conn().execute(
            f"CREATE TRIGGER crash BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'crash'); END"
        )
    response = _create(w)
    assert response.status_code >= 400, response.text
    assert _counts(MeshDB(w.path)) == (0, 0, 0, 0)
    monkeypatch.undo()


def _png_as(media_type: str) -> list[dict[str, str]]:
    return [{"type": "image", "media_type": media_type, "data": PNG}]


def _schema(**schema: Any) -> dict[str, Any]:
    return {"output_schema": {"type": "object", **schema}}


def _nested(depth: int) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string"}
    for _ in range(depth):
        schema = {"type": "array", "items": schema}
    return schema


def _doubling() -> dict[str, Any]:
    defs: dict[str, Any] = {"d0": {"type": "string"}}
    for i in range(1, 20):
        ref = {"$ref": f"#/definitions/d{i - 1}"}
        defs[f"d{i}"] = {"allOf": [ref, ref]}
    return {"output_schema": {"definitions": defs, "$ref": "#/definitions/d19"}}


REFUSED: dict[str, tuple[int, str, dict[str, Any]]] = {
    "remote ref": (422, "invalid_schema", _schema(properties={"a": {"$ref": "http://x/y.json"}})),
    "relative ref": (422, "invalid_schema", _schema(properties={"a": {"$ref": "other.json#/a"}})),
    "anchor ref": (422, "invalid_schema", _schema(properties={"a": {"$ref": "#name"}})),
    "dangling ref": (422, "invalid_schema", _schema(properties={"a": {"$ref": "#/definitions/x"}})),
    "lookahead": (422, "invalid_schema", _schema(properties={"a": {"pattern": "a(?=b)"}})),
    "backreference in $defs": (
        422,
        "invalid_schema",
        _schema(**{"$defs": {"a": {"pattern": r"(a)\1"}}}),
    ),
    "lookahead behind a ref": (
        422,
        "invalid_schema",
        _schema(
            properties={"a": {"$ref": "#/x-hidden/p"}},
            **{"x-hidden": {"p": {"pattern": "(?!a)"}}},
        ),
    ),
    "pattern not text": (422, "invalid_schema", _schema(properties={"a": {"pattern": 7}})),
    "patternProperties": (422, "invalid_schema", _schema(patternProperties={"a": {}})),
    "recursive ref": (422, "invalid_schema", _schema(properties={"next": {"$ref": "#"}})),
    "mutual recursion": (
        422,
        "invalid_schema",
        _schema(
            properties={"a": {"$ref": "#/definitions/a"}},
            definitions={
                "a": {"items": {"$ref": "#/definitions/b"}},
                "b": {"$ref": "#/definitions/a"},
            },
        ),
    ),
    "doubling refs": (422, "invalid_schema", _doubling()),
    "deep schema": (422, "invalid_schema", {"output_schema": _nested(40)}),
    "newer draft": (
        422,
        "invalid_schema",
        _schema(**{"$schema": "https://json-schema.org/draft/2020-12/schema"}),
    ),
    "nested newer draft": (
        422,
        "invalid_schema",
        _schema(properties={"a": {"$schema": "https://json-schema.org/draft/2019-09/schema"}}),
    ),
    "id": (422, "invalid_schema", _schema(**{"$id": "http://x/"})),
    "not a schema": (422, "invalid_schema", {"output_schema": {"type": 7}}),
    "codex open object": (
        422,
        "invalid_schema",
        {"engine": {"backend": "codex", "model": "gpt-6-luna"}, **_schema(properties={})},
    ),
    "codex optional property": (
        422,
        "invalid_schema",
        {
            "engine": {"backend": "codex", "model": "gpt-6-luna"},
            **_schema(properties={"a": {"type": "string"}}, additionalProperties=False),
        },
    ),
    "bad base64": (
        422,
        "invalid_image",
        {"input": [{"type": "image", "media_type": "image/png", "data": "!!notbase64"}]},
    ),
    "wrong image type": (422, "invalid_image", {"input": _png_as("image/jpeg")}),
    "too many images": (422, "too_many_images", {"input": _png_as("image/png") * 17}),
    "too much text": (
        413,
        "text_too_large",
        {"instructions": "x" * 200_000, "input": [{"type": "text", "text": "x" * 100_000}]},
    ),
    "empty": (422, "empty_request", {"instructions": "", "input": []}),
    "unknown model": (403, "not_allowed", {"engine": {"backend": "claude", "model": "opus"}}),
    "level outside the key": (403, "not_allowed", {"access": "read", "folder": "/etc"}),
    "folder without read": (422, "invalid_folder", {"folder": "/srv/repo"}),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_a_request_that_is_not_admissible_stores_nothing(w, case):
    status, reason, over = REFUSED[case]
    response = _create(w, **over)
    assert (response.status_code, _reason(response)) == (status, reason), response.text
    assert _counts(w.db) == (0, 0, 0, 0)


HEX = "^[a-f0-9]{64}$"
NAME = "^[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}$"
DATE = r"^\d{4}-\d{2}-\d{2}$"


def _matches(pattern: str, value: Any) -> bool:
    return valid_output(json.dumps(value), {"pattern": pattern})


@pytest.mark.parametrize(
    ("pattern", "good", "bad"),
    [
        (HEX, "0f" * 32, ["0f" * 31, "0F" * 32, "0f" * 32 + "\n"]),
        (NAME, "a" + "_-" * 40, ["_a", "a" * 97, "a b", ""]),
        (DATE, "2027-01-02", ["2027-1-2", "x2027-01-02", "2027-01-02\n"]),
    ],
)
def test_a_pattern_is_admitted_and_checked(w, pattern, good, bad):
    _run_id(_create(w, **_schema(properties={"a": {"type": "string", "pattern": pattern}})))
    assert _matches(pattern, good)
    assert [value for value in bad if _matches(pattern, value)] == []


def test_a_pattern_searches_strings_and_ignores_other_values():
    assert _matches("b+", "abbbc")
    assert not _matches("b+", "ac")
    assert [_matches("b", value) for value in (7, None, ["a"], {"a": "a"})] == [True] * 4


def test_a_hostile_string_does_not_hang_a_pattern():
    started = time.monotonic()
    assert not _matches("^(a+)+$", "a" * 1_000_000 + "b")
    assert not _matches("^(a+)+$", "a" * 10_000 + "b")
    assert _matches("^(a+)+$", "a" * 10_000)
    assert time.monotonic() - started < 2


def test_a_pattern_reached_only_through_a_ref_is_checked(w):
    schema = {
        "type": "object",
        "properties": {"a": {"$ref": "#/x-hidden/p"}},
        "x-hidden": {"p": {"pattern": "^x$"}},
    }
    _run_id(_create(w, output_schema=schema))
    assert valid_output('{"a": "x"}', schema)
    assert not valid_output('{"a": "y"}', schema)
    refused = _create(w, "k2", output_schema={**schema, "x-hidden": {"p": {"pattern": "(?=x)"}}})
    assert (refused.status_code, _reason(refused)) == (422, "invalid_schema")
    assert "unsupported pattern" in refused.json()["detail"]["message"]


def test_checking_a_schema_never_compiles_its_pattern_with_python(w, monkeypatch):
    seen: list[Any] = []
    real = re.compile

    def compile_(pattern: Any, *args: Any) -> Any:
        seen.append(pattern)
        return real(pattern, *args)

    monkeypatch.setattr(re, "compile", compile_)
    # Rust syntax that Python's ``re`` rejects: a format check would refuse it.
    pattern = r"^\p{Greek}+$"
    _run_id(
        _create(w, output_schema=_schema(properties={"a": {"pattern": pattern}})["output_schema"])
    )
    assert valid_output(json.dumps("αβ"), {"pattern": pattern})
    assert pattern not in seen


@pytest.mark.parametrize(
    ("pattern", "why"),
    [
        ("a" * 257, "longer than"),
        (r"\w{1001}", "expand past"),
        ("(?:a{50}){50}", "expand past"),
        ("(?:[ab]{40}c){30}", "expand past"),
        ("a{", "a literal"),
        ("(?x)a {1000}", "x flag"),
        ("a)", "unbalanced"),
        (r"\w{450}", "unsupported pattern"),
        ("a(?=b)", "unsupported pattern"),
        (r"(a)\1", "unsupported pattern"),
    ],
)
def test_a_pattern_too_costly_or_unreadable_is_refused(w, pattern, why):
    response = _create(w, **_schema(properties={"a": {"pattern": pattern}}))
    assert (response.status_code, _reason(response)) == (422, "invalid_schema"), response.text
    assert why in response.json()["detail"]["message"]
    assert _counts(w.db) == (0, 0, 0, 0)


def test_braces_that_repeat_nothing_are_not_counted(w):
    patterns = [r"^\{\d{3}\}$", "^[{}]{3}$", r"^\p{L}{3}$", r"^\x{41}$", "^[[:alpha:]{}]$"]
    properties = {f"a{i}": {"pattern": p} for i, p in enumerate(patterns)}
    _run_id(_create(w, **_schema(properties=properties)))


def test_the_number_of_patterns_and_the_time_to_build_them_are_bounded(w, monkeypatch):
    def refused(count: int, key: str) -> str:
        properties = {f"a{i}": {"pattern": f"a{i}"} for i in range(count)}
        response = _create(w, key, **_schema(properties=properties))
        return "" if response.status_code == 202 else response.json()["detail"]["message"]

    assert "different patterns" in refused(33, "many")
    assert refused(32, "limit") == ""
    monkeypatch.setattr(app_runs, "PATTERN_BUILD_SEC", -1.0)
    assert "too long to build" in refused(1, "slow")


def test_a_string_too_long_to_search_does_not_pass_a_pattern():
    assert _matches("a", "a" * 10_000)
    assert not _matches("a", "a" * 10_001)


def test_a_schema_keyword_in_a_subschema_does_not_drop_the_bounded_checks():
    inner = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "pattern": r"^\p{Greek}+$",
    }
    inline = {"items": inner}
    by_ref = {"items": {"$ref": "#/definitions/d"}, "definitions": {"d": inner}}
    for schema in (inline, by_ref):
        assert valid_output('["αβ"]', schema)
        assert not valid_output('["ab"]', schema)
    unchanged = json.dumps(by_ref)
    valid_output("[]", by_ref)
    assert json.dumps(by_ref) == unchanged


def test_an_absurdly_deep_schema_is_refused_by_the_parser(w):
    text = '{"items":' * 5000 + "{}" + "}" * 5000
    body = json.dumps(_body())[:-1] + ',"output_schema":' + text + "}"
    headers = {**w.key, "Idempotency-Key": "k", "Content-Type": "application/json"}
    assert w.api.post("/api/runs", content=body, headers=headers).status_code in (400, 422)
    assert _counts(w.db) == (0, 0, 0, 0)


def test_acceptable_schemas_and_images_are_admitted(w):
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "additionalProperties": False,
        "required": ["pattern", "items"],
        "properties": {
            # Property names that look like keywords are only names.
            "pattern": {"type": "string"},
            "items": {"type": "array", "items": {"$ref": "#/definitions/item"}},
        },
        "definitions": {"item": {"type": "string"}},
    }
    _run_id(_create(w, "a", output_schema=schema, input=_png_as("image/png")))
    _run_id(
        _create(
            w,
            "b",
            output_schema=schema,
            engine={"backend": "codex", "model": "gpt-6-luna"},
        )
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"tools": ["Bash"]},
        {"node_id": "worker-a"},
        {"access": "full"},
        {"input": [{"type": "file", "path": "/etc/passwd"}]},
        {"engine": {"backend": "claude", "model": "sonnet", "flags": []}},
    ],
)
def test_a_request_cannot_name_tools_nodes_or_other_levels(w, extra):
    assert _create(w, **extra).status_code == 422
    assert _counts(w.db) == (0, 0, 0, 0)


def test_the_idempotency_key_is_required_and_bounded(w):
    missing = w.api.post("/api/runs", json=_body(), headers=w.key)
    assert (missing.status_code, _reason(missing)) == (422, "idempotency_key_required")
    long = _create(w, "k" * 201)
    assert (long.status_code, _reason(long)) == (422, "invalid_idempotency_key")
    assert _counts(w.db) == (0, 0, 0, 0)


def test_an_oversized_or_unreadable_body_stores_nothing(w):
    headers = {**w.key, "Idempotency-Key": "k", "Content-Type": "application/json"}
    big = w.api.post("/api/runs", content=b"{" + b" " * (4 * 1024 * 1024), headers=headers)
    assert (big.status_code, _reason(big)) == (413, "payload_too_large")
    chunked = w.api.post("/api/runs", content=iter([b" " * (1024 * 1024)] * 5), headers=headers)
    assert chunked.status_code == 413
    deep = w.api.post("/api/runs", content=b"[" * 200_000, headers=headers)
    assert deep.status_code in (400, 422), deep.text
    assert w.api.post("/api/runs", content=b"{not json", headers=headers).status_code == 422
    assert _counts(w.db) == (0, 0, 0, 0)


# --------------------------------------------------------------------------- #
# Limits
# --------------------------------------------------------------------------- #
def test_two_keys_of_one_app_share_its_limits_also_in_parallel(w):
    first = _key(w.db, "batch", max_per_day=3)
    second = _key(w.db, "batch", max_per_day=3)
    barrier = threading.Barrier(12)

    def send(i: int) -> Any:
        barrier.wait()
        return _retried(w, f"p{i}", (first, second)[i % 2])

    with ThreadPoolExecutor(12) as pool:
        responses = list(pool.map(send, range(12)))
    assert sorted(r.status_code for r in responses) == [202] * 3 + [429] * 9
    assert {_reason(r) for r in responses if r.status_code == 429} == {"daily_limit_reached"}
    assert _counts(w.db) == (3, 3, 3, 3)
    # Another app is not held back, and a repeat of an admitted run still answers.
    _run_id(_create(w, "other"))
    won = next(i for i, r in enumerate(responses) if r.status_code == 202)
    assert _run_id(_create(w, f"p{won}", auth=first)) == responses[won].json()["run_id"]


@pytest.mark.parametrize("limit", ["MAX_WAITING_RUNS_PER_APP", "MAX_WAITING_RUNS"])
def test_a_full_run_queue_refuses_a_run(w, monkeypatch, limit):
    from src.control import app_runs

    monkeypatch.setattr(app_runs, limit, 1)
    _run_id(_create(w, "a"))
    full = _create(w, "b")
    assert (full.status_code, _reason(full)) == (429, "run_queue_full")
    assert _counts(w.db) == (1, 1, 1, 1)


# --------------------------------------------------------------------------- #
# Keys and scope
# --------------------------------------------------------------------------- #
def _paths(app: Any) -> list[tuple[str, str, str]]:
    """``(kind, method, path)`` for everything the app object serves."""
    from fastapi.routing import iter_route_contexts

    found: list[tuple[str, str, str]] = []
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        path = re.sub(r"\{[^}]+\}", "x", context.path or route.path)
        if isinstance(route, WebSocketRoute):
            found.append(("websocket", "GET", path))
        elif isinstance(route, Mount):
            found.append(("http", "GET", f"{path}/x"))
        else:
            found.extend(("http", method, path) for method in sorted(context.methods or ()))
    return found


def _ask(
    app: Any, kind: str, method: str, path: str, headers: dict[str, str], query: str = ""
) -> tuple[int, bytes]:
    """One raw ASGI request, so that the path arrives exactly as written."""
    sent: list[dict[str, Any]] = []
    scope = {
        "type": kind,
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "scheme": "http",
        "server": ("test", 80),
        "client": ("127.0.0.1", 1),
        "root_path": "",
        "http_version": "1.1",
        "subprotocols": [],
    }

    async def run() -> None:
        async def receive() -> dict[str, Any]:
            if kind == "websocket":
                return {"type": "websocket.connect"}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(dict(message))

        await asyncio.wait_for(app(scope, receive, send), timeout=5)

    asyncio.run(run())
    if sent[0]["type"] == "websocket.close":
        return 403, b"app_key_scope"
    return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])


def _refused_everywhere(app: Any, auth: dict[str, str], allowed: set[tuple[str, str]]) -> int:
    paths = _paths(app)
    assert len(paths) > 20, "no routes were listed"
    for kind, method, path in paths:
        if (method, path) in allowed:
            continue
        status, body = _ask(app, kind, method, path, auth)
        assert (status, b"app_key_scope" in body) == (403, True), (kind, method, path, status)
    return len(paths)


OWN_ROUTES = {("POST", "/api/runs"), ("GET", "/api/runs/x"), ("POST", "/api/runs/x/cancel")}


def test_an_app_key_gets_403_on_every_other_route_of_both_servers(w, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<head></head>")
    monkeypatch.setattr(control_api, "_web_dist_dir", lambda: dist)
    gateway = control_api.build_control_api(w.orchestrator)

    @gateway.websocket("/ws/probe")
    async def probe(websocket: Any) -> None:
        raise AssertionError("an app key reached a websocket")

    listed = {(method, path) for _, method, path in _paths(gateway)}
    assert OWN_ROUTES <= listed
    assert {("GET", "/health"), ("GET", "/api/events/stream"), ("GET", "/assets/x")} <= listed
    _refused_everywhere(gateway, w.key, OWN_ROUTES)
    _refused_everywhere(task_server.app, w.key, set())


def test_spellings_of_a_path_and_other_places_for_the_key_do_not_get_around_it(w):
    raw = w.key["Authorization"].split()[1]
    for method, path in [
        ("GET", "/API/RUNS/x"),
        ("POST", "/Api/Runs"),
        ("POST", "//api/runs"),
        ("POST", "/api//runs"),
        ("POST", "/api/runs/"),
        ("GET", "/api/runs"),
        ("GET", "/api/runs/x/"),
        ("GET", "/api/runs/a/b"),
        ("GET", "/api/runs/../sessions"),
        ("GET", "/api/%73essions"),
        ("DELETE", "/api/runs/x"),
        ("OPTIONS", "/api/runs"),
        ("GET", "/nothing-here"),
    ]:
        assert _ask(w.api.app, "http", method, path, w.key)[0] == 403, (method, path)
    # An encoded slash reaches the app decoded, and is still not one of the three.
    assert w.api.get("/api/runs%2Fx%2Fcancel%2F..", headers=w.key).status_code == 403
    for headers, query in [
        ({}, f"token={raw}"),
        ({}, f"token=%61itk_{raw[5:]}"),
        ({"X-Anything": raw}, ""),
        ({"Authorization": f"AITeamSender {raw}"}, ""),
        ({"Authorization": f"bearer  {raw.upper()}"}, ""),
    ]:
        assert _ask(w.api.app, "http", "GET", "/api/events/stream", headers, query)[0] == 403


def test_another_apps_run_reads_like_one_that_does_not_exist(w):
    run_id = _run_id(_create(w))
    other = _key(w.db, "other")
    for suffix, method in (("", "get"), ("?wait=1", "get"), ("/cancel", "post")):
        theirs = w.api.request(method, f"/api/runs/{run_id}{suffix}", headers=other)
        none = w.api.request(method, f"/api/runs/run_{'0' * 32}{suffix}", headers=other)
        assert (theirs.status_code, theirs.content) == (404, none.content)
        assert none.status_code == 404
    assert w.api.get(f"/api/runs/{run_id}", headers=w.key).json()["status"] == "queued"


def test_revoked_malformed_and_unknown_keys_get_401(w):
    run_id = _run_id(_create(w))
    raw = w.key["Authorization"].split()[1]
    key_id = w.db.list_app_keys()[0].key_id
    _, unknown, _ = app_keys.new_key()
    for bad in (
        "Bearer aitk_",
        "Bearer aitk_nonsense",
        f"Bearer {unknown}",
        f"Bearer aitk_{key_id}_{'a' * 43}",
        f"Basic {raw}",
        f"Bearer {raw}x",
        "Bearer something-else",
        "",
    ):
        headers = {"Authorization": bad, "Idempotency-Key": "z"}
        assert w.api.get(f"/api/runs/{run_id}", headers=headers).status_code == 401, bad
        assert w.api.post("/api/runs", json=_body(), headers=headers).status_code == 401, bad
    assert w.db.revoke_app_key(key_id)
    assert w.api.get(f"/api/runs/{run_id}", headers=w.key).status_code == 401
    assert _create(w).status_code == 401
    assert _counts(w.db) == (1, 1, 1, 1)


def test_the_owner_agents_and_shared_tokens_get_403_on_runs(w, monkeypatch):
    run_id = _run_id(_create(w))
    signed_in = w.api.post("/api/owner/session", headers={"Authorization": f"Bearer {OWNER}"})
    agent = control_api.caller_identity.Caller(kind="agent", id="s", name="n")
    monkeypatch.setattr(w.db, "agent_caller", lambda raw: agent)
    for value in (
        f"Bearer {signed_in.json()['credential']}",
        f"Bearer {OWNER}",
        f"Bearer {SHARED}",
        "AITeamSender some-credential",
    ):
        headers = {"Authorization": value, "Idempotency-Key": "z"}
        for response in (
            w.api.get(f"/api/runs/{run_id}", headers=headers),
            w.api.post("/api/runs", json=_body(), headers=headers),
            w.api.post(f"/api/runs/{run_id}/cancel", headers=headers),
        ):
            assert (response.status_code, _reason(response)) == (403, "app_key_required"), value
    assert _counts(w.db) == (1, 1, 1, 1)


def test_the_raw_key_is_printed_once_and_stored_nowhere(w, caplog):
    caplog.set_level(logging.DEBUG)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert (
            key_script.main(
                [
                    "create",
                    "news",
                    "--access",
                    "none,read",
                    "--engine",
                    "claude:sonnet,haiku",
                    "--read-folder",
                    "worker-a:/srv/repo",
                ]
            )
            == 0
        )
    raw = out.getvalue().strip()
    assert app_keys.key_id_of(raw)
    assert raw not in err.getvalue()
    secret = raw.split("_", 2)[2]
    headers = {"Authorization": f"Bearer {raw}"}
    run_id = _run_id(_create(w, auth=headers))
    w.api.get(f"/api/runs/{run_id}", headers=headers)
    w.api.post(f"/api/runs/{run_id}/cancel", headers=headers)
    errors = [
        _create(w, "bad", auth=headers, access="web"),
        w.api.get("/api/sessions", headers=headers),
    ]
    listed = io.StringIO()
    with redirect_stdout(listed):
        assert key_script.main(["list"]) == 0
        assert key_script.main(["revoke", app_keys.key_id_of(raw) or ""]) == 0
    dump = "\n".join(w.db._conn().iterdump())
    assert "caller_audit" in dump and "'app'" in dump  # the app's writes are audited
    for text in (dump, caplog.text, listed.getvalue(), *(e.text for e in errors)):
        assert secret not in text
    assert _create(w, "after", auth=headers).status_code == 401
    with redirect_stderr(io.StringIO()):
        assert key_script.main(["revoke", "none"]) == 1
        assert key_script.main(["create", "Bad Name", "--engine", "claude:sonnet"]) == 2


# --------------------------------------------------------------------------- #
# Waiting and cancel
# --------------------------------------------------------------------------- #
def test_wait_returns_as_soon_as_the_run_ends(w):
    run_id = _run_id(_create(w))
    key = w.db.list_app_keys()[0]

    def end() -> None:
        w.db.cancel_app_run(key.app, run_id)
        notify_turn_queue_changed()

    timer = threading.Timer(0.3, end)
    timer.start()
    loop_time = asyncio.new_event_loop().time
    start = loop_time()
    response = w.api.get(f"/api/runs/{run_id}?wait=30", headers=w.key)
    assert response.json()["status"] == "cancelled"
    assert loop_time() - start < 5
    assert w.api.get(f"/api/runs/{run_id}?wait=31", headers=w.key).status_code == 422


def test_wait_answers_the_current_state_when_the_time_is_up(w):
    run_id = _run_id(_create(w))
    response = w.api.get(f"/api/runs/{run_id}?wait=1", headers=w.key)
    assert (response.status_code, response.json()["status"]) == (200, "queued")


def test_waiters_are_bounded_and_a_client_that_leaves_frees_its_place(w, monkeypatch):
    monkeypatch.setattr(run_routes, "MAX_WAITERS_PER_APP", 1)
    run_id = _run_id(_create(w))
    app = w.api.app

    async def scenario() -> None:
        gone = asyncio.Event()

        async def call(left: asyncio.Event) -> list[dict[str, Any]]:
            sent: list[dict[str, Any]] = []
            first = True

            async def receive() -> dict[str, Any]:
                nonlocal first
                if first:
                    first = False
                    return {"type": "http.request", "body": b"", "more_body": False}
                await left.wait()
                return {"type": "http.disconnect"}

            async def send(message: dict[str, Any]) -> None:
                sent.append(dict(message))

            path = f"/api/runs/{run_id}"
            await app(
                {
                    "type": "http",
                    "method": "GET",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": b"wait=30",
                    "headers": [(b"authorization", w.key["Authorization"].encode())],
                    "scheme": "http",
                    "server": ("test", 80),
                    "client": ("127.0.0.1", 1),
                    "root_path": "",
                    "http_version": "1.1",
                },
                receive,
                send,
            )
            return sent

        waiting = asyncio.create_task(call(gone))
        await asyncio.sleep(0.5)
        second = await asyncio.wait_for(call(asyncio.Event()), timeout=5)
        assert second[0]["status"] == 429
        gone.set()
        await asyncio.wait_for(waiting, timeout=5)
        third_leaves = asyncio.Event()
        third = asyncio.create_task(call(third_leaves))
        await asyncio.sleep(0.5)
        assert not third.done()  # it got the freed place and is waiting
        third_leaves.set()
        assert (await asyncio.wait_for(third, timeout=5))[0]["status"] == 200

    asyncio.run(scenario())


def test_cancelling_a_waiting_run_ends_it_and_repeating_answers_the_same(w):
    run_id = _run_id(_create(w))
    first = w.api.post(f"/api/runs/{run_id}/cancel", headers=w.key)
    assert (first.status_code, first.json()["status"]) == (200, "cancelled")
    assert first.json()["attempts"][0]["outcome"] == "cancelled"
    assert w.db.get_task(_attempt(w.db, run_id)["task_id"])["status"] == "withdrawn"
    again = w.api.post(f"/api/runs/{run_id}/cancel", headers=w.key)
    assert again.json() == first.json()


@pytest.mark.parametrize(
    ("turn_status", "ends"), [("pending", True), ("running", False)], ids=["pending", "running"]
)
def test_cancel_of_an_active_run_takes_the_ordinary_turn_cancel(w, turn_status, ends):
    run_id = _run_id(_create(w))
    task_id = _attempt(w.db, run_id)["task_id"]
    with w.db._write() as conn:
        conn.execute(
            "UPDATE mesh_tasks SET status = ?, claim_token = ?, claimed_by = ?, "
            "started_at = ? WHERE id = ?",
            (
                turn_status,
                None if ends else "token",
                None if ends else "worker-a",
                None if ends else "now",
                task_id,
            ),
        )
    got = w.api.post(f"/api/runs/{run_id}/cancel", headers=w.key).json()
    assert got["status"] == ("cancelled" if ends else "running")
    controls = w.db._conn().execute(
        "SELECT COUNT(*) FROM mesh_tasks WHERE action = ?", (tq.CANCEL_MANAGED_ACTION,)
    )
    assert controls.fetchone()[0] == (0 if ends else 1)


def test_waiting_and_running_runs_are_counted_per_app_for_the_owner(w):
    _run_id(_create(w, "a"))
    running = _run_id(_create(w, "b"))
    with w.db._write() as conn:
        conn.execute(
            "UPDATE mesh_tasks SET status = 'running' WHERE id = ?",
            (_attempt(w.db, running)["task_id"],),
        )
    owner = {"Authorization": f"Bearer {OWNER}"}
    assert w.api.get("/api/app-runs/counts", headers=owner).json() == {
        "apps": [
            {
                "app": "digest",
                "waiting": 1,
                "running": 1,
                "estimated_cost_usd_30d": None,
                "unpriced_runs_30d": 0,
            }
        ]
    }
    assert w.api.get("/api/app-runs/counts", headers=w.key).status_code == 403
    # The shared worker token is not the owner.
    shared = w.api.get("/api/app-runs/counts", headers={"Authorization": f"Bearer {SHARED}"})
    assert shared.status_code == 403


# --------------------------------------------------------------------------- #
# Out of sight, and no other turn
# --------------------------------------------------------------------------- #
def test_a_runs_session_is_left_out_of_lists_search_and_counts(w):
    ordinary = w.orchestrator.session_service.create_session(
        backend="claude", repo_path="/srv/ordinary", node_id="worker-a"
    ).session.session_id
    session_id = _attempt(w.db, _run_id(_create(w)))["session_id"]
    owner = {"Authorization": f"Bearer {OWNER}"}

    def listed(url: str) -> set[str]:
        response = w.api.get(url, headers=owner)
        assert response.status_code == 200, response.text
        return {s["session_id"] for s in response.json()["sessions"]}

    assert listed("/api/sessions") == {ordinary}
    assert listed("/api/sessions?app_runs=true") == {ordinary, session_id}
    assert listed("/api/sessions/search") == {ordinary}
    assert listed(f"/api/sessions/search?q={session_id}") == set()
    assert listed("/api/sessions/search?app_runs=true") == {ordinary, session_id}
    searched = w.api.get("/api/sessions/search", headers=owner).json()
    assert searched["counts"]["all"] == 1
    assert sum(f["count"] for f in searched["backends"]) == 1
    # Naming it still opens it.
    assert w.api.get(f"/api/sessions/{session_id}", headers=owner).status_code == 200
    activity = node_activity(w.db, ["worker-a"])["worker-a"]
    assert [s.session_id for s in activity.sessions] == [ordinary]
    assert sum(activity.counts.values()) == 1
    assert w.db.stats()["sessions_total"] == 1
    store = w.orchestrator.session_service.store
    assert {s.session_id for s in store.list_all(app_runs=False)} == {ordinary}
    # Lifecycle work still sees it.
    assert session_id in {s.session_id for s in store.list_all()}


def test_no_caller_can_add_a_turn_to_a_runs_session(w, monkeypatch):
    attempt = _attempt(w.db, _run_id(_create(w)))
    session_id = attempt["session_id"]
    for source in ("human", "operator", "system", "app", "runtime"):
        with pytest.raises(tq.ScopeForbiddenError):
            w.db.enqueue_turn(
                session_id=session_id, body="more", operation_id=source, turn_source=source
            )
    # An agent's send, refused before its credential is even read.
    with pytest.raises(tq.ScopeForbiddenError, match="no other turn"):
        w.db.enqueue_turn(
            session_id=session_id,
            body="more",
            turn_source="agent",
            sender_session_id="other",
            sender_capability_hash="x",
        )
    owner = {"Authorization": f"Bearer {OWNER}"}
    response = w.api.post(
        f"/api/sessions/{session_id}/turn-requests",
        json={"body": "more"},
        headers={**owner, "Idempotency-Key": "x"},
    )
    assert response.status_code >= 400, response.text
    assert _counts(w.db)[3] == 1
    peers = w.db._conn().execute(f"SELECT COUNT(*) FROM sessions WHERE {db_mod.NOT_APP_RUN_SQL}")
    assert peers.fetchone()[0] == 0


def test_the_json_fallback_also_leaves_run_sessions_out(w, monkeypatch):
    session_id = _attempt(w.db, _run_id(_create(w)))["session_id"]
    monkeypatch.setattr(db_mod, "get_db", lambda: None)
    store = SessionStore()
    assert store.list_summaries() == [] and store.list_all(app_runs=False) == []
    assert [s.session_id for s in store.list_all()] == [session_id]


def test_a_repeat_is_answered_when_the_catalog_no_longer_has_the_model(w, monkeypatch):
    run_id = _run_id(_create(w))
    from src.control import app_run_admission

    monkeypatch.setattr(app_run_admission, "unknown_model_detail", lambda *a: "gone")
    assert _run_id(_create(w)) == run_id
    assert (_create(w, "new").status_code, _counts(w.db)) == (422, (1, 1, 1, 1))


def test_a_database_that_cannot_be_read_is_503(w, monkeypatch):
    def broken(*_: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    run_id = _run_id(_create(w))
    for name, call in (
        ("app_key_record", lambda: _create(w, "x")),
        ("app_run_for_key", lambda: _create(w, "x")),
        ("cancel_app_run", lambda: w.api.post(f"/api/runs/{run_id}/cancel", headers=w.key)),
    ):
        monkeypatch.setattr(w.db, name, broken)
        response = call()
        assert (response.status_code, _reason(response)) == (503, "run_store_unavailable"), name
        monkeypatch.delattr(w.db, name)


def test_the_key_script_runs_as_a_program(tmp_path):
    """As production runs it: a plain interpreter in another directory."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "app_keys.py"
    env = {
        **os.environ,
        "AI_TEAM_ENV_FILE": str(tmp_path / "none.env"),
        "MESH_DB_PATH": str(tmp_path / "keys.db"),
        "MESH_SHADOW_WRITE": "true",
    }
    run = subprocess.run(
        [sys.executable, str(script), "create", "digest", "--engine", "claude:haiku"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    assert app_keys.key_id_of(run.stdout.strip().splitlines()[-1]), run.stdout
    (tmp_path / "none.env").unlink(missing_ok=True)


def test_the_key_script_reports_an_unwritable_database_without_printing_a_key(monkeypatch, capsys):
    class ReadonlyDB:
        def create_app_key(self, *_args: object) -> None:
            raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(key_script.mesh_db, "get_db", lambda: ReadonlyDB())
    result = key_script.main(["create", "digest", "--engine", "claude:haiku"])
    captured = capsys.readouterr()
    assert result == 1
    assert captured.out == ""
    assert captured.err.count("\n") == 1
    assert "account that owns the data directory" in captured.err


def _stall(w: Any, body: bytes) -> tuple[float, Any]:
    """The most work the event loop did in one go while ``body`` was answered, and the
    answer. CPU time of the loop's thread, so that a loaded host does not count."""

    async def go() -> tuple[float, Any]:
        worst = 0.0
        done = asyncio.Event()

        async def beat() -> None:
            nonlocal worst
            while not done.is_set():
                before = time.thread_time()
                await asyncio.sleep(0.01)
                worst = max(worst, time.thread_time() - before)

        transport = httpx.ASGITransport(app=w.api.app)
        headers = {**w.key, "Idempotency-Key": "k", "Content-Type": "application/json"}
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            task = asyncio.create_task(beat())
            await asyncio.sleep(0.05)
            response = await client.post("/api/runs", content=body, headers=headers)
            done.set()
            await task
        return worst, response

    return asyncio.run(go())


def _unknown_fields(size: int) -> bytes:
    body = json.dumps(_body())[:-1]
    return (body + "".join(f',"{i:x}":0' for i in range(size)) + "}").encode()


HOSTILE: dict[str, Callable[[], bytes]] = {
    "many unknown fields": lambda: _unknown_fields(29_000),
    "a long input list": lambda: json.dumps(
        _body(input=[0] * 500_000), separators=(",", ":")
    ).encode(),
    "4 MiB of unknown fields": lambda: _unknown_fields(420_000),
    "many fields in engine": lambda: json.dumps(
        _body(engine={f"{i:x}": 0 for i in range(100_000)})
    ).encode(),
    "a huge schema": lambda: json.dumps(
        _body(output_schema={"a": [[[]]] * 500_000}), separators=(",", ":")
    ).encode(),
    "many fields in a part": lambda: json.dumps(
        _body(input=[{f"{i:x}": 0 for i in range(100_000)}])
    ).encode(),
}


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_a_hostile_body_neither_holds_the_event_loop_nor_is_echoed(w, case):
    stall, response = _stall(w, HOSTILE[case]())
    assert response.status_code == 422
    # Alone on the Pi the worst case takes 0.4 s; it took 13 to 16 s.
    assert stall < 1.5
    assert len(response.content) < 10_000
    detail = response.json()["detail"]
    if case == "a huge schema":
        assert detail["reason"] == "invalid_schema"
    else:
        assert len(detail) <= 20 and all(set(e) == {"type", "loc", "msg"} for e in detail)
    assert _counts(w.db) == (0, 0, 0, 0)


def test_a_422_of_any_route_is_bounded_and_echoes_nothing(w):
    response = w.api.post(
        "/api/instructions",
        json={"description": "d", "target_files": list(range(1000)), "x" * 5000: 1},
        headers={"Authorization": f"Bearer {OWNER}"},
    )
    assert response.status_code == 422
    assert len(response.json()["detail"]) == 20
    assert all(set(e) == {"type", "loc", "msg"} for e in response.json()["detail"])


def test_a_claude_schema_must_fit_the_command_line(w):
    # Quoting doubles every quote, so the limit is on the quoted argument.
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": [f"p{i}" for i in range(800)],
        "properties": {f"p{i}": {"type": "string"} for i in range(800)},
    }
    assert len(json.dumps(schema)) < app_runs.MAX_CLAUDE_SCHEMA_ARG < app_runs.MAX_SCHEMA_BYTES
    refused = _create(w, output_schema=schema)
    assert (refused.status_code, _reason(refused)) == (422, "invalid_schema")
    assert "command line" in refused.json()["detail"]["message"]
    _run_id(_create(w, output_schema=schema, engine={"backend": "codex", "model": "gpt-6-luna"}))


def _stalled_bodies(w: Any, auth: dict[str, str], count: int, then: Callable[[Any], Any]) -> Any:
    """``then(client)`` while ``count`` uploads of 4 MB that send nothing hold on."""

    async def go() -> tuple[list[int], Any]:
        answers: list[int] = []
        release = asyncio.Event()

        async def receive() -> dict[str, Any]:
            await release.wait()
            return {"type": "http.disconnect"}

        async def send(message: Any) -> None:
            if "status" in message:
                answers.append(message["status"])

        headers = [(b"content-length", b"4000000")]
        headers += [(k.lower().encode(), v.encode()) for k, v in auth.items()]
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/runs",
            "raw_path": b"/api/runs",
            "query_string": b"",
            "headers": headers,
            "http_version": "1.1",
            "scheme": "http",
            "client": ("127.0.0.1", 1),
            "server": ("t", 80),
            "root_path": "",
        }
        tasks = [asyncio.create_task(w.api.app(scope, receive, send)) for _ in range(count)]
        await asyncio.sleep(0.3)
        transport = httpx.ASGITransport(app=w.api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            result = await then(client)
        early = list(answers)
        release.set()
        await asyncio.gather(*tasks)
        return early, result

    return asyncio.run(go())


def _large_post(auth: dict[str, str]) -> Callable[[Any], Any]:
    body = json.dumps(_body(instructions="x" * 200_000, input=_png_as("image/png") * 16))
    body += " " * 300_000

    async def post(client: Any) -> int:
        headers = {**auth, "Idempotency-Key": "big", "Content-Type": "application/json"}
        return (await client.post("/api/runs", content=body, headers=headers)).status_code

    return post


def test_one_apps_stalled_uploads_leave_the_others_their_places(w):
    other = _key(w.db, "other")
    early, status = _stalled_bodies(w, w.key, 4, _large_post(other))
    assert (early, status) == ([429, 429], 202)
    early, status = _stalled_bodies(w, w.key, 2, _large_post(w.key))
    assert (early, status) == ([], 429)


@pytest.mark.parametrize(
    "auth",
    [{}, {"Authorization": "Bearer aitk_" + "0" * 16 + "_" + "a" * 43}],
    ids=["none", "unknown-key"],
)
def test_without_a_live_key_a_large_body_is_not_read(w, auth):
    early, status = _stalled_bodies(w, auth, 4, _large_post(w.key))
    assert (early, status) == ([401] * 4, 202)


def test_an_app_has_two_admissions_at_once(w, monkeypatch):
    from src.control import app_run_admission

    held, release = threading.Semaphore(0), threading.Event()
    real = app_run_admission.admit_run

    def slow(db: Any, store: Any, key: Any, body: Any, idempotency_key: Any) -> Any:
        if key.app == "digest":
            held.release()
            assert release.wait(10)
        return real(db, store, key, body, idempotency_key)

    monkeypatch.setattr(app_run_admission, "admit_run", slow)
    other = _key(w.db, "other")
    with ThreadPoolExecutor(2) as pool, w.api:
        waiting = [pool.submit(_create, w, name) for name in ("a", "b")]
        assert held.acquire(timeout=10) and held.acquire(timeout=10)
        third = _create(w, "c")
        assert (third.status_code, _reason(third)) == (429, "too_many_admissions")
        _run_id(_create(w, "d", auth=other))
        release.set()
        assert [f.result(timeout=10).status_code for f in waiting] == [202, 202]
        _run_id(_create(w, "c"))
