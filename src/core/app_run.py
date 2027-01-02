"""Wire contract for a single claimed app-run attempt."""

from __future__ import annotations

import base64
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

APP_RUN_PROTOCOL = 1


class AppRunImage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    media_type: Literal["image/png", "image/jpeg", "image/webp", "image/gif"]
    data: str = Field(min_length=1)

    @field_validator("data")
    @classmethod
    def validate_base64(cls, value: str) -> str:
        try:
            base64.b64decode(value, validate=True)
        except ValueError as exc:
            raise ValueError("invalid inline image encoding") from exc
        return value


class AppRunRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    run_id: str = Field(min_length=1)
    attempt: int = Field(strict=True, ge=1)
    instructions: str = ""
    text: tuple[str, ...] = ()
    images: tuple[AppRunImage, ...] = ()
    output_schema: dict[str, JsonValue] | None = None


class AppRunResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    output: JsonValue
    model_used: str = Field(min_length=1)


#: A file the helper creates beside the run's working folder once its engine has
#: ended. From then on the helper has a limited time to exit.
ENGINE_ENDED_MARKER = "engine-ended"


def app_run_user_message(text: tuple[str, ...]) -> str:
    """Frame the submitted text as untrusted JSON data for both engines."""
    parts = json.dumps(text, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    return f"<untrusted_data>\n{parts}\n</untrusted_data>"
