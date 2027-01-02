"""Offline transport tests. The fake executable cannot access a model provider."""

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.backends.codex_app_server import (
    CodexAppServerClient,
    CodexProtocolError,
    CodexRPCError,
    CodexRPCTimeout,
)


@pytest.fixture
def server(tmp_path):
    script = tmp_path / "codex.py"
    script.write_text("""#!/usr/bin/env python3
import json,sys,time,os
if "--version" in sys.argv:
    sys.exit(99)
def emit(value):
    print(json.dumps(value),flush=True)
limits_reads=0
for line in sys.stdin:
    request=json.loads(line)
    if "id" not in request: continue
    if "method" not in request:
        if request.get("error", {}).get("code") != -32601: sys.exit(98)
        continue
    method=request["method"]
    if method=="initialize":
        time.sleep(float(os.getenv("INIT_DELAY", "0")))
        emit({"id":request["id"],"result":{"codexHome":"/tmp","platformFamily":"unix","platformOs":"linux","userAgent":"codex/test"}})
        continue
    if method=="account/rateLimits/read":
        limits_reads+=1
        if limits_reads > 1: time.sleep(float(os.getenv("LIMITS_DELAY", "0")))
        emit({"id":request["id"],"result":{"rateLimits":{"limitId":"codex","planType":"plus","primary":{"usedPercent":31,"windowDurationMins":300,"resetsAt":2000000000}}}})
        continue
    if method=="thread/start" and request["params"]["cwd"]=="/delayed":
        time.sleep(0.25)
        emit({"id":request["id"],"result":{"thread":{"id":"late-confined","ephemeral":True,"status":{"type":"idle"}}}})
        continue
    if method=="turn/start" and request["params"]["threadId"]=="late-confined": sys.exit(97)
    if method=="thread/unsubscribe" and request["params"]["threadId"]=="late-confined":
        with open(os.getenv("UNLOAD_RECEIPT"), "w") as receipt: receipt.write("unloaded")
    mode=request["params"].get("threadId", "")
    if mode=="confined":
        emit({"id":"approval-1","method":"item/commandExecution/requestApproval","params":{"threadId":"confined","turnId":"turn","command":"private"}})
        emit({"method":"hook/started","params":{"threadId":"confined","turnId":"turn"}})
        emit({"method":"model/rerouted","params":{"threadId":"confined","turnId":"turn","toModel":"fallback"}})
    if mode=="ordinary-event":
        emit({"method":"model/rerouted","params":{"threadId":"ordinary-event","turnId":"turn","toModel":"fallback"}})
    if mode=="rate-limits":
        emit({"method":"account/rateLimits/updated","params":{"rateLimits":{"limitId":"codex","primary":{"usedPercent":45,"windowDurationMins":300,"resetsAt":2000000000}}}})
    if mode=="die": sys.exit(1)
    if mode=="hang": time.sleep(10); continue
    if mode=="slow": time.sleep(0.5)
    if mode=="malformed": print("not json",flush=True); continue
    if mode=="wrong-id": emit({"id":99999,"result":{}}); continue
    if mode=="unknown":
        emit({"method":"thread/custom","params":{"threadId":"unknown"}})
    if mode=="rejected":
        emit({"id":request["id"],"error":{"code":-32000,"message":"structured refusal","data":{"reason":"test"}}}); continue
    emit({"id":request["id"],"result":{}})
""")
    executable = script
    if os.name == "nt":
        executable = tmp_path / "codex.cmd"
        executable.write_text(f'@"{sys.executable}" "%~dp0codex.py" %*\r\n')
    else:
        script.chmod(0o700)
    clients = []

    def make(**env):
        client = CodexAppServerClient(str(executable), {**os.environ, **env})
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.close()
        assert all(not reader.is_alive() for reader in client.readers)


def test_initialize_and_clean_shutdown(server):
    client = server()
    client.start()
    process = client.process
    if os.name == "nt":
        assert client.windows_job is not None
    client.close()
    assert process.poll() is not None
    assert client.windows_job is None
    assert not any(t.is_alive() for t in client.readers)


def test_runtime_start_does_not_probe_version(server):
    client = server()
    client.start()
    assert client.process is not None


@pytest.mark.parametrize("mode", ["die", "malformed", "wrong-id"])
def test_protocol_failure_wakes_waiting_call(server, mode):
    client = server()
    client.start()
    with pytest.raises(CodexProtocolError):
        client.request("turn/interrupt", {"threadId": mode, "turnId": "turn"}, timeout=1)


def test_rpc_error_retains_structured_payload(server):
    client = server()
    client.start()
    with pytest.raises(CodexRPCError) as error:
        client.request("turn/interrupt", {"threadId": "rejected", "turnId": "turn"})
    assert error.value.error["data"] == {"reason": "test"}
    assert not client.failure


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (-32600, "session other-thread is archived."),
        (-32600, "session exact was not found."),
        (-32603, "session exact is archived."),
    ],
)
def test_attach_does_not_unarchive_after_unrelated_rejection(
    server,
    monkeypatch,
    code: int,
    message: str,
) -> None:
    client = server()
    methods: list[str] = []

    def reject(method: str, params: dict, timeout: float) -> dict:
        methods.append(method)
        raise CodexRPCError({"code": code, "message": message})

    monkeypatch.setattr(client, "request", reject)
    with pytest.raises(CodexRPCError):
        client.attach_thread("exact", "/repo", None, {})
    assert methods == ["thread/resume"]


@pytest.mark.parametrize("restored_id", ["exact", "different"])
def test_archive_recovery_is_bounded_and_checks_identity(
    server,
    monkeypatch,
    restored_id: str,
) -> None:
    client = server()
    calls: list[tuple[str, float]] = []

    def reject_resume(method: str, params: dict, timeout: float) -> dict:
        calls.append((method, timeout))
        if method == "thread/unarchive":
            return {"thread": {"id": restored_id}}
        raise CodexRPCError({"code": -32600, "message": "session exact is archived."})

    monkeypatch.setattr(client, "request", reject_resume)
    expected_error = CodexRPCError if restored_id == "exact" else CodexProtocolError
    with pytest.raises(expected_error):
        client.attach_thread("exact", "/repo", None, {})
    expected = ["thread/resume", "thread/unarchive"]
    if restored_id == "exact":
        expected.append("thread/resume")
    assert [method for method, _ in calls] == expected
    timeouts = [timeout for _, timeout in calls]
    assert all(timeout > 0 for timeout in timeouts)
    assert timeouts == sorted(timeouts, reverse=True)


def test_unknown_notification_does_not_poison_runtime(server):
    client = server()
    client.start()
    client.subscribe("unknown")
    assert client.request("turn/interrupt", {"threadId": "unknown", "turnId": "turn"}) == {}
    assert not client.failure


def test_deadline_is_request_scoped_and_late_reply_is_routed_not_fatal(server):
    """[A82 step 4 rework, M1] Replaces "deadline poisons the connection": one
    slow reply must never fail the SHARED client (that killed every other
    thread's turn). The late reply goes to ``on_late`` or is dropped; never
    replayed, never an unmatched-response failure."""
    client = server()
    client.start()
    late: list[dict] = []
    with pytest.raises(CodexRPCTimeout, match="deadline"):
        client.request(
            "turn/interrupt",
            {"threadId": "slow", "turnId": "turn"},
            timeout=0.05,
            on_late=late.append,
        )
    assert not client.failure
    assert client.request("turn/interrupt", {"threadId": "later", "turnId": "turn"}) == {}
    assert len(late) == 1 and late[0]["result"] == {}
    with pytest.raises(CodexRPCTimeout):
        client.request("turn/interrupt", {"threadId": "slow", "turnId": "turn"}, timeout=0.05)
    assert client.request("turn/interrupt", {"threadId": "after", "turnId": "turn"}) == {}
    assert not client.failure and client.process.poll() is None
    assert client.pending == {} and client.late == {}


def test_concurrent_rpc_ids_are_correlated(server):
    client = server()
    client.start()
    barrier = threading.Barrier(8)

    def invoke(index):
        barrier.wait(timeout=2)
        return client.request("turn/interrupt", {"threadId": str(index), "turnId": "turn"})

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(invoke, range(8))) == [{}] * 8
    assert client.pending == {}


def test_thread_channels_reject_competing_subscription(server):
    client = server()
    client.start()
    client.subscribe("exact")
    with pytest.raises(CodexProtocolError, match="thread_busy"):
        client.subscribe("exact")
    client.subscribe("different")
    client.unsubscribe("exact")
    client.subscribe("exact")


def test_late_ids_are_bounded_by_refusal_never_by_eviction(server, monkeypatch):
    """[A82 step 4 rework, M1] An evicted late id would make its reply read as
    unmatched and fail the shared client: the bound refuses new requests
    (request-scoped) until late replies drain."""
    import src.backends.codex_app_server as mod

    monkeypatch.setattr(mod, "MAX_LATE", 1)
    client = server()
    client.start()
    with pytest.raises(CodexRPCTimeout):
        client.request("turn/interrupt", {"threadId": "slow", "turnId": "turn"}, timeout=0.05)
    with pytest.raises(CodexProtocolError, match="capacity"):
        client.request("turn/interrupt", {"threadId": "x", "turnId": "turn"})
    assert not client.failure
    deadline = time.monotonic() + 5
    while client.late and time.monotonic() < deadline:
        time.sleep(0.02)
    assert client.request("turn/interrupt", {"threadId": "after", "turnId": "turn"}) == {}
    assert not client.failure


def test_hung_request_goes_late_then_unresponsive_and_its_route_can_be_forgotten(server):
    """[A82 pre-cutover, N1] Restores the ``hang``-mode coverage: a request the
    app-server never answers is request-scoped (the client stays healthy), is
    tracked as outstanding, flags the app-server unresponsive past a window,
    and its late route can be dropped without un-matching a future reply."""
    client = server()
    client.start()
    with pytest.raises(CodexRPCTimeout) as info:
        client.request("turn/interrupt", {"threadId": "hang", "turnId": "turn"}, timeout=0.05)
    request_id = info.value.request_id
    assert request_id > 0 and client.outstanding(request_id)
    assert client.unresponsive(5.0) is False
    time.sleep(0.2)
    assert client.unresponsive(0.1) is True
    assert client.forget_late(request_id) is True
    assert client.late == {} and client.outstanding(request_id)
    assert not client.failure and client.process.poll() is None


def test_account_limits_are_sanitized_and_updated_without_thread_id(server):
    client = server()
    client.start()
    assert client.rate_limits["primary"]["used_percent"] == 31
    assert client.rate_limits["plan_type"] == "plus"
    client.request("turn/interrupt", {"threadId": "rate-limits", "turnId": "turn"})
    assert client.rate_limits["primary"]["used_percent"] == 45
    assert not client.failure


def test_read_rate_limits_returns_allowlisted_shape(server):
    client = server()
    client.start()

    limits = client.read_rate_limits(timeout=2.0)

    assert limits["plan_type"] == "plus"
    assert limits["primary"]["used_percent"] == 31.0
    assert limits["primary"]["window_minutes"] == 300
    assert "credits" not in limits


def test_quota_timeout_does_not_fail_shared_runtime_or_next_rpc(server) -> None:
    client = server(LIMITS_DELAY="0.1")
    client.start()
    with pytest.raises(CodexRPCTimeout):
        client.read_rate_limits(timeout=0.01)
    assert not client.failure
    assert client.request("thread/read", {"threadId": "existing"}, timeout=2) == {}
    assert client.pending == {} and client.late == {}
    assert client.read_rate_limits(timeout=2)["primary"]["used_percent"] == 31


@pytest.mark.parametrize("timeouts", [1, 2])
def test_runtime_retries_only_unpublished_initialize_timeout(
    server, monkeypatch, timeouts: int
) -> None:
    import src.backends.codex_native as native

    clients: list[CodexAppServerClient] = []

    def make_client(executable, env) -> CodexAppServerClient:
        slow = len(clients) < timeouts
        client = server(INIT_DELAY="0.5" if slow else "0")
        original = client.request

        def request(method, params, **kwargs):
            if method == "initialize":
                kwargs["timeout"] = 0.2 if slow else 2.0
            return original(method, params, **kwargs)

        monkeypatch.setattr(client, "request", request)
        clients.append(client)
        return client

    monkeypatch.setattr(native, "CodexAppServerClient", make_client)
    monkeypatch.setattr(native, "resolve_codex_executable", lambda env: "fake-codex")
    backend = native.CodexBackend()
    if timeouts == 2:
        with pytest.raises(CodexRPCTimeout, match="initialize"):
            backend._runtime()
        assert backend._client is None
    else:
        with ThreadPoolExecutor(2) as pool:
            runtimes = list(pool.map(lambda _: backend._runtime(), range(2)))
        runtime = runtimes[0]
        assert runtimes[1] is runtime
        assert runtime is clients[1]
        assert backend._runtime() is runtime
        assert runtime.rate_limits["primary"]["used_percent"] == 31
    assert len(clients) == 2
    for failed in clients[:timeouts]:
        assert failed.process is None
        assert not any(reader.is_alive() for reader in failed.readers)


def test_startup_interrupt_cleans_owned_process_and_threads(server, monkeypatch) -> None:
    client = server()

    def interrupted(*args, **kwargs) -> None:
        raise KeyboardInterrupt()

    monkeypatch.setattr(client, "request", interrupted)
    try:
        with pytest.raises(KeyboardInterrupt):
            client.start()
        assert client.process is None
        assert not any(reader.is_alive() for reader in client.readers)
    finally:
        client.close()


def test_runtime_does_not_retry_protocol_rejection(server, monkeypatch) -> None:
    import src.backends.codex_native as native

    clients: list[CodexAppServerClient] = []

    def make_client(executable, env) -> CodexAppServerClient:
        client = server()

        def rejected(*args, **kwargs) -> None:
            raise CodexRPCError({"code": -32000, "message": "refused"})

        monkeypatch.setattr(client, "request", rejected)
        clients.append(client)
        return client

    monkeypatch.setattr(native, "CodexAppServerClient", make_client)
    monkeypatch.setattr(native, "resolve_codex_executable", lambda env: "fake-codex")
    backend = native.CodexBackend()
    with pytest.raises(CodexRPCError):
        backend._runtime()
    assert len(clients) == 1
    assert backend._client is None
    assert clients[0].process is None


def test_confined_server_request_is_denied_and_events_stay_on_the_thread(server):
    client = server()
    client.start()
    ordinary = client.subscribe("ordinary-event")
    confined = client.subscribe("confined", confined=True)
    client.request("turn/start", {"threadId": "confined"})
    assert confined.get() == {
        "method": "codex/serverRequest",
        "params": {"threadId": "confined"},
    }
    assert confined.get()["method"] == "hook/started"
    assert confined.get()["method"] == "model/rerouted"
    # The fake exits if it receives anything other than a JSON-RPC denial.
    assert client.request("thread/read", {"threadId": "ordinary-event"}) == {}
    assert ordinary.events.empty()
    assert not client.failure


def test_late_confined_start_unloads_unused_thread(server, tmp_path, monkeypatch) -> None:
    receipt = tmp_path / "unload-receipt"
    client = server(UNLOAD_RECEIPT=str(receipt))
    client.start()
    monkeypatch.setattr("src.backends.codex_app_server.RPC_TIMEOUT", 0.02)

    with pytest.raises(CodexRPCTimeout, match="thread/start"):
        client.start_confined_thread("/delayed", "model", developer_instructions="answer")

    deadline = time.monotonic() + 4
    while not receipt.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert receipt.read_text() == "unloaded"
    assert client.request("thread/read", {"threadId": "peer"}, timeout=2) == {}
    assert not client.failure and not client.channels
