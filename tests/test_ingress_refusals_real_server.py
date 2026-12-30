"""[A130 P4 / #436] A refusal sent before the body is read still reaches a client
that writes the whole body first, over a real uvicorn socket."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Generator
from pathlib import Path

import pytest
import uvicorn

from src.control import control_api
from src.control.routes import sessions as session_routes
from tests.test_control_api_write import TOKEN, _StubOrchestrator

MB = 1024 * 1024
BODY = 8 * MB  # well past what loopback socket buffers can absorb


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Generator[tuple[int, str]]:
    """The control API on a loopback port, configured as ``EmbeddedControlServer``
    configures uvicorn."""
    from config import config

    monkeypatch.setattr(config.telegram, "upload_max_mb", 1)
    monkeypatch.setattr(control_api, "_dashboard_token", lambda: TOKEN)
    orch = _StubOrchestrator()
    created = orch.session_service.create_session(backend="claude", repo_path=str(tmp_path))
    app = control_api.build_control_api(orch)
    running = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    try:
        deadline: float = time.monotonic() + 10
        while not running.started:
            assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)
        yield running.servers[0].sockets[0].getsockname()[1], created.session.session_id
    finally:
        running.should_exit = True
        thread.join(10)
        assert not thread.is_alive()


def _exchange(
    sock: socket.socket,
    path: str,
    *,
    size: int,
    chunked: bool,
    close: bool,
    token: str = TOKEN,
) -> tuple[int, dict[str, object]]:
    """Write the whole request, only then read. A reset raises."""
    body = b"x" * size
    head = (
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {token}\r\n"
        "Content-Type: multipart/form-data; boundary=b\r\n"
    )
    head += "Transfer-Encoding: chunked\r\n" if chunked else f"Content-Length: {size}\r\n"
    head += "Connection: close\r\n" if close else ""
    sock.sendall(f"{head}\r\n".encode())
    if chunked:
        # A valid file part header first, so the upload parser reads on to the cap.
        part = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\n'
        body = part + body
        for start in range(0, len(body), 64 * 1024):
            piece = body[start : start + 64 * 1024]
            sock.sendall(b"%x\r\n%s\r\n" % (len(piece), piece))
        sock.sendall(b"0\r\n\r\n")
    else:
        sock.sendall(body)
    return _response(sock)


def _response(sock: socket.socket) -> tuple[int, dict[str, object]]:
    data = b""
    while b"\r\n\r\n" not in data:
        data += _read(sock)
    head, _, payload = data.partition(b"\r\n\r\n")
    length = next(
        int(line.split(b":")[1])
        for line in head.lower().split(b"\r\n")
        if line.startswith(b"content-length:")
    )
    while len(payload) < length:
        payload += _read(sock)
    return int(head.split()[1]), json.loads(payload)


def _read(sock: socket.socket) -> bytes:
    part = sock.recv(64 * 1024)
    assert part, "connection closed before the response"
    return part


@pytest.mark.parametrize("close", [False, True], ids=["keep-alive", "close"])
@pytest.mark.parametrize("chunked", [False, True], ids=["length", "chunked"])
def test_early_refusals_reach_a_client_that_writes_first(
    server, monkeypatch, close: bool, chunked: bool
):
    port, sid = server
    upload = f"/api/sessions/{sid}/upload"
    full = threading.BoundedSemaphore(1)
    full.acquire()
    free = session_routes._UPLOAD_SLOTS
    # (path, token, slots, status, reason)
    cases = [
        (upload, TOKEN, free, 413, "file_too_large"),
        (upload, TOKEN, full, 429, "concurrency_limit_reached"),
        ("/api/sessions/nope/upload", TOKEN, free, 404, "session_not_found"),
        (upload, "wrong", free, 401, "Invalid token"),
        (f"/api/sessions/{sid}/keep", TOKEN, free, 413, "payload_too_large"),
        (f"/api/sessions/{sid}/effort", TOKEN, free, 413, "payload_too_large"),
    ]
    connection: socket.socket | None = None
    try:
        for path, token, slots, status, reason in cases:
            monkeypatch.setattr(session_routes, "_UPLOAD_SLOTS", slots)
            if connection is None or close:
                if connection is not None:
                    connection.close()
                connection = socket.create_connection(("127.0.0.1", port), timeout=10)
            got, payload = _exchange(
                connection, path, size=BODY, chunked=chunked, close=close, token=token
            )
            detail = payload["detail"]
            assert got == status, (path, payload)
            assert (detail["reason"] if isinstance(detail, dict) else detail) == reason

        # A following request works, on the same connection when it was kept.
        if close:
            connection.close()
            connection = socket.create_connection(("127.0.0.1", port), timeout=10)
        connection.sendall(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        assert _response(connection)[0] == 200
    finally:
        if connection is not None:
            connection.close()
