"""Prove a worker venv left on old, damaged packages is repaired by a restart.

Run by CI on Windows and Linux in a disposable venv holding an old claude-agent-sdk.
Uses the real uv and the real SDK; never starts a worker or an agent.
"""

import asyncio
import subprocess
import sys
import sysconfig
from importlib import metadata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.worker_environment import environment_problems, prepare_environment

INIT = '{"type":"system","subtype":"init","claude_code_version":"2.1.300"}'


async def read_init_message() -> list[dict]:
    """Read one message through our override of the SDK's private reader."""
    import anyio
    from anyio.streams.text import TextReceiveStream
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    from src.backends.claude_driver import _install_sdk_stream_resync

    _install_sdk_stream_resync()
    transport = SubprocessCLITransport("", ClaudeAgentOptions(cli_path=sys.executable))
    child = await anyio.open_process(
        [sys.executable, "-c", f"print({INIT!r})"], stdout=subprocess.PIPE
    )
    assert child.stdout is not None
    transport._process = child
    transport._stdout_stream = TextReceiveStream(child.stdout)
    return [message async for message in transport._read_messages_impl()]


old = metadata.version("claude-agent-sdk")
leftover = Path(sysconfig.get_path("purelib")) / "claude_agent_sdk-0.0.1.dist-info"
leftover.mkdir()
assert environment_problems(), "the smoke must start from outdated packages"
prepare_environment()
assert environment_problems() == []
assert not leftover.exists()
messages = asyncio.run(read_init_message())
assert [message["type"] for message in messages] == ["system"]
print(f"repaired: claude-agent-sdk {old} -> {metadata.version('claude-agent-sdk')}")
