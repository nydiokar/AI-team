"""[A130 P4 / #436] The keep, effort and upload routes bound the real bytes and work.

The app is driven as raw ASGI so a test decides how the body arrives (chunked,
stalled, cut off) and can see how much of it the gateway pulled.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from src.control import body_cap, control_api
from src.control.routes import sessions as session_routes
from tests.test_control_api_write import TOKEN, _StubOrchestrator

BOUNDARY = "boundary42"
MULTIPART = f"multipart/form-data; boundary={BOUNDARY}"
Receive = Callable[[], Awaitable[dict[str, Any]]]


@pytest.fixture
def orch() -> _StubOrchestrator:
    return _StubOrchestrator()


@pytest.fixture
def staging(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root: Path = tmp_path / "state" / "uploads"
    monkeypatch.setattr(control_api, "_upload_staging_root", lambda: root)
    return root


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> Callable[[_StubOrchestrator], Any]:
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    return control_api.build_control_api


@pytest.fixture
def remote(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uploads take the staged (worker-pulled) path."""
    monkeypatch.setattr("src.control.node_inspector.session_node", lambda _s: "Horse")


def _session(orch: _StubOrchestrator, path: Path) -> str:
    result = orch.session_service.create_session(backend="claude", repo_path=str(path))
    assert result.ok
    return result.session.session_id


class Body:
    """A request body delivered chunk by chunk, with no Content-Length."""

    def __init__(self, chunks: list[bytes], *, then: str = "end") -> None:
        self.chunks = chunks
        self.then = then  # "end" | "stall" | "disconnect"
        self.pulled = 0

    async def __call__(self) -> dict[str, Any]:
        if self.pulled < len(self.chunks):
            chunk = self.chunks[self.pulled]
            self.pulled += 1
            more = self.pulled < len(self.chunks) or self.then != "end"
            return {"type": "http.request", "body": chunk, "more_body": more}
        if self.then == "disconnect":
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def _call(
    app: Any,
    path: str,
    receive: Receive,
    *,
    content_type: str = "application/json",
    token: str = TOKEN,
    method: str = "POST",
) -> tuple[int, bytes]:
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1"),
            (b"authorization", f"Bearer {token}".encode()),
            (b"content-type", content_type.encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 9003),
    }
    status: list[int] = []
    body = bytearray()

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status.append(message["status"])
        else:
            body.extend(message.get("body", b""))

    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return status[0], bytes(body)


def _multipart(data: bytes, *, name: str = "a.txt", instruction: str | None = None) -> bytes:
    head = (
        f"--{BOUNDARY}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    extra = b""
    if instruction is not None:
        extra = (
            f"\r\n--{BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="instruction"\r\n\r\n{instruction}'
        ).encode()
    return head + data + extra + f"\r\n--{BOUNDARY}--\r\n".encode()


def _upload(app: Any, sid: str, receive: Receive, **kwargs: Any) -> Awaitable[tuple[int, bytes]]:
    kwargs.setdefault("content_type", MULTIPART)
    return _call(app, f"/api/sessions/{sid}/upload", receive, **kwargs)


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


async def _until(condition: Callable[[], bool]) -> None:
    deadline: float = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0.005)


class Stall:
    """A blocking store operation that counts how many copies are executing."""

    def __init__(self, then: Callable[..., Any]) -> None:
        self.release = threading.Event()
        self.then = then
        self.lock = threading.Lock()
        self.running = 0
        self.peak = 0
        self.started = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        with self.lock:
            self.running += 1
            self.started += 1
            self.peak = max(self.peak, self.running)
        try:
            if not self.release.wait(3):  # a call on the event loop must not hang
                self.release.set()  # and must not stall every later call too
            return self.then(*args, **kwargs)
        finally:
            with self.lock:
                self.running -= 1


# --- size: rejected while streaming ------------------------------------------


@pytest.mark.parametrize(("route", "chunk", "most"), [("keep", 1024, 5), ("effort", 100, 3)])
def test_chunked_oversize_flag_body_stops_at_the_cap(
    build, orch, tmp_path, monkeypatch, route, chunk, most
):
    monkeypatch.setattr(body_cap, "DRAIN_MAX_BYTES", 0)  # observe where the cap stops
    app = build(orch)
    sid = _session(orch, tmp_path)
    body = Body([b"x" * chunk] * 100)

    status, raw = asyncio.run(_call(app, f"/api/sessions/{sid}/{route}", body))

    assert status == 413
    assert b'"payload_too_large"' in raw
    assert body.pulled <= most


def test_chunked_oversize_upload_stops_at_the_cap(build, orch, staging, tmp_path, monkeypatch):
    from config import config

    monkeypatch.setattr(config.telegram, "upload_max_mb", 1)
    monkeypatch.setattr(body_cap, "DRAIN_MAX_BYTES", 0)  # observe where the cap stops
    app = build(orch)
    sid = _session(orch, tmp_path)
    block: bytes = b"x" * (256 * 1024)
    whole: bytes = _multipart(b"")
    body = Body([whole.split(b"\r\n\r\n")[0] + b"\r\n\r\n", *([block] * 100)])  # 25 MiB

    status, raw = asyncio.run(_upload(app, sid, body))

    assert status == 413
    assert b'"file_too_large"' in raw
    assert body.pulled <= 14  # 1 MiB limit + 2 MiB envelope, not 25 MiB
    assert _files(staging) == []


SMALL, PATHS, COMMIT = (
    control_api._SMALL_BODY_MAX_BYTES,
    control_api._PATH_BODY_MAX_BYTES,
    control_api._GIT_COMMIT_BODY_MAX_BYTES,
)


@pytest.mark.parametrize(
    ("method", "path", "cap"),
    [
        ("PUT", "/api/flags/ANY", SMALL),
        ("POST", "/api/push/unsubscribe", SMALL),
        ("POST", "/api/git/commit", COMMIT),
        ("POST", "/api/git/commit_all", COMMIT),
        ("POST", "/api/sessions", PATHS),
        ("POST", "/api/sessions/s1/cache-heartbeat", SMALL),
        ("POST", "/api/sessions/s1/bind", SMALL),
        ("POST", "/api/sessions/s1/model", SMALL),
        ("POST", "/api/sessions/s1/inspect", PATHS),
    ],
)
def test_declared_body_stops_at_the_cap_before_authentication(build, orch, method, path, cap):
    app = build(orch)
    over = Body([b"x" * 4096] * 1000)  # 4 MB
    within = Body([b"x" * cap])

    refused, raw = asyncio.run(_call(app, path, over, method=method, token="wrong"))
    admitted, _ = asyncio.run(_call(app, path, within, method=method, token="wrong"))

    assert (refused, b'"payload_too_large"' in raw) == (413, True)
    assert over.pulled == cap // 4096 + 1
    assert admitted != 413


def test_largest_valid_commit_body_fits_the_cap():
    text = "\U0001f600" * control_api._REASON_MAX  # 12 bytes a character when escaped
    body = control_api.GitCommitBody(task_id="t" * 128, task_description=text)

    assert len(json.dumps(body.model_dump())) <= COMMIT


def test_create_session_with_the_longest_path_fits_the_cap(build, orch):
    path = "/" + "ж" * 2047  # 4095 bytes, the most Linux accepts
    body = json.dumps({"backend": "claude", "repo_path": path, "node_id": "n" * 128}).encode()

    status, raw = asyncio.run(_call(build(orch), "/api/sessions", Body([body])))

    assert status not in (413, 422), raw


@pytest.mark.parametrize("route", ["keep", "effort"])
def test_stalled_flag_body_hits_the_read_deadline(build, orch, tmp_path, monkeypatch, route):
    monkeypatch.setattr(control_api, "_BODY_READ_DEADLINE_SEC", 0.05)
    app = build(orch)
    sid = _session(orch, tmp_path)

    status, raw = asyncio.run(
        _call(app, f"/api/sessions/{sid}/{route}", Body([b"{"], then="stall"))
    )

    assert status == 408
    assert b'"body_read_timeout"' in raw


def test_stalled_upload_body_hits_the_read_deadline(build, orch, staging, tmp_path, monkeypatch):
    monkeypatch.setattr(session_routes, "_UPLOAD_IDLE_SEC", 0.05)
    monkeypatch.setattr(session_routes, "_UPLOAD_SLOTS", threading.BoundedSemaphore(1))
    app = build(orch)
    sid = _session(orch, tmp_path)

    async def run() -> list[tuple[int, bytes]]:
        stalled = Body([_multipart(b"abc")[:40]], then="stall")
        first = await _upload(app, sid, stalled)
        second = await _upload(app, "missing", Body([b""]))  # the slot came back
        return [first, second]

    (status, raw), (second, _) = asyncio.run(run())

    assert status == 408
    assert b'"body_read_timeout"' in raw
    assert second == 404
    assert _files(staging) == []


def test_upload_body_is_not_read_before_authentication(build, orch, tmp_path, monkeypatch):
    monkeypatch.setattr(body_cap, "DRAIN_MAX_BYTES", 0)  # the drain discards it afterwards
    app = build(orch)
    body = Body([_multipart(b"abc")])

    status, _ = asyncio.run(_upload(app, _session(orch, tmp_path), body, token="wrong"))

    assert status == 401
    assert body.pulled == 0


# --- the unread rest of a refused body ---------------------------------------


def test_drain_of_a_refused_body_is_bounded_in_bytes(build, orch, monkeypatch):
    monkeypatch.setattr(body_cap, "DRAIN_MAX_BYTES", 10 * 1024)
    app = build(orch)
    body = Body([b"x" * 1024] * 100)

    status, _ = asyncio.run(_upload(app, "missing", body))

    assert (status, body.pulled) == (404, 10)


def test_drain_of_a_refused_body_is_bounded_in_time_and_holds_no_slot(
    build, orch, tmp_path, monkeypatch
):
    from config import config

    monkeypatch.setattr(config.telegram, "upload_max_mb", 1)
    monkeypatch.setattr(body_cap, "DRAIN_MAX_SEC", 0.3)
    monkeypatch.setattr(session_routes, "_UPLOAD_SLOTS", threading.BoundedSemaphore(1))
    app = build(orch)
    sid = _session(orch, tmp_path)

    async def run() -> list[int]:
        oversize = Body([b"x" * (4 << 20)], then="stall")
        first = asyncio.create_task(_upload(app, sid, oversize))
        await _until(lambda: oversize.pulled == 1)
        other, _ = await _upload(app, "missing", Body([b""]))  # not 429
        return [other, (await first)[0]]

    assert asyncio.run(run()) == [404, 413]


# --- malformed input keeps the structured errors -----------------------------


@pytest.mark.parametrize(
    ("body", "content_type", "status", "expected"),
    [
        (b"", MULTIPART, 422, b'"loc":["body","file"]'),
        (b"file=abc", "application/x-www-form-urlencoded", 422, b'"type":"missing"'),
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"\r\n\r\n'
            f"text\r\n--{BOUNDARY}--\r\n".encode(),
            MULTIPART,
            422,
            b"Expected UploadFile",
        ),
        (b"not multipart at all", MULTIPART, 400, b"detail"),
        (b"abc", "multipart/form-data", 400, b"Missing boundary"),
    ],
)
def test_malformed_upload_is_a_structured_refusal(
    build, orch, staging, tmp_path, body, content_type, status, expected
):
    app = build(orch)
    sid = _session(orch, tmp_path)

    got, raw = asyncio.run(_upload(app, sid, Body([body]), content_type=content_type))

    assert (got, expected in raw) == (status, True), raw
    assert _files(staging) == []


@pytest.mark.parametrize(
    ("route", "reason"), [("keep", b"invalid_keep_payload"), ("effort", b"invalid_effort")]
)
def test_malformed_flag_body_keeps_its_reason(build, orch, tmp_path, route, reason):
    app = build(orch)
    sid = _session(orch, tmp_path)

    status, raw = asyncio.run(_call(app, f"/api/sessions/{sid}/{route}", Body([b"{nope"])))

    assert (status, reason in raw) == (422, True)


# --- concurrency, cancellation, event loop -----------------------------------


@pytest.mark.parametrize(
    ("route", "method", "payload"),
    [
        ("keep", "set_keep", b'{"keep_pinned": true}'),
        ("effort", "set_effort", b'{"effort": "high"}'),
    ],
)
def test_flag_writes_are_bounded_and_cancellation_keeps_the_slot(
    build, orch, tmp_path, monkeypatch, route, method, payload
):
    app = build(orch)
    sid = _session(orch, tmp_path)
    stall = Stall(getattr(orch.session_service, method))
    monkeypatch.setattr(orch.session_service, method, stall)
    url = f"/api/sessions/{sid}/{route}"

    async def run() -> None:
        calls = [asyncio.create_task(_call(app, url, Body([payload]))) for _ in range(100)]
        await _until(lambda: sum(c.done() for c in calls) == 96)
        assert {c.result()[0] for c in calls if c.done()} == {429}
        assert (stall.started, stall.peak) == (1, 1)

        # The store is stalled; the event loop still serves other requests.
        health, _ = await _call(app, "/api/sessions", Body([b""]), method="GET")
        assert health == 200
        assert stall.running == 1

        waiting = [c for c in calls if not c.done()]
        for call in waiting:
            call.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        assert (await _call(app, url, Body([payload])))[0] == 429

        stall.release.set()
        await _until(lambda: stall.started == 4 and stall.running == 0)
        assert (await _call(app, url, Body([payload])))[0] == 200
        assert stall.peak == 1

    asyncio.run(run())


def test_hundred_uploads_execute_at_most_four_at_once(build, orch, staging, tmp_path, monkeypatch):
    app = build(orch)
    sid = _session(orch, tmp_path)
    running: int = 0
    peak: int = 0

    async def run() -> list[int]:
        release = asyncio.Event()

        async def store(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await release.wait()
            running -= 1
            return {"ok": True}

        monkeypatch.setattr(control_api, "_store_session_upload", store)
        calls = [
            asyncio.create_task(_upload(app, sid, Body([_multipart(b"abc")]))) for _ in range(100)
        ]
        await _until(lambda: running + sum(c.done() for c in calls) == 100)
        release.set()
        return [(await c)[0] for c in calls]

    statuses = asyncio.run(run())

    assert peak == 4
    assert (statuses.count(200), statuses.count(429)) == (4, 96)


def test_cancelled_upload_holds_its_slot_until_the_write_finishes(
    build, orch, staging, remote, tmp_path, monkeypatch
):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(session_routes, "_UPLOAD_SLOTS", slots)
    app = build(orch)
    sid = _session(orch, tmp_path)
    stall = Stall(shutil.copyfileobj)
    monkeypatch.setattr(shutil, "copyfileobj", stall)

    async def run() -> None:
        first = asyncio.create_task(_upload(app, sid, Body([_multipart(b"payload")])))
        await _until(lambda: stall.running == 1)

        assert (await _call(app, "/api/sessions", Body([b""]), method="GET"))[0] == 200
        assert stall.running == 1
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert (await _upload(app, sid, Body([_multipart(b"x")])))[0] == 429

        stall.release.set()
        await _until(lambda: slots._value == 1)
        assert [p.read_bytes() for p in _files(staging)] == [b"payload"]
        assert (await _upload(app, sid, Body([_multipart(b"x", name="b.txt")])))[0] == 200

    asyncio.run(run())


def test_concurrent_uploads_of_one_name_stay_distinct(build, orch, staging, remote, tmp_path):
    app = build(orch)
    sid = _session(orch, tmp_path)

    async def run() -> list[int]:
        results = await asyncio.gather(
            *[_upload(app, sid, Body([_multipart(b"abc", name="image.jpg")])) for _ in range(4)]
        )
        return [status for status, _ in results]

    assert asyncio.run(run()) == [200] * 4
    assert sorted(p.name for p in _files(staging)) == [
        "image.jpg",
        "image_1.jpg",
        "image_2.jpg",
        "image_3.jpg",
    ]


# --- cleanup -----------------------------------------------------------------


def test_disconnect_mid_upload_leaves_nothing_and_frees_the_slot(
    build, orch, staging, remote, tmp_path, monkeypatch
):
    monkeypatch.setattr(session_routes, "_UPLOAD_SLOTS", threading.BoundedSemaphore(1))
    app = build(orch)
    sid = _session(orch, tmp_path)

    async def run() -> list[int]:
        cut = Body([_multipart(b"abcdef")[:-20]], then="disconnect")
        first, _ = await _upload(app, sid, cut)
        assert _files(staging) == []
        second, _ = await _upload(app, sid, Body([_multipart(b"abc")]))
        return [first, second]

    assert asyncio.run(run()) == [400, 200]


@pytest.mark.parametrize("staged", [True, False])
def test_failed_write_removes_the_partial_file(build, orch, staging, tmp_path, monkeypatch, staged):
    monkeypatch.setattr(
        "src.control.node_inspector.session_node", lambda _s: "Horse" if staged else None
    )

    async def not_enrolled(_sid: str) -> bool:
        return False

    monkeypatch.setattr(control_api, "_session_turn_queue_enrolled", not_enrolled)
    repo = tmp_path / "repo"
    repo.mkdir()
    app = build(orch)
    sid = _session(orch, repo)

    def fail(_source: Any, destination: Any) -> None:
        destination.write(b"part")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copyfileobj", fail)

    status, _ = asyncio.run(_upload(app, sid, Body([_multipart(b"abc")])))

    assert status == (503 if staged else 409)  # local: this session is pinned
    assert _files(staging) == []
    assert _files(repo) == []


def test_upload_that_keeps_trickling_hits_the_total_deadline(
    build, orch, staging, tmp_path, monkeypatch
):
    """No single gap reaches the idle limit; only the total deadline ends it."""
    assert session_routes._UPLOAD_READ_TOTAL_SEC == 600.0
    monkeypatch.setattr(session_routes, "_UPLOAD_IDLE_SEC", 5.0)
    monkeypatch.setattr(session_routes, "_UPLOAD_READ_TOTAL_SEC", 0.3)
    app = build(orch)
    sid = _session(orch, tmp_path)
    first: bytes = _multipart(b"abc")[:40]
    sent: int = 0

    async def trickle() -> dict[str, Any]:
        nonlocal sent
        await asyncio.sleep(0.02)
        sent += 1
        return {"type": "http.request", "body": first if sent == 1 else b"x", "more_body": True}

    status, raw = asyncio.run(_upload(app, sid, trickle))

    assert status == 408
    assert b'"body_read_timeout"' in raw
    assert _files(staging) == []
