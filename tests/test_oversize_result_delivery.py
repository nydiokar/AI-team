"""[#452] An oversized managed result neither stops the carrier nor loses text.

The carrier path runs against the real task server and a real MeshDB, and the
bytes on the wire are the ones ``_HTTP.post`` really produces.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import src.control.task_server as ts
import src.worker.agent as agent_mod
from src.worker.managed_result_spool import ManagedResultSpool, ResultSpoolError
from tests.test_turn_queue_carrier_integration import (
    NODE,
    TOKEN,
    _ClientHTTP,
    _FakeBackend,
    _row,
    _run_one,
    _seed_turn,
    _worker,
)
from tests.test_turn_queue_carrier_integration import (
    db as carrier_db,
)

_CHARS = 500_000  # WORKER_MAX_OUTPUT_CHARS, per text field
_CUT = "cut to fit the result limit"


db = pytest.fixture(carrier_db.__wrapped__)


class _WireHTTP(_ClientHTTP):
    """The carrier's own ``post`` encoding, delivered to the in-process server."""

    post = agent_mod._HTTP.post

    def __init__(self, client: TestClient) -> None:
        super().__init__(client)
        self.down = False

    def _request(self, method: str, path: str, *, data: bytes | None, timeout: int) -> Any:
        self.calls.append((method, path, data))
        if self.down and path.endswith("/result-managed"):
            raise TimeoutError("server down")
        headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
        return self._raise_or_return(
            path, self.client.request(method, path, content=data, headers=headers)
        )


class _Crash(BaseException):
    """The process dies here: nothing in the carrier handles it."""


def _crash(*_a: Any, **_k: Any) -> Any:
    raise _Crash


def _backend(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> list[str]:
    runs: list[str] = []

    class _Backend(_FakeBackend):
        async def __call__(self, *a: Any, **k: Any) -> dict[str, Any]:
            runs.append("turn")
            return {**await super().__call__(*a, **k), **fields}

    monkeypatch.setattr(agent_mod, "_execute_task", _Backend())
    return runs


def _turn(w: Any, db: Any, task_id: str) -> Any:
    _seed_turn(db, task_id, f"sess-{task_id}")
    _run_one(w, task_id)
    return _row(db, task_id)


def _carrier(tmp_path: Path, *, cap: int | None = None) -> Any:
    w = _worker(tmp_path, _WireHTTP(TestClient(ts.app)))
    if cap:
        w._result_spool.max_envelope_bytes = cap
    return w


def _restart(tmp_path: Path, cap: int | None = None) -> Any:
    w = _worker(tmp_path, _WireHTTP(TestClient(ts.app)), incarnation="inc-2")
    if cap:
        w._result_spool.max_envelope_bytes = cap
    w._restore_managed_claims_block()
    w._replay_result_spool()
    return w


def _artifacts(w: Any, pattern: str = "*.resolved") -> list[Path]:
    return list((w._result_spool.dir / "oversize").glob(pattern))


def _result(row: Any) -> dict[str, Any]:
    return json.loads(row["result"])


def _big_fields(char: str = "\x01") -> dict[str, str]:
    """Control characters escape to six bytes each: over a 6,000-byte cap."""
    usage = json.dumps({"type": "result", "usage": {"input_tokens": 7, "output_tokens": 3}})
    return {
        "output": "reply " + char * 300,
        "raw_stderr": "first\n" + char * 900 + "\nlast",
        "raw_stdout": "\n".join([usage, json.dumps({"type": "noise", "text": "n" * 4000})]),
    }


@pytest.mark.parametrize("char", ["ж", "語", "\U0001f600"], ids=["cyrillic", "cjk", "emoji"])
def test_three_full_fields_of_normal_text_are_sent_whole(db, tmp_path, monkeypatch, char):
    text = char * _CHARS
    _backend(monkeypatch, output=text, raw_stdout=text, raw_stderr=text)
    w = _carrier(tmp_path)

    row = _turn(w, db, "t-full")

    assert row["status"] == "completed", row["blocked_reason"]
    assert _result(row)["output"] == text
    assert not _artifacts(w, "*")
    assert w._managed_claims_blocked is None


@pytest.mark.parametrize("success", [True, False], ids=["success", "failure"])
def test_over_the_cap_is_delivered_cut_with_the_full_copy_kept(
    db, tmp_path, monkeypatch, caplog, success
):
    fields = _big_fields()
    _backend(monkeypatch, success=success, **fields)
    w = _carrier(tmp_path, cap=6000)

    with caplog.at_level(logging.WARNING):
        row = _turn(w, db, "t-cut")

    assert row["status"] == ("completed" if success else "failed"), row["blocked_reason"]
    [artifact] = _artifacts(w)
    full = json.loads(artifact.read_text(encoding="utf-8"))
    assert {k: full[k] for k in fields} == fields
    sent = json.loads([d for _m, p, d in w._http.calls if p.endswith("/result-managed")][0])
    assert len(json.dumps(sent, ensure_ascii=False).encode()) <= 6000
    # Diagnostics go before the reply, which fits once they are cut.
    assert sent["output"] == fields["output"]
    for field in ("raw_stderr", "raw_stdout"):
        assert _CUT in sent[field] and NODE in sent[field] and artifact.name in sent[field]
        assert f"original {len(fields[field])} chars" in sent[field]
    lines = [json.loads(line) for line in sent["raw_stdout"].splitlines()]
    assert lines[0]["type"] == "ai_team_truncated"
    assert sent["usage"]["input_tokens"] == 7
    assert "event=managed_result_cut" in caplog.text
    # The carrier goes on claiming, also after a restart.
    assert w._managed_claims_blocked is None
    assert _turn(w, db, "t-next")["status"] == row["status"]
    assert _restart(tmp_path)._managed_claims_blocked is None


def test_oversized_reply_is_cut_at_a_character_and_marked(db, tmp_path, monkeypatch):
    output = "\x01\U0001f600" * 2000
    _backend(monkeypatch, output=output)
    w = _carrier(tmp_path, cap=4000)

    row = _turn(w, db, "t-reply")

    assert row["status"] == "completed", row["blocked_reason"]
    reply = _result(row)["output"]
    head, marker = reply.split("\n\n[output " + _CUT)
    assert output.startswith(head) and head
    assert _artifacts(w)[0].name in marker
    row["reply_text"].encode("utf-8")


def test_raised_limit_raw_stderr_over_the_server_field_limit(db, tmp_path, monkeypatch):
    _backend(monkeypatch, raw_stderr="e" * (1024 * 1024 + 10) + "last")
    w = _carrier(tmp_path)

    row = _turn(w, db, "t-stderr")

    assert row["status"] == "completed", row["blocked_reason"]
    assert len(_artifacts(w)) == 1
    [sent] = [json.loads(d) for _m, p, d in w._http.calls if p.endswith("/result-managed")]
    assert _CUT in sent["raw_stderr"] and sent["raw_stderr"].endswith("last")  # the tail
    assert len(sent["raw_stderr"]) <= 1024 * 1024


def test_lone_surrogate_does_not_lose_the_result(db, tmp_path, monkeypatch):
    # A lone surrogate, and a pair split into two code points.
    _backend(monkeypatch, output="ok \udcff and \ud83d\ude00 é")
    w = _carrier(tmp_path)

    row = _turn(w, db, "t-sur")

    assert row["status"] == "completed", row["blocked_reason"]
    assert _result(row)["output"] == "ok � and \U0001f600 é"


def test_full_copy_keeps_a_lone_surrogate(db, tmp_path, monkeypatch):
    output = "\udcff" + "\x01" * 2000
    _backend(monkeypatch, output=output)
    w = _carrier(tmp_path, cap=4000)

    assert _turn(w, db, "t-sur2")["status"] == "completed"
    assert json.loads(_artifacts(w)[0].read_text(encoding="utf-8"))["output"] == output


@pytest.mark.parametrize("failing", ["preserve_oversize", "commit"])
def test_no_cut_result_without_a_kept_copy_and_a_spooled_envelope(
    db, tmp_path, monkeypatch, failing
):
    _backend(monkeypatch, **_big_fields())
    w = _carrier(tmp_path, cap=6000)
    original = getattr(ManagedResultSpool, failing)
    calls: list[int] = []

    def broken(self: Any, *a: Any) -> Any:
        calls.append(1)
        if failing == "commit" and len(calls) == 1:
            return original(self, *a)  # the oversize refusal itself
        raise ResultSpoolError("disk full")

    monkeypatch.setattr(ManagedResultSpool, failing, broken)

    row = _turn(w, db, "t-hold")

    assert row["status"] == "recovery_required"
    assert row["result"] in (None, "")
    assert not [p for _m, p, _d in w._http.calls if p.endswith("/result-managed")]
    assert w._managed_claims_blocked == "oversize_result:t-hold"
    assert len(_artifacts(w, "*.json")) == (1 if failing == "commit" else 0)
    assert (
        f"artifact={'write_failed' if failing != 'commit' else w._result_spool.dir}"
        in (row["blocked_reason"])
    )


def test_crash_after_the_full_copy_is_a_visible_hold(db, tmp_path, monkeypatch):
    runs = _backend(monkeypatch, **_big_fields())
    w = _carrier(tmp_path, cap=6000)
    with monkeypatch.context() as m:
        m.setattr("src.worker.managed_result_spool.bound_envelope", _crash)
        with pytest.raises(_Crash):
            _turn(w, db, "t-c1")

    w2 = _restart(tmp_path, cap=6000)
    asyncio.run(w2._reconcile_managed_claims())

    assert _row(db, "t-c1")["status"] == "recovery_required"
    assert w2._managed_claims_blocked
    assert len(_artifacts(w2, "*.json")) == 1
    assert runs == ["turn"]


def test_crash_after_spooling_the_cut_result_delivers_it(db, tmp_path, monkeypatch):
    runs = _backend(monkeypatch, **_big_fields())
    w = _carrier(tmp_path, cap=6000)
    with monkeypatch.context() as m:
        m.setattr(ManagedResultSpool, "resolve_oversize", _crash)
        with pytest.raises(_Crash):
            _turn(w, db, "t-c2")
    assert _artifacts(w, "*.json")

    w2 = _restart(tmp_path, cap=6000)
    assert w2._managed_claims_blocked is None
    asyncio.run(w2._redeliver_spooled_results())

    row = _row(db, "t-c2")
    assert row["status"] == "completed"
    assert len(_artifacts(w2)) == 1 and runs == ["turn"]
    assert not w2._result_spool.list_spooled()


def test_undelivered_cut_result_survives_a_restart(db, tmp_path, monkeypatch):
    runs = _backend(monkeypatch, **_big_fields())
    w = _carrier(tmp_path, cap=6000)
    w._http.down = True
    assert _turn(w, db, "t-down")["status"] == "running"
    assert w._managed_claims_blocked is None

    w2 = _restart(tmp_path, cap=6000)
    assert w2._managed_claims_blocked is None
    asyncio.run(w2._redeliver_spooled_results())

    assert _row(db, "t-down")["status"] == "completed" and runs == ["turn"]


def test_spool_file_of_the_previous_worker_version_replays(db, tmp_path, monkeypatch):
    _backend(monkeypatch)
    w = _carrier(tmp_path)
    w._http.down = True
    assert _turn(w, db, "t-old")["status"] == "running"
    [path] = w._result_spool.dir.glob("*.json")
    body = json.loads(path.read_text(encoding="utf-8"))
    body["envelope"]["output"] = "старый \udcff"
    path.write_text(json.dumps(body), encoding="utf-8")  # ASCII escapes, as before

    w2 = _restart(tmp_path)
    asyncio.run(w2._redeliver_spooled_results())

    assert _result(_row(db, "t-old"))["output"] == "старый �"


def test_eviction_logs_which_artifact(tmp_path, monkeypatch, caplog):
    import src.worker.managed_result_spool as spool_module

    monkeypatch.setattr(spool_module, "MAX_OVERSIZE_ARTIFACT_BYTES", 150)
    spool = ManagedResultSpool(tmp_path)
    first = spool.preserve_oversize("turn-a", "tok-a", {"output": "a" * 100})
    spool.resolve_oversize(first)

    with caplog.at_level(logging.WARNING):
        spool.preserve_oversize("turn-b", "tok-b", {"output": "b" * 100})

    assert f"event=managed_oversize_artifact_evicted name={first.name}.resolved" in caplog.text
