"""OpenCode HTTP backend for the worker's shared turn carrier.

V1 uses per-workspace servers and native assistant parent IDs. V2 uses one
private server per native store, an exact inbox ID, and the native idle
boundary. Both return the same carrier result and use its timeout policy.
"""
import base64
import contextlib
from collections.abc import Iterator, Mapping
import hashlib
import json
import logging
import os
import re
import secrets
import uuid
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

from src.backends.opencode_v2 import (
    HISTORY_LIMIT, OWNER_KEY, V2_VERSION, InvalidTranscript, NativeOutcome, native_outcome,
)
from src.core.process_utils import (
    ensure_node_on_path, process_gone_proof, process_identity, terminate_many_popen,
)
from src.core.interfaces import CodingBackend, ExecutionResult, Session, SessionStatus
from src.core.turn_liveness import TurnControl, TurnLimits, turn_control

logger = logging.getLogger(__name__)


def _mcp_jobs_configured() -> bool:
    """True if setup_mcp.py has registered the jobs server in OpenCode's config."""
    try:
        cfg = json.loads(
            (Path.home() / ".config" / "opencode" / "config.json").read_text(encoding="utf-8")
        )
        return "jobs" in cfg.get("mcp", {})
    except Exception:
        return False


# Repo-level lock: only one mutating OpenCode run per repo path at a time.
# Key: normalised absolute repo path string.  Value: threading.Lock().
_repo_locks: Dict[str, threading.Lock] = {}
_repo_locks_mutex = threading.Lock()


def _get_repo_lock(repo_path: str) -> threading.Lock:
    key = str(Path(repo_path).resolve())
    with _repo_locks_mutex:
        if key not in _repo_locks:
            _repo_locks[key] = threading.Lock()
        return _repo_locks[key]


def _run_git(cwd: str, args: List[str], timeout: int = 10) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        if result.returncode != 0:
            return None
        return result.stdout
    except Exception:
        return None


def _git_changed_files(cwd: str) -> List[str]:
    out = _run_git(cwd, ["status", "--porcelain"])
    if not out:
        return []
    files = []
    for line in out.splitlines():
        line = line.rstrip()
        if not line:
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        files.append(path.strip())
    return files


def _auto_commit(cwd: str, label: str) -> None:
    """Stage all changes and commit so the working tree is clean for the next run."""
    try:
        add = subprocess.run(
            ["git", "add", "-A"],
            cwd=cwd,
            capture_output=True,
            timeout=30,
            creationflags=_NO_WINDOW,
        )
        if add.returncode != 0:
            logger.warning("event=opencode_auto_commit_add_failed cwd=%s", cwd)
            return
        msg = f"chore(opencode): auto-commit after task [{label}]"
        commit = subprocess.run(
            ["git", "commit", "-m", msg],
            cwd=cwd,
            capture_output=True,
            timeout=30,
            creationflags=_NO_WINDOW,
        )
        if commit.returncode == 0:
            logger.info("event=opencode_auto_committed cwd=%s label=%s", cwd, label)
        else:
            # Nothing to commit is fine (returncode 1 with "nothing to commit")
            stderr = commit.stderr.decode(errors="replace").strip()
            if "nothing to commit" not in stderr:
                logger.warning("event=opencode_auto_commit_failed cwd=%s stderr=%s", cwd, stderr)
    except Exception as e:
        logger.warning("event=opencode_auto_commit_exception cwd=%s err=%s", cwd, e)


# Markers opencode emits (in stdout JSON events or on stderr) when its own
# permission system blocks a tool call. These mean the agent was *prevented*
# from acting, not that it chose to stop.
_PERMISSION_BLOCK_MARKERS = (
    "auto-rejecting",
    "rejected permission",
    "user rejected permission",
    "the user rejected",
    "permission denied",
)

# Forward-looking phrases that signal the model only stated an *intention* to
# work rather than reporting completed work. Used together with "no side
# effects" to catch the false-success / intent-only pattern. Kept deliberately
# narrow: bare openers like "let me " / "i'll " are NOT here because they very
# often begin substantive, completed replies and would cause false positives.
_INTENT_ONLY_PREFIXES = (
    "understood",
    "starting with",
    "starting by",
    "let me start",
    "i'll start",
    "i will start",
    "let me begin",
    "i'll begin",
    "working autonomously",
)


def _detect_permission_block(stdout: str, stderr: str) -> str:
    """Return the matched marker if opencode auto-rejected a permission, else ''.

    Only markers that indicate an *actual rejection* count. We deliberately do
    NOT treat the bare token "external_directory" as a block: opencode prints it
    in permission *prompts* even for calls that are subsequently allowed, so
    matching it alone causes false positives on successful runs. A genuine
    rejection always co-occurs with "auto-rejecting" or a "rejected" phrase.
    """
    haystack = f"{stderr}\n{stdout}".lower()
    for marker in _PERMISSION_BLOCK_MARKERS:
        if marker in haystack:
            return marker
    return ""


def _looks_intent_only(output: str) -> bool:
    """True if the text only announces intent (no evidence of completed work).

    Conservative: only fires for short outputs that *start* with a forward-looking
    phrase. A long, substantive reply is never treated as intent-only.
    """
    text = (output or "").strip().lower()
    if not text:
        return True  # empty output with a permission block is definitely a dead end
    if len(text) > 600:
        return False
    return any(text.startswith(p) for p in _INTENT_ONLY_PREFIXES)


# ---------------------------------------------------------------------------
# OpenCode server-mode backend
# ---------------------------------------------------------------------------

def _find_free_port(preferred: int) -> int:
    """Return `preferred` if available, otherwise any free port.

    Both checks use SO_REUSEADDR=False (the default) so a port in TIME_WAIT
    is reported as in-use and we fall back to a kernel-assigned port.
    The caller must pass the returned port to the child process immediately;
    there is an inherent TOCTOU window, but it is small for loopback sockets.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    # Let the OS choose; bind on 0 then read back the assigned port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_NATIVE_ID_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def managed_message_id(turn_uuid: str) -> str:
    """[A82 Step 4b] Deterministic OpenCode ``messageID`` for a managed turn.

    Derived from the carrier's write-ahead ``turn_uuid`` so the native user
    message (and every assistant reply whose ``parentID`` is it) is attributable
    to exactly that attempt even after a carrier crash. Format verified against
    the installed opencode 1.18.32 ``Identifier`` module: the server only
    requires the ``msg`` prefix (``ID ... does not start with msg`` otherwise);
    native ids are ``msg_`` + 12 hex (6 bytes) + 14 base62 chars, mirrored here.
    History order is ``time_created`` then ``id`` (``MessageV2.page`` /
    ``latest``), so the hash-derived "time" bytes cannot reorder the turn."""
    digest = hashlib.sha256(f"ai-team.managed-turn:{turn_uuid}".encode()).digest()
    tail = "".join(_NATIVE_ID_BASE62[b % 62] for b in digest[6:20])
    return f"msg_{digest[:6].hex()}{tail}"


class _ManagedTurn(BaseModel):
    """[A82 Step 4b] In-memory record of one managed attempt on this backend
    instance (never persisted; the carrier's claim record is the durable one)."""

    model_config = ConfigDict(extra="forbid")

    turn_uuid: str
    session_id: str
    key: str = ""
    oc_session_id: str = ""
    reserved_session_id: str = ""
    kind: str = "turn"                      # "turn" | "compaction"
    message_id: str = ""                    # our user message id ("" for compaction)
    target_model: dict[str, str] | None = None
    repo_path: str = ""
    predecessor: str = ""
    known_ids: List[str] = Field(default_factory=list)  # compaction: pre-submit ids
    phase: str = "reserved"                 # reserved | submitted | held
    cancel_armed: bool = False
    cancel_delivered: bool = False
    submitted_at: float = 0.0               # time.monotonic()
    server_identity: Optional[Dict[str, Any]] = None
    forgotten: bool = False                 # [m4] terminal server-side: no late delivery
    late_pending: bool = False              # [m4] late capture not yet attempted


class _LateManagedOutcome(BaseModel):
    """[A82 step 4 rework, m4] The real reply of a held managed turn, handed to
    the carrier's proactive sink — the same duck-typed shape its
    ``_capture_late_managed_result`` binds by ``managed_turn_uuid`` only."""

    late_managed: bool = True
    managed_turn_uuid: str
    output: str
    is_error: bool
    error_text: str = ""
    error_class: str = ""
    backend_session_id: str = ""
    raw_ndjson: str = ""


# [A82 step 4 rework, m7] Write-ahead record of a FIRST turn's native session
# (gateway session id → native id), written before the prompt is submitted so a
# recovery on that turn (the gateway never learns the id from a result) keeps
# the session's history instead of creating a second native session. Cleared
# once a terminal result carries the id to the carrier.
# [A82 pre-cutover, m7] It lives in the carrier's own state dir — the same
# ``WORKER_STATE_DIR`` (default ``logs/carrier_state``) base the carrier's result
# spool and claim store use (``WorkerAgent._carrier_state_dir``), so it shares
# their persistence (e.g. the container's state volume). Cleared also when a
# recovery resolves (late capture delivered the id) or the gateway knows the id.
def _native_store_path() -> Path:
    root = os.getenv("WORKER_STATE_DIR") or os.path.join("logs", "carrier_state")
    return Path(root) / "opencode-native-sessions.sqlite3"


def _native_store(sql: str, args: tuple) -> List[tuple]:
    path = _native_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    try:
        with conn:
            conn.execute("CREATE TABLE IF NOT EXISTS native_sessions (session_id TEXT PRIMARY KEY, "
                         "server_key TEXT NOT NULL, native_id TEXT NOT NULL)")
            return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _clear_native(session_id: str, native_id: str = "") -> None:
    """[A82 pre-cutover, m7] Drop ``session_id``'s write-ahead row (only the one
    naming ``native_id`` when given). Never creates the store."""
    if not _native_store_path().exists():
        return
    try:
        if native_id:
            _native_store("DELETE FROM native_sessions WHERE session_id = ? AND native_id = ?",
                          (session_id, native_id))
        else:
            _native_store("DELETE FROM native_sessions WHERE session_id = ?", (session_id,))
    except (OSError, sqlite3.Error):
        logger.warning("event=opencode_native_store_clear_failed session=%s", session_id)


def _stored_native(session_id: str, key: str) -> str:
    try:
        rows = _native_store("SELECT native_id FROM native_sessions WHERE session_id = ? AND server_key = ?",
                             (session_id, key))
    except (OSError, sqlite3.Error):
        logger.warning("event=opencode_native_store_read_failed session=%s", session_id)
        return ""
    return str(rows[0][0]) if rows else ""


class _RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl) -> None:
        return None


_V2_SESSION_RESERVATION = "reserved:"


def _v2_session_id() -> str:
    """Use the V2.4.2 SessionID.create wire format for a caller-reserved ID."""
    # OpenCode's descending identifier packs a millisecond timestamp and a
    # 12-bit counter into 48 bits. A random suffix distinguishes same-ms IDs.
    timestamp = time.time_ns() // 1_000_000
    descending = (~((timestamp << 12) | 1)) & ((1 << 48) - 1)
    suffix = "".join(secrets.choice(_NATIVE_ID_BASE62) for _ in range(14))
    return f"ses_{descending:012x}{suffix}"


def _v2_token_total(steps: tuple[dict, ...]) -> dict:
    totals: dict[str, int] = {}
    cache_totals: dict[str, int] = {}
    for step in steps:
        tokens = step.get("tokens")
        if not isinstance(tokens, dict):
            continue
        cache = tokens.get("cache")
        for source, target, names in (
            (tokens, totals, ("input", "output", "reasoning")),
            (cache, cache_totals, ("read", "write")),
        ):
            if isinstance(source, dict):
                for name in names:
                    n = source.get(name)
                    if type(n) is int and n >= 0:
                        target[name] = target.get(name, 0) + n
    return {**totals, "cache": cache_totals} if totals or cache_totals else {}


def _http_status(err: Optional[str]) -> Optional[int]:
    """HTTP status code embedded in an ``OpenCodeServerBackend._http`` error."""
    m = re.match(r"HTTP (\d{3}) ", err or "")
    return int(m.group(1)) if m else None


class OpenCodeServerBackend(CodingBackend):
    """Run managed turns through the OpenCode protocol selected by the worker.

    The optional V2 data directory is private to one server. V1 retains its
    existing per-workspace launch and data layout.
    """

    def __init__(self) -> None:
        self._exe = shutil.which("opencode") or "opencode"
        data_home = os.environ.get("OPENCODE_V2_DATA_HOME")
        self._v2_data = Path(data_home).expanduser().resolve() if data_home else None
        self._authorization = ""
        self._v2_http = (urllib.request.build_opener(urllib.request.ProxyHandler({}), _RejectRedirect())
                         if self._v2_data is not None else None)
        self._procs: Dict[str, subprocess.Popen] = {}   # resolved dir -> process
        self._base_urls: Dict[str, str] = {}            # resolved dir -> base URL
        self._lock = threading.Lock()      # guards _procs / _base_urls
        self._repo_capacity = threading.BoundedSemaphore(8)
        self._server_slots = threading.BoundedSemaphore(8)
        self._server_slot_keys: set[str] = set()
        # [A82 Step 4b] managed-turn bookkeeping (memory only).
        self._managed: Dict[str, _ManagedTurn] = {}          # turn_uuid -> attempt
        self._armed_cancels: set[str] = set()                # cancels for not-yet-seen turns
        self._native: Dict[str, tuple[str, str]] = {}        # gateway sid -> (server key, native id)
        self._proactive_sink: Any = None                     # [m4] carrier late-reply sink
        self._refused_since: Dict[str, float] = {}           # [m6] server key -> first refusal (monotonic)
        self._refused_last: Dict[str, float] = {}            # [m6] server key -> latest refusal (monotonic)

    def _server_key(self, repo_path: str) -> str:
        """Resolve a repo path to the key used to look up its dedicated server."""
        if not repo_path:
            return ""
        if self._v2_data is not None:
            return str(self._v2_data)
        try:
            return str(Path(repo_path).resolve())
        except Exception:
            return repo_path

    def _session_route(self, oc_id: str = "") -> str:
        prefix = "/api" if self._v2_data is not None else ""
        return f"{prefix}/session" + (f"/{quote(oc_id, safe='')}" if oc_id else "")

    def _open_url(self, request: urllib.request.Request, *, timeout: float) -> Any:
        if self._v2_http is not None:
            request.add_unredirected_header("Authorization", self._authorization)
            return self._v2_http.open(request, timeout=timeout)
        return urllib.request.urlopen(request, timeout=timeout)

    # ------------------------------------------------------------------
    # CodingBackend interface
    # ------------------------------------------------------------------

    def create_session(self, session: Session, *, turn: TurnControl,
                        telemetry_context=None, telemetry_sink=None) -> ExecutionResult:
        """Start the native session (if needed) and run the first prompt
        (``session.last_user_message``) tagged with ``turn.turn_uuid``. One body:
        ``_send_message`` resolves/creates the native session behind every gate."""
        return self._send_message(session, session.last_user_message, turn=turn, kind="turn",
                                  telemetry_context=telemetry_context, telemetry_sink=telemetry_sink)

    def resume_session(self, session: Session, message: str, *, turn: TurnControl,
                       telemetry_context=None, telemetry_sink=None) -> ExecutionResult:
        """Continue the native session: submit ``message`` tagged with
        ``turn.turn_uuid``; busy ⇒ typed conflict before submit; lost ack ⇒
        reconcile by id (never resubmit); only OUR correlated reply is returned;
        expiry/unattributable ⇒ ``RecoveryRequiredError`` with late delivery via
        the proactive sink."""
        return self._send_message(session, message, turn=turn, kind="turn",
                                  telemetry_context=telemetry_context, telemetry_sink=telemetry_sink)

    def run_oneoff(self, cwd: str, message: str, *, turn: Optional[TurnControl] = None,
                   telemetry_context=None, telemetry_sink=None) -> ExecutionResult:
        """[R1] A throwaway ``Session`` + :meth:`create_session` with its own
        ``turn_control``. The temporary native session is deleted afterwards."""
        turn = turn or turn_control(str(uuid.uuid4()))
        sess = Session(
            session_id=f"oneoff-{turn.turn_uuid}", backend="opencode-server",
            repo_path=cwd, status=SessionStatus.IDLE, created_at="", updated_at="",
            last_user_message=message,
        )
        result = self.create_session(sess, turn=turn,
                                     telemetry_context=telemetry_context, telemetry_sink=telemetry_sink)
        oc_id = sess.backend_session_id
        # One-off sessions have no caller-owned resume handle, so delete this
        # explicitly temporary session after it completed (or was never submitted).
        if oc_id and (result.success or result.error_class in
                      {"capacity_exceeded", "repo_busy", "event_stream_unavailable"}):
            self._http(self._server_key(cwd), "DELETE", self._session_route(oc_id))
        result.backend_session_id = ""
        return result

    def cancel(self, session: Session, turn_uuid: str) -> bool:
        """Cancel exactly ``turn_uuid``: arm it when it has not begun here; abort
        only while its message is the running one; refuse (False, disarmed) when
        another message is running — never abort someone else's turn."""
        if not turn_uuid:
            return False
        with self._lock:
            entry = self._managed.get(turn_uuid)
            if entry is None:
                self._armed_cancels.add(turn_uuid)
                return True
            entry.cancel_armed = True
            phase = entry.phase
        if phase == "reserved":
            return True        # the pre-submit check refuses to submit it
        delivered = self._abort_if_ours(entry)
        if delivered is False:
            with self._lock:
                entry.cancel_armed = False
            return False
        if phase == "held":
            return bool(delivered)  # no live waiter to deliver it later
        return True            # delivered, or armed for when ours is running

    def close(self, session: Session) -> None:
        # OpenCode DELETE removes the session and all its data. Ordinary close
        # only releases gateway-side ownership; persisted history remains resumable.
        # [A82 pre-cutover] A closed session gets no late delivery: stop its held
        # attempts' late watchers (their entries stay, so quiescence still
        # follows native truth until resolved / forgotten).
        with self._lock:
            for entry in self._managed.values():
                if entry.phase == "held" and entry.session_id == (session.session_id or ""):
                    entry.forgotten = True
        return None

    def compact_session(self, session: Session, *, turn: TurnControl,
                        telemetry_context=None, telemetry_sink=None) -> ExecutionResult:
        """One compaction (native ``POST /session/{id}/summarize``) as one managed
        turn owned by ``turn``: not quiescent ⇒ typed conflict before submit; an
        unattributable outcome ⇒ ``RecoveryRequiredError``. Its socket timeout is
        ``turn.remaining()`` — no config wall clock lives here."""
        return self._send_message(session, "", turn=turn, kind="compaction",
                                  telemetry_context=telemetry_context, telemetry_sink=telemetry_sink)

    def terminate_active_processes(self) -> None:
        with self._lock:
            procs = list(self._procs.values())
            self._procs = {}
            self._base_urls = {}
            slot_count = len(self._server_slot_keys)
            self._server_slot_keys.clear()
            # Kill inside the lock so _ensure_server cannot start a new server
            # while the old processes are still alive and own their ports.
            if procs:
                terminate_many_popen(procs)
            for _ in range(slot_count):
                self._server_slots.release()

    # ------------------------------------------------------------------
    # [A82 Step 4b] Managed (protocol-1) turn contract — OpenCode native.
    #
    # Attribution: the user message is submitted under
    # ``managed_message_id(turn_uuid)``; the result is ONLY the assistant reply
    # whose ``parentID`` is that id. Never interrupts: a busy/unknown session is
    # a pre-submit conflict; ambiguity (lost ack, deadline, server death) is
    # ``recovery_required`` and the native turn is left running. Abort is
    # session-wide in OpenCode, so a cancel is delivered only while the running
    # (latest) user message is provably ours.
    # ------------------------------------------------------------------
    _MANAGED_POLL_SEC: float = 1.0
    _MANAGED_ACK_TIMEOUT_SEC: int = 30
    _MANAGED_RECONCILE_TRIES: int = 5
    _MANAGED_IDLE_GRACE_POLLS: int = 3
    _MANAGED_ABSENT_GRACE_SEC: float = 60.0
    _LATE_CAPTURE_SEC: float = 36000.0      # [m4] how long a held turn's reply is awaited
    _UNREACHABLE_TERMINATE_SEC: float = 60.0  # [m6] a LIVE serve refusing connections this long

    def set_proactive_sink(self, sink: Any) -> None:
        """[A82 step 4 rework, m4] Carrier sink for late managed replies."""
        self._proactive_sink = sink


    def provision_sender_capability(self, session_id: str, token: Optional[str]) -> bool:
        """Fail closed. OpenCode's only MCP seams are per server PROCESS
        (``opencode.json`` / ``OPENCODE_CONFIG_CONTENT`` at launch) or per
        directory INSTANCE (``POST /mcp``, "add MCP server to the system"); there
        is no per-session MCP config. One ``opencode serve`` is shared by every
        session in the repo, so provisioning one session's scoped sender token
        would hand it to its neighbours (and a launch-time config would put the
        raw token in the child env / on disk). Agent send is therefore not
        available on OpenCode."""
        return False


    def _capture_late(self, entry: _ManagedTurn, session: Session, start: float) -> None:
        """[A82 step 4 rework, m4] A held turn's real reply (parented to OUR
        derived message id) is still captured after the deadline and handed to
        the carrier's proactive sink as ``late_managed`` bound to the turn uuid
        (mirrors the Claude/Codex late-delivery contract). The session stays
        non-quiescent until this attempt was made. Never aborts."""
        response: Dict[str, Any] = {}
        # The late window is its own TurnControl (no event reader feeds it, so no
        # touches): it expires only after _LATE_CAPTURE_SEC with no reply.
        late_turn = TurnControl(turn_uuid=entry.turn_uuid,
                                limits=TurnLimits(stall_sec=self._LATE_CAPTURE_SEC,
                                                  hard_cap_sec=self._LATE_CAPTURE_SEC))
        try:
            response = self._await_reply(entry, late_turn)
        except Exception as e:  # noqa: BLE001 — server lost / never recorded / window over
            logger.info("event=opencode_managed_late_capture_ended turn=%s why=%s", entry.turn_uuid, e)
        try:
            with self._lock:
                live = self._managed.get(entry.turn_uuid) is entry and not entry.forgotten
            sink = self._proactive_sink
            if response and live and sink is not None:
                result = self._managed_outcome(response, session, entry.oc_session_id,
                                               time.time() - start, None, None)
                sink(entry.session_id, _LateManagedOutcome(
                    managed_turn_uuid=entry.turn_uuid, output=result.output or "",
                    is_error=not result.success, error_text="; ".join(result.errors or []),
                    error_class=result.error_class or "", backend_session_id=entry.oc_session_id,
                    raw_ndjson=result.raw_stdout or ""))
                _clear_native(entry.session_id, entry.oc_session_id)  # [m7] recovery resolved: id delivered
        except Exception:  # noqa: BLE001 — the sink must never kill this thread silently
            logger.warning("event=opencode_managed_late_delivery_failed turn=%s", entry.turn_uuid,
                           exc_info=True)
        finally:
            with self._lock:
                entry.late_pending = False

    def _managed_reserve(self, entry: _ManagedTurn) -> None:
        """Register ``entry`` as THE active attempt of its session, or raise a
        typed conflict. A held (recovery) attempt blocks until it is natively
        resolved (or forgotten); the native probe runs outside the lock."""
        from src.control.turn_queue import OwnershipConflictError

        with self._lock:
            if entry.turn_uuid in self._managed:
                raise OwnershipConflictError("managed turn already active on this backend")
            others = [e for e in self._managed.values()
                      if e.session_id == entry.session_id
                      or (entry.oc_session_id and e.oc_session_id == entry.oc_session_id)]
        for other in others:
            if other.phase != "held" or other.late_pending or self._entry_in_flight(other) is not False:
                raise OwnershipConflictError("another managed turn of this session is in flight")
        with self._lock:
            for other in others:
                if self._managed.get(other.turn_uuid) is other:
                    self._managed.pop(other.turn_uuid, None)   # natively resolved hold
            if any(e.session_id == entry.session_id or
                   (entry.oc_session_id and e.oc_session_id == entry.oc_session_id)
                   for e in self._managed.values()):
                raise OwnershipConflictError("another managed turn of this session is in flight")
            if entry.turn_uuid in self._armed_cancels:
                self._armed_cancels.discard(entry.turn_uuid)
                entry.cancel_armed = True
            self._managed[entry.turn_uuid] = entry

    def _managed_native_session(self, entry: _ManagedTurn, session: Session, start: float) -> Optional[ExecutionResult]:
        """Resolve the native session. A saved native id the server no longer
        knows is recovery — never re-created. [A82 step 4 rework, m7] A first
        turn's session is NOT created here: ``_managed_create_native`` does it
        only after the reserve / lock / idle gates passed; a first turn whose
        earlier attempt created one (write-ahead record) reuses it."""
        from src.control.turn_queue import RecoveryRequiredError

        key = self._server_key(session.repo_path)
        entry.key = key
        entry.repo_path = session.repo_path
        err = self._ensure_server(key, session.repo_path)
        if err:
            return ExecutionResult(False, "", backend_session_id=session.backend_session_id or "",
                                   errors=[err], error_class="server_unavailable",
                                   execution_time=time.time() - start)
        oc_id = session.backend_session_id or ""
        if oc_id:
            _clear_native(entry.session_id)  # [m7] the gateway knows its id: the record is stale
        if not oc_id and entry.kind == "turn":
            with self._lock:
                known = self._native.get(entry.session_id)
            oc_id = known[1] if known and known[0] == key else _stored_native(entry.session_id, key)
            if self._v2_data is not None and oc_id.startswith(_V2_SESSION_RESERVATION):
                oc_id = oc_id.removeprefix(_V2_SESSION_RESERVATION)
                entry.reserved_session_id = oc_id
            elif oc_id:
                session.backend_session_id = oc_id
        if oc_id:
            info, ierr = self._http(key, "GET", self._session_route(oc_id), timeout=10)
            if self._v2_data is not None and isinstance(info, dict):
                info = info.get("data")
            if ierr and _http_status(ierr) == 404:
                if entry.reserved_session_id:
                    return None  # The same reserved ID may still be created.
                raise RecoveryRequiredError(
                    "saved OpenCode native session no longer exists; refusing to re-create it")
            if ierr or not isinstance(info, dict) or info.get("id") != oc_id:
                return ExecutionResult(False, "", backend_session_id=oc_id,
                                       errors=[ierr or "OpenCode session lookup returned no id"],
                                       error_class="server_unavailable", execution_time=time.time() - start)
        elif entry.kind != "turn":
            return ExecutionResult(False, "", errors=["OpenCode native session ID is missing."],
                                   error_class="session_identity_missing", execution_time=time.time() - start)
        if oc_id:
            if self._v2_data is not None:
                location = info.get("location")
                if not isinstance(location, dict) or location.get("directory") != str(Path(session.repo_path).resolve()):
                    raise RecoveryRequiredError("OpenCode session location does not match the pinned workspace")
                entry.target_model = info.get("model")
                if entry.reserved_session_id:
                    self._commit_v2_session_reservation(entry)
                    session.backend_session_id = oc_id
            entry.oc_session_id = oc_id
            with self._lock:
                self._native[entry.session_id] = (key, oc_id)
        return None

    def _managed_create_native(self, entry: _ManagedTurn, session: Session, start: float) -> Optional[ExecutionResult]:
        """[A82 step 4 rework, m7] Create a first turn's native session — only
        after every gate passed — and record it write-ahead (before the prompt
        is submitted) so a recovery on this turn keeps it."""
        agent = self._session_agent(session) or "build"
        body: dict[str, Any] = {"title": session.session_id, "agent": agent}
        if self._v2_data is not None:
            if not entry.reserved_session_id:
                entry.reserved_session_id = _v2_session_id()
                try:
                    reserved = _native_store(
                        "INSERT OR IGNORE INTO native_sessions VALUES (?, ?, ?) RETURNING native_id",
                        (entry.session_id, entry.key, _V2_SESSION_RESERVATION + entry.reserved_session_id),
                    )
                except (OSError, sqlite3.Error) as exc:
                    raise RecoveryRequiredError("OpenCode could not persist its native session reservation") from exc
                if not reserved:
                    raise RecoveryRequiredError("OpenCode native session reservation already exists")
            body.update(id=entry.reserved_session_id,
                        location={"directory": str(Path(session.repo_path).resolve())})
            model = self._v2_model(session)
            if model is not None:
                body["model"] = model
        created, cerr = self._http(entry.key, "POST", self._session_route(), body)
        if self._v2_data is not None and isinstance(created, dict):
            created = created.get("data")
            if isinstance(created, dict) and (
                created.get("id") != body["id"] or created.get("location") != body["location"]
            ):
                created = None
        oc_id = created.get("id", "") if isinstance(created, dict) else ""
        if cerr or not oc_id:
            return ExecutionResult(False, "", errors=[cerr or "Server returned session without ID"],
                                   error_class="server_unavailable", execution_time=time.time() - start)
        if self._v2_data is not None:
            entry.target_model = body.get("model")
            self._commit_v2_session_reservation(entry)
        else:
            try:
                _native_store("INSERT OR REPLACE INTO native_sessions VALUES (?, ?, ?)",
                              (entry.session_id, entry.key, oc_id))
            except (OSError, sqlite3.Error):
                logger.warning("event=opencode_native_store_write_failed session=%s — memory only", entry.session_id)
        session.backend_session_id = oc_id
        entry.oc_session_id = oc_id
        with self._lock:
            self._native[entry.session_id] = (entry.key, oc_id)
        return None

    def _commit_v2_session_reservation(self, entry: _ManagedTurn) -> None:
        """Publish the confirmed native ID on the existing write-ahead row."""
        from src.control.turn_queue import RecoveryRequiredError

        native_id = entry.reserved_session_id
        try:
            committed = _native_store(
                "UPDATE native_sessions SET native_id = ? "
                "WHERE session_id = ? AND server_key = ? AND native_id = ? RETURNING native_id",
                (native_id, entry.session_id, entry.key, _V2_SESSION_RESERVATION + native_id),
            )
        except (OSError, sqlite3.Error) as exc:
            raise RecoveryRequiredError("OpenCode could not commit its native session reservation") from exc
        if not committed:
            raise RecoveryRequiredError("OpenCode native session reservation changed")

    def _managed_acquire(self, session: Session) -> threading.Lock:
        """Non-blocking repo lock + capacity; busy ⇒ typed pre-submit conflict."""
        from src.control.turn_queue import OwnershipConflictError

        lock = _get_repo_lock(session.repo_path)
        if not self._repo_capacity.acquire(blocking=False):
            raise OwnershipConflictError("OpenCode server capacity is full")
        if not lock.acquire(blocking=False):
            self._repo_capacity.release()
            raise OwnershipConflictError("another OpenCode turn is running against this repo")
        return lock

    def _managed_release(self, lock: threading.Lock) -> None:
        lock.release()
        self._repo_capacity.release()

    def _managed_presubmit(self, entry: _ManagedTurn, turn: TurnControl, require_idle: bool = True) -> None:
        """Idle gate + process identity. Raises a typed conflict unless the
        native session is provably idle (unknown ⇒ refuse; never abort). Reports
        the backend process identity to ``turn.on_process`` BEFORE submit."""
        from src.control.turn_queue import OwnershipConflictError

        status = self._native_status(entry.key, entry.oc_session_id) if require_idle else "idle"
        if status != "idle":
            raise OwnershipConflictError(
                f"OpenCode session is {status or 'in an unknown state'}; managed turn not submitted")
        if self._v2_data is None:
            self._record_managed_process(entry, turn)

    def _record_managed_process(self, entry: _ManagedTurn, turn: TurnControl) -> None:
        from src.control.turn_queue import OwnershipConflictError

        if self._v2_data is not None and turn.ownership is not None and turn.on_process is None:
            raise OwnershipConflictError("OpenCode managed V2 turn requires a durable process callback")
        proc = self._procs.get(entry.key)
        if proc is not None and proc.poll() is None:
            ident = process_identity(proc.pid)
            entry.server_identity = dict(ident)
            if turn.on_process is not None:
                record = dict(ident)
                if self._v2_data is not None:
                    record["native_recovery"] = {
                        "repo_path": entry.repo_path,
                        "backend_session_id": entry.oc_session_id,
                        "action": "compact_session" if entry.kind == "compaction" else "resume_session",
                        "scope": str(self._v2_data),
                        "predecessor": entry.predecessor,
                    }
                recorded = turn.on_process(record)
                if self._v2_data is not None and turn.ownership is not None and recorded is not True:
                    raise OwnershipConflictError("OpenCode recovery identity could not be written to the durable claim")
        elif self._v2_data is not None:
            raise OwnershipConflictError("OpenCode native server identity is unavailable")

    def _send_message(self, session: Session, message: str, *, turn: TurnControl, kind: str = "turn",
                      telemetry_context: Any = None, telemetry_sink: Any = None) -> ExecutionResult:
        """Execute or reconcile one carrier attempt under the native admission gates.

        Busy/unknown sessions refuse before submission. Ambiguous outcomes
        retain carrier ownership for recovery. Only TurnControl supplies the
        live turn's stall and hard-cap policy.
        """
        from src.control.turn_queue import (
            OwnershipConflictError, RecoveryRequiredError, TurnQueueError,
        )

        ownership = turn.ownership
        if ownership is not None and (getattr(ownership, "session_id", "") or "") != (session.session_id or ""):
            raise OwnershipConflictError("managed ownership does not match the session",
                                         task_id=getattr(ownership, "task_id", None))
        turn_uuid = turn.turn_uuid
        if not turn_uuid:
            raise OwnershipConflictError("OpenCode turn requires a turn_uuid (attribution key)",
                                         task_id=getattr(ownership, "task_id", None))
        start = time.time()
        v2 = self._v2_data is not None
        entry = _ManagedTurn(turn_uuid=turn_uuid, session_id=session.session_id or "", kind=kind,
                             message_id=managed_message_id(turn_uuid) if kind == "turn" or v2 else "")
        keep = False
        lock: threading.Lock | None = None
        try:
            if kind != "turn" and not v2:
                return self._managed_compaction_body(entry, session, turn, start)
            if v2:
                lock = self._managed_acquire(session)
            early = self._managed_native_session(entry, session, start)
            if early is not None:
                return early
            self._managed_reserve(entry)
            if lock is None:
                lock = self._managed_acquire(session)
            try:
                if not entry.oc_session_id:
                    early = self._managed_create_native(entry, session, start)
                    if early is not None:
                        return early
                key, oc_id, mid = entry.key, entry.oc_session_id, entry.message_id
                existing = self._v2_exists(entry) if v2 else self._message_exists(key, oc_id, mid)
                if existing is None:
                    raise OwnershipConflictError("could not verify the managed message id before submit")
                if v2:
                    if existing:
                        raise RecoveryRequiredError("OpenCode input already exists; use the durable admission record")
                    entry.predecessor = self._v2_checkpoint(entry)
                # Re-bind (our id already recorded ⇒ an earlier invocation of THIS
                # attempt submitted it): no idle gate, never resubmitted.
                self._managed_presubmit(entry, turn, require_idle=not existing)
                if not existing and entry.cancel_armed:
                    return ExecutionResult(False, "", backend_session_id=oc_id,
                                           errors=["Managed turn cancelled before submission."],
                                           error_class="cancelled", execution_time=time.time() - start)
                if v2:
                    self._v2_prepare(entry, session)
                    if self._v2_checkpoint(entry) != entry.predecessor:
                        raise OwnershipConflictError("OpenCode history changed during admission")
                    self._record_managed_process(entry, turn)
                stop_reader = threading.Event()
                reader_ready = threading.Event()
                state: Dict[str, Any] = {}  # event-reader telemetry bookkeeping
                activity = threading.Thread(
                    target=self._read_activity_events,
                    args=(key, oc_id, telemetry_context, telemetry_sink, stop_reader, reader_ready,
                          turn, state),
                    name=f"opencode-events-{oc_id[:12]}", daemon=True)
                activity.start()
                reader_ready.wait(timeout=2)
                try:
                    if not reader_ready.is_set() and not v2:
                        if existing:
                            raise RecoveryRequiredError("OpenCode event stream unavailable while re-binding the attempt")
                        return ExecutionResult(False, "", backend_session_id=oc_id,
                            errors=["OpenCode event stream did not connect; turn was not submitted."],
                            error_class="event_stream_unavailable", execution_time=time.time() - start)
                    with self._lock:
                        entry.phase = "submitted"
                        entry.submitted_at = time.monotonic()
                    if not existing:
                        refused = self._submit_v2(entry, message, turn) if v2 else self._submit(entry, session, message)
                        if refused:
                            return ExecutionResult(False, "", backend_session_id=oc_id, errors=[refused],
                                                   error_class="provider_error", execution_time=time.time() - start)
                    response = self._await_v2_reply(entry, turn) if v2 else self._await_reply(entry, turn)
                finally:
                    stop_reader.set()
                    activity.join(timeout=2)
                elapsed = time.time() - start
                if entry.cancel_delivered:
                    return ExecutionResult(False, "", backend_session_id=oc_id,
                                           errors=["OpenCode managed turn cancelled."], error_class="cancelled",
                                           execution_time=elapsed)
                if v2:
                    result = self._v2_result(response, session, oc_id, elapsed, telemetry_context, telemetry_sink)
                else:
                    result = self._managed_outcome(response, session, oc_id, elapsed, telemetry_context, telemetry_sink)
                _clear_native(entry.session_id, oc_id)  # [m7] the terminal result carries the id now
                return result
            finally:
                self._managed_release(lock)
                lock = None
        except TurnQueueError as e:
            recovery = isinstance(e, RecoveryRequiredError)
            keep = recovery and entry.phase != "reserved"
            if keep:
                with self._lock:
                    entry.phase = "held"
                    # V2 uses the durable carrier reconciler in either incarnation.
                    # The legacy in-memory watcher remains the V1 recovery path.
                    late = not v2 and bool(entry.message_id) and self._proactive_sink is not None
                    entry.late_pending = late
                if late:
                    threading.Thread(target=self._capture_late, args=(entry, session, start),
                                     name=f"opencode-late-{turn_uuid[:12]}", daemon=True).start()
            logger.warning("event=opencode_managed_%s kind=%s turn=%s err=%s",
                           "recovery" if recovery else "conflict", kind, turn_uuid, e)
            return ExecutionResult(
                False, "", backend_session_id=entry.oc_session_id or session.backend_session_id or "",
                errors=[str(e)], error_class="recovery_required" if recovery else "managed_conflict",
                execution_time=time.time() - start)
        finally:
            if lock is not None:
                self._managed_release(lock)
            if not keep:
                with self._lock:
                    if self._managed.get(turn_uuid) is entry:
                        self._managed.pop(turn_uuid, None)

    def _managed_outcome(self, response: Dict[str, Any], session: Session, oc_id: str, elapsed: float,
                         telemetry_context: Any, telemetry_sink: Any) -> ExecutionResult:
        """The managed result for OUR correlated reply (``{}`` ⇒ ended without one)."""
        result = self._turn_result(response, session.repo_path, oc_id, elapsed,
                                   telemetry_context, telemetry_sink)
        native_error = ((response.get("info") or {}).get("error") or {}) if response else {}
        if native_error:
            detail = (native_error.get("data") or {}).get("message") or native_error.get("name") or "error"
            result.success = False
            result.errors = [f"OpenCode turn ended with an error: {detail}"] + list(result.errors or [])
            result.error_class = result.error_class or "provider_error"
        elif not response:
            result.errors = ["OpenCode finished this turn without a reply."] + list(result.errors or [])
        return result

    def recover_turn(self, session: Session, *, turn_uuid: str, native_claim: Mapping[str, object],
                     cancel_requested: bool = False) -> ExecutionResult | None:
        """Recover the fenced native projection after the carrier loses its attempt."""
        from src.control.turn_queue import RecoveryRequiredError

        predecessor = native_claim.get("predecessor")
        if (self._v2_data is None or native_claim.get("scope") != str(self._v2_data) or not turn_uuid
                or not session.backend_session_id or not isinstance(predecessor, str)):
            raise RecoveryRequiredError("OpenCode V2 recovery requires its original native store and session")
        entry = _ManagedTurn(
            turn_uuid=turn_uuid, session_id=session.session_id,
            message_id=managed_message_id(turn_uuid),
            kind="compaction" if native_claim.get("action") == "compact_session" else "turn",
            predecessor=predecessor,
        )
        lock = self._managed_acquire(session)
        try:
            return self._recover_v2_entry(entry, session, cancel_requested=cancel_requested)
        finally:
            self._managed_release(lock)

    def _recover_v2_entry(self, entry: _ManagedTurn, session: Session, *, cancel_requested: bool) -> ExecutionResult | None:
        from src.control.turn_queue import RecoveryRequiredError

        start = time.monotonic()
        early = self._managed_native_session(entry, session, time.time())
        if early is not None:
            raise RecoveryRequiredError("OpenCode native server is unavailable for recovery")
        # Treat the activity read as a gate, never as the terminal result.
        # Reading the idle projection afterwards closes the race where native
        # completion commits between a running history read and an idle check.
        status = self._native_status(entry.key, entry.oc_session_id)
        try:
            outcome = self._v2_history(entry)
        except InvalidTranscript as exc:
            raise RecoveryRequiredError(str(exc)) from exc
        if outcome is None:
            raise RecoveryRequiredError("OpenCode history is unavailable for recovery")
        if outcome.state == "completed":
            return self._v2_result(outcome, session, entry.oc_session_id, time.monotonic() - start,
                                   None, None, recovering=True)
        if status != "idle":
            if status == "busy" and outcome.state == "running" and cancel_requested:
                self._abort_if_ours(entry)
            raise RecoveryRequiredError("OpenCode recovered attempt has not become idle")
        items = self._v2_inbox(entry.key, entry.oc_session_id)
        if items is None or len(items) > 1:
            raise RecoveryRequiredError("OpenCode recovery cannot prove exclusive pending input")
        if items:
            if outcome.state != "absent" or not self._v2_owned_item(entry, items[0], pending=True):
                raise RecoveryRequiredError("OpenCode recovery found competing pending input")
            if self._v2_checkpoint(entry) != entry.predecessor:
                raise RecoveryRequiredError("OpenCode pending input has a competing predecessor")
            route = f"{self._session_route(entry.oc_session_id)}/inbox/{quote(entry.message_id, safe='')}"
            if cancel_requested:
                _, err = self._http(entry.key, "DELETE", route, timeout=5)
                if err or self._v2_exists(entry) is not False:
                    raise RecoveryRequiredError("OpenCode could not verify cancellation of its pending input")
                return ExecutionResult(
                    False, "", backend_session_id=entry.oc_session_id,
                    errors=["OpenCode pending input was cancelled."], error_class="cancelled",
                )
            # V2.4.2 wakes execution only when delivery changes. A restart can
            # leave an already-steered item pending, so move it back to queue
            # before the documented queue-to-steer wake. The same item ID
            # survives both mutations. Never submit another prompt.
            if items[0].get("delivery") == "steer":
                _, err = self._http(entry.key, "PATCH", route, {"delivery": "queue"}, timeout=5)
                if err:
                    raise RecoveryRequiredError("OpenCode could not reconcile its pending delivery mode")
            _, err = self._http(entry.key, "PATCH", route, {"delivery": "steer"}, timeout=5)
            raise RecoveryRequiredError(
                "OpenCode could not confirm the pending wake" if err
                else "OpenCode is reconciling its original pending input"
            )
        if outcome.state == "running":
            # A pending wake can race the activity observation. Without the
            # durable idle marker, neither failure nor success is established.
            raise RecoveryRequiredError("OpenCode delivered the input without a committed outcome")
        if self._v2_exists(entry) is not False:
            raise RecoveryRequiredError("OpenCode history has insufficient coverage of the recovered input")
        return None

    def _v2_inbox(self, key: str, oc_id: str) -> list[dict] | None:
        payload, err = self._http(key, "GET", self._session_route(oc_id) + "/inbox", timeout=5)
        items = payload.get("data") if isinstance(payload, dict) else None
        if err or not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            return None
        return items

    @staticmethod
    def _v2_owned_item(entry: _ManagedTurn, item: object, *, pending: bool) -> bool:
        if not isinstance(item, dict) or item.get("id") != entry.message_id:
            return False
        if pending and item.get("sessionID") != entry.oc_session_id:
            return False
        if entry.kind == "compaction":
            return item.get("type") == "compaction" and (pending or item.get("reason") == "manual")
        source = item.get("payload") if pending else item
        metadata = source.get("metadata") if isinstance(source, dict) else None
        return item.get("type") == "user" and isinstance(metadata, dict) and metadata.get(OWNER_KEY) == entry.turn_uuid

    def _v2_exists(self, entry: _ManagedTurn) -> bool | None:
        route = f"{self._session_route(entry.oc_session_id)}/message/{quote(entry.message_id, safe='')}"
        response, err = self._http(entry.key, "GET", route, timeout=5)
        if not err:
            return True if isinstance(response, dict) and self._v2_owned_item(
                entry, response.get("data"), pending=False
            ) else None
        if _http_status(err) != 404:
            return None
        items = self._v2_inbox(entry.key, entry.oc_session_id)
        if items is None:
            return None
        for item in items:
            if item.get("id") == entry.message_id:
                return True if self._v2_owned_item(entry, item, pending=True) else None
        return False

    def _v2_model(self, session: Session) -> dict[str, str] | None:
        model, provider = self._parse_model(self._session_model(session))
        return {"id": model, "providerID": provider or "opencode"} if model else None

    def _v2_prepare(self, entry: _ManagedTurn, session: Session) -> None:
        from src.control.turn_queue import OwnershipConflictError

        if self._v2_inbox(entry.key, entry.oc_session_id) != []:
            raise OwnershipConflictError("OpenCode cannot prove an empty inbox before starting a turn")
        model = self._v2_model(session)
        if model is not None and entry.target_model != model:
            _, err = self._http(entry.key, "POST", self._session_route(entry.oc_session_id) + "/model",
                                {"model": model}, timeout=5)
            if err:
                raise OwnershipConflictError("OpenCode could not select the requested session model")

    def _v2_checkpoint(self, entry: _ManagedTurn) -> str:
        from src.control.turn_queue import OwnershipConflictError

        route = self._session_route(entry.oc_session_id)
        page, err = self._http(entry.key, "GET", f"{route}/message?order=desc&limit=1", timeout=5)
        data = page.get("data") if isinstance(page, dict) else None
        if not err and isinstance(data, list):
            if not data:
                return ""
            if len(data) == 1 and isinstance(data[0], dict):
                identity = data[0].get("id")
                if isinstance(identity, str) and identity:
                    return identity
        raise OwnershipConflictError("OpenCode could not read the native admission checkpoint")

    def _submit_v2(self, entry: _ManagedTurn, message: str, turn: TurnControl) -> str | None:
        from src.control.turn_queue import RecoveryRequiredError

        operation = "compact" if entry.kind == "compaction" else "prompt"
        body: dict[str, Any] = {"id": entry.message_id}
        if operation == "prompt":
            body.update(text=message, metadata={OWNER_KEY: entry.turn_uuid}, delivery="queue")
        route = f"{self._session_route(entry.oc_session_id)}/{operation}"
        data, err = self._http(entry.key, "POST", route, body,
                               timeout=min(self._MANAGED_ACK_TIMEOUT_SEC, max(1, int(turn.remaining()))))
        if not err and isinstance(data, dict) and self._v2_owned_item(entry, data.get("data"), pending=True):
            return None
        # A conflict or ambiguous transport response is reconciled against the
        # same ID. A mutation is never retried behind the carrier's back.
        status = _http_status(err)
        for attempt in range(self._MANAGED_RECONCILE_TRIES):
            exists = self._v2_exists(entry)
            if exists is True:
                return None
            if exists is False and status in (400, 401, 403, 404):
                return "OpenCode rejected the managed input before admission."
            if turn.expired() or attempt + 1 == self._MANAGED_RECONCILE_TRIES:
                break
            time.sleep(self._MANAGED_POLL_SEC)
        raise RecoveryRequiredError("OpenCode could not verify admission of the owned native input")

    def _v2_history(self, entry: _ManagedTurn) -> NativeOutcome | None:
        route = self._session_route(entry.oc_session_id)
        data, err = self._http(entry.key, "GET", f"{route}/message?order=desc&limit={HISTORY_LIMIT}", timeout=5)
        if err:
            return None
        if not entry.predecessor and isinstance(data, dict):
            messages, cursor = data.get("data"), data.get("cursor")
            following = cursor.get("next") if isinstance(cursor, dict) else None
            if (isinstance(messages, list) and messages and isinstance(messages[-1], dict)
                    and messages[-1].get("id") == entry.message_id and isinstance(following, str) and following):
                # V2.4.2 can emit a next cursor even at the oldest message.
                # Follow it to prove the admission checkpoint was empty.
                tail, err = self._http(entry.key, "GET",
                                       f"{route}/message?cursor={quote(following, safe='')}&limit=1", timeout=5)
                if err or not isinstance(tail, dict) or tail.get("data") != []:
                    raise InvalidTranscript("OpenCode could not prove an empty admission checkpoint")
                data = {**data, "cursor": {**cursor, "next": None}}
        return native_outcome(data, entry.message_id, entry.turn_uuid,
                              compaction=entry.kind == "compaction", predecessor=entry.predecessor)

    def _await_v2_reply(self, entry: _ManagedTurn, turn: TurnControl) -> NativeOutcome:
        from src.control.turn_queue import RecoveryRequiredError

        while not entry.forgotten:
            expiry = turn.expired()
            if expiry:
                raise RecoveryRequiredError(f"OpenCode managed turn {expiry} without a provable result")
            if not self._base_urls.get(entry.key):
                raise RecoveryRequiredError("OpenCode server disconnected before a provable result")
            if entry.cancel_armed and not entry.cancel_delivered:
                self._abort_if_ours(entry)
            try:
                outcome = self._v2_history(entry)
            except InvalidTranscript as exc:
                raise RecoveryRequiredError(str(exc)) from exc
            if outcome is not None and outcome.state == "completed":
                return outcome
            time.sleep(self._MANAGED_POLL_SEC)
        raise RecoveryRequiredError("OpenCode managed attempt is already resolved by the carrier")

    def _v2_result(self, outcome: NativeOutcome, session: Session, oc_id: str, elapsed: float,
                   telemetry_context: Any, telemetry_sink: Any, *, recovering: bool = False) -> ExecutionResult:
        terminal = outcome.terminal or {}
        usage_steps = (*outcome.assistants, outcome.compaction) if outcome.compaction else outcome.assistants
        usage = _v2_token_total(usage_steps)
        raw = json.dumps({"type": "step_finish", "tokens": usage}) + "\n" if usage else ""
        if outcome.compaction is not None:
            self._emit_usage(telemetry_context, telemetry_sink, outcome.compaction)
        for index, step in enumerate(outcome.assistants, 1):
            self._emit_usage(telemetry_context, telemetry_sink, step, sequence=index)

        parts: list[dict] = []
        for step in outcome.assistants:
            content = step.get("content")
            if isinstance(content, list):
                parts.extend(part for part in content if isinstance(part, dict) and part.get("type") == "text"
                             and isinstance(part.get("text"), str))
        last = outcome.assistants[-1] if outcome.assistants else {}
        compact_error = (outcome.compaction or {}).get("status") == "failed"
        if terminal.get("outcome") == "succeeded" and not compact_error:
            if outcome.compaction is not None:
                return ExecutionResult(True, "", backend_session_id=oc_id, execution_time=elapsed, raw_stdout=raw)
            result = self._turn_result(
                {"info": last, "parts": [*parts, {"type": "step-finish", "reason": last.get("finish")}]},
                "" if recovering else session.repo_path, oc_id, elapsed, None, None,
            )
            result.raw_stdout = raw
            return result
        output, _, _ = self._parse_message_response({"parts": parts})
        error = terminal.get("error") or (outcome.compaction or {}).get("error") or last.get("error") or {}
        detail = error.get("message") if isinstance(error, dict) else None
        cancelled = terminal.get("outcome") == "interrupted"
        return ExecutionResult(
            False, output, backend_session_id=oc_id, execution_time=elapsed,
            errors=[str(detail or ("OpenCode interrupted the turn." if cancelled else "OpenCode execution failed."))],
            error_class="cancelled" if cancelled else "provider_error", raw_stdout=raw,
        )

    def _v2_activity(self, event: dict, oc_id: str, turn: TurnControl, context: Any,
                     sink: Any, state: dict) -> None:
        data, name = event.get("data"), event.get("type")
        if not isinstance(data, dict) or data.get("sessionID") != oc_id or not isinstance(name, str):
            return
        if name.startswith(("session.step.", "session.text.", "session.reasoning.", "session.tool.",
                            "session.compaction.")):
            turn.touch()
        category = {
            "session.text.delta": "writing",
            "session.tool.called": "tool_started",
            "session.tool.success": "tool_completed",
            "session.tool.failed": "tool_completed",
            "permission.asked": "waiting_permission",
            "session.execution.succeeded": "finished",
        }.get(name)
        call_id = data.get("id")
        if isinstance(call_id, str):
            names = state.setdefault("v2_tool_names", {})
            if name == "session.tool.input.started" and isinstance(data.get("name"), str) and len(names) < 512:
                names[call_id] = re.sub(r"[^A-Za-z0-9_.:-]", "_", data["name"])[:60]
            tool_state = {"session.tool.called": "running", "session.tool.success": "completed",
                          "session.tool.failed": "error"}.get(name)
            if tool_state:
                self._emit_tool_telemetry(context, sink, names.get(call_id, "tool"), call_id, tool_state, state)
        if category and state.get("v2_activity") != category:
            from src.core.activity import publish_activity

            publish_activity(session_id=getattr(context, "session_id", None), task_id=getattr(context, "turn_id", None),
                             category=category)
            state["v2_activity"] = category

    def _submit(self, entry: _ManagedTurn, session: Session, message: str) -> Optional[str]:
        """POST prompt_async under our deterministic id. A lost/failed ack is
        reconciled by that id; never resubmitted, never aborted. Returns a
        refusal message iff OpenCode definitively rejected the request (4xx and
        our id is provably not recorded) — nothing ran, so it is a plain
        failure, not recovery."""
        from src.control.turn_queue import RecoveryRequiredError

        body: Dict[str, Any] = {"parts": [{"type": "text", "text": message}], "messageID": entry.message_id}
        model_id, provider_id = self._parse_model(self._session_model(session))
        if model_id:
            body["model"] = {"providerID": provider_id or "opencode", "modelID": model_id}
        _, err = self._http(entry.key, "POST", f"/session/{entry.oc_session_id}/prompt_async", body,
                            timeout=self._MANAGED_ACK_TIMEOUT_SEC)
        if not err:
            return None
        code = _http_status(err)
        if code is not None and 400 <= code < 500 and code not in (408, 429):
            # Definitive refusal of the request itself (nothing recorded).
            if self._message_exists(entry.key, entry.oc_session_id, entry.message_id) is False:
                return f"OpenCode refused the managed prompt: {err}"
        for attempt in range(max(1, self._MANAGED_RECONCILE_TRIES)):
            if self._message_exists(entry.key, entry.oc_session_id, entry.message_id):
                return None
            if attempt + 1 < self._MANAGED_RECONCILE_TRIES:
                time.sleep(self._MANAGED_POLL_SEC)
        raise RecoveryRequiredError(f"OpenCode prompt acceptance is ambiguous ({err}); "
                                    "message id not found in native history")

    def _await_reply(self, entry: _ManagedTurn, turn: TurnControl) -> Dict[str, Any]:
        """Wait for OUR terminal reply. Returns the correlated assistant message
        (``{}`` ⇒ our turn ended without one). The turn is given up on only when
        ``turn.expired()`` is non-empty — no native progress for the stall window
        (the event reader ``turn.touch()``es every native event, so a long but
        working turn is never cut off) or the hard cap / lost server ⇒ typed
        recovery; the native turn is never interrupted for it."""
        from src.control.turn_queue import RecoveryRequiredError

        key, oc_id, mid = entry.key, entry.oc_session_id, entry.message_id
        idle_polls = 0
        while True:
            if entry.forgotten:
                return {}  # [m4] terminal server-side: nothing to deliver
            if entry.cancel_armed and not entry.cancel_delivered:
                self._abort_if_ours(entry)
            expiry = turn.expired()
            if expiry:
                raise RecoveryRequiredError(f"OpenCode managed turn {expiry} "
                                            f"({'no native progress' if expiry == 'stalled' else 'hard cap'}) "
                                            "without a terminal reply")
            status = self._native_status(key, oc_id)
            if status is None:
                if not self._base_urls.get(key):
                    raise RecoveryRequiredError("OpenCode server was lost mid-turn; outcome unknown")
            elif status == "busy":
                idle_polls = 0
            else:
                history, herr = self._http(key, "GET", f"/session/{oc_id}/message?limit=100", timeout=10)
                if not herr:
                    response = self._find_correlated_response(history, mid)
                    if response:
                        return response
                    exists = self._message_exists(key, oc_id, mid)
                    if exists:
                        idle_polls += 1
                        if idle_polls >= self._MANAGED_IDLE_GRACE_POLLS:
                            # Idle long enough: the latest correlated step is all there is.
                            return self._find_correlated_response(history, mid, terminal_only=False)
                    elif exists is False and time.monotonic() - entry.submitted_at > self._MANAGED_ABSENT_GRACE_SEC:
                        raise RecoveryRequiredError("OpenCode never recorded the managed prompt")
            time.sleep(self._MANAGED_POLL_SEC)

    def _managed_compaction_body(self, entry: _ManagedTurn, session: Session, turn: TurnControl,
                                 start: float) -> ExecutionResult:
        from src.control.turn_queue import RecoveryRequiredError

        early = self._managed_native_session(entry, session, start)
        if early is not None:
            return early
        key, oc_id = entry.key, entry.oc_session_id
        model_id, provider_id = self._parse_model(self._session_model(session))
        if not provider_id or not model_id:
            providers, perr = self._http(key, "GET", "/config/providers", timeout=10)
            defaults = providers.get("default") if isinstance(providers, dict) else None
            if not perr and isinstance(defaults, dict) and defaults:
                provider_id, model_id = next(iter(defaults.items()))
        if not provider_id or not model_id:
            return ExecutionResult(False, "", backend_session_id=oc_id,
                errors=["OpenCode has no selected or configured default model for native compaction."],
                error_class="model_unavailable", execution_time=time.time() - start)
        self._managed_reserve(entry)
        lock = self._managed_acquire(session)
        try:
            history, herr = self._http(key, "GET", f"/session/{oc_id}/message?limit=100", timeout=10)
            if herr or not isinstance(history, list):
                from src.control.turn_queue import OwnershipConflictError
                raise OwnershipConflictError("could not snapshot native history before compaction")
            entry.known_ids = [str((m.get("info") or {}).get("id")) for m in history if isinstance(m, dict)]
            self._managed_presubmit(entry, turn)
            if entry.cancel_armed:
                return ExecutionResult(False, "", backend_session_id=oc_id,
                                       errors=["Managed compaction cancelled before submission."],
                                       error_class="cancelled", execution_time=time.time() - start)
            with self._lock:
                entry.phase = "submitted"
                entry.submitted_at = time.monotonic()
            # One compaction; its socket timeout is turn.remaining() (streams no
            # progress), never a config wall clock.
            summarized, err = self._http(key, "POST", f"/session/{oc_id}/summarize",
                                         {"providerID": provider_id, "modelID": model_id},
                                         timeout=max(1, int(turn.remaining())))
            if entry.cancel_delivered:
                return ExecutionResult(False, "", backend_session_id=oc_id,
                                       errors=["OpenCode managed compaction cancelled."],
                                       error_class="cancelled", execution_time=time.time() - start)
            if err or summarized is False:
                # Synchronous call with server-chosen ids: a failed/lost
                # response is not attributable (it may have compacted).
                raise RecoveryRequiredError(f"OpenCode compaction outcome is ambiguous: "
                                            f"{err or 'summarize returned false'}")
            return ExecutionResult(True, "", backend_session_id=oc_id, execution_time=time.time() - start)
        finally:
            self._managed_release(lock)

    # -- native probes --------------------------------------------------- #
    def _native_status(self, key: str, oc_id: str) -> Optional[str]:
        """``idle`` / ``busy`` from ``GET /session/status`` (an absent entry is
        idle on opencode 1.18.x); ``None`` when unknown/unreachable."""
        if not key or not oc_id or not self._base_urls.get(key):
            return None
        if self._v2_data is not None:
            active, err = self._http(key, "GET", "/api/session/active", timeout=5)
            data = active.get("data") if isinstance(active, dict) else None
            if err or not isinstance(data, dict) or any(not isinstance(item, dict) for item in data.values()):
                return None
            return "busy" if oc_id in data else "idle"
        states, err = self._http(key, "GET", "/session/status", timeout=5)
        if err or not isinstance(states, dict):
            return None
        status = states.get(oc_id)
        if status is None:
            return "idle"
        state = status.get("type") if isinstance(status, dict) else status
        return "idle" if state == "idle" else "busy"

    def _message_exists(self, key: str, oc_id: str, message_id: str) -> Optional[bool]:
        info, err = self._http(key, "GET", f"/session/{oc_id}/message/{message_id}", timeout=10)
        if not err:
            got = (info.get("info") or {}).get("id") if isinstance(info, dict) else None
            return got == message_id
        return False if _http_status(err) == 404 else None

    def _latest_user(self, history: Any) -> Optional[Dict[str, Any]]:
        """OpenCode's own "latest user message" order: time.created, then id."""
        users = [m for m in history if isinstance(m, dict) and isinstance(m.get("info"), dict)
                 and m["info"].get("role") == "user"] if isinstance(history, list) else []
        if not users:
            return None
        return max(users, key=lambda m: ((m["info"].get("time") or {}).get("created") or 0,
                                         str(m["info"].get("id") or "")))

    def _running_is_ours(self, entry: _ManagedTurn) -> Optional[bool]:
        """True iff the session is busy AND its latest user message is ours;
        False when busy with someone else's message; None when not running/unknown."""
        if self._native_status(entry.key, entry.oc_session_id) != "busy":
            return None
        if self._v2_data is not None:
            try:
                outcome = self._v2_history(entry)
                return True if outcome is not None and outcome.state == "running" else None
            except InvalidTranscript:
                return False
        history, err = self._http(entry.key, "GET", f"/session/{entry.oc_session_id}/message?limit=20", timeout=10)
        latest = None if err else self._latest_user(history)
        if latest is None:
            return None
        latest_id = str(latest["info"].get("id") or "")
        if entry.message_id:
            return latest_id == entry.message_id
        is_compaction = any(isinstance(p, dict) and p.get("type") == "compaction" for p in latest.get("parts") or [])
        return is_compaction and latest_id not in entry.known_ids

    def _abort_if_ours(self, entry: _ManagedTurn) -> Optional[bool]:
        """Deliver the session-wide abort ONLY while our message is the running
        one. Returns True (delivered), False (another message runs), None (ours
        is not running yet / unknown — stays armed)."""
        ours = self._running_is_ours(entry)
        if not ours:
            return ours
        route = self._session_route(entry.oc_session_id)
        v2 = self._v2_data is not None
        reply, err = self._http(entry.key, "POST", f"{route}/interrupt?resume=false" if v2 else f"{route}/abort", timeout=5)
        if err or (v2 and (not isinstance(reply, dict) or reply.get("interrupted") is not True)):
            return None
        with self._lock:
            entry.cancel_delivered = True
        return True

    def _entry_in_flight(self, entry: _ManagedTurn) -> Optional[bool]:
        """Is a HELD attempt's native work still running? A gone server process
        proves it stopped (OpenCode runs turns in-process); otherwise status +
        history decide; unknown ⇒ None."""
        if entry.server_identity and process_gone_proof(entry.server_identity):
            return False
        status = self._native_status(entry.key, entry.oc_session_id)
        if status is None:
            return None
        if status == "busy":
            return True
        if self._v2_data is not None:
            return self._v2_inbox(entry.key, entry.oc_session_id) != []
        if entry.kind == "compaction" or not entry.message_id:
            return False
        exists = self._message_exists(entry.key, entry.oc_session_id, entry.message_id)
        if exists is None:
            return None
        if exists:
            return False
        return time.monotonic() - entry.submitted_at < self._MANAGED_ABSENT_GRACE_SEC

    def is_quiescent(self, session: Session) -> bool:
        """No native work for ``session`` is in flight: no running local attempt,
        every held attempt natively resolved, and the native session idle.
        Unknown / unreachable ⇒ False. No native session at all ⇒ True."""
        sid = session.session_id or ""
        with self._lock:
            entries = [e for e in self._managed.values() if e.session_id == sid]
            known = self._native.get(sid)
        for e in entries:
            if e.phase != "held" or e.late_pending or self._entry_in_flight(e) is not False:
                return False
        oc_id = session.backend_session_id or (known[1] if known else "")
        if not oc_id:
            return True
        key = self._server_key(session.repo_path) if session.repo_path else (known[0] if known else "")
        if not key:
            return False
        if self._v2_data is not None:
            # The carrier checks quiescence before calling resume. A cold V2
            # worker must open its fenced store to inspect an existing session.
            if self._ensure_server(key, session.repo_path):
                return False
            return self._native_status(key, oc_id) == "idle" and self._v2_inbox(key, oc_id) == []
        if not self._base_urls.get(key):
            # Without a live V1 server for this repo, native state is unknown.
            return False
        return self._native_status(key, oc_id) == "idle"

    def forget_turn(self, session: Session, turn_uuid: str) -> bool:
        """Drop a HELD attempt (or an armed cancel) the carrier learned is
        terminal server-side. An attempt whose call is still running here is
        not dropped — its own waiter ends it (reply / deadline)."""
        with self._lock:
            entry = self._managed.get(turn_uuid)
            dropped = entry is not None and entry.phase == "held"
            if dropped:
                entry.forgotten = True
                self._managed.pop(turn_uuid, None)
            armed = turn_uuid in self._armed_cancels
            self._armed_cancels.discard(turn_uuid)
        return dropped or armed



    def _turn_result(
        self, response: Dict[str, Any], cwd: str, oc_session_id: str, elapsed: float,
        telemetry_context: Any, telemetry_sink: Any,
    ) -> ExecutionResult:
        """Build the ExecutionResult for a terminal correlated OpenCode reply."""
        output, errors, finish = self._parse_message_response(response)

        if finish in ("stop", "tool-calls"):
            success = not errors
        elif finish == "unknown":
            # Truncated but partial output was returned — treat as success so the
            # user sees the partial answer (truncation note already appended in parser).
            success = not errors
        else:
            # finish="" → no step-finish part at all, malformed/empty response.
            errors.append(f"Generation ended with unexpected finish reason: {finish!r}")
            success = False

        # Collect git diff
        files_modified: List[str] = []
        git_diff_stat = ""
        git_diff = ""
        if cwd:
            files_modified = _git_changed_files(cwd)
            git_diff_stat = _run_git(cwd, ["diff", "--stat", "HEAD"]) or ""
            git_diff = _run_git(cwd, ["diff", "HEAD"]) or ""

        # Suspect-run / dead-end detection (mirrors the CLI backend): a clean
        # finish that only announced intent after a permission block, with NO
        # files changed, is a dead-end rather than a success. The files-modified
        # check makes this safe — a run that did real work is never flagged.
        result_error_class = ""
        if success and finish != "stop" and not files_modified and not git_diff.strip():
            try:
                blocked = _detect_permission_block(json.dumps(response), "")
            except Exception:
                blocked = ""
            if blocked and _looks_intent_only(output):
                success = False
                result_error_class = "permission_block"
                errors.append(
                    "OpenCode stopped early on an auto-rejected permission "
                    f"({blocked}) with only intent-only text and no file changes. "
                    "This is a dead-end, not a success. Widen the opencode "
                    "permission/allowed paths or keep actions inside the repo."
                )

        parsed_output: Dict[str, Any] = {
            "git_diff_stat": git_diff_stat,
            "git_diff": git_diff,
            "tokens": response.get("info", {}).get("tokens"),
            "cost": response.get("info", {}).get("cost"),
            "finish": finish,
        }
        self._emit_usage(telemetry_context, telemetry_sink, response.get("info", {}))

        # Auto-commit so the working tree is clean for the next run.
        if success and cwd and files_modified:
            _auto_commit(cwd, oc_session_id)
            files_modified = []  # consumed by the commit

        return ExecutionResult(
            success=success,
            output=output,
            backend_session_id=oc_session_id,
            errors=errors,
            execution_time=elapsed,
            files_modified=files_modified,
            parsed_output=parsed_output,
            error_class=result_error_class,
        )

    def _read_activity_events(
        self, key: str, oc_session_id: str, telemetry_context: Any, telemetry_sink: Any,
        stop: threading.Event, ready: threading.Event, turn: TurnControl,
        reader_state: Dict[str, Any],
    ) -> None:
        """Read bounded OpenCode SSE frames and forward only safe structural
        labels. Every native event of OUR turn calls ``turn.touch()`` so a long
        but working turn is never given up on (its stall clock keeps resetting);
        ``reader_state`` carries the tool-telemetry bookkeeping."""
        base_url = self._base_urls.get(key, "")
        if not base_url:
            return
        last_activity: tuple[str, str] | None = None
        try:
            while not stop.is_set():
                v2 = self._v2_data is not None
                request = urllib.request.Request(base_url + ("/api/event" if v2 else "/event"),
                                                 headers={"Accept": "text/event-stream"})
                try:
                    with self._open_url(request, timeout=1) as response:
                        ready.set()
                        while not stop.is_set():
                            line = response.readline(262145)
                            if len(line) > 262144:
                                reader_state["error"] = "OpenCode event stream malformed: frame exceeds 256 KiB."
                                return
                            if not line:
                                break
                            if not line.startswith(b"data:"):
                                continue
                            raw = line[5:].strip()
                            if len(raw) > 262144:
                                reader_state["error"] = "OpenCode event stream malformed: payload exceeds 256 KiB."
                                return
                            try:
                                envelope = json.loads(raw)
                            except (UnicodeDecodeError, json.JSONDecodeError):
                                reader_state["error"] = "OpenCode event stream malformed: invalid JSON."
                                return
                            event = envelope.get("payload", envelope) if isinstance(envelope, dict) else {}
                            if not isinstance(event, dict):
                                reader_state["error"] = "OpenCode event stream malformed: payload is not an object."
                                return
                            if v2:
                                self._v2_activity(event, oc_session_id, turn, telemetry_context,
                                                  telemetry_sink, reader_state)
                                continue
                            props = event.get("properties") or {}
                            if not isinstance(props, dict):
                                reader_state["error"] = "OpenCode event stream malformed: event properties are not an object."
                                return
                            raw_part = props.get("part")
                            native_id = props.get("sessionID") or props.get("sessionId")
                            if not native_id and isinstance(raw_part, dict):
                                native_id = raw_part.get("sessionID")
                            if native_id != oc_session_id:
                                continue
                            if raw_part is not None and not isinstance(raw_part, dict):
                                reader_state["error"] = "OpenCode event stream malformed: message part is not an object."
                                return
                            part = raw_part or {}
                            name = event.get("type", "")
                            if not isinstance(name, str) or not name:
                                reader_state["error"] = "OpenCode event stream malformed: missing event type."
                                return
                            activity_category = ""
                            activity_tool = ""
                            if name == "session.status":
                                status = props.get("status") or {}
                                if not isinstance(status, dict):
                                    reader_state["error"] = "OpenCode event stream malformed: session status is not an object."
                                    return
                                activity_category = "backend_busy" if status.get("type") == "busy" else ""
                            elif name == "message.part.updated":
                                if part.get("type") == "tool":
                                    tool = part.get("tool", "tool")
                                    safe_tool = re.sub(r"[^A-Za-z0-9_.:-]", "_", str(tool))[:60] or "tool"
                                    state = part.get("state") or {}
                                    if not isinstance(state, dict):
                                        reader_state["error"] = "OpenCode event stream malformed: tool state is not an object."
                                        return
                                    tool_status = state.get("status")
                                    activity_tool = {
                                        "bash": "Bash", "read": "Read", "edit": "Edit",
                                        "write": "Write", "glob": "Glob", "grep": "Grep",
                                        "task": "Task", "websearch": "WebSearch",
                                        "webfetch": "WebFetch", "notebookedit": "NotebookEdit",
                                    }.get(str(tool).casefold(), "")
                                    activity_category = (
                                        "tool_started" if tool_status in ("running", "pending")
                                        else "tool_completed" if tool_status in ("completed", "error")
                                        else ""
                                    )
                                    self._emit_tool_telemetry(telemetry_context, telemetry_sink, safe_tool,
                                        str(part.get("callID") or part.get("id") or ""), tool_status, reader_state)
                                elif part.get("type") == "text":
                                    activity_category = "writing"
                            elif name == "session.idle":
                                activity_category = "finished"
                            elif name == "permission.asked":
                                activity_category = "waiting_permission"
                            elif name == "session.error":
                                reader_state["error"] = "OpenCode reported a session error."
                            if name == "message.part.updated":
                                # Any streamed part of OUR session (text, reasoning, a tool
                                # starting / streaming output / finishing) is native progress.
                                turn.touch()
                            activity_key = (activity_category, activity_tool)
                            if activity_category and activity_key != last_activity:
                                from src.core.activity import publish_activity
                                publish_activity(
                                    session_id=getattr(telemetry_context, "session_id", None),
                                    task_id=getattr(telemetry_context, "turn_id", None),
                                    category=activity_category,
                                    tool=activity_tool or None,
                                )
                                last_activity = activity_key
                    if not stop.wait(0.1):
                        continue
                except (TimeoutError, socket.timeout, OSError, urllib.error.URLError):
                    if stop.wait(0.1):
                        break
        except Exception:
            # Status and history reconciliation remain the source of truth for
            # completion; activity transport cannot produce a successful result.
            pass
    def _find_correlated_response(self, history: Any, message_id: str, *,
                                  terminal_only: bool = True) -> Dict[str, Any]:
        """Select only the assistant result explicitly parented to this request.

        ``terminal_only``: skip a reply still being generated (no
        ``time.completed``) or a finished intermediate ``tool-calls`` step —
        ``/session/status`` can read idle while either is the latest message."""
        if not isinstance(history, list):
            return {}
        for item in reversed(history[-100:]):
            if not isinstance(item, dict):
                continue
            info = item.get("info") or {}
            if (info.get("role") == "assistant" and
                    (info.get("parentID") or info.get("parentId")) == message_id):
                if terminal_only and not info.get("error"):
                    steps = [p.get("reason") for p in item.get("parts") or []
                             if isinstance(p, dict) and p.get("type") == "step-finish"]
                    done = (info.get("time") or {}).get("completed") or steps
                    finish = info.get("finish") or (steps[-1] if steps else "")
                    if not done or finish == "tool-calls":
                        return {}
                return item
        return {}

    def _emit_tool_telemetry(
        self, context: Any, sink: Any, tool_name: str, tool_call_id: str, state: Any,
        progress: Dict[str, Any],
    ) -> None:
        if context is None or sink is None or not tool_call_id or state not in ("running", "completed", "error"):
            return
        from src.core.telemetry import EMITTER_PROCESS_INSTANCE_ID, build_event
        statuses = progress.setdefault("tool_status", {})
        now = time.monotonic()
        key = tool_call_id
        sequence_by_id = progress.setdefault("tool_sequence_by_id", {})
        completed = progress.setdefault("completed_tools", set())
        if state == "running":
            if key in statuses or key in completed:
                return
            if int(progress.get("tool_sequence", 0)) >= 512:
                return
            sequence = int(progress.get("tool_sequence", 0)) + 1
            progress["tool_sequence"] = sequence
            statuses[key] = now
            sequence_by_id[key] = sequence
            event_name = "tool.call.started"
            attrs = {"tool_name": tool_name, "tool_category": "other", "sequence": sequence}
        else:
            if key in completed:
                return
            if int(progress.get("tool_terminal_count", 0)) >= 512:
                return
            sequence = sequence_by_id.pop(key, int(progress.get("tool_sequence", 0)) + 1)
            started = statuses.pop(key, now)
            completed.add(key)
            progress["tool_terminal_count"] = int(progress.get("tool_terminal_count", 0)) + 1
            event_name = "tool.call.failed" if state == "error" else "tool.call.completed"
            attrs = {"tool_name": tool_name, "tool_category": "other", "sequence": sequence,
                     "duration_ms": max(0, int((now - started) * 1000))}
            if event_name == "tool.call.failed":
                attrs["error_code"] = "tool_error"
            else:
                attrs["status"] = "success"
        try:
            event = build_event(event_name, turn_id=context.turn_id, node_id=context.node_id,
                emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID, source="backend",
                invocation_id=context.invocation_id, tool_call_id=tool_call_id or None,
                backend="opencode-server", model=context.model, attributes=attrs)
            sink.emit(event)
        except Exception:
            logger.warning("event=opencode_telemetry_emit_failed")

    def _emit_usage(self, context: Any, sink: Any, info: Any, *, sequence: int = 1) -> None:
        if context is None or sink is None:
            return
        from src.core.telemetry import EMITTER_PROCESS_INSTANCE_ID, build_event
        tokens = info.get("tokens") if isinstance(info, dict) else None
        if not isinstance(tokens, dict) or not any(
            isinstance(tokens.get(key), int) and tokens.get(key) >= 0 for key in ("input", "output")
        ):
            try:
                sink.emit(build_event("telemetry.coverage", turn_id=context.turn_id,
                    node_id=context.node_id, emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID,
                    source="backend", invocation_id=context.invocation_id, backend="opencode-server",
                    model=context.model, attributes={"area": "usage", "coverage": "unavailable",
                    "reason_code": "opencode_message_tokens_missing",
                    "adapter_version": "opencode-server-v2" if self._v2_data is not None else "opencode-server-v1"}))
            except Exception:
                logger.warning("event=opencode_telemetry_emit_failed")
            return
        attrs = {
            "sequence": sequence,
            "input_tokens": tokens.get("input"),
            "output_tokens": tokens.get("output"),
            "cache_read_tokens": tokens.get("cache", {}).get("read") if isinstance(tokens.get("cache"), dict) else None,
            "cache_creation_tokens": tokens.get("cache", {}).get("write") if isinstance(tokens.get("cache"), dict) else None,
            "input_token_semantics": "unknown",
            "usage_granularity": "request",
            "usage_source": "opencode.message.tokens" if self._v2_data is not None else "opencode.message.info.tokens",
            "usage_coverage": "provider_reported",
        }
        attrs = {key: value for key, value in attrs.items() if value is not None}
        try:
            sink.emit(build_event("model.request.usage", turn_id=context.turn_id,
                node_id=context.node_id, emitter_process_instance_id=EMITTER_PROCESS_INSTANCE_ID,
                source="backend", invocation_id=context.invocation_id,
                backend="opencode-server", model=context.model, attributes=attrs))
        except Exception:
            logger.warning("event=opencode_telemetry_emit_failed")

    @staticmethod
    def _parse_message_response(response: Dict[str, Any]) -> tuple:
        """Return (output_text, errors, finish_reason) from a message POST response."""
        parts = response.get("parts") or []
        text_chunks: List[str] = []
        errors: List[str] = []
        finish = ""

        for part in parts:
            ptype = part.get("type", "")
            if ptype == "text":
                chunk = part.get("text") or ""
                if chunk:
                    text_chunks.append(chunk)
            elif ptype == "step-finish":
                finish = part.get("reason") or ""
            elif ptype == "error":
                msg = part.get("message") or part.get("text") or ""
                if msg:
                    errors.append(msg)

        output = "".join(text_chunks).strip()

        # Detect truncated generation
        if finish == "unknown" and output:
            logger.warning("event=opencode_server_truncated_output finish=%s output_len=%d", finish, len(output))
            output += "\n\n_(Note: response was cut off — OpenCode reported an interrupted generation.)_"

        return output, errors, finish

    # ------------------------------------------------------------------
    # Server lifecycle
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _native_launch_options(self, env: dict) -> Iterator[dict]:
        if self._v2_data is None:
            yield {}
            return
        import fcntl
        import stat

        data = self._v2_data
        default = Path(env.get("XDG_DATA_HOME") or Path.home() / ".local/share").resolve()
        if data == default:
            raise OSError("OpenCode V2 requires a dedicated data directory")
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = data.stat()
        if descriptor.st_uid != os.getuid() or stat.S_IMODE(descriptor.st_mode) & 0o077:
            raise OSError("OpenCode V2 data directory must be private and owned by the worker")
        # Hold the lock in the native process itself. A carrier crash cannot
        # release it while a previous OpenCode server can still mutate the store.
        fd = os.open(data / ".ai-team-opencode.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            password = secrets.token_urlsafe(32)
            self._authorization = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode("ascii")
            env.update(XDG_DATA_HOME=str(data), OPENCODE_PASSWORD=password)
            yield {"pass_fds": (fd,), "start_new_session": True}
        finally:
            os.close(fd)

    def _ensure_server(self, key: str, repo_path: str) -> Optional[str]:
        """Start the per-directory server if not running and verify it responds.

        `opencode serve` has no per-request directory override, so each distinct
        repo directory gets its own server process launched with `cwd=repo_path`.
        Returns error string or None.
        """
        # Cost guard: blocked under test mode unless OpenCode e2e is opted in.
        from src.core.test_guard import assert_live_calls_allowed
        assert_live_calls_allowed("opencode-server")

        # NOTE: deliberately NO auth.json pre-flight here. opencode authenticates
        # via a cached session in opencode.db, so a missing/empty auth.json does
        # NOT mean "logged out" — checking it produces false negatives that block
        # working setups. A genuine auth failure surfaces as an error from the
        # message POST and is handled there.

        with self._lock:
            proc = self._procs.get(key)
            if proc is not None and proc.poll() is None and self._base_urls.get(key):
                return None  # already up

            # Clean up any dead process reference before restarting.
            if proc is not None:
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
                self._procs.pop(key, None)
                self._base_urls.pop(key, None)
                self._release_server_slot_locked(key)

            if not repo_path:
                return "repo_path is required to start an opencode server."

            p = Path(repo_path)
            if not p.exists() or not p.is_dir():
                return f"Repository path does not exist or is not a directory: {repo_path}"

            if not self._server_slots.acquire(blocking=False):
                return "OpenCode server capacity is full (8 repo servers are already resident)."
            self._server_slot_keys.add(key)

            try:
                from config import config as _cfg
                oc_cfg = _cfg.opencode
                host = getattr(oc_cfg, "server_host", "127.0.0.1")
                preferred_port = int(getattr(oc_cfg, "server_port", 4096))
            except Exception:
                host = "127.0.0.1"
                preferred_port = 4096

            v2 = self._v2_data is not None
            if v2:
                host = "127.0.0.1"
            port = _find_free_port(preferred_port)
            cmd = [self._exe, "serve", "--hostname", host, "--port", str(port)]

            logger.info("event=opencode_server_start cmd=%s cwd=%s", cmd, repo_path)
            proc_env = ensure_node_on_path()
            try:
                with self._native_launch_options(proc_env) as launch:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=repo_path,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL if v2 else subprocess.PIPE,
                        env=proc_env,
                        creationflags=_NO_WINDOW,
                        **launch,
                    )
            except Exception as e:
                self._release_server_slot_locked(key)
                return f"Failed to start opencode server: {e}"

            # Register the proc immediately so it is never orphaned if an
            # exception occurs below (terminate_active_processes will find it).
            self._procs[key] = proc

            base_url = f"http://{host}:{port}"

            # Wait up to 15 seconds for the server to accept connections.
            deadline = time.time() + 15
            while time.time() < deadline:
                if proc.poll() is not None:
                    stderr_tail = ""
                    try:
                        stderr_tail = proc.stderr.read(2000).decode(errors="replace").strip()
                    except Exception:
                        pass
                    self._procs.pop(key, None)
                    self._release_server_slot_locked(key)
                    return (
                        f"opencode server process exited immediately (exit={proc.returncode}). "
                        + (f"stderr: {stderr_tail}" if stderr_tail else "No stderr captured.")
                    )
                try:
                    request = urllib.request.Request(base_url + ("/api/info" if v2 else "/global/health"))
                    # Preserve the existing V1 health request and require both the
                    # V2 contract version and our own process identity on loopback.
                    response = self._open_url(request, timeout=1) if v2 else urllib.request.urlopen(request.full_url, timeout=1)
                    with response as resp:
                        health = json.loads(resp.read(4097))
                    ready = isinstance(health, dict) and (
                        health.get("pid") == proc.pid and health.get("version") == V2_VERSION
                        if v2 else health.get("healthy") is True
                    )
                    if not ready:
                        raise RuntimeError("OpenCode health endpoint returned an invalid response")
                    break
                except Exception:
                    time.sleep(0.3)
            else:
                self._procs.pop(key, None)
                terminate_many_popen([proc])
                self._release_server_slot_locked(key)
                return f"OpenCode server readiness timed out on {base_url}."

            self._base_urls[key] = base_url
            logger.info("event=opencode_server_ready url=%s pid=%s cwd=%s", base_url, proc.pid, repo_path)
            return None

    def _release_server_slot_locked(self, key: str) -> None:
        if key in self._server_slot_keys:
            self._server_slot_keys.remove(key)
            self._server_slots.release()

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _http(
        self,
        key: str,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout: int = 300,
    ) -> tuple:
        """Make an HTTP request against the server for `key`. Returns (parsed_json, error_str_or_None).

        Request and response bodies are capped at 8 MiB. Timeouts do not imply
        server death; connection failures do and release the repo server slot
        so a later call may start a fresh process.
        """
        base_url = self._base_urls.get(key, "")
        url = base_url + path
        data = json.dumps(body).encode() if body is not None else None
        if data is not None and len(data) > 8 * 1024 * 1024:
            return {}, f"OpenCode request exceeded 8 MiB ({method} {path})"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._open_url(req, timeout=timeout) as resp:
                declared_size = resp.headers.get("Content-Length")
                if declared_size and int(declared_size) > 8 * 1024 * 1024:
                    return {}, f"OpenCode response exceeded 8 MiB ({method} {path})"
                raw = resp.read(8 * 1024 * 1024 + 1)
                self._refused_since.pop(key, None)
                if len(raw) > 8 * 1024 * 1024:
                    return {}, f"OpenCode response exceeded 8 MiB ({method} {path})"
                if not raw:
                    return {}, None
                return json.loads(raw), None
        except urllib.error.HTTPError as e:
            self._refused_since.pop(key, None)  # the server answered
            if self._v2_data is not None:
                e.close()
                return {}, f"HTTP {e.code} from OpenCode ({method} {path})"
            raw = e.read(8 * 1024 * 1024 + 1)
            try:
                err_body = json.loads(raw)
                msg = err_body.get("data", {}).get("message") or err_body.get("name") or str(e)
            except Exception:
                msg = raw.decode(errors="replace") if raw else str(e)
            return {}, f"HTTP {e.code} from opencode server ({method} {path}): {msg}"
        except (TimeoutError, socket.timeout) as e:
            # A timed-out generation may still be running. Abort it while
            # retaining the server and native session so subsequent turns can
            # resume the same history.
            if method == "POST" and path.endswith("/message"):
                session_id = path.split("/")[-2]
                self._http(key, "POST", f"/session/{session_id}/abort", timeout=5)
            return {}, (
                f"opencode request timed out ({method} {path}) after {timeout}s"
            )
        except (ConnectionRefusedError, ConnectionResetError, OSError) as e:
            # [A82 step 4 rework, m6] A transport error is not proof the SHARED
            # serve is gone — terminating it kills every turn it hosts. A
            # connect-phase timeout (URLError(timeout)) is a timeout; a reset or
            # refusal on a LIVE process is transient (unknown to the caller).
            # Only proven death (the process exited), or a live process that
            # has refused connections for _UNREACHABLE_TERMINATE_SEC (it is not
            # serving: unrecoverable), clears the reference for a restart.
            reason = getattr(e, "reason", e)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                return {}, f"opencode request timed out ({method} {path}) after {timeout}s"
            now = time.monotonic()
            with self._lock:
                proc = self._procs.get(key)
                dead = proc is None or proc.poll() is not None
                refusing = isinstance(reason, ConnectionRefusedError)
                if refusing:
                    # [A82 pre-cutover, m6] Only a CONTINUOUS refusal streak
                    # counts: an earlier refusal older than the window (no
                    # refusal since) is isolated — the streak restarts.
                    last = self._refused_last.get(key)
                    if last is not None and now - last >= self._UNREACHABLE_TERMINATE_SEC:
                        self._refused_since.pop(key, None)
                    self._refused_last[key] = now
                first = self._refused_since.setdefault(key, now) if refusing else None
                wedged = first is not None and now - first >= self._UNREACHABLE_TERMINATE_SEC
                if dead or wedged:
                    self._procs.pop(key, None)
                    self._base_urls.pop(key, None)
                    self._refused_since.pop(key, None)
                    self._release_server_slot_locked(key)
            if not (dead or wedged):
                return {}, f"opencode server unreachable ({method} {path}): {e} — server kept (transient)"
            if proc is not None:
                terminate_many_popen([proc])  # reap an exited group / stop a wedged one
            return {}, f"opencode server unreachable ({method} {path}): {e} — will restart on next call"
        except Exception as e:
            return {}, f"Request failed ({method} {path}): {e}"

    # ------------------------------------------------------------------
    # Helpers to read model/agent from session metadata
    # ------------------------------------------------------------------

    @staticmethod
    def _session_model(session: Session) -> Optional[str]:
        # Resolve via the shared catalog logic: session.model → config default →
        # catalog default.
        try:
            from config.models import resolve_model
            return resolve_model(session)
        except Exception:
            try:
                from config import config as _cfg
                return getattr(_cfg.opencode, "default_model", None) or None
            except Exception:
                return None

    @staticmethod
    def _session_agent(session: Session) -> Optional[str]:
        meta = session.task_history[-1] if session.task_history else {}
        explicit = meta.get("opencode_agent") or None
        if explicit:
            return explicit
        try:
            from config import config as _cfg
            return getattr(_cfg.opencode, "default_agent", None) or None
        except Exception:
            return None

    @staticmethod
    def _parse_model(model_str: Optional[str]) -> tuple:
        """Split 'provider/model' into (model_id, provider_id). Falls back to bare model ID.

        Hardened against malformed input: a string like 'big-pickle/' or '/big-pickle'
        previously yielded an empty model or provider half, which opencode rejects with
        an opaque ProviderModelNotFoundError (HTTP 500). We never emit an empty model_id:
        if the model half is blank, we treat the whole non-empty token as a bare model id.
        """
        if not model_str:
            return None, None
        model_str = model_str.strip()
        if not model_str:
            return None, None
        if "/" in model_str:
            provider, _, model = model_str.partition("/")
            provider = provider.strip()
            model = model.strip()
            if provider and model:
                return model, provider
            # Malformed (one side empty) — recover the non-empty half as a bare model id
            # rather than sending an empty model to the server.
            bare = model or provider
            logger.warning(
                "event=opencode_model_malformed input=%r recovered_model=%r",
                model_str, bare,
            )
            return (bare or None), None
        return model_str, None
