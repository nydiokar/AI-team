"""[A82 Stage 3 rework 4, m2] Streamed request-body byte cap (pure ASGI).

A ``Content-Length`` check alone is bypassed by a chunked upload, and FastAPI
reads (and parses) the whole body before any route dependency runs. This
middleware counts the bytes as they are RECEIVED for the matching routes and
answers a structured 413 as soon as the cap is exceeded — before the body is
parsed or reaches the route. Buffering is bounded by the cap itself.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any, Protocol

from pydantic import BaseModel

Scope = dict[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

# A refusal sent while the client is still writing is lost if the server then
# closes the socket (``Connection: close``): the client sees a reset instead of
# the reason. On ``drain`` routes the rest of the body is first read and thrown
# away, one chunk at a time, up to these bounds.
DRAIN_MAX_BYTES: int = 64 * 1024 * 1024
DRAIN_MAX_SEC: float = 10.0

_TOO_LARGE = json.dumps({"detail": {"ok": False, "reason": "payload_too_large"}}).encode()


class BodyTooLarge(Exception):
    """A streamed body passed its byte cap."""


class BodyReadTimeout(Exception):
    """A streamed body stalled, or did not finish within its total deadline."""


def capped_receive(receive: Receive, cap: int, *, idle_sec: float, total_sec: float) -> Receive:
    """The unbuffered variant, for bodies too large to hold and replay (uploads):
    the same byte count and read deadline, applied as the consumer reads. ``cap``
    0 counts nothing; the deadlines still apply."""
    deadline: float = asyncio.get_running_loop().time() + total_sec
    total: int = 0
    complete: bool = False

    async def limited() -> Message:
        nonlocal total, complete
        if complete:
            return await receive()
        remaining: float = deadline - asyncio.get_running_loop().time()
        try:
            message = await asyncio.wait_for(receive(), timeout=max(0.0, min(idle_sec, remaining)))
        except TimeoutError:
            raise BodyReadTimeout from None
        if message["type"] == "http.request":
            total += len(message.get("body", b"") or b"")
            if cap and total > cap:
                raise BodyTooLarge
            complete = not message.get("more_body", False)
        return message

    return limited


async def _call_draining(
    app: Callable[..., Awaitable[None]], scope: Scope, receive: Receive, send: Send
) -> None:
    """Run ``app``, reading out an unread body before a 4xx/5xx is sent. The route
    has returned by then, so nothing it limits is held while this waits."""
    complete: bool = False
    started: bool = False

    async def tracked() -> Message:
        nonlocal complete, started
        started = True
        message = await receive()
        if message["type"] == "http.disconnect" or not message.get("more_body", False):
            complete = True
        return message

    async def drain() -> None:
        deadline: float = asyncio.get_running_loop().time() + DRAIN_MAX_SEC
        total: int = 0
        while not complete and total < DRAIN_MAX_BYTES:
            remaining: float = deadline - asyncio.get_running_loop().time()
            try:
                message = await asyncio.wait_for(tracked(), timeout=max(0.0, remaining))
            except TimeoutError:
                return
            total += len(message.get("body", b"") or b"")

    # A client awaiting "100 Continue" has sent nothing yet, and reading would ask
    # it to. A 408 means the body already stalled.
    expects_continue: bool = any(name == b"expect" for name, _ in scope.get("headers") or [])

    async def draining(message: Message) -> None:
        if (
            message["type"] == "http.response.start"
            and message["status"] >= 400
            and message["status"] != 408
            and (started or not expects_continue)
        ):
            await drain()
        await send(message)

    await app(scope, tracked, draining)


class Refused(BaseModel):
    """A request that gets no place, answered before its body is read."""

    status: int
    reason: str


class Places(Protocol):
    async def take(self, scope: Scope) -> Callable[[], None] | Refused:
        """A place, as the function that frees it, or why there is none."""
        ...


class _SharedPlaces:
    """``count`` places for everyone who reaches the route."""

    def __init__(self, count: int) -> None:
        self.gate = threading.BoundedSemaphore(count)

    async def take(self, scope: Scope) -> Callable[[], None] | Refused:
        if not self.gate.acquire(blocking=False):
            return Refused(status=429, reason="concurrency_limit_reached")
        return self.gate.release


class BodyCapMiddleware:
    """``rules`` is a list of ``(path_regex, max_bytes)``; the first matching
    rule for a POST/PUT/PATCH request applies. Other requests pass through
    untouched (streamed, unbuffered). ``drain`` lists the paths whose refusals
    wait for the body (see ``DRAIN_MAX_BYTES``), capped here or in the route.

    A rule is ``(path_regex, max_bytes[, places[, ungated_bytes]])``; ``places``
    is how many bodies are read at once, or a :class:`Places` that decides. With
    ``ungated_bytes``, a body that declares at most that size takes no place."""

    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        rules: list[
            tuple[str, int] | tuple[str, int, int | Places] | tuple[str, int, int | Places, int]
        ],
        read_deadline_sec: float | None = None,
        drain: list[str] | None = None,
    ) -> None:
        self.app = app
        self.drain: list[re.Pattern[str]] = [re.compile(path) for path in drain or []]
        self.rules: list[tuple[re.Pattern[str], int, Places | None, int]] = []
        for rule in rules:
            path_pattern, max_bytes = rule[:2]
            places = rule[2] if len(rule) > 2 else None
            ungated = rule[3] if len(rule) > 3 else -1
            self.rules.append(
                (
                    re.compile(path_pattern),
                    int(max_bytes),
                    _SharedPlaces(places) if isinstance(places, int) else places,
                    ungated,
                )
            )
        # [A82 Stage 4a] Optional total body-read deadline for capped routes
        # (design §8 "Body-read deadline"); None keeps the prior behavior.
        self.read_deadline_sec = read_deadline_sec

    def _rule_for(self, scope: Scope) -> tuple[int, Places | None]:
        if scope.get("type") != "http" or scope.get("method") not in ("POST", "PUT", "PATCH"):
            return 0, None
        path = scope.get("path") or ""
        for rx, cap, gate, ungated in self.rules:
            if rx.fullmatch(path):
                return cap, None if _declares_at_most(scope, ungated) else gate
        return 0, None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path: str = scope.get("path") or ""
        if scope.get("type") == "http" and any(rx.fullmatch(path) for rx in self.drain):
            await _call_draining(self._capped, scope, receive, send)
            return
        await self._capped(scope, receive, send)

    async def _capped(self, scope: Scope, receive: Receive, send: Send) -> None:
        cap, gate = self._rule_for(scope)
        if not cap:
            await self.app(scope, receive, send)
            return
        release: Callable[[], None] | None = None
        if gate is not None:
            taken = await gate.take(scope)
            if isinstance(taken, Refused):
                await _reject(send, status=taken.status, reason=taken.reason)
                return
            release = taken
        try:
            await self._receive_and_call(scope, receive, send, cap)
        finally:
            if release is not None:
                release()

    async def _receive_and_call(self, scope: Scope, receive: Receive, send: Send, cap: int) -> None:
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                try:
                    if int(value) > cap:
                        await _reject(send)
                        return
                except ValueError:
                    await _reject(send, status=400, reason="invalid_content_length")
                    return
        chunks: list[bytes] = []
        total = 0
        loop_deadline = (
            asyncio.get_running_loop().time() + self.read_deadline_sec
            if self.read_deadline_sec is not None
            else None
        )
        while True:
            if loop_deadline is None:
                message = await receive()
            else:
                remaining = loop_deadline - asyncio.get_running_loop().time()
                try:
                    message = await asyncio.wait_for(receive(), timeout=max(0.0, remaining))
                except TimeoutError:
                    await _reject(send, status=408, reason="body_read_timeout")
                    return
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"") or b""
            total += len(body)
            if total > cap:
                await _reject(send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        buffered = b"".join(chunks)
        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": buffered, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def _declares_at_most(scope: Scope, limit: int) -> bool:
    """Whether the request declares a body of at most ``limit`` bytes. The byte
    count is still enforced while it is read."""
    for name, value in scope.get("headers") or []:
        if name == b"content-length":
            return value.isdigit() and int(value) <= limit
    return False


async def _reject(send: Send, status: int = 413, reason: str = "payload_too_large") -> None:
    body = (
        _TOO_LARGE
        if reason == "payload_too_large"
        else json.dumps({"detail": {"ok": False, "reason": reason}}).encode()
    )
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
