"""Copy this standard-library client into your workflow as app_runs_client.py."""

from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from typing import Literal, cast
from urllib.parse import urlsplit
from uuid import uuid4

JsonValue = bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"] | None
Access = Literal["none", "web", "read"]
Backend = Literal["claude", "codex"]
MediaType = Literal["image/png", "image/jpeg", "image/webp", "image/gif"]
RunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]

RUN_ERROR_CODES = frozenset(
    {
        "policy_not_enforced",
        "invalid_output",
        "engine_error",
        "timed_out",
        "node_lost",
        "access_unavailable",
    }
)
_STATUSES = frozenset({"queued", "running", "completed", "failed", "cancelled"})
_TEMPORARY_429 = frozenset(
    {
        "run_queue_full",
        "too_many_waiters",
        "too_many_admissions",
        "concurrency_limit_reached",
    }
)
_TEMPORARY_HTTP = frozenset({502, 503, 504})
_BODY_BYTES = 4 * 1024 * 1024
_RESPONSE_BYTES = 8 * 1024 * 1024
_REFUSAL_BYTES = 16 * 1024
_APP_KEY = re.compile(r"aitk_[a-f0-9]{16}_([a-zA-Z0-9_-]{43})")
_RUN_ID = re.compile(r"run_[a-zA-Z0-9_-]{1,128}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,79}")
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(block)
    for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_CREATE_BUDGET = 90
_MAX_BACKOFF = 5.0
_MESSAGE_CHARS = 512
_PAGE_WAIT = 30


class RunError(Exception):
    """Base class for errors returned by the client."""


class Refused(RunError):
    def __init__(self, status: int, reason: str, message: str = "") -> None:
        self.status = status
        self.reason = reason
        self.message = message[:_MESSAGE_CHARS]
        description = f"Gateway refused the request ({status}, {reason})."
        super().__init__(f"{description} {self.message}" if self.message else description)


class RunFailed(RunError):
    """The stored run failed. Its idempotency key returns this same run for good, so
    trying again needs a new key."""

    def __init__(self, run_id: str, error_code: str) -> None:
        self.run_id = run_id
        self.error_code = error_code
        self.known_code = error_code in RUN_ERROR_CODES
        label = "failed" if self.known_code else "failed with an unrecognized code"
        super().__init__(f"Run {run_id} {label} ({error_code}).")


class Cancelled(RunError):
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(f"Run {run_id} was cancelled.")


class StillRunning(RunError):
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(f"Wait expired before a terminal result was read for run {run_id}.")


class Unreachable(RunError):
    def __init__(self, run_id: str | None, idempotency_key: str | None) -> None:
        self.run_id = run_id
        self.idempotency_key = idempotency_key
        super().__init__("The gateway did not return a usable response within the retry budget.")


class ProtocolError(RunError):
    """A gateway reply did not match the run protocol."""


@dataclass(frozen=True)
class Engine:
    backend: Backend
    model: str


@dataclass(frozen=True)
class Image:
    media_type: MediaType
    data: bytes | str | Path = field(repr=False)


@dataclass(frozen=True)
class RunRequest:
    engine: Engine
    instructions: str = field(default="", repr=False)
    text: str | tuple[str, ...] = field(default=(), repr=False)
    images: tuple[Image, ...] = field(default=(), repr=False)
    output_schema: dict[str, JsonValue] | None = field(default=None, repr=False)
    access: Access = "none"
    folder: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: RunStatus
    output: JsonValue = field(repr=False)
    model_used: str | None = field(repr=False)
    usage: JsonValue = field(repr=False)
    error_code: str | None


def _request_body(request: RunRequest) -> bytes:
    engine = request.engine
    if not isinstance(engine, Engine) or engine.backend not in ("claude", "codex"):
        raise ValueError("Choose a Claude or Codex engine.")
    if type(engine.model) is not str or not engine.model:
        raise ValueError("Supply the engine model as a non-empty string.")
    if request.access not in ("none", "web", "read"):
        raise ValueError("Access must be none, web or read.")
    if request.folder is not None and type(request.folder) is not str:
        raise ValueError("A folder must be a string.")
    if (request.access == "read") != bool(request.folder) or request.folder == "":
        raise ValueError("Supply a folder only for read access, which requires one.")
    text = (request.text,) if isinstance(request.text, str) else request.text
    if (
        type(request.instructions) is not str
        or type(text) is not tuple
        or any(type(part) is not str for part in text)
    ):
        raise ValueError("Instructions and text parts must be strings.")
    if type(request.images) is not tuple or len(request.images) > 16:
        raise ValueError("Supply images as a tuple of at most 16 images.")
    if len(text) + len(request.images) > 64:
        raise ValueError("A run supports at most 64 input parts.")
    if request.output_schema is not None and not isinstance(request.output_schema, dict):
        raise ValueError("The output schema must be a JSON object.")
    parts: list[JsonValue] = [{"type": "text", "text": part} for part in text]
    remaining = _BODY_BYTES
    for image in request.images:
        if not isinstance(image, Image) or image.media_type not in (
            "image/png",
            "image/jpeg",
            "image/webp",
            "image/gif",
        ):
            raise ValueError("Supply images with a PNG, JPEG, WebP or GIF media type.")
        limit = (remaining // 4) * 3
        if type(image.data) is bytes:
            raw = image.data
        elif isinstance(image.data, (str, Path)):
            try:
                with Path(image.data).open("rb") as source:
                    raw = source.read(limit + 1)
            except (OSError, ValueError):
                raise ValueError("Could not read the image file.") from None
        else:
            raise ValueError("Image data must be bytes or a file path.")
        if len(raw) > limit:
            raise ValueError("The encoded request exceeds 4 MiB.")
        encoded = base64.b64encode(raw).decode("ascii")
        remaining -= len(encoded)
        parts.append({"type": "image", "media_type": image.media_type, "data": encoded})
    try:
        body = json.dumps(
            {
                "access": request.access,
                "folder": request.folder,
                "engine": {"backend": engine.backend, "model": engine.model},
                "instructions": request.instructions,
                "input": parts,
                "output_schema": request.output_schema,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
    except (ValueError, TypeError, RecursionError):
        raise ValueError("The request must contain valid UTF-8 JSON.") from None
    if len(body) > _BODY_BYTES:
        raise ValueError("The encoded request exceeds 4 MiB.")
    return body


def _private_literal(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback or any(address in network for network in _PRIVATE_NETWORKS)


def _timeout(value: float) -> float:
    if (
        type(value) not in (int, float)
        or not 0 < value <= threading.TIMEOUT_MAX
        or not math.isfinite(value)
    ):
        raise ValueError("Timeout must be a positive, finite number of seconds.")
    return value


def _refusal_details(payload: bytes | None) -> tuple[object, str]:
    if not payload:
        return None, ""
    if len(payload) > _REFUSAL_BYTES:
        return None, "The gateway's refusal details were too large to display."
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError):
        return None, ""
    detail = data.get("detail") if isinstance(data, dict) else None
    if isinstance(detail, dict):
        message = detail.get("message")
        return detail.get("reason"), message if isinstance(message, str) else ""
    if isinstance(detail, list):
        messages = []
        for issue in detail[:3]:
            if not isinstance(issue, dict) or not isinstance(message := issue.get("msg"), str):
                continue
            loc = issue.get("loc")
            path = (
                ".".join(str(part) for part in loc[:8] if type(part) in (str, int))
                if isinstance(loc, list)
                else ""
            )
            messages.append(f"{path}: {message}" if path else message)
        return None, ". ".join(messages)
    return None, ""


# A status with no body means the response was lost after the headers.
_Wire = tuple[int, bytes | None] | None


class RunsClient:
    """A synchronous client. Deadlines are in seconds, measured on a monotonic clock."""

    def __init__(
        self, url: str, *, key: str | None = None, allow_insecure_http: bool = False
    ) -> None:
        key = os.getenv("AI_TEAM_APP_KEY") if key is None else key
        matched = _APP_KEY.fullmatch(key) if isinstance(key, str) else None
        if key is None or matched is None:
            raise ValueError("Supply an app key or set AI_TEAM_APP_KEY.")
        self._secret = matched[1]
        if not isinstance(url, str) or self._secret in url or any(ord(char) < 33 for char in url):
            raise ValueError("Use a gateway origin URL without credentials.")
        try:
            origin = urlsplit(url)
            port = origin.port
        except ValueError:
            raise ValueError("Use a valid gateway origin URL.") from None
        if (
            origin.scheme not in ("http", "https")
            or not origin.hostname
            or origin.username is not None
            or origin.password is not None
            or origin.path not in ("", "/")
            or "?" in url
            or "#" in url
        ):
            raise ValueError("Use a gateway origin URL without credentials, path or query.")
        if type(allow_insecure_http) is not bool:
            raise ValueError("allow_insecure_http must be a boolean.")
        host = origin.hostname
        if origin.scheme == "http":
            # Make localhost equivalent to a loopback literal without trusting DNS.
            if host == "localhost":
                host = "127.0.0.1"
            if not (allow_insecure_http or _private_literal(host)):
                raise ValueError("Use HTTPS or explicitly allow HTTP for this gateway.")
        self._host = host
        self._port = port
        self._tls = None
        if origin.scheme == "https":
            # Use system trust roots without enabling SSLKEYLOGFILE.
            self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            self._tls.load_default_certs()
        self._key = key

    def _code(self, value: object, default: str) -> str:
        if isinstance(value, str) and _CODE.fullmatch(value) and self._secret not in value:
            return value
        return default

    def _validate_id(self, run_id: object) -> str:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or self._secret in run_id:
            raise ProtocolError("Invalid run ID.")
        return run_id

    def _once(
        self, method: str, path: str, body: bytes | None, idem: str | None, timeout: float
    ) -> _Wire:
        # HTTPConnection does not follow redirects or use proxy environment variables.
        # Its socket timeout alone allows a slow-drip response to extend the wait.
        # The calling thread enforces a wall deadline and shuts the captured socket.
        done: Queue[_Wire | ProtocolError] = Queue(maxsize=1)
        expired = threading.Event()
        deadline = time.monotonic() + timeout
        connection = (
            http.client.HTTPSConnection(self._host, self._port, timeout=timeout, context=self._tls)
            if self._tls is not None
            else http.client.HTTPConnection(self._host, self._port, timeout=timeout)
        )
        connected: socket.socket | None = None
        status: int | None = None

        def send() -> None:
            nonlocal connected, status
            data: bytes | None = None
            error: ProtocolError | None = None
            try:
                connection.connect()
                connected = connection.sock
                if expired.is_set():
                    return
                headers = {"Authorization": f"Bearer {self._key}", "Accept": "application/json"}
                if body is not None:
                    headers["Content-Type"] = "application/json"
                if idem is not None:
                    headers["Idempotency-Key"] = idem
                connection.request(method, path, body=body, headers=headers)
                with connection.getresponse() as response:
                    status = response.status
                    if status in _TEMPORARY_HTTP or 300 <= status < 400:
                        return
                    limit = _RESPONSE_BYTES if 200 <= status < 300 else _REFUSAL_BYTES
                    data = response.read(limit + 1)
                    if len(data) <= limit and response.length not in (0, None):
                        data = None
            except ssl.SSLCertVerificationError:
                error = ProtocolError("Gateway TLS certificate verification failed.")
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                connection.close()
                done.put(error or ((status, data) if status is not None else None))

        threading.Thread(target=send, daemon=True).start()
        try:
            result = done.get(timeout=max(0.0, deadline - time.monotonic()))
        except Empty:
            expired.set()
            if connected is not None:
                try:
                    connected.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            return (status, None) if status is not None else None
        if isinstance(result, ProtocolError):
            raise result
        return result

    def _request(
        self,
        method: str,
        path: str,
        *,
        expected: int,
        deadline: float,
        run_id: str | None = None,
        body: bytes | None = None,
        idem: str | None = None,
    ) -> dict[str, JsonValue]:
        delay = 0.25
        while (remaining := deadline - time.monotonic()) > 0:
            # Leave time for the response to travel after the server's wait.
            seconds = min(_PAGE_WAIT, max(0, int(remaining - 0.25))) if method == "GET" else 0
            target = f"{path}?wait={seconds}" if method == "GET" else path
            wire = self._once(method, target, body, idem, min(remaining, seconds + 10))
            if wire is not None:
                status, payload = wire
                if status == expected and payload is not None:
                    return self._decode(payload)
                if status != expected and status not in _TEMPORARY_HTTP:
                    code, message = _refusal_details(payload)
                    reason = self._code(
                        code, "redirect_refused" if 300 <= status < 400 else "unknown_refusal"
                    )
                    if status != 429 or reason not in _TEMPORARY_429:
                        message = message.replace(self._key, "[redacted]").replace(
                            self._secret, "[redacted]"
                        )
                        printable = "".join(char if char.isprintable() else " " for char in message)
                        raise Refused(status, reason, printable.strip())
            time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(delay * 2, _MAX_BACKOFF)
        raise Unreachable(run_id, idem)

    def _decode(self, payload: bytes) -> dict[str, JsonValue]:
        if len(payload) > _RESPONSE_BYTES:
            raise ProtocolError("The gateway response exceeds 8 MiB.")
        try:
            value = json.loads(payload, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            raise ProtocolError("The gateway response is not valid JSON.") from None
        if not isinstance(value, dict):
            raise ProtocolError("Expected a JSON object from the gateway.")
        return cast("dict[str, JsonValue]", value)

    def _status(self, data: dict[str, JsonValue], run_id: str) -> RunStatus:
        if data.get("run_id") != run_id:
            raise ProtocolError("The gateway returned a different run ID.")
        status = data.get("status")
        if not isinstance(status, str) or status not in _STATUSES:
            raise ProtocolError("The gateway returned an unrecognized run status.")
        return cast("RunStatus", status)

    def _result(self, data: dict[str, JsonValue], run_id: str) -> RunResult:
        status = self._status(data, run_id)
        model_used = data.get("model_used")
        if model_used is not None and not isinstance(model_used, str):
            raise ProtocolError("The gateway returned an invalid model name.")
        if not all(name in data for name in ("output", "usage", "error_code", "model_used")):
            raise ProtocolError("The gateway response is missing run fields.")
        error = data["error_code"]
        return RunResult(
            run_id,
            status,
            data["output"],
            model_used,
            data["usage"],
            self._code(error, "unknown") if error is not None or status == "failed" else None,
        )

    def create(self, request: RunRequest, *, idempotency_key: str | None = None) -> str:
        """Create or recover a run and return its ID, with a 90-second budget."""
        return self._create(request, idempotency_key, time.monotonic() + _CREATE_BUDGET)

    def _create(self, request: RunRequest, idempotency_key: str | None, deadline: float) -> str:
        idem = uuid4().hex if idempotency_key is None else idempotency_key
        if (
            not isinstance(idem, str)
            or not 1 <= len(idem) <= 200
            or idem != idem.strip()
            or not idem.isascii()
            or not idem.isprintable()
            or self._secret in idem
        ):
            raise ValueError("Use 1–200 printable ASCII characters for the idempotency key.")
        body = _request_body(request)
        data = self._request(
            "POST", "/api/runs", expected=202, deadline=deadline, body=body, idem=idem
        )
        run_id = self._validate_id(data.get("run_id"))
        self._status(data, run_id)
        return run_id

    def wait(self, run_id: str, *, timeout: float) -> RunResult:
        """Wait for a completed run. An expired wait leaves the run alone."""
        return self._wait(self._validate_id(run_id), time.monotonic() + _timeout(timeout))

    def _wait(self, run_id: str, deadline: float) -> RunResult:
        while time.monotonic() < deadline:
            data = self._request(
                "GET", f"/api/runs/{run_id}", expected=200, deadline=deadline, run_id=run_id
            )
            result = self._result(data, run_id)
            if result.status == "completed":
                return result
            if result.status == "failed":
                raise RunFailed(run_id, result.error_code or "unknown")
            if result.status == "cancelled":
                raise Cancelled(run_id)
            time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        raise StillRunning(run_id)

    def run(
        self, request: RunRequest, *, timeout: float, idempotency_key: str | None = None
    ) -> RunResult:
        """Create and wait within one timeout, with at most 90 seconds for create."""
        started = time.monotonic()
        deadline = started + _timeout(timeout)
        run_id = self._create(request, idempotency_key, min(deadline, started + _CREATE_BUDGET))
        return self._wait(run_id, deadline)

    def cancel(self, run_id: str) -> RunResult:
        """Request cancellation and return the current state."""
        run_id = self._validate_id(run_id)
        data = self._request(
            "POST",
            f"/api/runs/{run_id}/cancel",
            expected=200,
            deadline=time.monotonic() + 45,
            run_id=run_id,
        )
        return self._result(data, run_id)


def _invalid_constant(_: str) -> None:
    raise ValueError("Invalid JSON number.")
