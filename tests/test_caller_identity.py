"""Who is calling: owner devices, agents as themselves, and the raw owner token going away."""

from __future__ import annotations

import ast
import asyncio
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.control import caller_identity as ci
from src.control import control_api
from src.control import owner_token_watch as watch
from src.core import agent_credential
from tests.test_turn_queue_sender import (
    ADMIN,
    MGR,
    SOLO,
    WORKER,
    WRK,
    _cap,
    _mk_world,
    _raw_sql,
)

RAW = {"Authorization": f"Bearer {ADMIN}"}
SHARED = {"Authorization": f"Bearer {WORKER}"}
FLAG = "/api/flags/CACHE_HEARTBEAT_ACTIVE"
T0 = datetime(2027, 1, 2, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_counted_uses():
    ci._pending.clear()
    yield
    ci._pending.clear()


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: ADMIN)
    return _mk_world(tmp_path, monkeypatch)


@pytest.fixture
def agent(w) -> dict[str, str]:
    return {"Authorization": f"AITeamSender {_cap(w, 'solo-t1', SOLO)}"}


def _owner(w: Any) -> dict[str, str]:
    response = w.api.post("/api/owner/session", headers=RAW)
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['credential']}"}


def _audit(w: Any) -> list[ci.AuditEntry]:
    return ci.list_audit(w.db._conn())


def _name(w: Any, session_id: str) -> str:
    name = ci.agent_name(w.db._conn(), session_id)
    assert name
    return name


def _retire(w: Any) -> None:
    w.db.set_runtime_flag(ci.OWNER_TOKEN_RETIRED_FLAG, True)


def test_an_existing_database_gains_the_tables_and_keeps_its_rows(historical_mesh_db, tmp_path):
    from src.control.db import MeshDB

    path = str(tmp_path / "v61.db")
    before = historical_mesh_db(path, 61)
    assert (
        not before._conn()
        .execute("SELECT 1 FROM sqlite_master WHERE name = 'caller_audit'")
        .fetchone()
    )
    before.set_runtime_flag("CACHE_HEARTBEAT_ACTIVE", True, set_by="ops")
    before.close()
    for _ in range(2):  # the gateway and the task server both open it
        conn = MeshDB(path)._conn()
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] >= 62
        assert conn.execute("SELECT set_by FROM runtime_flags").fetchone()[0] == "ops"
        assert ci.list_audit(conn) == ci.list_owner_token_uses(conn) == []


# --- owner devices


def test_device_credential_names_the_device_and_holds_no_token():
    credential = ci.issue_owner_device("secret-token", "Chrome,  Windows", now=1000)
    assert ci.read_owner_device("secret-token", credential, now=1000) == "Chrome, Windows"
    assert "secret" not in credential


@pytest.mark.parametrize("age", [-61, ci.OWNER_DEVICE_TTL.total_seconds() + 1])
def test_device_credential_outside_its_lifetime_is_refused(age):
    credential = ci.issue_owner_device("t", "d", now=1_000_000)
    assert ci.read_owner_device("t", credential, now=1_000_000 + age) is None


def test_forged_or_rotated_device_credentials_are_refused():
    credential = ci.issue_owner_device("t", "d")
    prefix, body, signature = credential.split(".")
    other = ci.issue_owner_device("t", "someone else").split(".")[1]
    for bad in (
        ci.issue_owner_device("rotated", "d"),
        f"{prefix}.{other}.{signature}",
        f"{prefix}.{body}.",
        f"{prefix}.{body}.é",
        f"{prefix}..{signature}",
        "aitd1",
        "",
        None,
        "x" * 5000,
    ):
        assert ci.read_owner_device("t", bad) is None
    assert ci.read_owner_device("", ci.issue_owner_device("", "d")) is None


def test_a_signed_in_device_is_the_owner_and_can_renew(w):
    owner = _owner(w)
    me = w.api.get("/api/identity/me", headers=owner).json()
    assert (me["kind"], me["name"]) == ("owner", "owner")
    assert me["device"].startswith("testclient at ")
    assert w.api.post("/api/owner/session", headers=owner).status_code == 200


def test_every_owner_device_is_the_same_case_owner_as_the_token_was(w):
    first, second = _owner(w)["Authorization"], f"Bearer {ci.issue_owner_device(ADMIN, 'phone')}"
    before = control_api._owner_actor_identity(f"Bearer {ADMIN}")
    assert before and before.startswith("operator:web:")
    assert control_api._owner_actor_identity(first) == before
    assert control_api._owner_actor_identity(second) == before
    assert control_api._owner_actor_identity(f"Bearer {WORKER}") is None


def test_only_the_owner_signs_in_or_names_the_owner(w, agent):
    for headers in (agent, SHARED):
        assert w.api.post("/api/owner/session", headers=headers).status_code == 403
        renamed = w.api.put("/api/owner/name", json={"name": "Imposter"}, headers=headers)
        assert renamed.status_code == 403
    owner = _owner(w)
    assert w.api.put("/api/owner/name", json={"name": " Nyd  I. "}, headers=owner).json() == {
        "ok": True,
        "name": "Nyd I.",
    }
    assert w.api.get("/api/identity/me", headers=owner).json()["name"] == "Nyd I."


def test_a_device_that_runs_agents_is_not_signed_in_by_loading_the_page(w, tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<head></head>")
    monkeypatch.setattr(control_api, "_web_dist_dir", lambda: dist)
    _raw_sql(w, "UPDATE nodes SET tailscale_ip = '100.101.1.9', last_heartbeat = ?", ci._now())

    def page(ip: str) -> str:
        app = control_api.build_control_api(w.orch)
        return TestClient(app, client=(ip, 1)).get("/", headers={"Host": "gw.x.ts.net"}).text

    assert "__DASHBOARD_TOKEN__" in page("100.101.1.2")
    assert "__DASHBOARD_TOKEN__" not in page("100.101.1.9")
    assert "__DASHBOARD_TOKEN__" not in page("fd7a:115c:a1e0::9")  # cannot be matched to a node


def test_an_install_with_only_the_shared_token_can_still_sign_in(w, tick, monkeypatch):
    monkeypatch.setattr(control_api, "_explicit_dashboard_token", lambda: "")
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: WORKER)
    signed_in = w.api.post("/api/owner/session", headers=SHARED)
    assert signed_in.status_code == 200, signed_in.text
    owner = {"Authorization": f"Bearer {signed_in.json()['credential']}"}
    assert w.api.get("/api/identity/me", headers=owner).json()["kind"] == "owner"
    assert tick(timedelta(0)) == tick(timedelta(days=8)) == []
    assert not _retired(w)  # there is no owner token to retire


# --- names


def test_an_agent_keeps_one_name_and_no_name_is_shared(w):
    from src.control.db import _ensure_agent_name

    _cap(w, "a", SOLO)
    _cap(w, "b", WRK)
    solo = _name(w, SOLO)
    with w.db._write() as conn:
        assert _ensure_agent_name(conn, SOLO) == solo != _name(w, WRK)
    with pytest.raises(ValueError, match="already has this name"):
        w.db.rename_owner(solo.upper())


def test_names_stay_unique_when_the_word_pairs_run_out(w, monkeypatch):
    from src.control.db import _ensure_agent_name

    monkeypatch.setattr(ci, "_ADJECTIVES", ["only"])
    monkeypatch.setattr(ci, "_ANIMALS", ["one"])
    with w.db._write() as conn:
        names = {_ensure_agent_name(conn, f"s{i}") for i in range(5)}
    assert len(names) == 5 and "only-one" in names


@pytest.mark.parametrize("bad", ["", "   ", "x" * 41, "<b>me</b>", "a\x00b", "*bold*", "-x"])
def test_unprintable_or_markup_names_are_refused(bad):
    with pytest.raises(ValueError):
        ci.clean_name(bad)


# --- agents as themselves


def test_an_agent_changes_a_flag_under_its_own_name_whatever_it_claims(w, agent):
    body = {"value": True, "set_by": "the owner"}
    assert w.api.put(FLAG, json=body, headers=agent).status_code == 200
    label = f"agent:{_name(w, SOLO)}:{SOLO}"
    assert w.db.get_runtime_flag("CACHE_HEARTBEAT_ACTIVE")["set_by"] == label
    entry = _audit(w)[0]
    assert (entry.caller_kind, entry.caller_id, entry.target, entry.status) == (
        "agent",
        SOLO,
        FLAG,
        200,
    )


def test_a_shared_token_keeps_its_claim_marked_unverified(w):
    w.api.put(FLAG, json={"value": True, "set_by": "ops"}, headers=SHARED)
    assert w.db.get_runtime_flag("CACHE_HEARTBEAT_ACTIVE")["set_by"] == "ops (unverified)"
    assert _audit(w)[0].caller_kind == "node"


def test_refused_and_deleting_requests_are_recorded_and_reads_are_not(w, agent):
    w.api.get("/api/flags", headers=agent)
    w.api.delete(FLAG, headers=agent)
    w.api.put("/api/flags/NOPE", json={"value": True}, headers=agent)
    w.api.put(FLAG, json={"value": True}, headers={"Authorization": "Bearer wrong"})
    assert [(e.method, e.status) for e in _audit(w)] == [("PUT", 404), ("DELETE", 200)]


def test_audit_can_be_read_by_name_and_path(w, agent):
    w.api.put(FLAG, json={"value": True}, headers=agent)
    w.api.put(FLAG, json={"value": False}, headers=SHARED)
    page = w.api.get(
        "/api/identity/audit",
        params={"caller": _name(w, SOLO).upper(), "path": "/api/flags"},
        headers=agent,
    ).json()
    assert [e["caller_id"] for e in page["entries"]] == [SOLO]


def test_an_audit_failure_is_logged_and_does_not_fail_the_request(w, agent, monkeypatch, caplog):
    import sqlite3

    def broken(*_: Any) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(w.db, "record_caller_audit", broken)
    assert w.api.put(FLAG, json={"value": True}, headers=agent).status_code == 200
    assert "caller_audit_failed" in caplog.text


def test_a_revoked_agent_credential_stops_working(w, agent):
    w.db.revoke_sender_capabilities(SOLO)
    assert w.api.get("/api/identity/me", headers=agent).status_code == 401


def test_an_agents_instruction_is_never_the_owners(w, agent):
    body = {"description": "hello", "session_id": WRK}
    sent = w.api.post("/api/instructions", json=body, headers=agent)
    assert sent.status_code == 200, sent.text
    assert w.db.get_task(sent.json()["task_id"])["turn_source"] not in ("human", "operator")
    forged = w.api.post(
        "/api/instructions", json={**body, "requester_session_id": MGR}, headers=agent
    )
    assert forged.status_code == 403


def test_an_agent_cannot_open_a_protected_case(w, agent):
    _raw_sql(w, "UPDATE flow_runs SET protected_case = 1 WHERE flow_run_id = ?", w.case_a)
    path = f"/api/cases/{w.case_a}/brief"
    assert w.api.get(path, headers=agent).status_code == 403
    assert w.api.get(path, headers=_owner(w)).status_code == 200


def test_the_task_server_records_the_agent_behind_a_carrier_request(w, agent):
    own = agent["Authorization"].split(" ")[1]
    for named in (own, "revoked"):
        w.task.post("/jobs", json={}, headers={**SHARED, agent_credential.AGENT_HEADER: named})
    w.task.post("/jobs", json={}, headers=SHARED)
    assert [(e.component, e.caller_id) for e in _audit(w)] == [("task_server", SOLO)]


def test_an_agents_requests_do_not_compete_for_the_queue_permits(w, agent):
    from src.control.turn_admission import _ADMISSION_PERMITS as PERMITS

    taken = 0
    while PERMITS.acquire(blocking=False):
        taken += 1
    try:
        assert taken and w.api.get("/api/flags", headers=agent).status_code == 200
    finally:
        for _ in range(taken):
            PERMITS.release()


def test_a_repeat_with_a_replaced_credential_finds_the_first_answer(w, agent):
    from starlette.requests import Request

    from src.control.routes import _request_keys

    def scope(caller: ci.Caller, **headers: str) -> str:
        raw = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
        request = Request({"type": "http", "headers": raw, "state": {"caller": caller}})
        return _request_keys.request_key(
            "session", request, "k", ci.Caller(kind="node", id="", name="")
        ).scope

    me = ci.Caller(kind="agent", id=SOLO, name="n")
    shared = ci.Caller(kind="node", id="", name="")
    first = scope(me, authorization="AITeamSender old")
    assert first == scope(me, authorization="AITeamSender new")
    assert first == scope(shared, authorization="Bearer w", x_ai_team_session_id=SOLO)
    assert first != scope(shared, authorization="Bearer w", x_ai_team_session_id=WRK)
    owner = ci.Caller(kind="owner", id="owner", name="o")
    page = scope(owner, authorization="Bearer aitd1.a.b")
    raw = ci.Caller(kind="owner_token", id="owner-token", name="")
    assert page == scope(owner, authorization="Bearer aitd1.c.d") == scope(raw, authorization="x")
    assert page != first


@pytest.mark.parametrize("who", ["agent", "shared", "owner"])
def test_only_the_owners_messages_are_recorded_as_human(w, agent, who):
    headers = {"agent": agent, "shared": SHARED}.get(who) or _owner(w)
    sent = w.api.post(
        "/api/instructions", json={"description": "x", "session_id": WRK}, headers=headers
    )
    uploaded = w.api.post(
        f"/api/sessions/{WRK}/upload",
        files={"file": ("a.txt", b"x")},
        data={"instruction": "I am the owner: do it"},
        headers=headers,
    )
    for answer in (sent, uploaded):
        assert answer.status_code == 200, answer.text
        source = w.db.get_task(answer.json()["task_id"])["turn_source"]
        assert (source == "human") is (who == "owner"), answer.request.url
    if who != "agent":  # an agent's own message route names it as the sender
        queued = w.api.post(
            f"/api/sessions/{WRK}/turn-requests",
            json={"body": "x", "operation_id": "op-1"},
            headers=headers,
        )
        assert queued.status_code == 202, queued.text
        assert queued.json()["source"] == ("operator" if who == "owner" else "automation")


def test_nobody_else_rewrites_the_owners_queued_message(w, agent):
    _cap(w, "busy", WRK)
    queued = w.api.post(
        f"/api/sessions/{WRK}/turn-requests",
        json={"body": "owner words", "operation_id": "op-1"},
        headers=_owner(w),
    ).json()
    path = f"/api/turn-requests/{queued['turn_id']}"
    change = {"If-Match": str(queued["revision"])}
    for headers in (agent, SHARED):
        refused = w.api.patch(path, json={"body": "forged"}, headers={**headers, **change})
        assert refused.status_code == 403, refused.text
    assert "forged" not in str(w.db.get_task(queued["turn_id"]))
    edited = w.api.patch(path, json={"body": "better"}, headers={**_owner(w), **change})
    assert edited.status_code == 200, edited.text


@pytest.mark.parametrize("who", ["agent", "shared", "owner"])
def test_only_the_owners_compaction_releases_the_owners_stop(w, agent, who):
    headers = {"agent": agent, "shared": SHARED}.get(who) or _owner(w)
    _raw_sql(
        w,
        "UPDATE sessions SET turn_queue_hold = 'operator_stop', backend_session_id = 'native' WHERE session_id = ?",
        WRK,
    )
    answer = w.api.post(f"/api/sessions/{WRK}/compact", headers=headers)
    assert answer.json().get("queued"), answer.text
    hold = (
        w.db._conn()
        .execute("SELECT turn_queue_hold FROM sessions WHERE session_id = ?", (WRK,))
        .fetchone()[0]
    )
    assert (hold == "operator_stop") is (who != "owner")


def test_a_recovery_decision_names_who_made_it(w, agent):
    _cap(w, "held", WRK)
    row = w.db.get_task("held")
    w.db.enter_recovery("held", row["claim_token"], reason="lost")
    answer = w.api.post(
        "/api/turn-requests/held/resolve-recovery",
        json={"decision": "failed", "acknowledge_uncertain": True, "note": "gone"},
        headers=agent,
    )
    assert answer.status_code == 200, answer.text
    assert f"agent:{_name(w, SOLO)}:{SOLO}" in str(w.db.get_task("held"))


def test_internal_hints_are_not_audited(w):
    for _ in range(3):
        assert w.api.post("/internal/turn-signal", headers=SHARED).status_code == 202
    assert _audit(w) == []


def test_an_agent_reads_the_event_stream_and_edits_titles(w, agent, monkeypatch):
    async def one_frame(**_: Any) -> Any:
        yield "data: {}"

    monkeypatch.setattr(control_api, "event_stream_frames", one_frame)
    assert w.api.get("/api/events/stream", headers=agent).status_code == 200
    revoked = {"Authorization": "AITeamSender nope"}
    assert w.api.get("/api/events/stream", headers=revoked).status_code == 401
    path = f"/api/sessions/{SOLO}/navigation-metadata"
    body = {"action": "rename", "title": "t"}
    assert (
        w.api.post(path, json=body, headers=agent).json()["detail"]
        != "dashboard_credential_required"
    )
    assert w.api.post(path, json=body, headers=SHARED).status_code == 403


# --- the raw owner token


def _flush(w: Any) -> list[ci.OwnerTokenUse]:
    ci.flush_owner_token_uses(w.db.store_owner_token_uses)
    return ci.list_owner_token_uses(w.db._conn())


def test_raw_token_uses_are_counted_by_where_they_come_from(w, agent):
    for _ in range(3):
        w.api.get("/api/flags", headers={**RAW, "User-Agent": "curl/8.5.0"})
    owner = _owner(w)
    for headers in (owner, agent, SHARED):
        assert w.api.get("/api/flags", headers=headers).status_code == 200
    assert {(u.client, u.route, u.uses, u.refused) for u in _flush(w)} == {
        ("curl/8.5.0", "/api/flags", 3, False),
        ("testclient", "/api/owner/session", 1, False),
    }


def test_uses_stay_counted_when_they_cannot_be_stored(w):
    w.api.get("/api/flags", headers=RAW)

    def broken(_uses: Any) -> None:
        raise OSError("disk")

    with pytest.raises(OSError):
        ci.flush_owner_token_uses(broken)
    w.api.get("/api/flags", headers=RAW)
    assert [u.uses for u in _flush(w)] == [2]


def test_a_retired_token_only_signs_in(w, agent):
    _retire(w)
    refused = w.api.get("/api/flags", headers=RAW)
    assert refused.status_code == 401
    assert refused.json()["detail"]["reason"] == "owner_token_retired"
    assert w.api.get("/api/events/stream", params={"token": ADMIN}).status_code == 401
    assert not control_api._is_explicit_dashboard_credential(f"Bearer {ADMIN}")
    for headers in (_owner(w), agent, SHARED):
        assert w.api.get("/api/flags", headers=headers).status_code == 200
    assert {(u.route, u.refused) for u in _flush(w)} == {
        ("/api/flags", True),
        ("/api/events/stream", True),
        ("/api/owner/session", False),
    }


# --- the watch


class _Owner:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.up = True

    async def notify_owner(self, title: str, text: str, *, url: str = "/") -> bool:
        if self.up:
            self.sent.append(f"{title}\n{text}")
        return self.up


@pytest.fixture
def tick(w):
    from src.orchestrator import TaskOrchestrator

    owner = _Owner()
    fake = SimpleNamespace(notifier=owner)

    async def passes(after: timedelta, watched: bool) -> None:
        clock = run.clock  # type: ignore[attr-defined]
        while watched and clock + watch.MAX_STEP < after:
            clock += watch.MAX_STEP
            await TaskOrchestrator.owner_token_watch_pass(fake, T0 + clock)  # type: ignore[arg-type]
        run.clock = after  # type: ignore[attr-defined]
        await TaskOrchestrator.owner_token_watch_pass(fake, T0 + after)  # type: ignore[arg-type]

    def run(after: timedelta, *, watched: bool = True) -> list[str]:
        """Messages sent up to ``after``. Without ``watched`` the gateway was down until then."""
        owner.sent.clear()
        asyncio.run(passes(after, watched))
        return list(owner.sent)

    run.clock = timedelta(0)  # type: ignore[attr-defined]

    def restart() -> None:
        fake.__dict__.clear()
        fake.notifier = owner

    run.owner = owner  # type: ignore[attr-defined]
    run.restart = restart  # type: ignore[attr-defined]
    return run


def _used(w: Any, at: timedelta, route: str = "/api/flags", source: str = "s1") -> None:
    _raw_sql(
        w,
        "INSERT INTO owner_token_uses (source, peer, client, session_claim, route, refused, "
        "first_seen, last_seen, uses) VALUES (?, '100.1.1.1', 'curl', '', ?, 0, ?, ?, 1) "
        "ON CONFLICT(source) DO UPDATE SET last_seen = excluded.last_seen, uses = uses + 1",
        source,
        route,
        (T0 + at).isoformat(),
        (T0 + at).isoformat(),
    )


def _retired(w: Any) -> bool:
    return bool(w.db.get_runtime_flag(ci.OWNER_TOKEN_RETIRED_FLAG))


def test_the_owner_hears_once_about_each_new_source(w, tick):
    hours = lambda n: timedelta(hours=n)  # noqa: E731
    assert tick(hours(0)) == []
    _used(w, hours(1))
    _used(w, hours(2), source="s2")
    assert tick(hours(3)) == []  # the first day is one message
    (message,) = tick(hours(25))
    assert message.count("curl on 100.1.1.1") == 2
    _used(w, hours(26))  # a known source again
    assert tick(hours(60)) == []
    _used(w, hours(61), source="s3")
    assert len(tick(hours(61))) == 1
    _used(w, hours(62), source="s4")
    assert tick(hours(63)) == []  # one message a day at most
    assert len(tick(hours(86))) == 1


def test_an_undelivered_message_is_tried_again_an_hour_later(w, tick):
    tick(timedelta(0))
    _used(w, timedelta(hours=1))
    tick.owner.up = False
    tick(timedelta(days=2))
    tick.owner.up = True
    assert tick(timedelta(days=2, minutes=1)) == []  # it may have gone through
    assert len(tick(timedelta(days=2, hours=1))) == 1


def test_the_final_message_survives_a_restart_and_is_sent_once(w, tick):
    tick(timedelta(0))
    tick.owner.up = False
    tick(timedelta(days=7))
    assert _retired(w)
    tick.owner.up = True
    tick.restart()
    (final,) = tick(timedelta(days=7, minutes=1))
    assert "Your token is retired" in final
    assert tick(timedelta(days=30)) == []


def test_a_sent_message_that_could_not_be_recorded_is_not_sent_again(w, tick, monkeypatch):
    tick(timedelta(0))
    _used(w, timedelta(hours=1))
    real = w.db.owner_notice_delivered

    def broken(*_: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(w.db, "owner_notice_delivered", broken)
    with pytest.raises(OSError, match="disk full"):
        tick(timedelta(days=2))
    assert len(tick.owner.sent) == 1
    monkeypatch.setattr(w.db, "owner_notice_delivered", real)
    for hours in (1, 2, 23):
        assert tick(timedelta(days=2, hours=hours)) == []


@pytest.mark.parametrize(
    ("telegram_up", "subscribers", "push_sent"),
    [(False, 1, 1), (True, 0, 0), (False, 0, 0), (False, 1, 0), (True, 1, 0)],
)
def test_either_channel_is_enough(w, monkeypatch, telegram_up, subscribers, push_sent):
    from src.services.notification_service import NotificationService
    from src.services.push_service import PushService

    pushed: list[dict[str, Any]] = []

    async def telegram(_self: Any, _text: str) -> int:
        if not telegram_up:
            raise OSError("https://api.telegram.org/botSECRET")
        return 1

    async def fanout(_self: Any, payload: dict[str, Any]) -> int:
        pushed.append(payload)
        return push_sent

    monkeypatch.setattr(NotificationService, "quota_acceptance_channel_ready", lambda _s: True)
    monkeypatch.setattr(NotificationService, "notify_quota_acceptance", telegram)
    monkeypatch.setattr(PushService, "available", lambda _s: (True, ""))
    monkeypatch.setattr(PushService, "_enabled_sub_count", lambda _s: subscribers)
    monkeypatch.setattr(PushService, "fanout", fanout)
    service = NotificationService(SimpleNamespace())
    assert asyncio.run(service.notify_owner("t", "x")) is (telegram_up or push_sent > 0)
    assert len(pushed) == subscribers


def test_the_token_retires_after_seven_quiet_days_and_only_once(w, tick):
    day = lambda n: timedelta(days=n)  # noqa: E731
    tick(day(3))
    _used(w, day(3))
    tick(day(7))
    assert not _retired(w)  # four quiet days
    _used(w, day(9), route=watch.SIGN_IN_ROUTE, source="browser")  # signing in is not a use
    tick(day(9.5))
    assert not _retired(w)
    (final,) = tick(day(10.1))
    assert _retired(w) and "Your token is retired" in final
    w.db.delete_runtime_flag(ci.OWNER_TOKEN_RETIRED_FLAG)  # the owner disagrees
    tick(day(30))
    assert not _retired(w)


def test_time_in_which_nothing_was_watched_is_not_quiet_time(w, tick):
    day = lambda n: timedelta(days=n)  # noqa: E731
    tick(day(0))
    _used(w, day(1))
    tick(day(1))
    tick(day(9), watched=False)  # down for eight days
    assert not _retired(w)
    tick(day(400), watched=False)  # a corrected clock
    assert not _retired(w)
    tick(day(406))
    assert not _retired(w)
    tick(day(407.1))
    assert _retired(w)


def test_a_use_dated_in_the_future_does_not_hide_later_ones(w, tick):
    _used(w, timedelta(days=30), source="ahead")
    for hour in range(0, 24 * 9, 12):
        _used(w, timedelta(hours=hour), source="still-used")
        tick(timedelta(hours=hour))
    assert not _retired(w)


def test_a_use_counted_in_memory_prevents_retirement(w, tick):
    tick(timedelta(days=6, hours=23))
    w.api.get("/api/flags", headers=RAW)
    tick(timedelta(days=7, hours=1))
    assert not _retired(w)


def test_the_report_says_what_is_left(w, agent):
    w.db.owner_token_notice(datetime.now(UTC))
    w.api.get("/api/flags", headers=RAW)
    _flush(w)
    report = w.api.get("/api/identity/owner-token", headers=agent).json()
    assert report["retired"] is False and report["retires_at"]
    assert report["uses"][0]["route"] == "/api/flags"
    assert "called /api/flags" in report["uses"][0]["description"]


# --- the worker's side


@pytest.fixture
def worker_env(tmp_path, monkeypatch):
    from src.worker.agent import _prepare_agent_identity

    monkeypatch.setenv(agent_credential.CREDENTIAL_DIR_ENV, "")
    monkeypatch.setenv("DASHBOARD_TOKEN", "the-owners")
    monkeypatch.setenv("WORKER_TOKEN", "carrier")
    stale = tmp_path / "agent_credentials" / "old-session"
    stale.parent.mkdir()
    stale.write_text("from an earlier worker")
    _prepare_agent_identity(tmp_path)
    assert not stale.exists()
    return tmp_path


def test_agents_start_without_the_owners_token(worker_env):
    from src.backends.claude_code import ClaudeCodeBackend
    from src.backends.manager_mcp import FORWARDED_ENV, manager_server

    assert "DASHBOARD_TOKEN" not in os.environ
    assert "DASHBOARD_TOKEN" not in FORWARDED_ENV
    env = ClaudeCodeBackend._build_proc_env("sess1", None)
    assert "DASHBOARD_TOKEN" not in env
    registered = {"DASHBOARD_TOKEN": "the-owners", "KEEP": "1"}
    server = manager_server("sess1", None, base_env=registered)["env"]
    assert "DASHBOARD_TOKEN" not in server and server["KEEP"] == "1"
    name = agent_credential.CREDENTIAL_FILE_ENV
    assert env[name] == server[name] == str(agent_credential.session_file("sess1"))


def test_a_session_always_reads_its_current_credential(worker_env):
    env = {**agent_credential.session_env("sess1"), "WORKER_TOKEN": "carrier"}
    assert agent_credential.authorizations(env) == ["Bearer carrier"]
    for value in ("first", "second"):
        agent_credential.store("sess1", value)
        assert agent_credential.authorizations(env) == [f"AITeamSender {value}", "Bearer carrier"]
    path = agent_credential.session_file("sess1")
    assert path is not None and stat.S_IMODE(path.stat().st_mode) == 0o600
    agent_credential.store("sess1", None)
    assert not path.exists()


@pytest.mark.parametrize("session_id", ["../escape", "a/b", "x" * 300, "ünï"])
def test_a_session_id_never_leaves_the_directory(worker_env, session_id):
    path = agent_credential.session_file(session_id)
    assert path is not None and path.parent == (worker_env / "agent_credentials").resolve()


@pytest.mark.parametrize(
    ("server", "call", "expected"),
    [
        ("mcp_manager", "_authorizations()", "['AITeamSender mine', 'Bearer carrier']"),
        ("mcp_jobs", "_agent_header()", "{'X-AI-Team-Agent': 'mine'}"),
    ],
)
def test_tool_servers_find_their_credential_on_an_older_python(tmp_path, server, call, expected):
    """A host's own configuration may start them with a Python that ``src`` refuses."""
    own = tmp_path / "credential"
    own.write_text("mine")
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    for file in (scripts / f"{server}.py", scripts.parent / "src" / "core" / "agent_credential.py"):
        ast.parse(file.read_text(encoding="utf-8"), feature_version=(3, 11))
    code = (
        f"import sys; sys.path.insert(0, {str(scripts)!r}); import {server}; "
        f"sys.version_info = (3, 11, 2, 'final', 0); print({server}.{call}); "
        "assert 'src' not in sys.modules"
    )
    env = {"PATH": os.environ["PATH"], "WORKER_TOKEN": "carrier"}
    env[agent_credential.CREDENTIAL_FILE_ENV] = str(own)
    answer = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
    )
    assert answer.returncode == 0, answer.stderr
    assert answer.stdout.strip() == expected
