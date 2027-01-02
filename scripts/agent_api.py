#!/usr/bin/env python3
"""Call the control API as yourself.

    python scripts/agent_api.py GET /api/identity/me
    python scripts/agent_api.py GET /api/identity/owner-token
    python scripts/agent_api.py PUT /api/flags/NAME '{"value": true}'

Inside an agent session it uses that session's own credential. Elsewhere it uses the
shared WORKER_TOKEN. It never uses the owner's token. Exit status: 0 for a 2xx answer.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if sys.path[0] != str(ROOT):
    sys.path.insert(0, str(ROOT))

from src.core import agent_credential  # noqa: E402


def call(method: str, path: str, body: str | None, env: dict[str, str]) -> tuple[int, str]:
    from src.control.agent_sender import sender_base_url

    status, text = 0, "no agent credential and no WORKER_TOKEN"
    for authorization in agent_credential.authorizations(env):
        request = urllib.request.Request(
            f"{sender_base_url(env)}{path}",
            data=body.encode() if body is not None else None,
            headers={"Authorization": authorization, "Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return int(response.status), response.read().decode()
        except urllib.error.HTTPError as error:
            status, text = error.code, error.read().decode(errors="replace")
            if status != 401:
                break
    return status, text


def main() -> int:
    if len(sys.argv) not in (3, 4) or not sys.argv[2].startswith("/"):
        print(__doc__, file=sys.stderr)
        return 2
    from dotenv import dotenv_values

    stored = dotenv_values(os.environ.get("AI_TEAM_ENV_FILE") or ROOT / ".env")
    env = {key: value for key, value in stored.items() if value} | dict(os.environ)
    try:
        status, text = call(
            sys.argv[1].upper(), sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else None, env
        )
    except OSError as error:
        print(f"could not reach the gateway: {error}", file=sys.stderr)
        return 1
    print(text)
    if not 200 <= status < 300:
        print(f"HTTP {status}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
