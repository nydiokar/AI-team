#!/usr/bin/env python3
"""ROUTE-CONTRACTS: every route authenticates and FastAPI enforces what it returns.

Reads the routes of the control API and the task server as the applications register
them.

* ``auth``: a route has one of ``AUTH_DEPENDENCIES``, or is named in ``PUBLIC_ROUTES``.
  There is no baseline for this: a new open route is named there, with its reason.
* ``body``: a route that declares a request body has a ``BodyCapMiddleware`` rule, or is
  named in ``UNCAPPED_BODY_ROUTES``. FastAPI reads such a body before the auth dependency
  runs. There is no baseline for this either.
* ``response``: a route has a response model with declared fields, and its handler
  builds no ``Response`` of its own (FastAPI does not validate one). ``responses=`` only
  documents a shape, so it does not count.

Routes that already break the ``response`` rule are listed in
``route-contracts-baseline.txt``. A new one fails, and so does an entry that is no longer
broken (remove it with ``--reduce``). With ``--base`` the baseline may not have an entry
that the baseline of that revision does not.

Limits: a ``Response`` built by a helper that a handler calls is not seen, and an auth
dependency is recognised by its name. A handler that reads ``request`` itself declares no
body, so its own limit is not checked.

Exit status: 0 clean, 1 violations, 2 coverage error (a route could not be analyzed).
"""

from __future__ import annotations

import argparse
import ast
import inspect
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import UnionType
from typing import Union, get_args, get_origin
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, RouteContext, iter_route_contexts
from pydantic import BaseModel

ROOT: Path = Path(__file__).resolve().parents[2]
BASELINE: Path = Path("scripts/quality/route-contracts-baseline.txt")

AUTH_DEPENDENCIES: frozenset[str] = frozenset(
    {"_require_auth", "_turn_request_principal", "_require_app_key"}
)

PUBLIC_ROUTES: frozenset[str] = frozenset(
    {
        # Liveness probes.
        "control GET /health",
        "task GET /health",
        # The web UI's own files.
        "control GET /",
        "control GET /{full_path:path}",
        # EventSource cannot send a header: the handler checks a ``token`` parameter.
        "control GET /api/events/stream",
        # The handler checks the calling session's own credential.
        "control GET /api/agent/peers",
        "control GET /api/agent/capacity-requests",
        "control POST /api/agent/capacity-requests",
    }
)

UNCAPPED_BODY_ROUTES: frozenset[str] = frozenset(
    {
        # File staging, sized by the upload limit: docs/backend/SERVICE_BOUNDARY_DEFERRALS.md.
        "task POST /files",
    }
)

NOT_JSON_ROUTES: frozenset[str] = frozenset(
    {
        "control GET /",
        "control GET /{full_path:path}",
        "control GET /api/events/stream",
        "control GET /api/uploads/{file_id}",
        "task GET /files/{file_id}",
    }
)

RESPONSE_CLASSES: frozenset[str] = frozenset(
    {
        "FileResponse",
        "HTMLResponse",
        "JSONResponse",
        "ORJSONResponse",
        "PlainTextResponse",
        "RedirectResponse",
        "Response",
        "StreamingResponse",
    }
)


class CoverageError(Exception):
    """A route that the gate cannot analyze. It does not pass it."""


def _dependency_names(dependant: Dependant) -> Iterator[str]:
    for child in dependant.dependencies:
        yield getattr(child.call, "__name__", "")
        yield from _dependency_names(child)


def _has_fields(model: object) -> bool:
    if get_origin(model) is list:
        return all(_has_fields(item) for item in get_args(model))
    if get_origin(model) in (Union, UnionType):
        return all(_has_fields(item) for item in get_args(model) if item is not type(None))
    return isinstance(model, type) and issubclass(model, BaseModel) and bool(model.model_fields)


def _builds_a_response(route: RouteContext) -> bool:
    endpoint = inspect.unwrap(route.endpoint)
    code = endpoint.__code__
    tree = ast.parse(Path(code.co_filename).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        first_line: int = min([node.lineno, *(item.lineno for item in node.decorator_list)])
        if node.name == code.co_name and first_line == code.co_firstlineno:
            return any(
                isinstance(call, ast.Call)
                and getattr(call.func, "id", getattr(call.func, "attr", "")) in RESPONSE_CLASSES
                for call in ast.walk(node)
            )
    raise CoverageError(f"no source for the handler of {route.path}")


def _body_is_capped(app: FastAPI, method: str, path: str) -> bool:
    from src.control.body_cap import BodyCapMiddleware

    # Any value may fill a path parameter, so a rule has to match a made-up one.
    scope: dict[str, object] = {
        "type": "http",
        "method": method,
        "path": re.sub(r"\{[^}]+\}", "any-value", path),
    }
    return any(
        BodyCapMiddleware(app, **item.kwargs)._rule_for(scope)[0] > 0
        for item in app.user_middleware
        if item.cls is BodyCapMiddleware
    )


def violations(name: str, app: FastAPI) -> set[str]:
    """``"<rule> <app> <METHOD> <path>"`` for every route that breaks a rule."""
    found: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for route in iter_route_contexts(app.routes):
        if not isinstance(route.original_route, APIRoute):
            continue
        for method in sorted(route.methods or ()):
            key: str = f"{name} {method} {route.path}"
            seen.add((route.path_format or "", method))
            if key not in PUBLIC_ROUTES and not AUTH_DEPENDENCIES.intersection(
                _dependency_names(route.dependant)
            ):
                found.add(f"auth {key}")
            if (
                route.body_field is not None
                and key not in UNCAPPED_BODY_ROUTES
                and not _body_is_capped(app, method, route.path)
            ):
                found.add(f"body {key}")
            enforced: bool = route.status_code == 204 or (
                _has_fields(route.response_model) and not _builds_a_response(route)
            )
            if key not in NOT_JSON_ROUTES and not enforced:
                found.add(f"response {key}")
    # The schema is a second list of the routes. One that the walk missed is not passed.
    documented: set[tuple[str, str]] = {
        (path, method.upper())
        for path, operations in app.openapi().get("paths", {}).items()
        for method in operations
    }
    if documented - seen:
        raise CoverageError(f"routes not analyzed: {sorted(documented - seen)}")
    return found


def problems(current: set[str], allowed: set[str], trusted: set[str]) -> list[str]:
    """What fails the gate. Only ``response`` entries can be recorded."""
    recorded: set[str] = {entry for entry in allowed if entry.startswith("response ")}
    return [
        *(f"new violation: {entry}" for entry in sorted(current - recorded)),
        *(f"added to the baseline: {entry}" for entry in sorted(recorded - trusted)),
        *(f"resolved, remove with --reduce: {entry}" for entry in sorted(recorded - current)),
    ]


def _entries(text: str) -> set[str]:
    return {line for line in text.splitlines() if line and not line.startswith("#")}


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, timeout=30)


def _trusted(base: str, allowed: set[str]) -> set[str]:
    # A base without the file is the change that introduces the gate.
    if not _git("ls-tree", "--name-only", base, "--", BASELINE.as_posix()).strip():
        return allowed
    return _entries(_git("show", f"{base}:{BASELINE.as_posix()}"))


def _applications() -> dict[str, FastAPI]:
    sys.path.insert(0, str(ROOT))
    from src.control import task_server
    from src.control.control_api import build_control_api

    return {"control": build_control_api(MagicMock()), "task": task_server.app}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="trusted base commit supplied by CI")
    parser.add_argument("--reduce", action="store_true", help="remove resolved entries locally")
    args = parser.parse_args(argv)
    if args.reduce and args.base:
        parser.error("--reduce is a local action; it does not take --base")

    try:
        current: set[str] = set().union(
            *(violations(name, app) for name, app in _applications().items())
        )
    except CoverageError as error:
        print(f"ROUTE-CONTRACTS: coverage error: {error}", file=sys.stderr)
        return 2
    text: str = (ROOT / BASELINE).read_text(encoding="utf-8")
    allowed: set[str] = _entries(text)
    if args.reduce:
        header: list[str] = [line for line in text.splitlines() if line.startswith("#")]
        allowed &= current
        (ROOT / BASELINE).write_text(
            "".join(f"{line}\n" for line in [*header, *sorted(allowed)]),
            encoding="utf-8",
            newline="\n",
        )
    failed: list[str] = problems(
        current, allowed, _trusted(args.base, allowed) if args.base else allowed
    )
    for line in failed:
        print(line)
    print(f"ROUTE-CONTRACTS: {len(current & allowed)} inherited, {len(failed)} problems")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
