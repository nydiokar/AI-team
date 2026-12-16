"""Paid-free V2 wire fixtures. The HTTP transport runs the fake in process."""

import base64
import io
import json
import time
from collections.abc import Iterable
from email.message import Message
from typing import BinaryIO, Literal
from wsgiref.types import StartResponse, WSGIEnvironment

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from scripts import opencode_v2_probe as probe

AUTH = "Basic " + base64.b64encode(b"opencode:fixture-only").decode()
FRAME_LIMIT = 256 * 1024
REQUEST_LIMIT = 8 * 1024 * 1024


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Location(Body):
    directory: str = Field(pattern=r"^/")


class Create(Body):
    id: str | None = Field(default=None, pattern=r"^ses")
    parentID: str | None = Field(default=None, pattern=r"^ses")
    location: Location | None = None


class Compact(Body):
    id: str | None = Field(default=None, pattern=r"^msg_")
    delivery: Literal["steer", "queue"] | None = None


class Prompt(Compact):
    text: str
    metadata: dict[str, object] = Field(default_factory=dict)
    resume: bool | None = None


class ContractServer:
    """Model only the documented subset asserted here, with no model execution."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, object]] = {}
        self.inbox: dict[str, dict[str, object]] = {}

    def __call__(self, env: WSGIEnvironment, start: StartResponse) -> Iterable[bytes]:
        status, value = self.dispatch(env)
        content_type = "application/json"
        if isinstance(value, bytes):
            content_type, body = "text/event-stream", value
        else:
            body = json.dumps(value).encode()
        start(status, [("Content-Type", content_type)])
        return [body]

    def dispatch(self, env: WSGIEnvironment) -> tuple[str, object]:
        if env.get("HTTP_AUTHORIZATION") != AUTH:
            return "401 Unauthorized", {}
        method, path = env["REQUEST_METHOD"], env["PATH_INFO"]
        if method == "GET" and path == "/api/info":
            return "200 OK", {"version": "2.4.2", "pid": 42, "urls": [], "paths": {"tmp": "/tmp"}}
        if method == "GET" and path == "/api/event":
            return "200 OK", b"".join(event_frames(durable_log=False))
        if method == "GET" and path == "/api/experimental/session/ses_one/log":
            return "200 OK", b"".join(event_frames(durable_log=True))
        if method == "POST":
            try:
                size = int(env.get("CONTENT_LENGTH") or 0)
            except ValueError:
                return "400 Bad Request", {}
            if size < 0:
                return "400 Bad Request", {}
            if size > REQUEST_LIMIT:
                return "413 Content Too Large", {}
            stream: BinaryIO = env["wsgi.input"]
            raw = stream.read(size)
            if len(raw) != size:
                return "400 Bad Request", {}
            try:
                if path == "/api/session":
                    body = Create.model_validate_json(raw)
                    parent = self.sessions.get(body.parentID) if body.parentID else None
                    if body.parentID and parent is None:
                        return "404 Not Found", {}
                    location = (body.location or Location(directory="/work")).model_dump()
                    if parent:
                        location = parent["location"]
                    sid = body.id or f"ses_generated_{len(self.sessions)}"
                    session = self.sessions.setdefault(
                        sid,
                        {
                            "id": sid,
                            "location": location,
                            **({"parentID": body.parentID} if body.parentID else {}),
                            "projectID": "fixture",
                            "time": {"created": 1, "updated": 1},
                            "cost": 0,
                            "tokens": TOKENS,
                        },
                    )
                    return "200 OK", {"data": session}
                _, api, resource, sid, action = path.split("/")
                if (api, resource) != ("api", "session") or sid not in self.sessions:
                    return "404 Not Found", {}
                if action == "interrupt":
                    if env["QUERY_STRING"] not in ("", "resume=false", "resume=true"):
                        return "400 Bad Request", {}
                    return "200 OK", {"interrupted": False}
                if action == "prompt":
                    prompt = Prompt.model_validate_json(raw)
                    return self.enqueue(
                        sid,
                        prompt,
                        "user",
                        {"text": prompt.text, "metadata": prompt.metadata},
                    )
                if action == "compact":
                    return self.enqueue(sid, Compact.model_validate_json(raw), "compaction", {})
            except (ValidationError, ValueError):
                return "400 Bad Request", {}
        if method == "GET" and path == "/api/session/ses_one/message":
            return "200 OK", {
                "data": [
                    {
                        "id": "msg_reply",
                        "type": "assistant",
                        "agent": "build",
                        "model": {"providerID": "fixture", "id": "offline"},
                        "finish": "stop",
                        "time": {"created": 2, "completed": 3},
                        "content": [{"type": "text", "text": "fixture reply"}],
                        "tokens": TOKENS,
                        "cost": 0,
                    }
                ],
                "cursor": {},
            }
        return "404 Not Found", {}

    def enqueue(
        self, sid: str, body: Compact, kind: str, payload: dict[str, object]
    ) -> tuple[str, object]:
        mid = body.id or f"msg_generated_{len(self.inbox)}"
        item = self.inbox.setdefault(
            mid,
            {
                "id": mid,
                "sessionID": sid,
                "type": kind,
                "payload": payload,
                "time": {"created": 1},
                "delivery": body.delivery or "steer",
            },
        )
        if item["sessionID"] != sid or item["type"] != kind:
            return "409 Conflict", {}
        return "200 OK", {"data": item}


TOKENS = {"input": 1, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 0}}


def event_frames(*, durable_log: bool) -> Iterable[bytes]:
    sid, aid = "ses_one", "msg_reply"
    events: dict[str, dict[str, object]] = {
        "session.inbox.delivered": {"inboxID": "msg_prompt"},
        "session.step.ended": {
            "assistantMessageID": aid,
            "finish": "stop",
            "cost": 0,
            "tokens": TOKENS,
        },
        "session.tool.success": {
            "assistantMessageID": aid,
            "id": "call_1",
            "content": [{"type": "text", "text": "ok"}],
            "executed": True,
        },
        "session.usage.updated": {"cost": 0, "tokens": TOKENS},
        "session.message.content.updated": {
            "messageID": aid,
            "content": [{"type": "text", "text": "ok"}],
        },
        "session.execution.succeeded": {},
    }

    # A reconnect can replay several delivered items from the same execution.
    # None of the step, content, or terminal events publishes their causal input.
    records = list(events.items())
    if durable_log:
        records.insert(1, ("session.inbox.delivered", {"inboxID": "msg_foreign"}))
    sequence = 0
    for name, data in records:
        if (
            durable_log
            and name == "session.usage.updated"
            or not durable_log
            and name == "session.message.content.updated"
        ):
            continue
        sequence += 1
        envelope: dict[str, object] = {
            "id": f"evt_{sequence}",
            "created": sequence,
            "type": name,
            "data": {"sessionID": sid, **data},
        }
        if name != "session.usage.updated":
            envelope["durable"] = {"aggregateID": sid, "seq": sequence, "version": 1}
        yield f"data: {json.dumps(envelope)}\n\n".encode()


class InvalidEvent(ValueError):
    pass


def read_event(stream: BinaryIO) -> dict[str, object]:
    """Check the bounded, data-only records modeled by these fixtures."""
    line = stream.readline(FRAME_LIMIT + 1)
    if len(line) + 1 > FRAME_LIMIT or not line.startswith(b"data: "):
        raise InvalidEvent("invalid event payload")
    if stream.read(1) != b"\n":
        raise InvalidEvent("unterminated event frame")
    decoded = json.loads(line[6:])
    if not isinstance(decoded, dict) or not isinstance(decoded.get("type"), str):
        raise InvalidEvent("invalid event envelope")
    if not isinstance(decoded.get("data"), dict):
        raise InvalidEvent("invalid event data")
    return decoded


@pytest.fixture
def client() -> Iterable[httpx.Client]:
    with httpx.Client(
        transport=httpx.WSGITransport(app=ContractServer()),
        base_url="http://fixture",
        headers={"Authorization": AUTH},
    ) as http:
        yield http


def test_auth_is_required_for_info_and_events(client: httpx.Client) -> None:
    for path in ("/api/info", "/api/event"):
        assert client.get(path, headers={"Authorization": ""}).status_code == 401
        assert client.get(path, auth=("opencode", "incorrect")).status_code == 401
        assert client.get(path).status_code == 200
    assert client.get("/api/info").json()["version"] == "2.4.2"


def test_create_returns_stable_id_and_child_inherits_location(client: httpx.Client) -> None:
    location = {"directory": "/workspace"}
    first = client.post("/api/session", json={"id": "ses_one", "location": location})
    duplicate = client.post(
        "/api/session", json={"id": "ses_one", "location": {"directory": "/changed"}}
    )
    child = client.post("/api/session", json={"id": "ses_two", "parentID": "ses_one"})
    assert first.status_code == duplicate.status_code == child.status_code == 200
    assert first.json() == duplicate.json()
    assert "parentID" not in first.json()["data"]
    assert child.json()["data"]["parentID"] == "ses_one"
    assert child.json()["data"]["location"] == location


def test_prompt_idempotency_is_scoped_to_session_and_item_kind(client: httpx.Client) -> None:
    for sid in ("ses_one", "ses_two"):
        assert client.post("/api/session", json={"id": sid}).status_code == 200
    path = "/api/session/ses_one/prompt"
    body = {
        "id": "msg_prompt",
        "text": "message",
        "delivery": "queue",
        "resume": False,
        "metadata": {"turn_uuid": "fixture-turn"},
    }
    first = client.post(path, json=body)
    duplicate = client.post(path, json={**body, "text": "changed"})
    assert first.status_code == duplicate.status_code == 200
    assert first.json() == duplicate.json()
    item = first.json()["data"]
    assert (item["id"], item["sessionID"], item["type"], item["delivery"]) == (
        "msg_prompt",
        "ses_one",
        "user",
        "queue",
    )
    assert item["payload"] == {"text": "message", "metadata": body["metadata"]}
    assert client.post("/api/session/ses_two/prompt", json=body).status_code == 409
    assert client.post("/api/session/ses_one/compact", json={"id": body["id"]}).status_code == 409
    history = client.get("/api/session/ses_one/message").json()
    assert body["id"] not in {message["id"] for message in history["data"]}


def test_message_history_and_control_routes(client: httpx.Client) -> None:
    client.post("/api/session", json={"id": "ses_one"})
    history = client.get("/api/session/ses_one/message?limit=10").json()
    assert set(history) == {"data", "cursor"}
    (message,) = history["data"]
    assert message["type"] == "assistant"
    assert message["content"] == [{"type": "text", "text": "fixture reply"}]
    assert message["time"]["completed"] == 3
    assert message["finish"] == "stop"
    assert message["tokens"] == TOKENS
    assert "parentID" not in message
    for resume in ("false", "true"):
        result = client.post("/api/session/ses_one/interrupt", params={"resume": resume})
        assert result.status_code == 200
        assert result.json() == {"interrupted": False}
    compact = client.post(
        "/api/session/ses_one/compact", json={"id": "msg_summary", "delivery": "queue"}
    )
    assert compact.status_code == 200
    assert compact.json()["data"]["id"] == "msg_summary"
    assert compact.json()["data"]["type"] == "compaction"


def test_sse_envelopes_expose_distinct_identity_fields(client: httpx.Client) -> None:
    response = client.get("/api/event")
    assert response.headers["Content-Type"] == "text/event-stream"
    stream = io.BytesIO(response.content)
    events = [read_event(stream) for _ in range(5)]
    assert stream.read() == b""
    assert [event["type"] for event in events] == [
        "session.inbox.delivered",
        "session.step.ended",
        "session.tool.success",
        "session.usage.updated",
        "session.execution.succeeded",
    ]
    assert events[0]["data"] == {"sessionID": "ses_one", "inboxID": "msg_prompt"}
    assert events[1]["data"]["assistantMessageID"] == "msg_reply"
    assert events[-1]["data"] == {"sessionID": "ses_one"}

    log = client.get("/api/experimental/session/ses_one/log")
    log_stream = io.BytesIO(log.content)
    durable_events = [read_event(log_stream) for _ in range(6)]
    assert [event["type"] for event in durable_events] == [
        "session.inbox.delivered",
        "session.inbox.delivered",
        "session.step.ended",
        "session.tool.success",
        "session.message.content.updated",
        "session.execution.succeeded",
    ]
    assert [event["data"]["inboxID"] for event in durable_events[:2]] == [
        "msg_prompt",
        "msg_foreign",
    ]
    assert durable_events[4]["data"]["messageID"] == "msg_reply"
    assert durable_events[4]["durable"]["aggregateID"] == "ses_one"
    assert all("inboxID" not in event["data"] for event in durable_events[2:])


@pytest.mark.parametrize(
    "bad",
    [
        b"data: " + b"x" * FRAME_LIMIT + b"\n\n",
        b"data: {\n\n",
        b'{"type":42,"data":{}}\n\n',
        b'{"type":"x","data":[]}\n\n',
    ],
)
def test_rejects_bad_event_frames(bad: bytes) -> None:
    with pytest.raises(ValueError):
        read_event(io.BytesIO(bad))


def test_rejects_oversized_and_malformed_requests(client: httpx.Client) -> None:
    client.post("/api/session", json={"id": "ses_one"})
    path = "/api/session/ses_one/prompt"
    assert client.post(path, content=b"[").status_code == 400
    assert client.post(path, content=b"", headers={"Content-Length": "garbage"}).status_code == 400
    assert client.post(path, content=b"", headers={"Content-Length": "-1"}).status_code == 400
    assert client.post(path, json={"parts": [{"type": "text", "text": "V1"}]}).status_code == 400
    assert client.post(path, json={"text": "valid", "resume": "false"}).status_code == 400
    assert client.post(path, content=b"x" * (REQUEST_LIMIT + 1)).status_code == 413


class FakeResponse(io.BytesIO):
    status = 200
    length = None

    def __init__(self, body: bytes, content_type: str = "application/json") -> None:
        super().__init__(body)
        self.headers = Message()
        self.headers["Content-Type"] = content_type


@pytest.mark.parametrize(
    ("body", "content_type", "code"),
    [
        (b"x" * 65, "application/json", "response_too_large"),
        (b"\xff", "application/json", "malformed_json"),
        (b"<html/>", "text/html", "unexpected_content_type"),
    ],
)
def test_probe_bounds_and_validates_responses(
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    content_type: str,
    code: str,
) -> None:
    class FakeConnection:
        def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
            assert (method, path, headers["Authorization"]) == ("GET", "/api/info", AUTH)

        def getresponse(self) -> FakeResponse:
            return FakeResponse(body, content_type)

        def close(self) -> None:
            pass

    monkeypatch.setattr(probe, "MAX_BODY_BYTES", 64)
    monkeypatch.setattr(
        probe.http.client, "HTTPConnection", lambda *_args, **_kwargs: FakeConnection()
    )
    with pytest.raises(probe.ProbeError, match=code):
        probe._get(probe._origin("http://127.0.0.1:42"), "/api/info", "fixture-only")


def test_probe_deadline_interrupts_a_wait() -> None:
    with pytest.raises(TimeoutError), probe.deadline(0.02):
        time.sleep(1)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://user:secret@example.com",
        "https://example.com/?token=x",
    ],
)
def test_probe_rejects_unsafe_origins(url: str) -> None:
    with pytest.raises(probe.ProbeError, match="invalid_origin"):
        probe._origin(url)


def test_probe_only_returns_redacted_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    responses: dict[str, tuple[int, object]] = {
        "/api/info": (200, {"version": "2.4.2", "urls": ["secret"]}),
        "/api/config": (200, [{"type": "document", "info": {"mcp": {"servers": {"secret": {}}}}}]),
        "/api/provider": (200, {"location": {"directory": "/secret"}, "data": [{"id": "secret"}]}),
    }

    def request(_url: object, path: str, password: str | None) -> tuple[int, object]:
        if password is None:
            assert path == "/api/info"
            return 401, None
        return responses[path]

    monkeypatch.setattr(probe, "_get", request)
    result = probe.probe(probe._origin("https://example.com"), "secret")
    assert result["mcp_servers_normalized"] is True
    assert result["unauthenticated_info"] == 401
    assert result["provider_count"] == 1
    assert "secret" not in json.dumps(result)
