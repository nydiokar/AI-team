"""
Model catalog — the single source of truth for which models each backend offers.

A "model" here is just a name passed on a CLI flag:
  - Claude:          --model <name>   (aliases auto-track the latest version)
  - Codex:           -m <name>
  - OpenCode (both): --model provider/model   (server: body.model={providerID,modelID})

The catalog drives the Telegram picker buttons, the per-backend default, and
validation. Claude names live here; Codex and OpenCode names are discovered
from the installed worker CLIs, so a stale gateway list cannot hide or invent
models. Backends, validation and pickers all read from this module.

Validation policy (see MODEL_PICKER_PLAN.md R5/R6):
  - claude: STRICT. Its model aliases are global and stable.
  - codex: ADVISORY. The target worker's installed Codex CLI advertises the
    machine/account model catalog, which can change independently of this gateway.
  - opencode / opencode-server: ADVISORY. Available models are enumerated from
    the worker's installed CLI, which can differ per node. Unknown names are
    passed through with a warning, never silently rewritten — this is what
    makes free-text `/model <name>` usable.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelOption:
    """One selectable model. `name` is both the button label value and the
    exact string passed to the backend's model flag."""

    name: str
    is_default: bool = False
    supported_efforts: tuple[str, ...] | None = None


# Backends whose model set is global/stable → strict validation.
# Codex is intentionally advisory: its local app-server publishes the current
# account/machine catalog, which can change independently of this gateway.
_STRICT_BACKENDS = {"claude"}
# Backends whose model set is environment-specific → advisory validation.
_ADVISORY_BACKENDS = {"codex", "opencode", "opencode-server"}

_EFFORTS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("low", "medium", "high", "xhigh", "max", "ultra"),
}


def effort_options(backend: str) -> list[str]:
    """Return supported selectable thinking-effort values for a backend."""
    return list(_EFFORTS.get(backend, ()))


def validate_effort(backend: str, effort: str | None) -> str | None:
    """Validate a session effort; None means use the backend default."""
    if not effort:
        return None
    value = effort.strip().lower()
    return value if value in _EFFORTS.get(backend, ()) else None


# OpenCode CLI and server share one seed only for offline fallbacks; the live
# catalog is discovered from the installed CLI (see _opencode_options).
_OPENCODE_MODELS: list[ModelOption] = [
    ModelOption("opencode/big-pickle", is_default=True),
    ModelOption("opencode/deepseek-v4-flash-free"),
    ModelOption("opencode/mimo-v2.5-free"),
    ModelOption("opencode/nemotron-3-ultra-free"),
    ModelOption("opencode/north-mini-code-free"),
]

BACKEND_MODELS: dict[str, list[ModelOption]] = {
    "claude": [
        ModelOption("sonnet", is_default=True),
        ModelOption("opus"),
        ModelOption("haiku"),
        ModelOption("fable"),
    ],
    # Codex is node-owned and discovered from that node's CLI. There is no
    # gateway fallback catalog: an empty list means discovery is unavailable.
    "codex": [],
    "opencode": _OPENCODE_MODELS,
    "opencode-server": _OPENCODE_MODELS,
}


def options(backend: str) -> list[ModelOption]:
    """Return the catalog options for a backend (empty list if unknown)."""
    return BACKEND_MODELS.get(backend, [])


def _read_codex_model_list() -> list[ModelOption]:
    """Read the model catalog advertised by the installed Codex CLI.

    Codex's app-server is local and uses newline-delimited JSON. Discovery is
    best-effort: a missing CLI, an old CLI, or an unavailable auth service must
    not make the gateway's model picker unusable.
    """
    # A model picker must not create a second app-server runtime. The owning
    # worker's already-running app-server is the authority for Codex's catalog
    # (see src/worker/agent.py:_discover_node_models, which calls
    # CodexBackend.list_models() on that live client and reports the result
    # through the node heartbeat). This gateway-side probe would have to spawn
    # a second, throwaway app-server process to answer the same question, so
    # it never does — Codex names are advisory and pass through unchanged.
    return []


# OpenCode's catalog is per worker/CLI install. Bound the standalone V2 catalog
# process and its output. A failed discovery must never invent model names.
_OPENCODE_MODEL_BYTES = 64 * 1024
_OPENCODE_MODEL_LIMIT = 200
_OPENCODE_MODEL_TIMEOUT_SEC = 12.0
_OPENCODE_MODEL_TTL_SEC = 300.0
_OPENCODE_MODEL_LINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def _read_opencode_model_list() -> list[ModelOption]:
    """Read the current catalog advertised by the installed OpenCode CLI.

    Output goes to a temporary file rather than an in-memory pipe so a broken
    CLI cannot exhaust worker memory; only a bounded prefix is parsed. The
    configured default is preserved when the CLI still advertises it.
    """
    exe = shutil.which("opencode") or "opencode"
    try:
        with tempfile.TemporaryFile() as out:
            proc = subprocess.Popen(
                [exe, "models", "--standalone"],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
            )
            try:
                proc.wait(timeout=_OPENCODE_MODEL_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                logger.warning("event=opencode_model_discovery_timeout")
                return []
            if proc.returncode != 0:
                logger.warning("event=opencode_model_discovery_failed exit=%s", proc.returncode)
                return []
            out.seek(0)
            raw: bytes = out.read(_OPENCODE_MODEL_BYTES + 1)
    except OSError as exc:
        logger.warning("event=opencode_model_discovery_unavailable error=%s", exc)
        return []
    if len(raw) > _OPENCODE_MODEL_BYTES:
        logger.warning("event=opencode_model_discovery_truncated bytes=%d", _OPENCODE_MODEL_BYTES)
    configured = _config_default("opencode-server") or ""
    names: list[str] = []
    for line in raw[:_OPENCODE_MODEL_BYTES].decode("utf-8", "replace").splitlines():
        name = line.strip()
        if not _OPENCODE_MODEL_LINE.fullmatch(name) or name in names:
            continue
        names.append(name)
        if len(names) >= _OPENCODE_MODEL_LIMIT:
            break
    return [ModelOption(name, is_default=(name == configured)) for name in names]


_OPENCODE_MODEL_CACHE: tuple[float, list[ModelOption]] = (0.0, [])
_OPENCODE_MODEL_CACHE_LOCK = threading.Lock()


def _opencode_options() -> list[ModelOption]:
    """Cached, best-effort OpenCode catalog; no stale static fallback."""
    global _OPENCODE_MODEL_CACHE
    now: float = time.monotonic()
    last: float = _OPENCODE_MODEL_CACHE[0]
    if last == 0.0 or now - last >= _OPENCODE_MODEL_TTL_SEC:
        with _OPENCODE_MODEL_CACHE_LOCK:
            now = time.monotonic()
            last = _OPENCODE_MODEL_CACHE[0]
            if last == 0.0 or now - last >= _OPENCODE_MODEL_TTL_SEC:
                discovered = _read_opencode_model_list()
                if discovered:
                    _OPENCODE_MODEL_CACHE = (now, discovered)
                elif _OPENCODE_MODEL_CACHE[1]:
                    logger.warning(
                        "event=opencode_model_discovery_empty keeping_last_good_catalog=true"
                    )
                    _OPENCODE_MODEL_CACHE = (now, _OPENCODE_MODEL_CACHE[1])
                else:
                    _OPENCODE_MODEL_CACHE = (now, [])
    return _OPENCODE_MODEL_CACHE[1]


_CODEX_MODEL_CACHE: tuple[float, list[ModelOption]] = (0.0, [])
_CODEX_MODEL_CACHE_LOCK = threading.Lock()


def _merge_codex_options(discovered: list[ModelOption]) -> list[ModelOption]:
    return list(discovered)


def available_options(backend: str) -> list[ModelOption]:
    """Return picker options, discovering environment-owned CLI catalogs.

    Codex and OpenCode names come from the CLIs installed on the executing
    worker, not from a gateway-maintained list. There is deliberately no stale
    static fallback: an empty catalog means discovery was unavailable.
    """
    if backend in ("opencode", "opencode-server"):
        return _opencode_options()
    if backend != "codex":
        return options(backend)
    global _CODEX_MODEL_CACHE
    now: float = time.monotonic()
    # ts == 0.0 is the "never fetched" sentinel → always refresh, independent of
    # the monotonic clock's magnitude. On a freshly-booted host time.monotonic()
    # can be below the 300s TTL, so `now - 0.0 >= 300` would stay False and pin
    # the empty seed cache (an empty Codex picker on Linux).
    last: float = _CODEX_MODEL_CACHE[0]
    if last == 0.0 or now - last >= 300:
        with _CODEX_MODEL_CACHE_LOCK:
            now = time.monotonic()
            last = _CODEX_MODEL_CACHE[0]
            if last == 0.0 or now - last >= 300:
                discovered = _read_codex_model_list()
                previous: list[ModelOption] = list(_CODEX_MODEL_CACHE[1])
                if discovered:
                    merged = _merge_codex_options(discovered)
                elif previous:
                    merged = previous
                    logger.warning(
                        "event=codex_model_discovery_empty keeping_last_good_catalog=true"
                    )
                else:
                    merged = []
                _CODEX_MODEL_CACHE = (now, merged)
    return _CODEX_MODEL_CACHE[1]


def default_model(backend: str) -> str | None:
    """Return the catalog default model name for a backend, or None."""
    catalog = (
        available_options(backend)
        if backend in ("codex", "opencode", "opencode-server")
        else options(backend)
    )
    for opt in catalog:
        if opt.is_default:
            return opt.name
    opts = catalog
    return opts[0].name if opts else None


def effort_options_for_model(backend: str, model: str | None) -> list[str]:
    """Return model-advertised efforts, falling back to backend capabilities."""
    if backend == "codex" and model:
        for option in available_options(backend):
            if option.name == model and option.supported_efforts:
                return list(option.supported_efforts)
    return effort_options(backend)


def is_known(backend: str, name: str) -> bool:
    """True if ``name`` is an exact entry in the backend's current catalog.

    Codex is node-owned: its catalog is discovered from the local app-server,
    so the static ``BACKEND_MODELS`` entry is intentionally empty. Validation
    must use the same discovered catalog that feeds the node advertisement.
    """
    catalog: list[ModelOption] = available_options(backend)
    return any(opt.name == name for opt in catalog)


def is_advisory(backend: str) -> bool:
    """True if the backend uses advisory (pass-through) validation."""
    return backend in _ADVISORY_BACKENDS


@lru_cache(maxsize=256)
def _warn_passthrough_once(backend: str, name: str) -> None:
    """Session lists resolve a model per row, so warn once per model per process."""
    logger.warning(
        "event=model_unknown_passthrough backend=%s model=%r — not in catalog, using as-is",
        backend,
        name,
    )


def validate(backend: str, name: str | None) -> str | None:
    """Validate a stored/typed model name for a backend.

    Returns the name to actually use:
      - None in  → None out (means "use the backend default" downstream).
      - strict backend + unknown name → None (caller falls back to default), warns.
      - advisory backend + unknown name → the name unchanged (pass-through), warns.
      - known name → the name unchanged.
    """
    if not name:
        return None
    name = name.strip()
    if not name:
        return None
    if is_known(backend, name):
        return name
    if backend in _STRICT_BACKENDS:
        logger.warning(
            "event=model_unknown_rejected backend=%s model=%r — falling back to default",
            backend,
            name,
        )
        return None
    # Advisory backend (opencode*): trust the caller; the worker's provider set
    # is unknown to the gateway. Pass through with a warning.
    _warn_passthrough_once(backend, name)
    return name


def unknown_model_detail(backend: str, name: str | None) -> str | None:
    """Why ``name`` must be refused for ``backend``, with the accepted names.

    None when it is acceptable: no name, a catalog name, or an advisory backend
    whose names pass through.
    """
    requested: str = (name or "").strip()
    if backend not in _STRICT_BACKENDS or not requested or is_known(backend, requested):
        return None
    accepted: str = ", ".join(opt.name for opt in options(backend))
    return f"unknown {backend} model {requested[:100]!r}; accepted: {accepted}"


def replacement_model(backend: str, stored: str | None) -> str | None:
    """The model that runs instead of a stored name the catalog refuses, else None."""
    if unknown_model_detail(backend, stored) is None:
        return None
    return resolved_default_model(backend)


def _config_default(backend: str) -> str | None:
    """Read the gateway-wide default model for a backend from config, if set."""
    try:
        from config import config as _cfg

        if backend == "claude":
            return getattr(_cfg.claude, "default_model", None)
        if backend == "codex":
            return getattr(_cfg.codex, "default_model", None)
        if backend in ("opencode", "opencode-server"):
            return getattr(_cfg.opencode, "default_model", None)
    except (ImportError, AttributeError) as exc:
        # Config is optional here (worker/standalone contexts); a missing
        # module or field simply means "no configured default". Never log raw
        # values from the config object.
        logger.debug(
            "event=config_default_unavailable backend=%s err_type=%s",
            backend,
            type(exc).__name__,
        )
    return None


def resolved_default_model(backend: str) -> str | None:
    """The model a model-LESS session actually resolves to for this backend.

    Precedence: config default → catalog default. This is exactly the default
    half of `resolve_model()` (i.e. what runs when `session.model is None`), so
    a read surface can render the *honest* default the driver will really use
    instead of a static catalog guess. The config value is passed through
    `validate()` so a stale/garbage default can't be shown/used.
    """
    cfg_default = validate(backend, _config_default(backend))
    if cfg_default:
        return cfg_default
    return default_model(backend)


def resolve_model(session: Any) -> str | None:
    """Resolve the model a backend should actually use for this session.

    Precedence: session.model → config default → catalog default.
    Returns None only if no default is configured anywhere (caller should then
    omit the model flag and let the CLI pick its own default).

    The session.model and config values are passed through `validate()` so a
    stale/garbage stored model can't reach the CLI (strict backends fall back;
    advisory backends pass through). See MODEL_PICKER_PLAN.md R6/R10.
    """
    backend = getattr(session, "backend", "") or ""
    picked = validate(backend, getattr(session, "model", None))
    if picked:
        return picked
    return resolved_default_model(backend)
