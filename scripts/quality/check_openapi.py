#!/usr/bin/env python3
"""Fail when ``docs/api/openapi.json`` is not what the application serves.

Builds the schema in memory and compares it with the committed file. Writes nothing and
reads no clock (``ERRORS.md`` carries a date, so it is not compared).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.api_docs.generate_api_docs import (  # noqa: E402
    OPENAPI_PATH,
    build_openapi,
    render_openapi,
)

COMMAND = "uv run --locked python scripts/api_docs/generate_api_docs.py"


def main() -> int:
    if OPENAPI_PATH.read_text(encoding="utf-8") == render_openapi(build_openapi()):
        return 0
    print(
        "docs/api/openapi.json does not match the routes and models of this revision.\n"
        f"Run `{COMMAND}` and commit docs/api/.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
