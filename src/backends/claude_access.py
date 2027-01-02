"""The Claude translation of an access policy (#475).

Three things live here: the ``ClaudeAgentOptions`` of a restricted session, the
path rule of the ``read`` level, and the check of the ``init`` message the CLI
sends at the start of every turn. The options and the hook prevent; the ``init``
check detects, every turn, so a CLI update cannot widen access unnoticed.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath
from typing import Any

from src.core.access import AccessError, AccessLevel, AccessPolicy

logger = logging.getLogger(__name__)

# Built-in tools per level. Nothing else exists for the session.
CLAUDE_TOOLS: dict[AccessLevel, tuple[str, ...]] = {
    AccessLevel.NONE: (),
    AccessLevel.WEB: ("WebSearch",),
    AccessLevel.READ: ("Read", "Grep", "Glob"),
}
# The tool the CLI adds when an output schema is set.
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"
PROVEN_LEVELS: tuple[str, ...] = (AccessLevel.NONE.value, AccessLevel.WEB.value)
LINUX_PROVEN_LEVELS: tuple[str, ...] = (AccessLevel.READ.value,)
UNPROVEN_LEVELS: tuple[str, ...] = (AccessLevel.READ.value,)
# Older CLIs ignore ``verbatim_prompts`` and expand ``@path`` in untrusted text.
MIN_CLI_VERSION: tuple[int, int, int] = (2, 1, 248)

# The CLI inherits the whole environment of the worker, which also loads ``.env``
# into its own. A restricted session keeps only what the CLI needs to start, sign
# in and reach the API; every other inherited name is overridden with "".
_INHERITED: frozenset[str] = frozenset(
    {
        "PATH",
        # home and configuration folders
        "HOME",
        "USER",
        "LOGNAME",
        "CLAUDE_CONFIG_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        # the Claude credential and API address
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        # proxy and certificates
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "CLAUDE_CODE_CERT_STORE",
        "CLAUDE_CODE_CLIENT_CERT",
        "CLAUDE_CODE_CLIENT_KEY",
        "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
        # locale and temporary files (``LC_*`` is matched by prefix)
        "LANG",
        "LANGUAGE",
        "TZ",
        "TMPDIR",
        "TMP",
        "TEMP",
        # Windows
        "ALLUSERSPROFILE",
        "APPDATA",
        "CLAUDE_CODE_GIT_BASH_PATH",
        "COMMONPROGRAMFILES",
        "COMPUTERNAME",
        "COMSPEC",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "USERDOMAIN",
        "USERNAME",
        "USERPROFILE",
        "WINDIR",
        # set by the SDK itself before our overrides
        "CLAUDE_CODE_ENTRYPOINT",
    }
)


def _inherited_env() -> Mapping[str, str]:
    """What the CLI would inherit if it started now."""
    return os.environ


def _is_inherited(name: str) -> bool:
    known: str = name.upper() if sys.platform == "win32" else name
    return known in _INHERITED or known.startswith("LC_")


def restricted_env(proc_env: dict[str, str]) -> dict[str, str]:
    """The CLI environment overrides of a restricted session."""
    path: str = proc_env.get("PATH", "")
    return {
        # "=C:"-style names are Windows internals, not variables.
        **{
            name: ""
            for name in _inherited_env()
            if not _is_inherited(name) and not name.startswith("=")
        },
        **({"PATH": path} if path else {}),
        # The operator's memory and CLAUDE.md files are private data: a ``web``
        # run could put them into a search query.
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    }


# The folder of machine-wide managed settings, per the CLI's documentation.
_MANAGED_SETTINGS_DIRS: dict[str, str] = {
    "darwin": "/Library/Application Support/ClaudeCode",
    "win32": r"C:\Program Files\ClaudeCode",
}


def managed_settings_dir() -> str:
    return _MANAGED_SETTINGS_DIRS.get(sys.platform, "/etc/claude-code")


def read_supported() -> bool:
    """``read`` depends on its hook. Managed settings load despite
    ``setting_sources=[]`` and may switch hooks off, so a host that has them does
    not offer it."""
    return not os.path.lexists(managed_settings_dir())


def offered_levels(*, unproven: bool = False) -> tuple[str, ...]:
    extra: tuple[str, ...] = (
        (LINUX_PROVEN_LEVELS if sys.platform == "linux" else UNPROVEN_LEVELS)
        if unproven or sys.platform == "linux"
        else ()
    )
    if not read_supported():
        extra = tuple(level for level in extra if level != AccessLevel.READ.value)
    return (*PROVEN_LEVELS, *extra)


def restricted_options(policy: AccessPolicy, *, structured_output: bool = False) -> dict[str, Any]:
    """The access-relevant ``ClaudeAgentOptions`` kwargs of a restricted session.

    ``read`` gets no ``allowed_tools`` entry on purpose: an allow rule would open
    every path whenever the hook failed to answer. Without it the CLI's own
    working-folder boundary stays as the second barrier, and the hook approves
    each call inside the folder."""
    tools: list[str] = list(CLAUDE_TOOLS[policy.level])
    options: dict[str, Any] = {
        "tools": tools,
        "allowed_tools": [] if policy.level is AccessLevel.READ else list(tools),
        "permission_mode": "dontAsk",
        "strict_mcp_config": True,
        "setting_sources": [],
        "verbatim_prompts": True,
    }
    if policy.level is AccessLevel.READ:
        from claude_agent_sdk import HookMatcher

        options["hooks"] = {
            "PreToolUse": [
                HookMatcher(hooks=[read_hook(policy, structured_output=structured_output)])
            ]
        }
    return options


# ---------------------------------------------------------------------------
# read: the path rule
# ---------------------------------------------------------------------------

_GLOB_CHARS = re.compile(r"[*?\[{]")
# A brace alternative or pattern that starts at the filesystem root or at home.
_ROOTED_ALTERNATIVE = re.compile(r"(^|[{,])\s*[/~]")
# Braces can spell ".." or a rooted path ("{.,.}./"); extensions need neither.
_BRACED_PATH = re.compile(r"\{[^}]*[./]")


def resolve_read_root(root: str) -> str:
    """The folder as the engine will see it. Raises unless it is a real directory
    that no symlink redirects."""
    if not os.path.isdir(root) or os.path.realpath(root) != root:
        raise AccessError("the read folder is missing or is not a resolved directory")
    return root


def _path_refusal(root: str, value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return "the path is not text"
    # The CLI trims and expands these before opening, so the check would see
    # another path than the tool.
    if value != value.strip() or value.startswith("~") or "\x00" in value:
        return "the path is not a plain path"
    real = Path(os.path.realpath(os.path.join(root, value)))
    if not real.is_relative_to(root):
        return "the path is outside the allowed folder"
    return None


def _pattern_refusal(base: str, root: str, value: object) -> str | None:
    """A file glob (Glob's ``pattern``, Grep's ``glob``)."""
    if not isinstance(value, str):
        return "the pattern is not text"
    if (
        ".." in value
        or "\\" in value
        or "\x00" in value
        or _ROOTED_ALTERNATIVE.search(value)
        or _BRACED_PATH.search(value)
        or PureWindowsPath(value).drive
    ):
        return "the pattern may only name files below the searched folder"
    # The literal part before the first wildcard is used as a directory.
    literal = _GLOB_CHARS.split(value, maxsplit=1)[0]
    if "/" in literal:
        return _path_refusal(root, os.path.join(base, literal.rsplit("/", 1)[0]))
    return None


def read_refusal(
    root: str, tool: str, tool_input: object, *, structured_output: bool = False
) -> str | None:
    """Why a ``read`` session may not make this tool call, or ``None`` to allow it."""
    if structured_output and tool == STRUCTURED_OUTPUT_TOOL:
        return None
    if not isinstance(tool_input, dict):
        return "the tool input is unreadable"
    if tool == "Read":
        return _path_refusal(root, tool_input.get("file_path"))
    if tool not in ("Grep", "Glob"):
        return f"tool {tool[:40]!r} is not available"
    base = tool_input.get("path")
    if base is None:
        base = root
    refused = _path_refusal(root, base)
    if refused:
        return refused
    if tool == "Glob":
        return _pattern_refusal(base, root, tool_input.get("pattern"))
    pattern = tool_input.get("pattern")
    # Grep's pattern is a regular expression, not a path; only a leading dash
    # could turn it into a search-program option such as --follow.
    if not isinstance(pattern, str) or pattern.startswith("-"):
        return "the search expression is not accepted"
    glob = tool_input.get("glob")
    return None if glob is None else _pattern_refusal(base, root, glob)


def read_hook(policy: AccessPolicy, *, structured_output: bool = False) -> Any:
    """The ``PreToolUse`` hook of a ``read`` session. It answers every tool call
    and denies on any error."""
    root: str = policy.read_root or ""

    async def hook(input_data: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        try:
            refused = read_refusal(
                resolve_read_root(root),
                str(input_data.get("tool_name")),
                input_data.get("tool_input"),
                structured_output=structured_output,
            )
        except Exception as exc:  # a hook that fails must deny
            logger.exception("event=access_path_check_failed")
            refused = f"the path could not be checked ({type(exc).__name__})"
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny" if refused else "allow",
                **({"permissionDecisionReason": refused} if refused else {}),
            }
        }

    return hook


# ---------------------------------------------------------------------------
# What the CLI reports
# ---------------------------------------------------------------------------


def _version(text: object) -> tuple[int, int, int] | None:
    found = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", str(text or ""))
    return (int(found[1]), int(found[2]), int(found[3])) if found else None


def cli_version_refusal(version: object) -> str | None:
    parsed = _version(version)
    if parsed is None or parsed < MIN_CLI_VERSION:
        needed = ".".join(map(str, MIN_CLI_VERSION))
        return f"Claude CLI {str(version)[:40]!r} is older than {needed} or unreadable"
    return None


def require_cli(cli_path: str | None) -> None:
    """Refuse a configured CLI that would expand ``@path``, before anything is sent
    to it. The bundled CLI is covered by the SDK pin and the ``init`` check."""
    if not cli_path:
        return
    try:
        out = subprocess.run(  # noqa: S603 — the operator's configured CLI
            [cli_path, "--version"], capture_output=True, text=True, timeout=30, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise AccessError(f"cannot read the Claude CLI version: {type(exc).__name__}") from exc
    refused = cli_version_refusal(out)
    if refused:
        raise AccessError(refused)


def init_violation(
    data: object, policy: AccessPolicy, *, structured_output: bool = False
) -> str | None:
    """Why an ``init`` message does not show the policy in force, or ``None``."""
    if not isinstance(data, dict):
        return "unreadable init message"
    expected: set[str] = set(CLAUDE_TOOLS[policy.level])
    if structured_output:
        expected.add(STRUCTURED_OUTPUT_TOOL)
    tools = data.get("tools")
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        return "init lists no tools"
    if set(tools) != expected:
        extra = sorted(set(tools) - expected)[:10]
        missing = sorted(expected - set(tools))
        return f"init tools differ from the level: extra={extra} missing={missing}"
    if data.get("mcp_servers") != []:
        return "init reports an MCP server"
    plugins = data.get("plugins")
    # The CLI always lists its own; anything else can bring hooks and tools.
    if not isinstance(plugins, list) or not all(
        isinstance(p, dict) and p.get("path") == "builtin" for p in plugins
    ):
        return "init reports a plugin that is not built in"
    if data.get("permissionMode") != "dontAsk":
        return f"init permission mode is {str(data.get('permissionMode'))[:40]!r}"
    return cli_version_refusal(data.get("claude_code_version"))
