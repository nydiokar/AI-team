"""Loopback HTTP tests for the copyable client. No gateway or model outside the fixture."""

import base64
import http.client
import json
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
from test_app_runs import PNG, _key, _orchestrator, _register

import src.control.db as db_mod
from scripts import app_runs_client as client
from src.control import control_api, turn_admission
from src.control.db import MeshDB
from src.control.turn_scheduler import notify_turn_queue_changed

REPO = Path(__file__).resolve().parents[1]
KEY = f"aitk_{'0' * 16}_{'a' * 43}"
TOKEN = KEY.split("_", 2)[2]
RUN_ID = "run_fixture"
REQUEST = client.RunRequest(client.Engine("claude", "haiku"), text="A note for classification.")
OUTPUT = {"needs_response": False, "summary": "The report arrived without errors."}


@contextmanager
def serve_app(app: Any) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def finish(db: MeshDB, run_id: str, *, error_code: str | None = None) -> None:
    # Stage 3 gateway worker settlement is developed separately. Give the
    # actual GET route a stored terminal record without running an engine.
    with db._write() as conn:
        conn.execute(
            "UPDATE inference_runs SET status=?, output=?, error_code=?, model_used=?, usage=? "
            "WHERE run_id=?",
            (
                "failed" if error_code else "completed",
                None if error_code else json.dumps(OUTPUT),
                error_code,
                "claude-served",
                '{"input_tokens":3}',
                run_id,
            ),
        )
    notify_turn_queue_changed()


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    db = MeshDB(str(tmp_path / "mesh.db"))
    monkeypatch.setattr(db_mod, "get_db", lambda: db)
    monkeypatch.setattr(turn_admission, "ALLOWANCE", turn_admission.SharedWaitingAllowance())
    _register(db)
    app = control_api.build_control_api(_orchestrator())
    key = _key(db)["Authorization"].split()[1]
    another_key = _key(db, "another")["Authorization"].split()[1]
    traffic = []
    settle = threading.Event()

    async def observe(scope, receive, send):
        if scope["type"] == "http":
            traffic.append((scope["method"], scope["path"], scope["query_string"]))
            if settle.is_set() and scope["method"] == "GET":
                finish(db, scope["path"].rsplit("/", 1)[-1])
        await app(scope, receive, send)

    with serve_app(observe) as origin:
        yield SimpleNamespace(
            db=db,
            key=key,
            origin=origin,
            another_key=another_key,
            traffic=traffic,
            settle=settle,
            runs=client.RunsClient(origin, key=key),
        )


def test_real_routes_create_repeat_wait_and_cancel(gateway, tmp_path):
    picture = tmp_path / "chart.png"
    raw = base64.b64decode(PNG)
    picture.write_bytes(raw)
    request = client.RunRequest(
        engine=client.Engine("claude", "haiku"),
        access="read",
        folder="/srv/repo",
        instructions="Use the note.",
        text=("one", "two"),
        images=(client.Image("image/png", raw), client.Image("image/png", picture)),
        output_schema={"type": "object"},
    )
    runs = gateway.runs
    run_id = runs.create(request, idempotency_key="fixed")
    assert runs.create(request, idempotency_key="fixed") == run_id
    stored = (
        gateway.db._conn()
        .execute("SELECT content FROM inference_runs WHERE run_id=?", (run_id,))
        .fetchone()
    )
    assert json.loads(stored["content"]) == {
        "instructions": "Use the note.",
        "text": ["one", "two"],
        "images": [{"data": PNG, "media_type": "image/png"}] * 2,
        "output_schema": {"type": "object"},
    }
    with pytest.raises(client.Refused) as refused:
        runs.create(REQUEST, idempotency_key="fixed")
    assert (refused.value.status, refused.value.reason) == (409, "idempotency_key_reused")
    another = client.RunsClient(gateway.origin, key=gateway.another_key)
    with pytest.raises(client.Refused) as refused:
        another.wait(run_id, timeout=1)
    assert (refused.value.status, refused.value.reason) == (404, "run_not_found")
    with pytest.raises(client.StillRunning) as timeout:
        runs.wait(run_id, timeout=0.15)
    assert timeout.value.run_id == run_id
    assert gateway.db.get_app_run("digest", run_id).status == "queued"

    timer = threading.Timer(0.2, finish, args=(gateway.db, run_id))
    timer.start()
    try:
        result = runs.wait(run_id, timeout=3)
    finally:
        timer.join()
    assert (result.output, result.model_used, result.usage) == (
        OUTPUT,
        "claude-served",
        {"input_tokens": 3},
    )
    assert any(query.startswith(b"wait=") and query != b"wait=0" for _, _, query in gateway.traffic)

    waiting = runs.create(REQUEST, idempotency_key="cancelled")
    assert runs.cancel(waiting).status == "cancelled"
    assert runs.create(REQUEST, idempotency_key="cancelled") == waiting
    assert runs.cancel(waiting).status == "cancelled"
    with pytest.raises(client.Cancelled) as cancelled:
        runs.wait(waiting, timeout=1)
    assert cancelled.value.run_id == waiting


@pytest.mark.parametrize("error_code", ["invalid_output", "future_failure"])
def test_failed_real_run_keeps_the_code(gateway, error_code):
    run_id = gateway.runs.create(REQUEST, idempotency_key="failed")
    finish(gateway.db, run_id, error_code=error_code)
    assert gateway.runs.create(REQUEST, idempotency_key="failed") == run_id
    with pytest.raises(client.RunFailed) as failed:
        gateway.runs.wait(run_id, timeout=1)
    assert (failed.value.run_id, failed.value.error_code) == (run_id, error_code)
    assert failed.value.known_code == (error_code == "invalid_output")


def test_client_error_sets_match_gateway_contract():
    # There is no single gateway constant for admission refusals: these come from
    # routes/runs.py (_Admissions and the create_run docstring), app_keys.py
    # (AppBodyPlaces), and db.py (create_app_run's queue admission).
    expected_temporary_429 = frozenset(
        {
            "run_queue_full",  # db.py -> MeshDB.create_app_run
            "too_many_waiters",  # routes/runs.py -> _Waiters.place
            "too_many_admissions",  # routes/runs.py -> _Admissions.run
            "concurrency_limit_reached",  # app_keys.py -> AppBodyPlaces.take
        }
    )
    # Public run errors are _KEPT_CODES and the exhausted retry outcome in
    # app_run_settle.py; worker-internal codes are mapped to engine_error.
    expected_run_error_codes = frozenset(
        {
            "policy_not_enforced",
            "invalid_output",
            "engine_error",
            "timed_out",
            "access_unavailable",
            "node_lost",
        }
    )
    assert client._TEMPORARY_429 == expected_temporary_429
    assert client.RUN_ERROR_CODES == expected_run_error_codes


def test_access_must_be_offered_by_online_worker(gateway):
    _register(gateway.db, access_levels={"claude": ["web"]})
    with pytest.raises(client.Refused) as refused:
        gateway.runs.create(REQUEST)
    assert (refused.value.status, refused.value.reason) == (409, "access_unavailable")


def test_guide_example_runs_from_a_copy_with_isolated_python(gateway, tmp_path):
    isolated = tmp_path / "empty"
    isolated.mkdir()
    shutil.copyfile(REPO / "scripts/app_runs_client.py", isolated / "app_runs_client.py")
    guide = (REPO / "docs/ADD_A_WORKFLOW.md").read_text(encoding="utf-8")
    example = re.search(r"```python\n(.*?)\n```", guide, re.S)
    assert example is not None
    (isolated / "daily_triage.py").write_text(example[1], encoding="utf-8")
    gateway.settle.set()
    command = [
        sys.executable,
        "-I",
        "-S",
        "-c",
        "import runpy, sys; sys.path.insert(0, '.'); runpy.run_path('daily_triage.py', run_name='__main__')",
    ]
    clean_env = {"AI_TEAM_URL": gateway.origin, "AI_TEAM_APP_KEY": gateway.key}
    first = subprocess.run(
        command,
        cwd=isolated,
        env=clean_env,
        check=True,
        capture_output=True,
        timeout=10,
    )
    second = subprocess.run(
        command,
        cwd=isolated,
        env=clean_env,
        check=True,
        capture_output=True,
        timeout=10,
    )
    assert json.loads(first.stdout) == json.loads(second.stdout) == OUTPUT
    assert gateway.db._conn().execute("SELECT COUNT(*) FROM inference_runs").fetchone()[0] == 1


@contextmanager
def fake_server(
    respond: Callable[[BaseHTTPRequestHandler, int], None],
) -> Iterator[tuple[str, list[tuple[str, str, dict[str, str], bytes]]]]:
    traffic: list[tuple[str, str, dict[str, str], bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            traffic.append((self.command, self.path, dict(self.headers), body))
            with suppress(BrokenPipeError, ConnectionResetError):
                respond(self, len(traffic) - 1)

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", traffic
        finally:
            server.shutdown()
            thread.join(5)
            assert not thread.is_alive()


def send(handler, status, data, **headers):
    payload = json.dumps(data).encode()
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(payload)))
    for label, value in headers.items():
        handler.send_header(label, value)
    handler.end_headers()
    handler.wfile.write(payload)


@pytest.mark.parametrize("idempotency_key", [None, "scheduled:2027-01-02"])
def test_lost_create_and_restart_reuse_one_body_and_key(idempotency_key):
    def respond(handler, index):
        if index == 0:
            # The create committed, but the reply vanished in flight.
            handler.close_connection = True
        elif index == 1:
            send(handler, 503, {"detail": {"reason": "run_store_unavailable"}})
        elif index == 2:
            send(handler, 429, {"detail": {"reason": "run_queue_full"}})
        else:
            send(handler, 202, {"run_id": RUN_ID, "status": "queued"})

    with fake_server(respond) as (origin, traffic):
        runs = client.RunsClient(origin, key=KEY)
        assert runs.create(REQUEST, idempotency_key=idempotency_key) == RUN_ID
    assert len(traffic) == 4
    ids = {headers["Idempotency-Key"] for _, _, headers, _ in traffic}
    if idempotency_key is None:
        assert len(ids) == 1 and next(iter(ids))
    else:
        assert ids == {idempotency_key}
    assert len({body for _, _, _, body in traffic}) == 1
    assert all(KEY not in path for _, path, _, _ in traffic)


@pytest.mark.parametrize("reason", ["too_many_admissions", "concurrency_limit_reached"])
def test_new_temporary_429_retries_same_create_body_and_key(reason):
    def respond(handler, index):
        if index == 0:
            send(handler, 429, {"detail": {"reason": reason}})
        else:
            send(handler, 202, {"run_id": RUN_ID, "status": "queued"})

    with fake_server(respond) as (origin, traffic):
        assert (
            client.RunsClient(origin, key=KEY).create(REQUEST, idempotency_key="same-attempt")
            == RUN_ID
        )
    assert len(traffic) == 2
    assert [entry[3] for entry in traffic] == [traffic[0][3]] * 2
    assert [entry[2]["Idempotency-Key"] for entry in traffic] == ["same-attempt"] * 2


def test_daily_limit_429_remains_final():
    with fake_server(
        lambda handler, _: send(handler, 429, {"detail": {"reason": "daily_limit_reached"}})
    ) as (origin, traffic):
        with pytest.raises(client.Refused) as refused:
            client.RunsClient(origin, key=KEY).create(REQUEST, idempotency_key="same-attempt")
    assert (refused.value.status, refused.value.reason) == (429, "daily_limit_reached")
    assert len(traffic) == 1


def test_truncated_success_and_proxy_errors_are_retried():
    def respond(handler, index):
        if index == 0:
            handler.send_response(202)
            handler.send_header("Content-Length", "200")
            handler.end_headers()
            handler.wfile.write(b'{"run_id":')
        elif index < 3:
            send(handler, (502, 504)[index - 1], {})
        else:
            send(handler, 202, {"run_id": RUN_ID, "status": "queued"})

    with fake_server(respond) as (origin, traffic):
        assert client.RunsClient(origin, key=KEY).create(REQUEST) == RUN_ID
    assert len(traffic) == 4


def test_exhausted_create_retries_keep_recovery_key(clock):
    with fake_server(lambda handler, _: send(handler, 503, {})) as (origin, traffic):
        runs = client.RunsClient(origin, key=KEY)
        with pytest.raises(client.Unreachable) as unreachable:
            runs.create(REQUEST)
    assert 4 < len(traffic) < 30 and clock.now == 90
    assert unreachable.value.idempotency_key == traffic[0][2]["Idempotency-Key"]
    assert unreachable.value.run_id is None
    assert KEY not in str(unreachable.value)


@pytest.mark.parametrize(
    ("status", "reason"),
    [(429, "daily_limit_reached"), (409, "access_unavailable"), (401, KEY), (401, TOKEN)],
)
def test_definite_refusals_do_not_retry_or_echo_credentials(status, reason, caplog):
    def respond(handler, index):
        send(handler, status, {"detail": {"reason": reason, "message": KEY}})

    with fake_server(respond) as (origin, traffic):
        runs = client.RunsClient(origin, key=KEY)
        with pytest.raises(client.Refused) as refused:
            runs.create(REQUEST)
    assert len(traffic) == 1
    assert refused.value.status == status
    assert refused.value.reason == ("unknown_refusal" if reason in (KEY, TOKEN) else reason)
    assert all(TOKEN not in value for value in (str(refused.value), repr(runs), caplog.text))


def test_redirect_does_not_send_another_request():
    with fake_server(lambda h, _: send(h, 500, {})) as (other, intercepted):
        with fake_server(lambda h, _: send(h, 307, {}, Location=f"{other}/api/runs")) as (
            origin,
            traffic,
        ):
            with pytest.raises(client.Refused) as refused:
                client.RunsClient(origin, key=KEY).create(REQUEST)
    assert (refused.value.status, refused.value.reason) == (307, "redirect_refused")
    assert len(traffic) == 1 and not intercepted


def test_slow_stream_cannot_extend_wait_or_cancel_run():
    def drip(handler, index):
        handler.send_response(200)
        handler.send_header("Content-Length", "100")
        handler.end_headers()
        for _ in range(60):
            handler.wfile.write(b" ")
            time.sleep(0.025)

    with fake_server(drip) as (origin, traffic):
        runs = client.RunsClient(origin, key=KEY)
        started = time.monotonic()
        with pytest.raises(client.Unreachable) as timeout:
            runs.wait(RUN_ID, timeout=0.25)
        elapsed = time.monotonic() - started
    assert elapsed < 1 and timeout.value.run_id == RUN_ID
    assert [entry[0] for entry in traffic] == ["GET"]


def test_oversized_and_unknown_status_fail_without_looping(monkeypatch):
    monkeypatch.setattr(client, "_RESPONSE_BYTES", 256)
    values = iter([{"oversized": "x" * 400}, {"run_id": RUN_ID, "status": "future_state"}])
    with fake_server(lambda h, _: send(h, 200, next(values))) as (origin, traffic):
        runs = client.RunsClient(origin, key=KEY)
        with pytest.raises(client.ProtocolError, match="exceeds"):
            runs.wait(RUN_ID, timeout=1)
        with pytest.raises(client.ProtocolError, match="unrecognized"):
            runs.wait(RUN_ID, timeout=1)
    assert len(traffic) == 2


def test_http_policy_and_verified_tls(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_TEAM_APP_KEY", KEY)
    log = tmp_path / "tls-secrets"
    monkeypatch.setenv("SSLKEYLOGFILE", str(log))
    runs = client.RunsClient("https://gateway.example")
    assert runs._tls.verify_mode == ssl.CERT_REQUIRED and runs._tls.check_hostname
    assert not log.exists()
    with pytest.raises(ValueError, match="HTTPS"):
        client.RunsClient("http://gateway.example")
    with pytest.raises(ValueError, match="HTTPS"):
        client.RunsClient("http://192.0.2.1")
    with pytest.raises(ValueError) as malformed:
        client.RunsClient(f"https://{KEY}@gateway.example")
    assert KEY not in str(malformed.value)
    client.RunsClient("http://gateway.example", allow_insecure_http=True)
    client.RunsClient("http://10.2.3.4")
    client.RunsClient("http://[::1]")


def test_wait_uses_repeated_long_polls_and_retries_only_temporary_refusals():
    def respond(handler, index):
        if index == 0:
            send(handler, 429, {"detail": {"reason": "too_many_waiters"}})
            return
        send(
            handler,
            200,
            {
                "run_id": RUN_ID,
                "status": "queued" if index == 1 else "completed",
                "output": OUTPUT if index == 2 else None,
                "model_used": None,
                "usage": None,
                "error_code": None,
            },
        )

    with fake_server(respond) as (origin, traffic):
        assert client.RunsClient(origin, key=KEY).wait(RUN_ID, timeout=60).output == OUTPUT
    assert [(method, path) for method, path, _, _ in traffic] == [
        ("GET", f"/api/runs/{RUN_ID}?wait=30")
    ] * 3


def test_a_tls_certificate_refusal_does_not_send_credentials_or_retry(monkeypatch):
    attempted = []

    def invalid_certificate(self):
        attempted.append(True)
        raise ssl.SSLCertVerificationError(KEY)

    monkeypatch.setattr(client.http.client.HTTPSConnection, "connect", invalid_certificate)
    with pytest.raises(client.ProtocolError, match="certificate verification") as refused:
        client.RunsClient("https://gateway.example", key=KEY).create(REQUEST)
    assert attempted == [True]
    assert KEY not in str(refused.value)


def test_real_validation_refusal_has_no_reason_field(gateway):
    # FastAPI rejects this before the route's stable detail.reason is built.
    host, port = gateway.origin.removeprefix("http://").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=2)
    try:
        connection.request(
            "POST",
            "/api/runs",
            body=b'{"engine":{"backend":"claude","model":7}}',
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {gateway.key}",
                "Idempotency-Key": "invalid-model-type",
            },
        )
        with connection.getresponse() as response:
            assert response.status == 422
            assert isinstance(json.loads(response.read())["detail"], list)
    finally:
        connection.close()


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)

    def advance(seconds):
        clock.now += seconds

    monkeypatch.setattr(client, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=advance))
    return clock


def test_create_and_wait_survive_a_minute_of_outage(monkeypatch, clock):
    runs = client.RunsClient("http://127.0.0.1", key=KEY)
    created = {}
    outage_calls = []
    waiting_since = None

    def once(method, path, body, idem, timeout):
        nonlocal waiting_since
        if method == "POST":
            # The first request commits. Its answer is lost, then the gateway is down.
            assert created.setdefault(idem, body) == body
            if clock.now < 61:
                outage_calls.append((method, clock.now))
                return None
            return 202, json.dumps({"run_id": RUN_ID, "status": "queued"}).encode()

        if waiting_since is None:
            waiting_since = clock.now
        if clock.now - waiting_since < 61:
            outage_calls.append((method, clock.now))
            return None
        return 200, json.dumps(
            {
                "run_id": RUN_ID,
                "status": "completed",
                "output": OUTPUT,
                "model_used": None,
                "usage": None,
                "error_code": None,
            }
        ).encode()

    monkeypatch.setattr(runs, "_once", once)
    assert runs.create(REQUEST) == RUN_ID
    assert 61 <= clock.now < 90
    assert runs.wait(RUN_ID, timeout=70).output == OUTPUT
    assert len(created) == 1
    for method in ("POST", "GET"):
        calls = [at for verb, at in outage_calls if verb == method]
        assert 5 < len(calls) < 25
        assert all(0.25 <= b - a <= 5 for a, b in zip(calls, calls[1:]))


def test_run_uses_one_shared_deadline(monkeypatch, clock):
    runs = client.RunsClient("http://127.0.0.1", key=KEY)

    def once(method, path, body, idem, timeout):
        if method == "POST":
            clock.now += 4.5
            return 202, json.dumps({"run_id": RUN_ID, "status": "queued"}).encode()
        clock.now += timeout
        return None

    monkeypatch.setattr(runs, "_once", once)
    with pytest.raises(client.Unreachable) as unavailable:
        runs.run(REQUEST, timeout=5)
    assert unavailable.value.run_id == RUN_ID
    assert clock.now == 5


def test_run_create_outage_uses_caller_deadline(monkeypatch, clock):
    runs = client.RunsClient("http://127.0.0.1", key=KEY)
    monkeypatch.setattr(runs, "_once", lambda *args: None)
    with pytest.raises(client.Unreachable) as unavailable:
        runs.run(REQUEST, timeout=3, idempotency_key="day-1")
    assert clock.now == 3
    assert unavailable.value.idempotency_key == "day-1"
    assert unavailable.value.run_id is None


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (
            {"reason": "invalid_schema", "message": f"Missing required properties. {KEY}"},
            "Missing required properties.",
        ),
        (
            {"reason": "invalid_schema", "message": "Use a valid schema. " + "x" * 600 + KEY},
            "Use a valid schema.",
        ),
        (
            [
                {
                    "loc": ["body", "input", 0],
                    "msg": f"Expected text. {TOKEN}",
                    "input": "echoed input",
                    "ctx": {"error": "echoed context"},
                }
            ],
            "body.input.0: Expected text.",
        ),
        (
            [{"loc": ["body", "input"], "msg": "Expected text.", "input": "x" * (64 * 1024)}],
            "too large",
        ),
    ],
)
def test_refusal_details_are_bounded_and_do_not_echo_input(detail, expected):
    def respond(handler, index):
        send(handler, 422, {"detail": detail})

    with fake_server(respond) as (origin, traffic):
        with pytest.raises(client.Refused) as refused:
            client.RunsClient(origin, key=KEY).create(REQUEST)
    assert len(traffic) == 1
    assert expected in refused.value.message and expected in str(refused.value)
    assert len(refused.value.message) <= 512
    assert all(
        value not in str(refused.value) for value in (KEY, TOKEN, "echoed input", "echoed context")
    )


def test_cleartext_localhost_reaches_loopback():
    def respond(handler, index):
        send(handler, 202, {"run_id": RUN_ID, "status": "queued"})

    with fake_server(respond) as (origin, traffic):
        runs = client.RunsClient(origin.replace("127.0.0.1", "localhost"), key=KEY)
        assert runs.create(REQUEST) == RUN_ID
    assert len(traffic) == 1
    with pytest.raises(ValueError, match="HTTPS"):
        client.RunsClient("http://100.64.1.2", key=KEY)
    client.RunsClient("http://100.64.1.2", key=KEY, allow_insecure_http=True)


def test_real_schema_refusal_keeps_its_message(gateway):
    request = client.RunRequest(
        client.Engine("claude", "haiku"),
        text="review this",
        output_schema={"type": "object", "patternProperties": {"x": {"type": "string"}}},
    )
    with pytest.raises(client.Refused) as refused:
        gateway.runs.create(request)
    assert (refused.value.status, refused.value.reason) == (422, "invalid_schema")
    assert "patternProperties is not supported" in refused.value.message
