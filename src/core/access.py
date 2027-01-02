"""Access levels: what a session may touch (#475).

A session without a level is an ordinary session with full access. A level is
fixed when the session is created. The hazard is a level that gets lost or is
not understood, so every reader goes through :func:`parse_access`: only a truly
absent level (``None``) means "ordinary", and anything else it cannot read
raises. Callers must refuse on that, never fall back.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath

from pydantic import BaseModel, ConfigDict


class AccessLevel(StrEnum):
    NONE = "none"  # only answer
    WEB = "web"  # search the web
    READ = "read"  # read files in one folder


class AccessError(ValueError):
    """The level or its folder cannot be read. Never treat it as "no level"."""


# Stored in place of a level once the engine broke it. It is no level, so every
# reader refuses the session and it has to be replaced.
VIOLATED_ACCESS: str = "violated"
# Error text of a turn that a broken level ended. The controller retires the
# session that reports it; other ``policy_not_enforced`` causes do not.
REVOKED_PREFIX: str = "policy_not_enforced: session revoked"


class AccessPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    level: AccessLevel
    read_root: str | None = None


def parse_access(level: object, read_root: object = None) -> AccessPolicy | None:
    """The policy for a stored or received level; ``None`` for an ordinary session."""
    if level is None:
        if read_root is not None:
            raise AccessError("a read folder without an access level")
        return None
    if not isinstance(level, str) or level not in tuple(AccessLevel):
        raise AccessError(f"unknown access level: {str(level)[:40]!r}")
    if level != AccessLevel.READ:
        if read_root is not None:
            raise AccessError(f"access level {level!r} takes no folder")
        return AccessPolicy(level=AccessLevel(level))
    return AccessPolicy(level=AccessLevel.READ, read_root=_folder(read_root))


def _folder(value: object) -> str:
    """An absolute, already-normalised folder path of either platform. Whether it
    exists and is free of symlinks is checked where the engine runs."""
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        raise AccessError("access level 'read' needs a folder")
    for flavour in (PurePosixPath, PureWindowsPath):
        path = flavour(value)
        if path.is_absolute():
            if ".." in path.parts or len(path.parts) < 2:
                raise AccessError("the read folder must be resolved and below the root")
            if flavour is PurePosixPath and str(path) != value:
                raise AccessError("the read folder must be a normalised path")
            return value
    raise AccessError("the read folder must be an absolute path")
