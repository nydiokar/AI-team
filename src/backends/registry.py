from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping

from src.core.interfaces import CodingBackend

from .claude_code import ClaudeCodeBackend
from .codex_native import CodexBackend
from .codex_native import runtime_available as codex_runtime_available
from .opencode import OpenCodeServerBackend

DEFAULT_BACKEND = "claude"

# The ONE place the backend set is declared. name -> zero-arg factory.
# [A102 S1-OpenCode, R3] The OpenCode CLI backend (``opencode``) was retired by
# the operator on 2026-10-02 and its class deleted; nodes no longer advertise
# it. OpenCode sessions use ``opencode-server``.
_FACTORIES: dict[str, Callable[[], CodingBackend]] = {
    "claude": ClaudeCodeBackend,
    "codex": CodexBackend,
    "opencode-server": OpenCodeServerBackend,
}


# [A82 Stage 8a / A102 S1-OpenCode R3] Retired backend names: no new session,
# turn or compaction is admitted for them. The OpenCode CLI backend class was
# deleted (R3), so it is no longer in ``_FACTORIES``; keeping the name here lets
# the gateway refuse it with an operator-facing reason instead of a bare
# "unknown backend". Registry-level policy, never carrier/server logic.
RETIRED_BACKENDS: dict[str, str] = {
    "opencode": "the OpenCode CLI backend is retired; use opencode-server",
}


# Backends that can carry the Manager's Case tools with a per-session identity.
# OpenCode sessions share one server and its MCP configuration, so they cannot.
_MANAGER_BACKENDS: frozenset[str] = frozenset({"claude", "codex"})


def supports_manager_role(name: str) -> bool:
    return (name or "").strip().lower() in _MANAGER_BACKENDS


def is_retired_backend(name: str) -> bool:
    return (name or "").strip().lower() in RETIRED_BACKENDS


def retired_backend_reason(name: str) -> str:
    """Operator-facing reason for a retired backend ("" when not retired)."""
    return RETIRED_BACKENDS.get((name or "").strip().lower(), "")


def active_backend_names() -> tuple[str, ...]:
    """Backends a NEW session may use (registered and not retired)."""
    return tuple(n for n in _FACTORIES if n not in RETIRED_BACKENDS)


def build_backends() -> dict[str, CodingBackend]:
    """Instantiate {name: CodingBackend} — replaces the duplicated dict literals."""
    return {name: factory() for name, factory in _FACTORIES.items()}


def valid_backend_names() -> tuple[str, ...]:
    return tuple(_FACTORIES.keys())


def is_valid_backend(name: str) -> bool:
    return (name or "").strip().lower() in _FACTORIES


def available_session_backends(
    names: Iterable[str],
    backends: Mapping[str, CodingBackend],
) -> tuple[str, ...]:
    """Installed adapters whose runtime can honor the common turn contract.

    Codex additionally needs the offline app-server protocol check. Other
    adapters validate their runtime at construction or native session boot.
    """
    return tuple(
        name
        for name in names
        if name in _FACTORIES
        and backends.get(name) is not None
        and (name != "codex" or _codex_runtime_ready())
    )


def _codex_runtime_ready() -> bool:
    try:
        return codex_runtime_available()
    except Exception:
        logging.getLogger(__name__).warning(
            "event=backend_runtime_probe_failed backend=codex",
            exc_info=True,
        )
        return False
