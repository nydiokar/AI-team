"""Bounded runtime status exchanged through carrier heartbeats."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.core.activity import ActivityTool

NATIVE_STATUS_MAX_SESSIONS = 128
NATIVE_STATUS_MAX_AGE_SECONDS = 75

NativeSessionState = Literal["working", "needs_input", "idle", "unknown"]
NativeJobLabel = Literal["Shell", "Agent", "Monitor", "Background job"]


class NativeSessionStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    state: NativeSessionState = "unknown"
    tool: ActivityTool | None = None
    background_jobs: int = Field(default=0, ge=0)
    background_labels: tuple[NativeJobLabel, ...] = Field(default=(), max_length=4, strict=False)


class NativeSessionReport(NativeSessionStatus):
    activity_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


NativeSessionReports = Annotated[
    dict[Annotated[str, Field(min_length=1, max_length=128)], NativeSessionReport],
    Field(max_length=NATIVE_STATUS_MAX_SESSIONS),
]


class NativeSessionView(NativeSessionStatus):
    observed_at: str | None = None

    @property
    def label(self) -> str:
        labels = {
            "working": f"Using {self.tool}" if self.tool else "Working",
            "idle": "Idle",
            "needs_input": "Needs input",
            "unknown": "Activity unknown",
        }
        if not self.background_jobs:
            return labels[self.state]
        unit = "job" if self.background_jobs == 1 else "jobs"
        jobs = f"{self.background_jobs} background {unit}"
        return jobs if self.state == "idle" else f"{labels[self.state]} · {jobs}"
