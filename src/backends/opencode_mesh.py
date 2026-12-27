"""[A115 / #384] Mesh tools for sessions that share one ``opencode serve`` process.

OpenCode's MCP configuration belongs to the whole server, so a per-session credential
in it would reach every neighbour. The server is instead given only the address of this
loopback endpoint, which holds nothing secret. OpenCode (2.6.7) stamps each tool call
with the native id of the session that made it, outside the model's arguments:
``params._meta["ai.opencode/sessionID"]``. The owning backend resolves that id to the
session's ACTIVE managed turn and to the credential kept in worker memory.

The stamp is only worth what its author is, so a call is accepted only over a TCP
connection owned by the backend's own server process. Another local process, such as a
shell a session started, cannot claim a neighbour's id. As for every backend, code
running as the worker's own user is inside the trust boundary.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import psutil

from src.control import agent_sender

logger = logging.getLogger(__name__)

SESSION_META_KEY = "ai.opencode/sessionID"
PATH = "/mcp"
MAX_BODY_BYTES = 256 * 1024
MAX_CONCURRENT_CALLS = 8
READ_TIMEOUT_SEC = 15.0
PROTOCOL_VERSION = "2025-06-18"

# Native session id -> its credential, or None when it has no active managed turn.
ResolveCredential = Callable[[str], str | None]


class _Endpoint(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """OpenCode drops its probe connections early; that is not an incident."""
        logger.debug("event=opencode_mesh_connection_dropped", exc_info=True)


class MeshToolBroker:
    """One loopback MCP endpoint per backend instance; started with its server."""

    def __init__(
        self,
        resolve: ResolveCredential,
        server_pids: Callable[[], set[int]],
        base_url: Callable[[], str],
    ) -> None:
        self._resolve = resolve
        self._server_pids = server_pids
        self._base_url = base_url
        self._calls = threading.BoundedSemaphore(MAX_CONCURRENT_CALLS)
        self._lock = threading.Lock()
        self._http: _Endpoint | None = None

    def start(self) -> str:
        """Address to put in the OpenCode configuration. Idempotent."""
        with self._lock:
            if self._http is None:
                self._http = _Endpoint(("127.0.0.1", 0), self._handler())
                threading.Thread(
                    target=self._http.serve_forever, name="opencode-mesh-tools", daemon=True
                ).start()
            return f"http://127.0.0.1:{self._http.server_port}{PATH}"

    def stop(self) -> None:
        with self._lock:
            http, self._http = self._http, None
        if http is not None:
            http.shutdown()
            http.server_close()

    def owns_peer(self, port: int) -> bool:
        """Whether the client end of a loopback connection is our OpenCode server."""
        for pid in self._server_pids():
            try:
                if any(c.laddr.port == port for c in psutil.Process(pid).net_connections("tcp")):
                    return True
            except psutil.Error:
                continue
        return False

    def call(self, name: str, arguments: dict[str, Any], meta: Any) -> tuple[bool, str]:
        native_id = meta.get(SESSION_META_KEY) if isinstance(meta, dict) else None
        if not isinstance(native_id, str) or not native_id:
            return False, f"{name} refused: OpenCode did not identify the calling session"
        credential = self._resolve(native_id)
        if credential is None:
            return False, (
                f"{name} refused: only a session running a gateway-managed turn has a mesh "
                "identity; a subagent must ask its parent session to make this call"
            )
        if not self._calls.acquire(blocking=False):
            return False, f"{name} refused: too many mesh calls in progress; retry shortly"
        try:
            return agent_sender.call_tool(name, credential, self._base_url(), arguments)
        finally:
            self._calls.release()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        broker = self

        class Handler(BaseHTTPRequestHandler):
            timeout = READ_TIMEOUT_SEC  # HTTP/1.0: one request per connection

            def log_message(self, format: str, *args: Any) -> None:
                return None

            def _reply(self, status: int, body: bytes = b"") -> None:
                self.send_response(status)
                if body:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 — no server-initiated stream
                self._reply(405)

            def do_POST(self) -> None:  # noqa: N802
                length = self.headers.get("Content-Length") or ""
                if self.path != PATH:
                    return self._reply(404)
                if not length.isdecimal():
                    return self._reply(411)
                if int(length) > MAX_BODY_BYTES:
                    return self._reply(413)
                if not broker.owns_peer(self.client_address[1]):
                    logger.warning("event=opencode_mesh_foreign_peer_refused")
                    return self._reply(403)
                try:
                    request = json.loads(self.rfile.read(int(length)))
                except ValueError:
                    return self._reply(400)
                if not isinstance(request, dict):
                    return self._reply(400)
                reply = agent_sender.rpc_reply(request, broker.call, PROTOCOL_VERSION)
                if reply is None:
                    return self._reply(202)
                return self._reply(200, json.dumps(reply).encode("utf-8"))

        return Handler


def server_config(existing: str | None, url: str) -> str:
    """``OPENCODE_CONFIG_CONTENT`` with the mesh endpoint added to what it held."""
    config = json.loads(existing) if existing else {}
    servers = config.setdefault("mcp", {}).setdefault("servers", {})
    servers[agent_sender.SENDER_SERVER_NAME] = {
        "type": "remote",
        "url": url,
        "oauth": False,
        # Plain tools: Code Mode would hide them behind a script the model must write.
        "codemode": False,
        # Longer than our own call to the gateway, so its answer is not lost.
        "timeout": {"execution": int((agent_sender.HTTP_TIMEOUT_SEC + 5) * 1000)},
    }
    return json.dumps(config)


def mcp_status(page: Any) -> str:
    """Connection status of the mesh endpoint in a ``GET /api/mcp`` page, or ''."""
    servers = page.get("data") if isinstance(page, dict) else None
    for server in servers if isinstance(servers, list) else []:
        if isinstance(server, dict) and server.get("name") == agent_sender.SENDER_SERVER_NAME:
            status = server.get("status")
            return str(status.get("status") or "") if isinstance(status, dict) else ""
    return ""
