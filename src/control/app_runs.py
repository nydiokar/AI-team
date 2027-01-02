"""App runs (#475): what a request may contain, checked before anything is stored.

A run is one restricted session with one managed turn, recorded in ``inference_runs``
(``MeshDB.create_app_run``). This module holds the request and record models and the
checks that need no database: text and image limits and the output schema. It
never logs or echoes the submitted content.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import subprocess
import time
from collections.abc import Iterator
from typing import Annotated, Any, Literal
from urllib.parse import unquote

from jsonschema import Draft7Validator, SchemaError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from src.control.app_run_pattern import MAX_PATTERNS, PatternRefused, compile_pattern
from src.core.access import AccessLevel
from src.core.app_run import AppRunImage

# The whole request body; the routes are capped at it before parsing.
MAX_BODY_BYTES = 4 * 1024 * 1024
# Instructions, text parts and schema together, in characters.
MAX_TEXT_CHARS = 262_144
MAX_PARTS = 64
# The Claude CLI takes the schema as one argument. Windows limits the whole command
# line to 32,767 characters, and quoting doubles every quote.
MAX_CLAUDE_SCHEMA_ARG = 30_000
MAX_IMAGES = 16
MAX_KEY_CHARS = 200
MAX_SCHEMA_BYTES = 64 * 1024
MAX_SCHEMA_DEPTH = 24
# Schema nodes after every ``$ref`` is followed, so a small schema cannot be huge.
MAX_SCHEMA_NODES = 5_000

# Waiting runs have their own room: they take nothing from the waiting allowance of
# people's turns, and people's turns take nothing from theirs.
MAX_WAITING_RUNS_PER_APP = 50
MAX_WAITING_RUNS = 200
# One run's output, as stored JSON.
MAX_OUTPUT_BYTES = 1024 * 1024
# A claimed or working attempt on a node silent for this long is lost.
NODE_LOST_SEC = 300
# On top of that, the gateway must have watched the node stay silent this long (three
# heartbeats): stored heartbeat ages say nothing after it was down or its host slept.
NODE_SILENT_GRACE_SEC = 90
# A longer pause between two passes restarts that watch.
NODE_SILENT_GAP_SEC = 60
MAX_ATTEMPTS = 2
# Content and output are cleared this long after a run ends.
RETENTION_DAYS = 30
# The owner's cost estimate covers the runs that ended in this time.
COST_WINDOW_DAYS = 30

# What a worker may report for a failed run turn; anything else reads as engine_error.
WORKER_ERROR_CODES = frozenset(
    {
        "policy_not_enforced",
        "invalid_output",
        "engine_error",
        "timed_out",
        "recovery_required",
        "cancelled",
        "access_unavailable",
        "invalid_task_payload",
    }
)
ENGINE_REASONS = frozenset(
    {
        "auth",
        "usage_limit",
        "rate_limit",
        "upstream_error",
        "invalid_request",
        "cli_missing",
        "cli_start_failed",
        "unknown",
    }
)
# Turn error classes after which nobody knows the outcome: the run is tried once more.
# "cancelled" counts only when no cancel was requested (the turn is then "cancelled").
LOST_ERROR_CLASSES = frozenset({"recovery_required", "cancelled", "carrier_lost", "node_lost"})

RunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})

_DRAFT7 = frozenset(
    {
        "http://json-schema.org/draft-07/schema#",
        "http://json-schema.org/draft-07/schema",
        "https://json-schema.org/draft-07/schema#",
        "https://json-schema.org/draft-07/schema",
    }
)
# ``patternProperties``: jsonschema matches it with Python's ``re``, which can hang.
# ``$id`` moves the base a ``$ref`` resolves against. The rest belongs to later drafts.
_REFUSED_KEYWORDS = ("patternProperties", "$id", "$dynamicRef", "$recursiveRef")
# Building all patterns of a schema stops here.
PATTERN_BUILD_SEC = 1.0
_ONE_SCHEMA = (
    "additionalItems",
    "additionalProperties",
    "contains",
    "propertyNames",
    "not",
    "if",
    "then",
    "else",
    "items",
)
_SCHEMA_LISTS = ("allOf", "anyOf", "oneOf", "items")
_SCHEMA_MAPS = ("properties", "definitions", "$defs", "dependencies")


class RunRefused(ValueError):
    """A request that is not admitted: its HTTP status and stable reason."""

    def __init__(self, status: int, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.status = status
        self.reason = reason
        self.message = message


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class RunEngine(_Strict):
    backend: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=128)


class TextPart(_Strict):
    type: Literal["text"]
    text: str = Field(max_length=MAX_TEXT_CHARS)


class ImagePart(_Strict):
    type: Literal["image"]
    media_type: Literal["image/png", "image/jpeg", "image/webp", "image/gif"]
    data: str = Field(min_length=1, max_length=MAX_BODY_BYTES)


class RunCreate(_Strict):
    """``POST /api/runs``. There is no field for tools, flags, nodes or directories."""

    access: AccessLevel = AccessLevel.NONE
    # Level ``read`` only: one of the key's allowed folders.
    folder: str | None = Field(default=None, max_length=4096)
    engine: RunEngine
    instructions: str = Field(default="", max_length=MAX_TEXT_CHARS)
    input: tuple[Annotated[TextPart | ImagePart, Field(discriminator="type")], ...] = Field(
        default=(), max_length=MAX_PARTS
    )
    # Not ``JsonValue``: the body is parsed JSON already, and walking 4 MiB of it
    # here held the event loop for seconds. ``checked_content`` limits it off the loop.
    output_schema: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _bounded_shape(cls, data: Any) -> Any:
        """Refuse an oversized shape as one error. Validation makes one error per
        bad item and runs on the event loop, which 500,000 items held for seconds."""
        if not isinstance(data, dict):
            return data
        if len(data) > len(cls.model_fields):
            raise ValueError("unknown fields")
        engine, parts = data.get("engine"), data.get("input")
        if isinstance(engine, dict) and len(engine) > len(RunEngine.model_fields):
            raise ValueError("unknown fields in engine")
        if isinstance(parts, list) and (
            len(parts) > MAX_PARTS
            or any(isinstance(p, dict) and len(p) > len(ImagePart.model_fields) for p in parts)
        ):
            raise ValueError(f"input takes at most {MAX_PARTS} parts of known fields")
        return data


class RunContent(_Strict):
    """What ``inference_runs.content`` holds: the ``AppRunRequest`` fields of the run."""

    instructions: str = ""
    text: tuple[str, ...] = ()
    images: tuple[AppRunImage, ...] = ()
    output_schema: dict[str, JsonValue] | None = None


class NewAppRun(BaseModel):
    """A checked request on its way into the admission transaction."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    app: str
    key_id: str
    idempotency_key: str
    body_digest: str
    access: AccessLevel
    read_root: str | None
    # Level ``read``: the nodes on which the key allows ``read_root``.
    read_nodes: tuple[str, ...]
    backend: str
    model: str
    max_parallel: int
    max_per_day: int
    content: RunContent


class AppRunAttempt(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempt: int
    session_id: str
    task_id: str
    node_id: str
    created_at: str
    ended_at: str | None = None
    outcome: str | None = None


class AppRunRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str
    app: str
    status: RunStatus
    error_code: str | None = None
    access: str
    backend: str
    model: str
    model_used: str | None = None
    output: JsonValue = None
    usage: JsonValue = None
    created_at: str
    updated_at: str
    completed_at: str | None = None
    cancel_requested_at: str | None = None
    attempts: tuple[AppRunAttempt, ...] = ()


class AppRunCancel(BaseModel):
    """What a cancel did. ``node_id`` is set when a worker has to be told."""

    model_config = ConfigDict(frozen=True)

    record: AppRunRecord
    node_id: str | None = None
    turn_changed: bool = False


class AppRunCandidate(BaseModel):
    """An open run whose current turn may decide something."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    run_id: str
    app: str
    attempt: int
    task_id: str
    # None: the turn row is gone.
    turn_status: str | None = None
    error_class: str | None = None
    # Who withdrew the turn; ends in the reason for a refusal.
    withdrawn_by: str | None = None
    cancel_requested_at: str | None = None
    key_revoked: bool = False
    backend: str
    model: str
    model_used: str | None = None
    # Stored JSON text; None when the turn kept no output.
    output: str | None = None
    output_schema: dict[str, JsonValue] | None = None


class AppRunCounts(BaseModel):
    model_config = ConfigDict(frozen=True)

    app: str
    waiting: int
    running: int


class AppRunUsage(BaseModel):
    """The finished runs of one app on one model. Tokens are those of the runs with
    usage; the three input numbers do not overlap."""

    model_config = ConfigDict(frozen=True)

    app: str
    # The served model; the requested one where none is kept.
    model: str
    runs_with_usage: int
    runs_without_usage: int
    input: int
    output: int
    cache_read: int
    cache_creation: int


def check_schema_size(schema: dict[str, Any]) -> str:
    """The canonical text of a schema within the depth and size limits. Runs before
    anything else serializes a caller's schema."""
    _check_depth(schema)
    try:
        text = json.dumps(schema, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except ValueError:
        raise _invalid("schema holds a number that is not JSON") from None
    if len(text) > MAX_SCHEMA_BYTES:
        raise _invalid(f"schema is larger than {MAX_SCHEMA_BYTES} characters")
    return text


def request_digest(body: RunCreate) -> str:
    """Digest of a request. Defaults are left out, so a field added later does not
    change the digest of a request that never set it."""
    canonical = json.dumps(
        body.model_dump(mode="json", exclude_defaults=True),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def checked_content(body: RunCreate) -> RunContent:
    """The content of an admissible request, or :class:`RunRefused`."""
    text = tuple(part.text for part in body.input if isinstance(part, TextPart))
    images = tuple(part for part in body.input if isinstance(part, ImagePart))
    if not body.instructions and not body.input:
        raise RunRefused(422, "empty_request", "give instructions or input")
    schema_text = ""
    if body.output_schema is not None:
        schema_text = _check_schema(body.output_schema, strict=body.engine.backend == "codex")
        if body.engine.backend == "claude":
            _check_claude_schema_size(body.output_schema)
    chars = len(body.instructions) + sum(map(len, text)) + len(schema_text)
    if chars > MAX_TEXT_CHARS:
        raise RunRefused(
            413, "text_too_large", f"text and schema are limited to {MAX_TEXT_CHARS} characters"
        )
    for value in (body.instructions, *text, schema_text):
        _require_encodable(value)
    if len(images) > MAX_IMAGES:
        raise RunRefused(422, "too_many_images", f"at most {MAX_IMAGES} images")
    for image in images:
        _check_image(image)
    return RunContent(
        instructions=body.instructions,
        text=text,
        images=tuple(AppRunImage(media_type=i.media_type, data=i.data) for i in images),
        output_schema=body.output_schema,
    )


def _check_claude_schema_size(schema: dict[str, Any]) -> None:
    # As the SDK writes it and as Windows quotes it, so it fits every worker.
    argument = subprocess.list2cmdline([f"--json-schema={json.dumps(schema)}"])
    if len(argument) > MAX_CLAUDE_SCHEMA_ARG:
        raise _invalid(
            f"for claude the schema takes at most {MAX_CLAUDE_SCHEMA_ARG} characters "
            f"on the command line, this one takes {len(argument)}"
        )


def _require_encodable(value: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise RunRefused(422, "invalid_text", "text is not valid Unicode") from None


def _check_image(image: ImagePart) -> None:
    try:
        raw = base64.b64decode(image.data, validate=True)
    except (binascii.Error, ValueError):
        raise RunRefused(422, "invalid_image", "image data is not valid base64") from None
    matches = {
        "image/png": raw.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg": raw.startswith(b"\xff\xd8\xff"),
        "image/gif": raw.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": raw[:4] == b"RIFF" and raw[8:12] == b"WEBP",
    }
    if not matches[image.media_type]:
        raise RunRefused(422, "invalid_image", "image bytes do not match the media type")


def _invalid(message: str) -> RunRefused:
    return RunRefused(422, "invalid_schema", message)


def _check_depth(value: object) -> None:
    """Bound the raw nesting before anything recurses over the schema. Stops at the
    size limit too: every value takes at least one character, and walking millions
    of them held the interpreter."""
    seen = 0
    stack: list[Iterator[object]] = [iter((value,))]
    while stack:
        for item in stack[-1]:
            seen += 1
            if seen > MAX_SCHEMA_BYTES:
                raise _invalid(f"schema is larger than {MAX_SCHEMA_BYTES} characters")
            if len(stack) > MAX_SCHEMA_DEPTH:
                raise _invalid(f"schema is nested deeper than {MAX_SCHEMA_DEPTH}")
            children = (
                item.values() if isinstance(item, dict) else item if isinstance(item, list) else ()
            )
            if children:
                stack.append(iter(children))
                break
        else:
            stack.pop()


class _SchemaWalk:
    """Every schema a validator can reach, ``$ref`` targets included, wherever they
    are. A target that is not under a schema keyword is checked all the same."""

    def __init__(self, root: dict[str, Any], *, strict: bool) -> None:
        self.root = root
        self.strict = strict
        self.sizes: dict[int, int] = {}
        self.open: set[int] = set()
        # Every schema object found, and every ``pattern`` on them.
        self.nodes: list[dict[str, Any]] = []
        self.patterns: dict[str, None] = {}

    def size(self, node: object) -> int:
        if isinstance(node, bool):
            return 1
        if not isinstance(node, dict):
            raise _invalid("a schema must be an object or a boolean")
        if (known := self.sizes.get(id(node))) is not None:
            return known
        if id(node) in self.open:
            raise _invalid("recursive $ref is not supported")
        if len(self.open) >= MAX_SCHEMA_DEPTH * 2:
            raise _invalid("$ref chain is too long")
        self.open.add(id(node))
        self.nodes.append(node)
        self._keywords(node)
        total = 1
        for child in self._children(node):
            total += self.size(child)
            if total > MAX_SCHEMA_NODES:
                raise _invalid(f"schema expands to more than {MAX_SCHEMA_NODES} parts")
        self.open.discard(id(node))
        self.sizes[id(node)] = total
        return total

    def _keywords(self, node: dict[str, Any]) -> None:
        for keyword in _REFUSED_KEYWORDS:
            if keyword in node:
                raise _invalid(f"{keyword} is not supported")
        if "pattern" in node:
            if not isinstance(node["pattern"], str):
                raise _invalid("pattern must be a string")
            self.patterns[node["pattern"]] = None
            if len(self.patterns) > MAX_PATTERNS:
                raise _invalid(f"more than {MAX_PATTERNS} different patterns")
        if "$schema" in node and node["$schema"] not in _DRAFT7:
            raise _invalid("only JSON Schema draft-07 is supported")
        kind = node.get("type")
        is_object = kind == "object" or (isinstance(kind, list) and "object" in kind)
        if self.strict and (is_object or "properties" in node):
            properties = node.get("properties", {})
            required = node.get("required", [])
            if (
                node.get("additionalProperties") is not False
                or not isinstance(properties, dict)
                or not isinstance(required, list)
                or sorted(map(str, required)) != sorted(properties)
            ):
                raise _invalid(
                    "for codex every object sets additionalProperties: false "
                    "and requires all its properties"
                )

    def _children(self, node: dict[str, Any]) -> list[object]:
        children: list[object] = []
        if "$ref" in node:
            children.append(self._target(node["$ref"]))
        for keyword in _ONE_SCHEMA:
            if keyword in node and not isinstance(node[keyword], list):
                children.append(node[keyword])
        for keyword in _SCHEMA_LISTS:
            if isinstance(node.get(keyword), list):
                children.extend(node[keyword])
        for keyword in _SCHEMA_MAPS:
            entries = node.get(keyword)
            if isinstance(entries, dict):
                # A list under ``dependencies`` names properties; it is no schema.
                children.extend(v for v in entries.values() if not isinstance(v, list))
        return children

    def _target(self, ref: object) -> object:
        if not isinstance(ref, str) or not (ref == "#" or ref.startswith("#/")):
            raise _invalid("only local $ref ('#/...') is supported")
        node: object = self.root
        for raw in unquote(ref[1:]).split("/")[1:]:
            part = raw.replace("~1", "/").replace("~0", "~")
            if isinstance(node, dict) and part in node:
                node = node[part]
            elif isinstance(node, list) and part.isdecimal() and int(part) < len(node):
                node = node[int(part)]
            else:
                raise _invalid("a $ref points at nothing")
        return node


def _check_patterns(patterns: dict[str, None]) -> None:
    started = time.monotonic()
    for pattern in patterns:
        try:
            compile_pattern(pattern)
        except PatternRefused as exc:
            raise _invalid(f"unsupported pattern: {exc}") from None
        if time.monotonic() - started > PATTERN_BUILD_SEC:
            raise _invalid("the patterns take too long to build")


def validation_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """An admitted schema as it is validated: without ``$schema``, on which
    ``jsonschema`` would drop to its own keywords for that subschema."""
    copy: dict[str, Any] = json.loads(json.dumps(schema))
    walk = _SchemaWalk(copy, strict=False)
    walk.size(copy)
    for node in walk.nodes:
        node.pop("$schema", None)
    return copy


def _check_schema(schema: dict[str, Any], *, strict: bool) -> str:
    """The canonical text of an acceptable schema."""
    text = check_schema_size(schema)
    if strict and schema.get("type") != "object":
        raise _invalid("for codex the schema root is an object")
    walk = _SchemaWalk(schema, strict=strict)
    walk.size(schema)
    _check_patterns(walk.patterns)
    try:
        # No format checks: "regex" would compile patterns with Python's ``re``.
        Draft7Validator.check_schema(schema, format_checker=None)
    except SchemaError:
        raise _invalid("not a valid draft-07 schema") from None
    return text
