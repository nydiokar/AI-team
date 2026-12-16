"""Streamed request limits and pre-parse concurrency gates."""

from __future__ import annotations

import asyncio

from src.control.body_cap import BodyCapMiddleware


def test_body_cap_concurrency_gate_rejects_before_second_request_body_is_read():
    async def run() -> tuple[list[int], int]:
        started: asyncio.Event = asyncio.Event()
        release: asyncio.Event = asyncio.Event()
        app_calls: int = 0

        async def app(_scope, _receive, send):
            nonlocal app_calls
            app_calls += 1
            started.set()
            await release.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        middleware: BodyCapMiddleware = BodyCapMiddleware(
            app,
            rules=[(r"/api/manager", 1024, 1)],
        )
        scope: dict[str, object] = {
            "type": "http",
            "method": "POST",
            "path": "/api/manager",
            "headers": [],
        }

        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def call() -> list[int]:
            statuses: list[int] = []

            async def send(message):
                if message["type"] == "http.response.start":
                    statuses.append(int(message["status"]))

            await middleware(scope, receive, send)
            return statuses

        first = asyncio.create_task(call())
        await started.wait()
        second_statuses: list[int] = await call()
        release.set()
        first_statuses: list[int] = await first
        return first_statuses + second_statuses, app_calls

    statuses, app_calls = asyncio.run(run())

    assert statuses == [200, 429]
    assert app_calls == 1


def test_body_cap_stalled_pre_auth_body_expires_before_route_or_authentication():
    async def run() -> tuple[list[int], int]:
        app_calls: int = 0

        async def app(_scope, _receive, _send):
            nonlocal app_calls
            app_calls += 1

        middleware: BodyCapMiddleware = BodyCapMiddleware(
            app,
            rules=[(r"/api/cases/[^/]+/submissions", 65536, 4)],
            read_deadline_sec=0.01,
        )
        scope: dict[str, object] = {
            "type": "http",
            "method": "POST",
            "path": "/api/cases/case-1/submissions",
            "headers": [],
        }

        async def receive():
            await asyncio.Event().wait()

        statuses: list[int] = []

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(int(message["status"]))

        await middleware(scope, receive, send)
        return statuses, app_calls

    statuses, app_calls = asyncio.run(run())

    assert statuses == [408]
    assert app_calls == 0


def test_body_cap_rejects_oversize_content_length_before_reading_body():
    async def run() -> tuple[list[int], int, int]:
        app_calls: int = 0
        receive_calls: int = 0

        async def app(_scope, _receive, _send):
            nonlocal app_calls
            app_calls += 1

        middleware: BodyCapMiddleware = BodyCapMiddleware(
            app,
            rules=[(r"/api/cases", 4, 2)],
            read_deadline_sec=1,
        )
        scope: dict[str, object] = {
            "type": "http",
            "method": "POST",
            "path": "/api/cases",
            "headers": [(b"content-length", b"5")],
        }

        async def receive():
            nonlocal receive_calls
            receive_calls += 1
            return {"type": "http.request", "body": b"12345", "more_body": False}

        statuses: list[int] = []

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(int(message["status"]))

        await middleware(scope, receive, send)
        return statuses, app_calls, receive_calls

    statuses, app_calls, receive_calls = asyncio.run(run())

    assert statuses == [413]
    assert app_calls == 0
    assert receive_calls == 0


def test_control_api_installs_deadline_and_bounded_case_birth_body_gate():
    from src.control.control_api import (
        _BODY_READ_DEADLINE_SEC,
        _CASE_INTAKE_MAX_REQUEST_BYTES,
        _CASE_SPEC_MAX_REQUEST_BYTES,
        _INSTRUCTIONS_MAX_REQUEST_BYTES,
        _TURN_REQUESTS_MAX_REQUEST_BYTES,
        _preparse_byte_guard,
    )

    class App:
        middleware: type | None = None
        options: dict[str, object] = {}

        def add_middleware(self, middleware, **options) -> None:
            self.middleware = middleware
            self.options = options

    app = App()
    _preparse_byte_guard(app)

    assert app.middleware is BodyCapMiddleware
    assert app.options["read_deadline_sec"] == _BODY_READ_DEADLINE_SEC
    assert (r"/api/turn-requests/[^/]+/resolve-recovery", 16 * 1024, 4) in app.options["rules"]
    assert (r"/api/turn-requests/[^/]+/withdraw", 16 * 1024, 4) in app.options["rules"]
    assert (r"/api/turn-requests/[^/]+", _TURN_REQUESTS_MAX_REQUEST_BYTES, 4) in app.options[
        "rules"
    ]
    assert (r"/api/instructions", _INSTRUCTIONS_MAX_REQUEST_BYTES, 2) in app.options["rules"]
    assert (
        r"/api/sessions/[^/]+/turn-requests",
        _TURN_REQUESTS_MAX_REQUEST_BYTES,
        4,
    ) in app.options["rules"]
    assert (
        r"/api/sessions/[^/]+/turn-requests/(pause|resume|enroll|unenroll)",
        16 * 1024,
        4,
    ) in app.options["rules"]
    assert (r"/api/cases", _CASE_INTAKE_MAX_REQUEST_BYTES, 1) in app.options["rules"]
    assert (r"/api/cases/[^/]+/spec", _CASE_SPEC_MAX_REQUEST_BYTES, 1) in app.options["rules"]
    assert (r"/api/cases/[^/]+(?:/.*)?", 256 * 1024, 4) in app.options["rules"]
