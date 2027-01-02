"""An agent session's own credential, as its tools and shell find it.

The worker receives a credential at the managed claim and gets a new one whenever it
restarts, while an agent's environment is fixed when its process starts. So the
environment names a FILE and the worker keeps that file current. The value never appears
in an environment, an argument list or a configuration file.

Every process of this OS user can read the file. It tells agents apart; it does not
contain one that sets out to pose as another. Standard library only: MCP servers import it.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path

CREDENTIAL_FILE_ENV = "AI_TEAM_AGENT_CREDENTIAL_FILE"
# Set by the worker for itself. Backends derive each session's file from it.
CREDENTIAL_DIR_ENV = "AI_TEAM_AGENT_CREDENTIAL_DIR"
AGENT_SCHEME = "AITeamSender"
# Sent next to the shared worker token, to a server that authenticates carriers.
AGENT_HEADER = "X-AI-Team-Agent"
OWNER_ENV_NAME = "DASHBOARD_TOKEN"
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_MAX_CHARS = 256


def session_file(session_id: str, env: Mapping[str, str] | None = None) -> Path | None:
    """Where the session's credential is kept, or None outside a worker."""
    root = (os.environ if env is None else env).get(CREDENTIAL_DIR_ENV, "")
    if not root or not session_id:
        return None
    safe = _SAFE_ID.fullmatch(session_id) is not None
    return Path(root) / (
        session_id if safe else "h-" + hashlib.sha256(session_id.encode()).hexdigest()[:32]
    )


def session_env(session_id: str) -> dict[str, str]:
    """What a backend adds to one session's environment."""
    path = session_file(session_id)
    return {CREDENTIAL_FILE_ENV: str(path)} if path is not None else {}


def prepare_dir(path: Path) -> None:
    """An empty private directory. What an earlier worker process left is revoked."""
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    for entry in path.iterdir():
        if entry.is_file():
            entry.unlink(missing_ok=True)


def store(session_id: str, credential: str | None) -> None:
    """Replace the session's credential in one step, or remove it."""
    path = session_file(session_id)
    if path is None:
        return
    if not credential:
        path.unlink(missing_ok=True)
        return
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".new-")  # created 0600
    try:
        with os.fdopen(handle, "w", encoding="ascii") as out:
            out.write(credential)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def read(env: Mapping[str, str] | None = None) -> str | None:
    """This process's own credential as of now, or None if it has none."""
    name = (os.environ if env is None else env).get(CREDENTIAL_FILE_ENV, "")
    if not name:
        return None
    try:
        value = Path(name).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return value if 0 < len(value) <= _MAX_CHARS else None


def authorizations(env: Mapping[str, str] | None = None) -> list[str]:
    """``Authorization`` values to try in order: this agent, then the shared worker
    token. The owner's token is never among them."""
    source = os.environ if env is None else env
    own, shared = read(source), source.get("WORKER_TOKEN", "")
    return [
        *([f"{AGENT_SCHEME} {own}"] if own else []),
        *([f"Bearer {shared}"] if shared else []),
    ]


def drop_owner_token() -> bool:
    """Remove the owner's token from this process, and so from every agent it starts."""
    return os.environ.pop(OWNER_ENV_NAME, None) is not None
