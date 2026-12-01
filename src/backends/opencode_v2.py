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


def native_outcome(
    page: object, item_id: str, turn_uuid: str, *, compaction: bool, predecessor: str,
) -> NativeOutcome:
    """Read the documented input-to-idle interval in a fenced native session.

    The API returns messages in descending native history order. A user input
    or manual compaction admitted by the carrier must be the *only* external
    ingress in its interval. IDs, types and the native idle marker are required.
    Neither timestamps, synthetic text nor the latest assistant prove ownership.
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
            raise InvalidTranscript("invalid OpenCode message")
        identity = item.get("id")
        kind = item.get("type")
        if not isinstance(identity, str) or not isinstance(kind, str) or identity in seen:
            raise InvalidTranscript("invalid or repeated OpenCode message identity")
        seen.add(identity)
        if identity == item_id:
            if compaction:
                if kind != "compaction" or item.get("reason") != "manual":
                    raise InvalidTranscript("OpenCode compaction identity mismatch")
            else:
                metadata = item.get("metadata")
                if kind != "user" or not isinstance(metadata, dict) or metadata.get(OWNER_KEY) != turn_uuid:
                    raise InvalidTranscript("OpenCode input identity mismatch")
            # Input must directly follow the committed pre-admission head.
            # Otherwise a competing input may have been delivered before ours
            # in the same execution and be hidden by the input-to-idle suffix.
            older = messages[index + 1:index + 2]
            if predecessor:
                if not older or not isinstance(older[0], dict) or older[0].get("id") != predecessor:
                    raise InvalidTranscript("OpenCode input does not follow its admission checkpoint")
            elif older or page["cursor"].get("next"):
                raise InvalidTranscript("OpenCode input does not follow an empty admission checkpoint")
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
    for step in reversed(steps):
        kind = step["type"]
        if kind == "assistant" and not compaction:
            assistants.append(step)
        elif kind == "compaction" and step.get("reason") == "auto" and not compaction:
            continue
        else:
            raise InvalidTranscript("unexpected native message inside the owned execution")
    if terminal is None:
        return NativeOutcome(state="running")
    if terminal.get("outcome") not in ("succeeded", "failed", "interrupted"):
        raise InvalidTranscript("invalid OpenCode idle outcome")
    if compaction and item.get("status") not in ("completed", "failed"):
        raise InvalidTranscript("OpenCode compaction settled without a terminal summary")
    if terminal["outcome"] == "succeeded" and not compaction and (
        not assistants or assistants[-1].get("finish") in (None, "tool-calls")
    ):
        raise InvalidTranscript("OpenCode success has no terminal assistant step")
    return NativeOutcome(state="completed", terminal=terminal, assistants=tuple(assistants),
                         compaction=item if compaction else None)
