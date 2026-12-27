"""OpenCode V2 transcript evidence for gateway-managed native sessions."""

import base64
import binascii
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict

from src.control.turn_queue import RecoveryRequiredError

OWNER_KEY = "ai-team.turn.v1"
HISTORY_LIMIT = 200
RECOVERY_PARTIAL_LIMIT = 4096
# The one release this adapter's native contract, including SESSION_RULES, was verified
# against. Check for new tools that reach other sessions before accepting another.
V2_VERSION = "2.6.7"

# Built-in tools that write to, stop, move or schedule work in ANY session on the shared
# server, without asking. An injected prompt would act with the neighbour's identity, and
# a created or scheduled run would escape managed admission. Applied per session: these
# rules come last, so a project's own configuration cannot lift them, and subagents
# inherit them. Exact names, because a rule for an unknown name has no effect.
SESSION_RULES: list[dict[str, str]] = [
    {"action": f"opencode_session_{name}", "resource": "*", "effect": "deny"}
    for name in ("create", "prompt", "interrupt", "move", "rename")
] + [
    {"action": f"automation_{name}", "resource": "*", "effect": "deny"}
    for name in ("create", "update", "pause", "resume", "delete")
]


class InvalidTranscript(ValueError):
    """The native projection cannot prove that the result belongs to the attempt."""

    def __init__(self, reason: str, assistants: tuple[dict, ...] = ()) -> None:
        super().__init__(reason[:500])
        self.assistants = assistants


class RecoveryObservationError(RecoveryRequiredError):
    """The original attempt is still recoverable, or its native state is ambiguous."""

    def __init__(
        self,
        reason: str,
        *,
        kind: Literal["transient", "ambiguity"] = "transient",
        native_state: Literal["unknown", "active", "quiescent"] = "unknown",
        partial: str = "",
    ) -> None:
        super().__init__(reason[:500])
        self.kind = kind
        self.native_state = native_state
        self.partial = partial[:RECOVERY_PARTIAL_LIMIT]


class NativeOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: Literal["absent", "running", "completed"]
    terminal: dict | None = None
    assistants: tuple[dict, ...] = ()
    compaction: dict | None = None


def _field_diag(value: object) -> str:
    return repr(value[:64]) if isinstance(value, str) else "?"


def validate_history_page(page: object, *, wire: bool = False) -> list:
    if not isinstance(page, dict) or not isinstance(page.get("cursor"), dict):
        raise InvalidTranscript("missing OpenCode history cursor")
    messages = page.get("data")
    if not isinstance(messages, list) or len(messages) > HISTORY_LIMIT:
        raise InvalidTranscript("invalid OpenCode history page")
    for direction, index in (("previous", 0), ("next", -1)):
        token = page["cursor"].get(direction)
        if token is None:
            if wire and messages:
                raise InvalidTranscript("missing OpenCode history cursor anchor")
            continue
        if not isinstance(token, str) or not 1 <= len(token) <= 512 or not messages:
            raise InvalidTranscript("invalid OpenCode history cursor")
        try:
            decoded = json.loads(
                base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            )
        except (ValueError, UnicodeError, binascii.Error) as exc:
            raise InvalidTranscript("invalid OpenCode history cursor encoding") from exc
        anchor = messages[index]
        if not isinstance(anchor, dict) or decoded != {
            "id": anchor.get("id"),
            "order": "desc",
            "direction": direction,
        }:
            raise InvalidTranscript("inconsistent OpenCode history cursor anchor")
    return messages


def _msg_diag(item: object) -> str:
    if not isinstance(item, dict):
        return f"type={type(item).__name__}"
    identity = item.get("id")
    kind = item.get("type")
    reason = item.get("reason")
    role = item.get("role")
    metadata = item.get("metadata")
    owner = isinstance(metadata, dict) and OWNER_KEY in metadata
    parts = [f"id={_field_diag(identity)}", f"type={_field_diag(kind)}"]
    if isinstance(role, str):
        parts.append(f"role={_field_diag(role)}")
    if isinstance(reason, str):
        parts.append("reason_present=true")
    if isinstance(item.get("finish"), str):
        parts.append(f"finish={_field_diag(item['finish'])}")
    if isinstance(item.get("status"), str):
        parts.append(f"status={_field_diag(item['status'])}")
    if isinstance(metadata, dict) and "source" in metadata:
        parts.append("source_meta=true")
    if owner:
        parts.append("owner_meta=true")
    return " ".join(parts)


def _nearby_diag(messages: list, index: int, *, window: int = 2) -> str:
    nearby: list[str] = []
    for offset in range(-window, window + 1):
        pos = index + offset
        if offset == 0 or pos < 0 or pos >= len(messages):
            continue
        item = messages[pos]
        if isinstance(item, dict):
            identity = item.get("id")
            kind = item.get("type")
            nearby.append(f"{_field_diag(identity)}:{_field_diag(kind)}")
        else:
            nearby.append(type(item).__name__)
    return "[" + ", ".join(nearby) + "]" if nearby else "[]"


def _foreign_ingress(
    kind: str, item: dict, *, compaction: bool, private_writer: bool
) -> str | None:
    """Return a reason when a message proves foreign/ambiguous ownership, else None.

    Unknown kinds default to ignorable unless they prove foreign ingress or
    ownership ambiguity. Known ownership-relevant kinds stay strict.
    """
    if kind == "user":
        return "foreign user ingress"
    metadata = item.get("metadata")
    if isinstance(metadata, dict) and OWNER_KEY in metadata:
        return "competing AI-Team ownership metadata"
    if kind == "synthetic" and not private_writer:
        return "unverified synthetic admission"
    if kind == "compaction":
        # Manual compactions are ownership-relevant admissions; only the owned
        # compaction marker is valid and it is matched before this walk.
        if item.get("reason") == "manual":
            return "foreign manual compaction"
        # Non-manual compaction reasons (auto/overflow/etc.) are benign context
        # for normal turns when ownership is already proven.
        if not compaction:
            return None
        return "unexpected compaction inside owned compaction interval"
    if kind == "assistant":
        if compaction:
            return "unexpected assistant inside owned compaction interval"
        return None
    return None


def _is_instruction_notice(item: dict) -> bool:
    metadata = item.get("metadata")
    return (
        item.get("type") == "system"
        and isinstance(metadata, dict)
        and metadata.get("notice") == "instructions"
        and OWNER_KEY not in metadata
    )


def native_outcome(
    page: object,
    item_id: str,
    turn_uuid: str,
    *,
    compaction: bool,
    predecessor: str,
    private_writer: bool = False,
) -> NativeOutcome:
    """Read the documented input-to-idle interval in a fenced native session.

    The API returns messages in descending native history order. A user input
    or manual compaction admitted by the carrier must be the *only* external
    ingress in its interval. IDs, types and the native idle marker are required.
    Neither timestamps, synthetic text nor the latest assistant prove ownership.

    Ownership invariants are strict; unknown benign message kinds are ignored
    unless they prove foreign ingress or ownership ambiguity.
    """
    messages = validate_history_page(page)
    assert isinstance(page, dict)
    seen: set[str] = set()
    input_index = None
    for index, item in enumerate(messages):
        if not isinstance(item, dict):
            raise InvalidTranscript(f"invalid OpenCode message at index {index}")
        identity = item.get("id")
        kind = item.get("type")
        if (
            not isinstance(identity, str)
            or not identity
            or not isinstance(kind, str)
            or not kind
            or identity in seen
        ):
            raise InvalidTranscript(
                f"invalid or repeated OpenCode message identity: {_msg_diag(item)} nearby={_nearby_diag(messages, index)}"
            )
        seen.add(identity)
        if identity == item_id:
            input_index = index
    if input_index is None:
        return NativeOutcome(state="absent")

    item = messages[input_index]
    if compaction:
        if item["type"] != "compaction" or item.get("reason") != "manual":
            raise InvalidTranscript(f"OpenCode compaction identity mismatch: {_msg_diag(item)}")
    else:
        metadata = item.get("metadata")
        if (
            item["type"] != "user"
            or not isinstance(metadata, dict)
            or metadata.get(OWNER_KEY) != turn_uuid
        ):
            raise InvalidTranscript(f"OpenCode input identity mismatch: {_msg_diag(item)}")
    # A run whose instructions or tools changed since the last one opens with OpenCode's
    # own notice, stored just before the input that started it.
    before = input_index + 1
    while before < len(messages) and _is_instruction_notice(messages[before]):
        before += 1
    older = messages[before : before + 1]
    if predecessor:
        if not older or older[0]["id"] != predecessor:
            actual = _msg_diag(older[0]) if older else "none"
            raise InvalidTranscript(
                f"OpenCode input does not follow its admission checkpoint: expected={_field_diag(predecessor)} actual={actual}"
            )
    elif older or page["cursor"].get("next"):
        raise InvalidTranscript("OpenCode input does not follow an empty admission checkpoint")

    # Native idle commits the end of one execution. A private native background
    # wake can start a different execution afterwards. Keep its text separate.
    assistants: list[dict] = []
    terminal = None
    for index in range(input_index - 1, -1, -1):
        step = messages[index]
        kind = step["type"]
        if kind == "idle":
            if index != 0 and not private_writer:
                raise InvalidTranscript(
                    "unexpected native message after the idle boundary", tuple(assistants)
                )
            terminal = step
            break
        ingress = _foreign_ingress(kind, step, compaction=compaction, private_writer=private_writer)
        if ingress is not None:
            raise InvalidTranscript(
                f"unexpected native message inside the owned execution: {ingress}; "
                f"{_msg_diag(step)} nearby={_nearby_diag(messages, index)}",
                tuple(assistants),
            )
        if kind == "assistant":
            assistants.append(step)
    if terminal is None:
        return NativeOutcome(state="running", assistants=tuple(assistants))
    outcome = terminal.get("outcome")
    if outcome not in ("succeeded", "failed", "interrupted"):
        raise InvalidTranscript(
            f"invalid OpenCode idle outcome: {_msg_diag(terminal)}", tuple(assistants)
        )
    if compaction:
        status = item.get("status")
        if status not in ("completed", "failed"):
            raise InvalidTranscript(
                f"OpenCode compaction settled without a terminal summary: {_msg_diag(item)}"
            )
    if (
        outcome == "succeeded"
        and not compaction
        and (not assistants or assistants[-1].get("finish") in (None, "tool-calls"))
    ):
        last = _msg_diag(assistants[-1]) if assistants else "none"
        raise InvalidTranscript(
            f"OpenCode success has no terminal assistant step: terminal={_msg_diag(terminal)} last_assistant={last}",
            tuple(assistants),
        )
    return NativeOutcome(
        state="completed",
        terminal=terminal,
        assistants=tuple(assistants),
        compaction=item if compaction else None,
    )


def assistant_text(assistants: tuple[dict, ...]) -> str:
    return "".join(
        part["text"]
        for step in assistants
        if isinstance(content := step.get("content"), list)
        for part in content
        if isinstance(part, dict)
        and part.get("type") == "text"
        and isinstance(part.get("text"), str)
    ).strip()
