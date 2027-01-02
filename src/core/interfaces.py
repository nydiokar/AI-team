"""
Core interfaces for the Telegram Coding Gateway.
"""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from src.core.turn_liveness import TurnControl


class TaskType(Enum):
    CODE_REVIEW = "code_review"
    SUMMARIZE = "summarize"
    FIX = "fix"
    ANALYZE = "analyze"


class TaskPriority(Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class TaskStatus(Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class Task:
    """Task data structure"""

    id: str
    type: TaskType
    priority: TaskPriority
    status: TaskStatus
    created: str
    title: str
    target_files: list[str]
    prompt: str
    success_criteria: list[str]
    context: str
    metadata: dict[str, Any] = None


@dataclass
class TaskResult:
    """Task execution result"""

    task_id: str
    success: bool
    output: str
    errors: list[str]
    files_modified: list[str]
    execution_time: float
    timestamp: str
    file_changes: list[dict[str, Any]] = None
    # Raw process data for artifact persistence and diagnostics
    raw_stdout: str = ""
    raw_stderr: str = ""
    parsed_output: Any = None
    return_code: int = 0
    usage: dict[str, Any] | None = None
    # Retry metadata (filled by orchestrator)
    retries: int = 0
    error_class: str = ""

    def __post_init__(self):
        if self.file_changes is None:
            self.file_changes = []


@dataclass
class ValidationResult:
    """Validation result"""

    valid: bool
    similarity: float
    entropy: float
    issues: list[str]


class ITaskParser(ABC):
    """Interface for parsing task files"""

    @abstractmethod
    def parse_task_file(self, file_path: str) -> Task:
        """Parse a .task.md file into a Task object"""
        pass

    @abstractmethod
    def validate_task_format(self, file_path: str) -> list[str]:
        """Validate task file format and return errors"""
        pass


class ILlamaMediator(ABC):
    """Interface for local LLAMA integration"""

    @abstractmethod
    def parse_task(self, task_content: str) -> dict[str, Any]:
        """Parse task content using LLAMA"""
        pass

    @abstractmethod
    def create_claude_prompt(self, parsed_task: dict[str, Any]) -> str:
        """Create Claude-optimized prompt"""
        pass

    @abstractmethod
    def summarize_result(self, result: TaskResult, original_task: Task) -> str:
        """Summarize task result for user notification"""
        pass


class IValidationEngine(ABC):
    """Interface for validation operations"""

    @abstractmethod
    def validate_llama_output(
        self, input_text: str, output: str, task_type: TaskType
    ) -> ValidationResult:
        """Validate LLAMA's output for hallucinations"""
        pass

    @abstractmethod
    def validate_task_result(
        self, result: TaskResult, expected_files: list[str]
    ) -> ValidationResult:
        """Validate task execution result"""
        pass


class ITelegramInterface(ABC):
    """Interface for Telegram bot operations"""

    @abstractmethod
    async def notify_completion(self, task_id: str, summary: str, success: bool):
        """Notify user of task completion"""
        pass

    @abstractmethod
    async def notify_error(self, error_message: str):
        """Notify user of system errors"""
        pass

    @abstractmethod
    async def handle_task_command(self, task_description: str) -> str:
        """Handle /task command and return task ID"""
        pass


class IFileWatcher(ABC):
    """Interface for file system monitoring"""

    @abstractmethod
    def start(self, callback):
        """Start watching for new task files"""
        pass

    @abstractmethod
    def stop(self):
        """Stop file watching"""
        pass


class SessionStatus(Enum):
    IDLE = "idle"
    BUSY = "busy"
    AWAITING_INPUT = "awaiting_input"
    ERROR = "error"
    CANCELLED = "cancelled"
    CLOSED = "closed"
    # Affinity fallback (A18) — a session pinned to a remote mesh node whose
    # node is currently offline. Never runs the turn off-host (A11 invariant).
    #   PAUSED_PINNED_NODE_OFFLINE — transient: bounded hold, polling liveness,
    #       within AFFINITY_OFFLINE_GRACE_SEC. Resolves back to BUSY when the
    #       node re-registers, or to PINNED_NODE_OFFLINE when the grace expires.
    #   PINNED_NODE_OFFLINE — honest terminal-but-resumable: grace expired with
    #       the node still down. NOT a bare ERROR; the operator can retry once
    #       the node is back, or re-pin the session to another node.
    PAUSED_PINNED_NODE_OFFLINE = "paused_pinned_node_offline"
    PINNED_NODE_OFFLINE = "pinned_node_offline"


#: ``SessionOrigin.kind`` of the session of one app-run attempt (#475).
APP_RUN_ORIGIN_KIND = "app"


@dataclass(frozen=True)
class SessionOrigin:
    """Transport-neutral tag describing where a session came from.

    Adopted (concept only) from OpenClaw's sessionKey. Descriptive, not a
    routing policy — see docs/COCKPIT_REFACTOR_SPEC.md §B.0. Defaults reproduce
    today's behavior so existing sessions are unchanged.
    """

    channel: str = "telegram"  # "telegram" | "web" | "cli" | future surfaces
    kind: str = "user"  # "user" | "cron" | "subagent" (future workflow)


@dataclass
class Session:
    """Gateway session — maps a Telegram conversation to a backend coding agent session."""

    session_id: str
    backend: str  # "claude" | "codex"
    repo_path: str  # working directory / repo root
    status: SessionStatus
    created_at: str
    updated_at: str
    machine_id: str = ""
    backend_session_id: str = ""  # native session ID returned by the backend
    model: str | None = None  # picked model name; None = use backend default
    effort: str | None = None  # thinking/reasoning effort; None = backend default
    last_task_id: str = ""
    last_artifact_path: str = ""
    last_summary: str = ""
    last_user_message: str = ""
    last_result_summary: str = ""
    last_files_modified: list[str] = None
    telegram_chat_id: int | None = None
    telegram_thread_id: int | None = None
    owner_user_id: int | None = None
    task_history: list[dict[str, Any]] = None  # [{task_id, timestamp, success, execution_time}]
    origin: SessionOrigin | None = None  # where the session came from; defaults telegram/user

    # Driver state (P0 replacement engine)
    driver_type: str = ""  # "sdk" | "print_resume" | "" (unknown/legacy)
    driver_status: str = ""  # "live" | "lost" | "closed" | ""
    cache_health: str = "unknown"  # "unknown" | "healthy" | "unhealthy"
    cache_unhealthy_count: int = 0
    previous_backend_session_ids: list[str] = None  # history when rolling over

    # [A36] Durable Case affiliation. A session attached to (or opened for) a
    # managed Case carries its flow_run_id + role here so membership survives
    # across turns — set on attach/open, cleared on Case close (A37). None ⇒ the
    # session is standalone (Pattern A: many Tasks, no Case).
    current_case_id: str | None = None
    case_role: str | None = None  # "manager" | "worker" | "reviewer"

    # [Worker role] EXPLICIT, opt-in role-boot signal — distinct from `case_role`.
    # Set at session-create time by dispatch_worker(role='worker'); read by the
    # driver's _role_boot to load worker.md + worker tools. It is SEPARATE from
    # `case_role` on purpose: every Case-joined worker already carries
    # case_role='worker' and must stay tier-0 (role-less). Only this field opts a
    # worker into a role-ful boot. None ⇒ byte-identical legacy default.
    role_boot: str | None = None  # "worker" | None

    # Access level (#475): what the engine may touch. Fixed at create time. None
    # is an ordinary session with full access; read it only through
    # ``src.core.access.parse_access``, which refuses anything it cannot read.
    access: str | None = None
    access_read_root: str | None = None  # the folder of level "read"

    # [Session-fork] Session→session lineage. When a session is forked (continue a
    # stalled thread as a fresh session), the new session records the id of the one
    # it continues here. Purely a SESSION-axis pointer for a navigable thread — it
    # is INDEPENDENT of Case membership (current_case_id/case_role) and behavioral
    # role (role_boot), so a fork never collides with Manager/Worker semantics.
    # INSERT-seeded at create time, read-only after. None ⇒ not a continuation.
    continued_from: str | None = None

    # Operator keep marker. This is intentionally NOT mesh affinity pinning
    # (`machine_id`); it only records that the operator wants this session easy to
    # find later, with a note explaining why.
    keep_pinned: bool = False
    keep_note: str = ""

    # The stored record this object was read from. SessionStore.save compares against
    # it, so a save writes only what its caller changed. Never persisted or copied.
    loaded_row: dict[str, Any] | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self):
        if self.last_files_modified is None:
            self.last_files_modified = []
        if self.task_history is None:
            self.task_history = []
        if self.origin is None:
            self.origin = SessionOrigin()
        if self.previous_backend_session_ids is None:
            self.previous_backend_session_ids = []


@dataclass
class ExecutionTelemetry:
    """Bounded telemetry summary returned alongside a backend result."""

    invocation_id: str
    events: list[dict[str, Any]] = field(default_factory=list)
    coverage: dict[str, str] = field(default_factory=dict)


@dataclass
class ExecutionResult:
    """Result returned by a CodingBackend after one turn."""

    success: bool
    output: str
    backend_session_id: str = ""  # native session ID to store for next resume
    files_modified: list[str] = None
    errors: list[str] = None
    execution_time: float = 0.0
    raw_stdout: str = ""
    raw_stderr: str = ""
    parsed_output: Any = None
    return_code: int = 0
    file_changes: list[dict[str, Any]] = None
    error_class: str = ""  # categorised failure reason, e.g. "permission_block"
    telemetry: ExecutionTelemetry | None = None

    def __post_init__(self):
        if self.files_modified is None:
            self.files_modified = []
        if self.file_changes is None:
            self.file_changes = []
        if self.errors is None:
            self.errors = []


class CodingBackend(ABC):
    """Protocol for coding agent backends (Claude Code, Codex, …)."""

    def access_levels(self, *, unproven: bool = False) -> tuple[str, ...]:
        """The access levels this adapter enforces (#475). A worker advertises
        these, and gives a restricted session only to an adapter that lists its
        level. ``unproven`` adds the levels that still lack a live check. An
        adapter listing a level must refuse to run rather than widen it."""
        return ()

    @abstractmethod
    def create_session(
        self,
        session: "Session",
        *,
        turn: "TurnControl",
        telemetry_context: Any = None,
        telemetry_sink: Any = None,
    ) -> ExecutionResult:
        """Start a new session — runs the first turn with no prior context."""
        pass

    @abstractmethod
    def resume_session(
        self,
        session: "Session",
        message: str,
        *,
        turn: "TurnControl",
        telemetry_context: Any = None,
        telemetry_sink: Any = None,
    ) -> ExecutionResult:
        """Continue an existing session using the backend's native resume mechanism."""
        pass

    @abstractmethod
    def run_oneoff(
        self,
        cwd: str,
        message: str,
        *,
        turn: TurnControl | None = None,
        telemetry_context: Any = None,
        telemetry_sink: Any = None,
    ) -> ExecutionResult:
        """Run a single stateless turn with no session tracking."""
        pass

    @abstractmethod
    def cancel(self, session: "Session", turn_uuid: str) -> bool:
        """Cancel only the identified turn; never interrupt a different owner."""
        pass

    @abstractmethod
    def close(self, session: "Session") -> None:
        """Mark the session closed on the backend side (cleanup if needed)."""
        pass

    def compact_session(
        self,
        session: "Session",
        *,
        turn: "TurnControl",
        telemetry_context: Any = None,
        telemetry_sink: Any = None,
    ) -> ExecutionResult:
        """Compact native context without interrupting another turn."""
        from src.control.turn_queue import ManagedUnsupportedError

        raise ManagedUnsupportedError(
            "backend has no compaction operation",
            backend=type(self).__name__,
        )

    def recover_turn(
        self,
        session: "Session",
        *,
        turn_uuid: str,
        native_claim: Mapping[str, object],
        cancel_requested: bool = False,
    ) -> ExecutionResult | None:
        """Recover a durably identified attempt without submitting a new prompt."""
        from src.control.turn_queue import RecoveryRequiredError

        raise RecoveryRequiredError("backend does not support durable result recovery")

    def forget_turn(self, session: "Session", turn_uuid: str) -> bool:
        """Drop a server-terminal turn's pending wait, never native work."""
        return False

    def set_proactive_sink(self, sink: Any) -> None:
        """Install the carrier's callback for a correlated late outcome."""

    def is_quiescent(self, session: "Session") -> bool:
        """True iff no native work for ``session`` is in flight. Default False
        (unknown ⇒ not quiescent, fail closed)."""
        return False

    def quiescence_reason(self, session: "Session") -> str | None:
        """[A82 pre-cutover, m2] Why the last :meth:`is_quiescent` for
        ``session`` was False (short, operator-visible), or None if unknown.
        Default: None (the carrier then reports a generic reason)."""
        return None

    def provision_sender_capability(self, session_id: str, token: str | None) -> bool:
        """[A82 Stage 5] Give (or, with ``None``, withdraw) the session's scoped
        ``send_instruction`` capability to THIS backend instance — memory only,
        per session, never global env/config. Returns True iff the backend
        supports a per-session sender tool. Default: unsupported."""
        return False

    def provision_case_capability(
        self, session_id: str, token: str | None, *, birth: bool = False
    ) -> bool:
        """Give (or, with ``None``, withdraw) the session's Case authority to THIS
        backend instance, in memory only. False refuses the claimed turn before it
        starts. Default: unsupported, so only a turn without authority may run."""
        return token is None

    # [A82 Stage 4b] Producer 2 — managed compaction + operator cancel.


class ITaskOrchestrator(ABC):
    """Main orchestrator interface"""

    @abstractmethod
    async def start(self):
        """Start all system components"""
        pass

    @abstractmethod
    async def stop(self):
        """Stop all system components"""
        pass

    @abstractmethod
    async def process_task(self, task: Task) -> TaskResult:
        """Process a single task through the complete pipeline"""
        pass

    @abstractmethod
    async def submit_instruction(
        self,
        description: str,
        task_type: str | None = None,
        target_files: list[str] = None,
        session_id: str | None = None,
        cwd: str | None = None,
        source: str = "runtime",
        extra_metadata: dict[str, Any] | None = None,
    ) -> str:
        """Queue an instruction directly without writing a compatibility task file."""
        pass

    @abstractmethod
    def create_task_from_description(
        self, description: str, task_type: str = None, target_files: list[str] = None
    ) -> str:
        """Compatibility helper that writes a .task.md file for external ingestion."""
        pass
