"""OpenCode V2 transcript evidence for gateway-managed native sessions."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

OWNER_KEY = "ai-team.turn.v1"
HISTORY_LIMIT = 200
V2_VERSION = "2.4.2"


class InvalidTranscript(ValueError):
    """The native projection cannot prove that the result belongs to the attempt."""


class NativeOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: Literal["absent", "running", "completed"]
    terminal: dict | None = None
    assistants: tuple[dict, ...] = ()
    compaction: dict | None = None


def _msg_diag(item: object) -> str:
    if not isinstance(item, dict):
        return f"type={type(item).__name__}"
    identity = item.get("id")
    kind = item.get("type")
    reason = item.get("reason")
    role = item.get("role")
    metadata = item.get("metadata")
    owner = isinstance(metadata, dict) and OWNER_KEY in metadata
    parts = [f"id={identity!r}" if isinstance(identity, str) else "id=?",
             f"type={kind!r}" if isinstance(kind, str) else "type=?"]
    if isinstance(role, str):
        parts.append(f"role={role!r}")
    if isinstance(reason, str):
        parts.append(f"reason={reason!r}")
    if isinstance(item.get("finish"), str):
        parts.append(f"finish={item['finish']!r}")
    if isinstance(item.get("status"), str):
        parts.append(f"status={item['status']!r}")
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
            nearby.append(f"{identity!r}:{kind!r}" if isinstance(identity, str) and isinstance(kind, str) else "?")
        else:
            nearby.append(type(item).__name__)
    return "[" + ", ".join(nearby) + "]" if nearby else "[]"


def _foreign_ingress(kind: str, item: dict, *, compaction: bool) -> str | None:
    """Return a reason when a message proves foreign/ambiguous ownership, else None.

    Unknown kinds default to ignorable unless they prove foreign ingress or
    ownership ambiguity. Known ownership-relevant kinds stay strict.
    """
    if kind == "idle":
        return "competing idle marker"
    if kind == "user":
        return "foreign user ingress"
    if kind == "synthetic":
        return "foreign synthetic ingress"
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
    # Unknown/additive kinds are ignored unless they carry an ownership marker
    # that would indicate a competing AI-Team admission.
    metadata = item.get("metadata")
    if isinstance(metadata, dict) and OWNER_KEY in metadata:
        return "message carries AI-Team ownership metadata"
    return None


def native_outcome(
    page: object, item_id: str, turn_uuid: str, *, compaction: bool, predecessor: str,
) -> NativeOutcome:
    """Read the documented input-to-idle interval in a fenced native session.

    The API returns messages in descending native history order. A user input
    or manual compaction admitted by the carrier must be the *only* external
    ingress in its interval. IDs, types and the native idle marker are required.
    Neither timestamps, synthetic text nor the latest assistant prove ownership.

    Ownership invariants are strict; unknown benign message kinds are ignored
    unless they prove foreign ingress or ownership ambiguity.
    """
    if not isinstance(page, dict) or not isinstance(page.get("cursor"), dict):
        raise InvalidTranscript("missing OpenCode history cursor")
    messages = page.get("data")
    if not isinstance(messages, list) or len(messages) > HISTORY_LIMIT:
        raise InvalidTranscript("invalid OpenCode history page")
    seen: set[str] = set()
    owned: list[dict] = []
    for index, item in enumerate(messages):
        if not isinstance(item, dict):
            raise InvalidTranscript(f"invalid OpenCode message at index {index}")
        identity = item.get("id")
        kind = item.get("type")
        if not isinstance(identity, str) or not isinstance(kind, str) or identity in seen:
            raise InvalidTranscript(
                f"invalid or repeated OpenCode message identity: {_msg_diag(item)} nearby={_nearby_diag(messages, index)}")
        seen.add(identity)
        if identity == item_id:
            if compaction:
                if kind != "compaction" or item.get("reason") != "manual":
                    raise InvalidTranscript(f"OpenCode compaction identity mismatch: {_msg_diag(item)}")
            else:
                metadata = item.get("metadata")
                if kind != "user" or not isinstance(metadata, dict) or metadata.get(OWNER_KEY) != turn_uuid:
                    raise InvalidTranscript(f"OpenCode input identity mismatch: {_msg_diag(item)}")
            # Input must directly follow the committed pre-admission head.
            # Otherwise a competing input may have been delivered before ours
            # in the same execution and be hidden by the input-to-idle suffix.
            older = messages[index + 1:index + 2]
            if predecessor:
                if not older or not isinstance(older[0], dict) or older[0].get("id") != predecessor:
                    actual = _msg_diag(older[0]) if older else "none"
                    raise InvalidTranscript(
                        f"OpenCode input does not follow its admission checkpoint: expected={predecessor!r} actual={actual}")
            elif older or page["cursor"].get("next"):
                actual = _msg_diag(older[0]) if older else "none"
                raise InvalidTranscript(
                    f"OpenCode input does not follow an empty admission checkpoint: actual={actual} has_next={bool(page['cursor'].get('next'))}")
            break
        owned.append(item)
    else:
        return NativeOutcome(state="absent")

    # An idle marker closes the carrier's execution. Another marker or an
    # external write past it indicates that the exclusive-writer invariant was
    # violated before canonical completion, so refuse attribution.
    terminal = owned[0] if owned and owned[0]["type"] == "idle" else None
    steps = owned[1:] if terminal else owned
    assistants: list[dict] = []
    for offset, step in enumerate(reversed(steps)):
        kind = step["type"]
        ingress = _foreign_ingress(kind, step, compaction=compaction)
        if ingress is not None:
            # Recompute original index for nearby context.
            original_index = (len(steps) - 1 - offset) + (1 if terminal else 0)
            raise InvalidTranscript(
                f"unexpected native message inside the owned execution: {ingress}; {_msg_diag(step)} nearby={_nearby_diag(messages, original_index)}")
        if kind == "assistant":
            assistants.append(step)
        # Benign compaction reasons and unknown additive kinds are ignored.
    if terminal is None:
        return NativeOutcome(state="running")
    outcome = terminal.get("outcome")
    if outcome not in ("succeeded", "failed", "interrupted"):
        raise InvalidTranscript(f"invalid OpenCode idle outcome: {_msg_diag(terminal)}")
    if compaction:
        status = item.get("status")
        if status not in ("completed", "failed"):
            raise InvalidTranscript(f"OpenCode compaction settled without a terminal summary: {_msg_diag(item)}")
    if outcome == "succeeded" and not compaction and (
        not assistants or assistants[-1].get("finish") in (None, "tool-calls")
    ):
        last = _msg_diag(assistants[-1]) if assistants else "none"
        raise InvalidTranscript(
            f"OpenCode success has no terminal assistant step: terminal={_msg_diag(terminal)} last_assistant={last}")
    return NativeOutcome(state="completed", terminal=terminal, assistants=tuple(assistants),
                         compaction=item if compaction else None)
