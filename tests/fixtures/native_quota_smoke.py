"""Run the real Claude and Codex quota turns against loopback inference.

Run explicitly outside pytest with PYTHONPATH set to the repo root. The fixture
provides a fake key and the only model endpoint. It never uses existing auth.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.backends.codex_native import CodexBackend
from src.services.claude_usage_control import (
    QUOTA_ACTIVATION_PROMPT,
    claude_quota_turn_quiet,
    open_claude_window_with_minimal_turn,
)


def responses_stream(model: str) -> bytes:
    item = {
        "type": "message",
        "id": "msg_quota",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "0", "annotations": []}],
    }
    response = {
        "id": "resp_quota",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": model,
        "output": [item],
        "usage": {
            "input_tokens": 10,
            "output_tokens": 1,
            "total_tokens": 11,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }
    events = [
        {
            "type": "response.created",
            "response": {**response, "output": [], "status": "in_progress"},
        },
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "content": [], "status": "in_progress"},
        },
        {
            "type": "response.output_text.delta",
            "item_id": item["id"],
            "output_index": 0,
            "content_index": 0,
            "delta": "0",
        },
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": response},
    ]
    return event_stream(events)


def anthropic_stream(model: str) -> bytes:
    message = {
        "id": "msg_quota",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 0},
    }
    return event_stream(
        [
            {"type": "message_start", "message": message},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "0"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]
    )


def event_stream(events: list[dict[str, Any]]) -> bytes:
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()


def main() -> None:
    requests: list[tuple[str, dict[str, Any]]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            self.respond("application/json", b'{"object":"list","data":[]}')

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.startswith("/v1/messages"):
                requests.append(("claude", body))
                self.respond("text/event-stream", anthropic_stream(body["model"]))
            elif self.path == "/v1/responses":
                requests.append(("codex", body))
                self.respond("text/event-stream", responses_stream(body["model"]))
            else:
                self.respond("application/json", b"{}")

        def respond(self, content_type: str, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with tempfile.TemporaryDirectory(prefix="ai-team-native-quota-") as root:
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            smoke_home = Path(root)
            os.environ["CODEX_HOME"] = root
            os.environ["AI_TEAM_NATIVE_QUOTA_TEST_KEY"] = "mock-key"
            (smoke_home / "config.toml").write_text(f"""
model_provider = "loopback"
model = "gpt-5.4-mini"
[model_providers.loopback]
name = "Loopback fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
env_key = "AI_TEAM_NATIVE_QUOTA_TEST_KEY"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[mcp_servers.quota_smoke_mcp]
command = "/bin/sh"
args = ["-c", "touch {root}/mcp-started"]
""")
            listener = threading.Thread(target=server.serve_forever)
            listener.start()
            backend = CodexBackend()
            try:
                run_id = uuid4().hex
                result = backend.prewarm_quota(run_id, QUOTA_ACTIVATION_PROMPT, timeout=30)
                assert result["ok"] and result["quiet"], result
                assert len(requests) == 1, len(requests)
                provider, request = requests[0]
                assert provider == "codex", provider
                assert request["model"] == "gpt-6-luna", request["model"]
                assert request.get("tools") in (None, []), request.get("tools")
                assert QUOTA_ACTIVATION_PROMPT in json.dumps(request["input"])
                assert not (smoke_home / "mcp-started").exists()
                assert backend.quota_prewarm_quiet(run_id)
                assert not backend._loaded, "quota thread remained in the carrier's loaded set"
                print("Codex native quota turn passed: one request, zero tools, no MCP, quiescent")
                requests.clear()
                claude_settings = {
                    "CLAUDE_CONFIG_DIR": str(smoke_home / "claude"),
                    "ANTHROPIC_AUTH_TOKEN": "mock-key",
                    "ANTHROPIC_API_KEY": "mock-key",
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                }
                os.environ.update(claude_settings)
                os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
                os.environ.pop("CLAUDECODE", None)
                run_id = uuid4().hex
                result = asyncio.run(
                    open_claude_window_with_minimal_turn(run_id=run_id, timeout=30)
                )
                assert result["ok"], result["error"]
                assert len(requests) == 1, len(requests)
                provider, request = requests[0]
                assert provider == "claude", provider
                assert not request.get("tools")
                assert QUOTA_ACTIVATION_PROMPT in json.dumps(request["messages"])
                assert claude_quota_turn_quiet(run_id)
                print("Claude native quota turn passed: one request, zero tools, child reaped")
            finally:
                backend.terminate_active_processes()
                server.shutdown()
                listener.join()


if __name__ == "__main__":
    main()
