"""
Configuration settings for the AI Task Orchestrator
"""

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

# Environment variables owned by this process config. When AI_TEAM_ENV_FILE is
# explicit, that file is authoritative for these keys: commented/deleted keys
# clear stale supervisor environment values instead of silently reusing them.
_MANAGED_ENV_KEYS = {
    "CLAUDE_ALLOWED_ROOT",
    "CLAUDE_BASE_CWD",
    "CLAUDE_DEFAULT_MODEL",
    "CLAUDE_DRIVER_TYPE",
    "CLAUDE_MAX_TURNS",
    "CLAUDE_SDK_CLI_PATH",
    "CLAUDE_SDK_MAX_BUDGET_USD",
    "CLAUDE_SDK_MAX_TURNS",
    "CLAUDE_SKIP_PERMISSIONS",
    "CLAUDE_TIMEOUT_SEC",
    "CODEX_DEFAULT_MODEL",
    "CONTROL_API_ENABLED",
    "CONTROL_API_BIND_HOST",
    "CONTROL_API_HOST",
    "DASHBOARD_PORT",
    "DASHBOARD_TOKEN",
    "AI_TEAM_PROTECTED_CASES_ENABLED",
    "DELEGATED_ASSIGNMENTS_ENABLED",
    "GATEWAY_HEARTBEAT_INTERVAL_SEC",
    "GATEWAY_INACTIVITY_TIMEOUT_SEC",
    "APP_RUN_QUEUE_TIMEOUT_SEC",
    "GATEWAY_LOCAL_EXECUTION_ENABLED",
    "GATEWAY_SDK_TURN_TIMEOUT_SEC",
    "GATEWAY_TASK_TIMEOUT_SEC",
    "GATEWAY_TELEGRAM_ALLOWED_USERS",
    "GATEWAY_TELEGRAM_BOT_TOKEN",
    "GATEWAY_TELEGRAM_CHAT_ID",
    "GATEWAY_UPLOAD_MAX_MB",
    "GUARDED_WRITE",
    "SESSION_METADATA_ENABLED",
    "SESSION_METADATA_BACKFILL",
    "SESSION_METADATA_BASE_URL",
    "SESSION_METADATA_MODEL",
    "SESSION_METADATA_API_KEY",
    "SESSION_METADATA_TIMEOUT",
    "SESSION_METADATA_INTERVAL",
    "SESSION_METADATA_CONCURRENCY",
    "JOBS_READ_MODE",
    "MAX_CONCURRENT_TASKS",
    "MAX_QUEUE_SIZE",
    "MESH_CLAIM_LEASE_SEC",
    "MESH_CLAIM_MAX_RUNTIME_SEC",
    "MESH_BIND_HOST",
    "MESH_DB_PATH",
    "MESH_EMBEDDED_SERVER",
    "MESH_ENABLED",
    "MESH_HEALTH_FAILURE_THRESHOLD",
    "MESH_HEALTH_WINDOW_SIZE",
    "MESH_LOCAL_CARRIER_NODE_ID",
    "MESH_ONEOFF_QUEUE_TIMEOUT_SEC",
    "MESH_PENDING_MAX_AGE_SEC",
    "MESH_PENDING_REAPER_GRACE_SEC",
    "MESH_ROUTING_FRESHNESS_WAIT_SEC",
    "MESH_ROUTING_LIVE_STATE_MAX_AGE_SEC",
    "MESH_SESSION_RECONCILE_INTERVAL_SEC",
    "MESH_SHADOW_WRITE",
    "MESH_TAILSCALE_IP",
    "MESH_TASK_SERVER_PORT",
    "OPENCODE_DEFAULT_AGENT",
    "OPENCODE_DEFAULT_MODEL",
    "OPENCODE_TIMEOUT_SEC",
    "OPENCODE_V2_DATA_HOME",
    "TELEGRAM_MESSAGE_BUFFER_SEC",
    "TELEGRAM_RATE_LIMIT_REQUESTS",
    "TELEGRAM_RATE_LIMIT_WINDOW_SEC",
    "TELEMETRY_DETAILED_EVENTS",
    "TELEMETRY_ENABLED",
    "TELEMETRY_EVENT_RETENTION_DAYS",
    "TELEMETRY_OTLP_ENDPOINT",
    "TELEMETRY_SPOOL_MAX_BYTES",
    "TELEMETRY_SUMMARY_RETENTION_DAYS",
    "TOOL_PROFILES_DYNAMIC",
    "TOOL_PROFILES_OVERLAY",
    "TELEMETRY_TASK_SERVER_URL",
    "TELEMETRY_UPLOAD_BATCH_SIZE",
    "TELEMETRY_UPLOAD_INTERVAL_MS",
    "TELEMETRY_UPLOAD_MAX_BYTES",
    "WORKER_TOKEN",
}
# All settings keys, including those outside the legacy dotenv-clear policy.
SETTINGS_ENV_KEYS = _MANAGED_ENV_KEYS | {
    "AI_TEAM_ENV_FILE",
    "CLAUDE_GET_USAGE_TIMEOUT_SEC",
    "CLAUDE_QUOTA_PRINCIPAL_KEY",
    "CODEX_QUOTA_PRINCIPAL_KEY",
    "CONTROLLER_URL",
    "MESH_AFFINITY_OFFLINE_GRACE_SEC",
    "MESH_AFFINITY_OFFLINE_POLL_INTERVAL_SEC",
    "MESH_HEARTBEAT_TIMEOUT_SEC",
    "MESH_WARM_WORKER_IDLE_TTL_SEC",
    "QUOTA_DB_PATH",
    "QUOTA_EVENT_RETENTION_DAYS",
    "QUOTA_OBSERVE_INTERVAL_SEC",
    "QUOTA_OBSERVE_MAX_INTERVAL_SEC",
    "QUOTA_PREWARM_CIRCUIT_COOLDOWN_MAX_SEC",
    "QUOTA_PREWARM_CIRCUIT_COOLDOWN_SEC",
    "QUOTA_PREWARM_DELAY_AFTER_RESET_SEC",
    "QUOTA_PREWARM_MAX_ACTIVATION_PERCENT",
    "QUOTA_PREWARM_MAX_PER_DAY",
    "QUOTA_PREWARM_MIN_INTERVAL_SEC",
    "QUOTA_PREWARM_MODEL",
    "QUOTA_RESET_PROBE_LEAD_SEC",
    "QUOTA_SNAPSHOT_RETENTION_DAYS",
    "TG_REPLY_MAX_CHARS",
    "VAPID_PRIVATE_KEY",
    "VAPID_PUBLIC_KEY",
    "VAPID_SUBJECT",
}

# Load environment variables from .env file
try:
    from dotenv import dotenv_values, load_dotenv

    # Prefer explicit PM2 env file, then this project root, then CWD.
    configured_env = os.getenv("AI_TEAM_ENV_FILE")
    env_candidates = (
        [Path(configured_env).expanduser()]
        if configured_env
        else [Path(__file__).parent.parent / ".env", Path.cwd() / ".env"]
    )
    for env_path in env_candidates:
        if env_path.exists():
            if configured_env:
                configured_values = dotenv_values(env_path)
                for env_key in _MANAGED_ENV_KEYS - set(configured_values):
                    os.environ.pop(env_key, None)
            load_dotenv(env_path, override=bool(configured_env))
            print(f"Loaded environment from: {env_path}", file=sys.stderr)
            break
    else:
        print("Warning: .env file not found in project or current directory", file=sys.stderr)
except ImportError:
    print("Warning: python-dotenv not available, using system environment only", file=sys.stderr)


def sdk_cli_path_problem(path: str | None) -> str | None:
    """Why the configured Claude CLI cannot be run, or None. Unset means bundled."""
    if not path or (Path(path).is_file() and os.access(path, os.X_OK)):
        return None
    return f"CLAUDE_SDK_CLI_PATH is not an executable file: {path!r}. Fix or unset it."


@dataclass
class ClaudeConfig:
    """Claude Code CLI configuration"""

    base_command: list[str]
    output_format: str = "json"
    headless_mode: bool = True
    skip_permissions: bool = False
    timeout: int = 36000  # 10 hours
    max_turns: int = 0
    # [A53] Governor for the PERSISTENT SDK driver (Manager/worker role sessions) —
    # distinct from `max_turns` above, which tunes the legacy one-off/print_resume
    # path. None ⇒ no ceiling passed to ClaudeAgentOptions ⇒ byte-identical legacy
    # boot. A positive value is enforced by the SDK (turns) / (USD budget) and, on
    # breach, surfaces the session honestly instead of a silent stall. A Manager
    # session legitimately runs many turns, so this MUST be sized independently of
    # the one-off `max_turns`.
    sdk_max_turns: int | None = None
    sdk_max_budget_usd: float | None = None
    # Explicit `claude` binary for the persistent SDK driver. None (default) ⇒
    # the executable bundled inside the installed claude-agent-sdk, which can be
    # months older than the CLI on the box. Set CLAUDE_SDK_CLI_PATH per node to
    # run its workers on a specific CLI without touching the SDK dependency.
    sdk_cli_path: str | None = None
    # Working directory controls
    base_cwd: str | None = None
    allowed_root: str | None = None
    # Default model (alias like "sonnet"/"opus", or full name). None = CLI default.
    default_model: str | None = None
    # Driver preference: "sdk" (default) | "auto" (SDK); retired CLI modes fail closed
    driver_type: str = "sdk"


@dataclass
class CodexConfig:
    """Codex CLI configuration"""

    # Default model name passed via `-m` (e.g. "gpt-5.5"). None = CLI/config.toml default.
    default_model: str | None = None


@dataclass
class LlamaConfig:
    """Local LLAMA configuration"""

    model: str = "llama3.2:latest"
    host: str = "localhost"
    port: int = 11434
    timeout: int = 120
    context_window: int = 128000  # 128k context for llama3.2
    # Soft caps to keep prompts within reliable size in characters
    max_parse_chars: int = 200_000
    max_prompt_chars: int = 32_000
    max_summary_input_chars: int = 40_000


@dataclass
class TelegramConfig:
    """Telegram bot configuration"""

    bot_token: str = ""
    allowed_users: list[int] = None
    notification_chat_id: int | None = None
    upload_max_mb: int = 0  # 0 = no cap; Telegram's own limits apply

    def __post_init__(self):
        if self.allowed_users is None:
            self.allowed_users = []


@dataclass
class OpenCodeConfig:
    """Configuration for the worker's OpenCode v2 server backend."""

    default_model: str | None = "opencode/big-pickle"
    default_agent: str | None = None
    timeout_seconds: int = 1800  # 30 min wall-clock cap (inactivity timeout is primary)
    collect_diff: bool = True
    run_tests_after: bool = False
    test_command: str | None = None
    server_port: int = 4096  # preferred port; falls back to any free port


@dataclass
class ValidationConfig:
    """Validation engine configuration"""

    similarity_threshold: float = 0.7
    entropy_threshold: float = 0.8
    max_retries: int = 3
    backoff_multiplier: int = 2


@dataclass
class SystemConfig:
    """System-wide configuration"""

    tasks_dir: str = "tasks"
    results_dir: str = "results"
    summaries_dir: str = "summaries"
    logs_dir: str = "logs"
    log_level: str = "INFO"
    max_concurrent_tasks: int = 3
    # Docker controller deployments disable local execution explicitly. The
    # gateway still runs its queue workers to dispatch remote-pinned tasks; this
    # flag rejects work that would otherwise enter the local backend path.
    local_execution_enabled: bool = True
    task_timeout: int = 0  # explicit wall-clock kill (0 = use driver fallback of 4x inactivity_timeout_sec; drivers always enforce a hard cap now)
    inactivity_timeout_sec: int = (
        36000  # Turn no-progress budget consumed by the carrier (10 hours)
    )
    sdk_turn_timeout_sec: int = (
        36000  # Legacy accepted config; carrier TurnControl owns session deadlines
    )
    task_heartbeat_interval_sec: int = 300  # send "still working" every 5 min for long tasks
    guarded_write: bool = False
    # When True, _write_artifacts moves the heavy raw_stdout NDJSON (87% of
    # artifact bytes) to a gzipped sidecar (results/raw/<id>.ndjson.gz) and drops
    # it from the JSON. Safe to enable once the DB backfill parity check passes;
    # the conversation + structured fields then live in mesh_tasks, not the files.
    slim_artifacts: bool = False
    # Rate limiting and backpressure settings
    max_queue_size: int = 50
    # An app run that waits longer than this for a free slot ends ``timed_out``.
    app_run_queue_timeout_sec: int = 3600
    telegram_rate_limit_requests: int = 5
    telegram_rate_limit_window_sec: int = 60
    telegram_message_buffer_sec: float = 3.0
    # Cap on how many chars of agent reply text to forward to Telegram.
    # 0 = no limit (send everything). When the reply exceeds the cap the
    # first ~30% and last ~70% are kept, with a truncation notice inserted
    # between them so both the opening context and Claude's conclusion are visible.
    # Env: TG_REPLY_MAX_CHARS (e.g. 2000)
    telegram_reply_max_chars: int = 0


@dataclass
class MeshConfig:
    """Agent mesh network configuration.

    Phase 2: shadow-write DB is built and sessions/tasks are mirrored into SQLite.
    Phase 3: MESH_ENABLED=true activates worker dispatch routing in the orchestrator.

    DB_PATH is relative to the project root unless absolute.
    On the VPS this will point to a persistent volume path.
    """

    enabled: bool = False  # MESH_ENABLED — activates worker dispatch
    db_path: str = "state/mesh.db"  # MESH_DB_PATH — SQLite file location
    tailscale_ip: str = ""  # MESH_TAILSCALE_IP — this node's TS IP
    # Container bind addresses are distinct from the host's Tailscale address.
    # Empty preserves the legacy bind-to-tailscale behavior.
    bind_host: str = ""  # MESH_BIND_HOST
    task_server_port: int = 9002  # MESH_TASK_SERVER_PORT
    # [A82 Stage 4a] Registered node id of this host's managed-turn carrier (the
    # local worker daemon's WORKER_NODE_ID). Unpinned / host-pinned enrolled
    # sessions are assigned to it; never inferred from the hostname.
    local_carrier_node_id: str = ""  # MESH_LOCAL_CARRIER_NODE_ID
    worker_token: str = ""  # WORKER_TOKEN — shared mesh auth secret
    protected_cases_enabled: bool = False  # AI_TEAM_PROTECTED_CASES_ENABLED (admission only)
    jobs_read_mode: Literal["controller", "federated"] = "controller"  # JOBS_READ_MODE
    node_heartbeat_timeout_sec: int = 90  # MESH_HEARTBEAT_TIMEOUT_SEC
    oneoff_queue_timeout_sec: int = 36000  # MESH_ONEOFF_QUEUE_TIMEOUT_SEC (10 hours)
    # AGENT_18 — pinned-worker offline fallback (Option A, bounded hold-and-requeue).
    # When a session pinned to a remote node is dispatched while that node reads
    # offline, wait up to this many seconds for it to re-register (polling liveness)
    # instead of immediately driving the session to ERROR. A transient worker blip
    # (e.g. a 30s reboot) then stays invisible. 0 ⇒ DISABLED: byte-identical to the
    # pre-A18 (A11) behavior — fail immediately, no hold. Never relocates a pinned
    # turn to another host (that would break backend_session_id continuity — A11).
    affinity_offline_grace_sec: int = 0  # MESH_AFFINITY_OFFLINE_GRACE_SEC
    # Poll cadence while holding for the pinned node to come back. Clamped to the
    # grace window at use-site so a large interval can't overshoot the deadline.
    affinity_offline_poll_interval_sec: float = 5.0  # MESH_AFFINITY_OFFLINE_POLL_INTERVAL_SEC
    claim_lease_sec: int = 300  # MESH_CLAIM_LEASE_SEC — stale-claim reaper threshold (T4)
    claim_max_runtime_sec: int = (
        36000  # MESH_CLAIM_MAX_RUNTIME_SEC — hard cap for active claimed tasks (10 hours)
    )
    # [#177] Pending-task reaper (sibling of the stale-CLAIM reaper). Cancels
    # pending rows that can never be claimed: a closed session, an unknown/offline
    # pinned node past the grace window, or an age-ceiling leak. 0 on a threshold
    # disables that reason; enabled=False disables the whole sweep.
    pending_reaper_grace_sec: int = (
        1800  # MESH_PENDING_REAPER_GRACE_SEC — unknown/offline pin must persist this long
    )
    pending_max_age_sec: int = (
        604800  # MESH_PENDING_MAX_AGE_SEC — absolute ceiling for any pending row (7d)
    )
    session_reconcile_interval_sec: int = (
        60  # MESH_SESSION_RECONCILE_INTERVAL_SEC — 0 disables M3 loop
    )
    # A60 — §7 warm-worker idle-reaper. A65/A48 keep worker sessions warm (backend
    # slot held) after a Case closes, for re-dialogue. Idle beyond this TTL with no
    # open Case affiliation ⇒ reaped on the same reconciliation sweep. Generous
    # default so it never fights normal re-dialogue latency; 0 disables the reaper
    # entirely (byte-identical to pre-A60 behavior).
    warm_worker_idle_ttl_sec: int = 3600  # MESH_WARM_WORKER_IDLE_TTL_SEC — 0 disables
    routing_freshness_wait_sec: float = (
        2.0  # MESH_ROUTING_FRESHNESS_WAIT_SEC — pre-route nudge wait; 0 disables
    )
    routing_live_state_max_age_sec: int = (
        90  # MESH_ROUTING_LIVE_STATE_MAX_AGE_SEC — stale state is ignored for slot routing
    )
    shadow_write: bool = True  # always mirror to DB even when mesh routing is off
    # State Separation Phase 2: when False (default), the task server runs as its
    # own process (server_main.py / ai-team-server) and the gateway reaches it
    # over HTTP + the shared DB. Set MESH_EMBEDDED_SERVER=true to run it embedded
    # inside the gateway (single-process / fallback mode). Never run both at once.
    embedded_server: bool = False  # MESH_EMBEDDED_SERVER
    # Mesh health sliding-window detection (Phase 4.1)
    mesh_health_window_size: int = 6  # MESH_HEALTH_WINDOW_SIZE
    mesh_health_failure_threshold: int = 3  # MESH_HEALTH_FAILURE_THRESHOLD
    # Cockpit M3 read-only web dashboard (consumes db.list_* + events.ndjson).
    dashboard_port: int = 9003  # DASHBOARD_PORT
    dashboard_token: str = ""  # DASHBOARD_TOKEN — falls back to worker_token
    # Control API embedded in the gateway process (U1 — replaces dashboard_main).
    # Serves the read API on dashboard_port from inside the gateway, sharing its
    # live SessionService / NodeRegistry. Default on; set false to disable.
    control_api_enabled: bool = True  # CONTROL_API_ENABLED
    # Bind host for the Control API (UI + API). Empty → falls back to tailscale_ip,
    # then 127.0.0.1. Set to the machine's Tailscale IP to expose only to the tailnet.
    # Never set 0.0.0.0 unless you intend to expose it on every interface.
    control_api_host: str = ""  # CONTROL_API_HOST
    # Empty preserves CONTROL_API_HOST's existing external/bind behavior.
    control_api_bind_host: str = ""  # CONTROL_API_BIND_HOST


@dataclass
class TelemetryConfig:
    enabled: bool = True
    detailed_events: bool = True
    upload_batch_size: int = 50
    upload_interval_ms: int = 1000
    upload_max_bytes: int = 524_288
    spool_max_bytes: int = 268_435_456
    event_retention_days: int = 30
    summary_retention_days: int = 180
    task_server_url: str = ""
    otlp_endpoint: str = ""


@dataclass
class PushConfig:
    """Web Push (#21) config. Push is *disabled* unless both VAPID keys and a
    contact subject are present; absence never crashes the gateway."""

    vapid_public_key: str = ""  # VAPID_PUBLIC_KEY (base64url, exposed to browser)
    vapid_private_key: str = ""  # VAPID_PRIVATE_KEY (base64url, secret)
    vapid_subject: str = ""  # VAPID_SUBJECT (mailto: or https: contact URI)
    fanout_concurrency: int = 8  # max concurrent sends per outcome
    send_timeout_sec: float = 5.0  # per-send network timeout
    max_subscribe_bytes: int = 4096  # reject subscribe bodies larger than this

    @property
    def configured(self) -> bool:
        return bool(self.vapid_public_key and self.vapid_private_key and self.vapid_subject)

    def missing_config(self) -> list:
        """Names of the required env vars that are unset — for operator diagnosis."""
        missing = []
        if not self.vapid_public_key:
            missing.append("VAPID_PUBLIC_KEY")
        if not self.vapid_private_key:
            missing.append("VAPID_PRIVATE_KEY")
        if not self.vapid_subject:
            missing.append("VAPID_SUBJECT")
        return missing


@dataclass
class QuotaConfig:
    """Observe-only quota coordinator configuration."""

    enabled: bool = False  # QUOTA_COORDINATOR_ENABLED
    db_path: str = "state/quota_windows.db"  # QUOTA_DB_PATH
    observe_interval_sec: int = 300  # QUOTA_OBSERVE_INTERVAL_SEC
    observe_max_interval_sec: int = 21600  # QUOTA_OBSERVE_MAX_INTERVAL_SEC
    reset_probe_lead_sec: int = 900  # QUOTA_RESET_PROBE_LEAD_SEC
    claude_get_usage_timeout_sec: float = 60.0  # CLAUDE_GET_USAGE_TIMEOUT_SEC
    claude_principal_key: str = ""  # CLAUDE_QUOTA_PRINCIPAL_KEY
    codex_principal_key: str = ""  # CODEX_QUOTA_PRINCIPAL_KEY
    # Window prewarming (QUOTA_PREWARM_ENABLED flag; runs around the clock by
    # design — the value of an already-ticking window only exists before work
    # starts). One activation per window at most; these are the extra bounds.
    prewarm_model: str = "haiku"  # QUOTA_PREWARM_MODEL — cheapest tier
    prewarm_min_interval_sec: int = 3600  # QUOTA_PREWARM_MIN_INTERVAL_SEC
    prewarm_max_per_day: int = 8  # QUOTA_PREWARM_MAX_PER_DAY
    prewarm_delay_after_reset_sec: int = 120  # QUOTA_PREWARM_DELAY_AFTER_RESET_SEC
    # Spec §13 cost gate: max utilization the activation itself may consume,
    # measured as the provider's used_percent delta across it. Two breaches open
    # the circuit — a "minimal" turn that is not minimal means the activation
    # environment is not what we think it is.
    prewarm_max_activation_percent: float = 2.0  # QUOTA_PREWARM_MAX_ACTIVATION_PERCENT
    # A transient (consecutive-failures) circuit self-heals: after this cooldown
    # the prewarmer allows ONE half-open trial, doubling the wait per failed trial
    # up to the cap. This is what keeps warming ticking through a passing provider/
    # auth blip WITHOUT a manual worker restart. cost/anchor circuits stay latched.
    prewarm_circuit_cooldown_sec: int = 3600  # QUOTA_PREWARM_CIRCUIT_COOLDOWN_SEC
    prewarm_circuit_cooldown_max_sec: int = 21600  # QUOTA_PREWARM_CIRCUIT_COOLDOWN_MAX_SEC
    # Bounded history (A78 §4): redundant confirmation snapshots older than
    # this many days are pruned (boundary-FIRST rows are always kept).
    # 0 disables pruning entirely.
    snapshot_retention_days: int = 14  # QUOTA_SNAPSHOT_RETENTION_DAYS
    # Bounded coordinator_events (A93): diagnostic events older than this many
    # days are pruned daily. 0 disables event pruning.
    event_retention_days: int = 14  # QUOTA_EVENT_RETENTION_DAYS
    # Append-only history (A93): pruned snapshots and compacted event runs are
    # always copied to quota_archive.db (next to db_path) before deletion; a
    # failed archive deletes nothing.


class Config:
    """Main configuration class"""

    def __init__(self):
        self.claude = ClaudeConfig(
            base_command=self._get_claude_command(),
            skip_permissions=os.getenv("CLAUDE_SKIP_PERMISSIONS", "false").lower() == "true",
        )
        # Base working directory and allowlist root are expected via environment overrides; no OS-specific default.
        # Optional overrides from env
        try:
            mt = os.getenv("CLAUDE_MAX_TURNS")
            if mt is not None:
                self.claude.max_turns = max(1, int(mt))
        except Exception:
            pass
        try:
            to = os.getenv("CLAUDE_TIMEOUT_SEC")
            if to is not None:
                self.claude.timeout = max(1, int(to))
        except Exception:
            pass
        self._apply_sdk_governor_env()
        try:
            dt = os.getenv("CLAUDE_DRIVER_TYPE")
            if dt is not None and dt in ("sdk", "auto", "print_resume"):
                self.claude.driver_type = dt
        except Exception:
            pass
        self.llama = LlamaConfig()
        self.telegram = TelegramConfig(
            bot_token=os.getenv("GATEWAY_TELEGRAM_BOT_TOKEN", ""),
            allowed_users=self._parse_allowed_users(),
            notification_chat_id=self._parse_chat_id(),
        )
        self.validation = ValidationConfig()
        self.system = SystemConfig()
        self.codex = CodexConfig()
        self.opencode = OpenCodeConfig()
        self.mesh = MeshConfig()
        self.telemetry = TelemetryConfig()
        self.push = PushConfig(
            vapid_public_key=os.getenv("VAPID_PUBLIC_KEY", ""),
            vapid_private_key=os.getenv("VAPID_PRIVATE_KEY", ""),
            vapid_subject=os.getenv("VAPID_SUBJECT", ""),
        )
        self.quota = QuotaConfig()
        # Apply env overrides for selected runtime-tunable settings
        self._apply_env_overrides()

    def _get_claude_command(self) -> list[str]:
        """Determine the best Claude Code command configuration"""
        base_cmd = ["claude"]  # Use the correct claude command

        # Check for automation flags
        if os.getenv("CLAUDE_SKIP_PERMISSIONS", "false").lower() == "true":
            base_cmd.append("--dangerously-skip-permissions")

        base_cmd.extend(
            [
                "--output-format",
                "json",
                "-p",  # Headless mode
            ]
        )

        return base_cmd

    def _parse_allowed_users(self) -> list[int]:
        """Parse allowed Telegram users from environment"""
        users_str = os.getenv("GATEWAY_TELEGRAM_ALLOWED_USERS", "")
        if not users_str:
            return []

        try:
            return [int(uid.strip()) for uid in users_str.split(",") if uid.strip()]
        except ValueError:
            return []

    def _parse_chat_id(self) -> int | None:
        """Parse Telegram chat ID from environment"""
        chat_id_str = os.getenv("GATEWAY_TELEGRAM_CHAT_ID", "")
        if not chat_id_str:
            return None

        try:
            return int(chat_id_str)
        except ValueError:
            return None

    def validate(self) -> list[str]:
        """Validate configuration and return any errors"""
        errors = []

        if not self.telegram.bot_token:
            errors.append("GATEWAY_TELEGRAM_BOT_TOKEN environment variable is required")

        if not self.telegram.allowed_users:
            errors.append("GATEWAY_TELEGRAM_ALLOWED_USERS environment variable is required")

        if self.telegram.notification_chat_id == 0:
            errors.append("GATEWAY_TELEGRAM_CHAT_ID environment variable is required")

        return errors

    @staticmethod
    def _validated_default_model(backend: str, value: str) -> str | None:
        """Validate a *_DEFAULT_MODEL env value through the model catalog.

        Claude rejects unknown names; Codex and OpenCode pass through because
        their installed model catalogs are environment-specific. See
        config/models.py.
        """
        try:
            from config.models import validate as _validate_model

            return _validate_model(backend, value)
        except (ImportError, AttributeError, TypeError, ValueError) as exc:
            # Fail closed: an unvalidatable default must not bypass the strict
            # backend's catalog rejection (config/models.py). Never log the
            # raw model value — only the backend and the exception type.
            logger.warning(
                "event=default_model_validation_unavailable backend=%s err_type=%s",
                backend,
                type(exc).__name__,
            )
            return None

    def _apply_sdk_governor_env(self) -> None:
        """[A53] Parse the persistent-SDK-driver governor knobs (turns + USD budget).
        Absent or non-positive ⇒ None ⇒ no ceiling passed to the SDK ⇒ byte-identical
        legacy boot. Shared by ``__init__`` and ``_apply_env_overrides``."""
        try:
            smt = os.getenv("CLAUDE_SDK_MAX_TURNS")
            if smt is not None:
                v = int(smt)
                self.claude.sdk_max_turns = v if v > 0 else None
        except Exception:
            pass
        try:
            smb = os.getenv("CLAUDE_SDK_MAX_BUDGET_USD")
            if smb is not None:
                b = float(smb)
                self.claude.sdk_max_budget_usd = b if b > 0 else None
        except Exception:
            pass
        # Per-node CLI override, kept as configured. A bad path is never swapped for
        # the bundled CLI: the worker refuses to start (sdk_cli_path_problem), and
        # anywhere else the SDK fails when it tries to run it.
        cli = (os.getenv("CLAUDE_SDK_CLI_PATH") or "").strip()
        if cli:
            self.claude.sdk_cli_path = cli

    def _apply_env_overrides(self) -> None:
        """Apply environment variable overrides to runtime-tunable settings."""
        try:
            mt = os.getenv("CLAUDE_MAX_TURNS")
            if mt is not None:
                self.claude.max_turns = max(0, int(mt))
        except Exception:
            pass
        try:
            to = os.getenv("CLAUDE_TIMEOUT_SEC")
            if to is not None:
                self.claude.timeout = max(1, int(to))
        except Exception:
            pass
        self._apply_sdk_governor_env()
        # Optional working directory overrides (Windows-first). If provided, use them.
        try:
            base = os.getenv("CLAUDE_BASE_CWD")
            if base:
                self.claude.base_cwd = base
                # Default allowed_root to base if not explicitly set via env
                self.claude.allowed_root = base
            allowed = os.getenv("CLAUDE_ALLOWED_ROOT")
            if allowed:
                self.claude.allowed_root = allowed
        except Exception:
            pass
        # Guarded write mode
        try:
            gw = os.getenv("GUARDED_WRITE")
            if gw is not None:
                self.system.guarded_write = gw.lower() == "true"
        except Exception:
            pass
        # Rate limiting and backpressure settings
        try:
            max_tasks = os.getenv("MAX_CONCURRENT_TASKS")
            if max_tasks is not None:
                self.system.max_concurrent_tasks = max(1, int(max_tasks))
        except Exception:
            pass
        try:
            local_execution = os.getenv("GATEWAY_LOCAL_EXECUTION_ENABLED")
            if local_execution is not None:
                self.system.local_execution_enabled = local_execution.lower() in (
                    "1",
                    "true",
                    "yes",
                    "on",
                )
        except Exception:
            pass
        try:
            max_queue = os.getenv("MAX_QUEUE_SIZE")
            if max_queue is not None:
                self.system.max_queue_size = max(1, int(max_queue))
        except Exception:
            pass
        try:
            tg_rate = os.getenv("TELEGRAM_RATE_LIMIT_REQUESTS")
            if tg_rate is not None:
                self.system.telegram_rate_limit_requests = max(1, int(tg_rate))
        except Exception:
            pass
        try:
            tg_window = os.getenv("TELEGRAM_RATE_LIMIT_WINDOW_SEC")
            if tg_window is not None:
                self.system.telegram_rate_limit_window_sec = max(1, int(tg_window))
        except Exception:
            pass
        try:
            tg_buffer = os.getenv("TELEGRAM_MESSAGE_BUFFER_SEC")
            if tg_buffer is not None:
                self.system.telegram_message_buffer_sec = max(0.0, float(tg_buffer))
        except Exception:
            pass
        try:
            tg_reply_max = os.getenv("TG_REPLY_MAX_CHARS")
            if tg_reply_max is not None:
                self.system.telegram_reply_max_chars = max(0, int(tg_reply_max))
        except Exception:
            pass
        try:
            v = os.getenv("GATEWAY_UPLOAD_MAX_MB")
            if v is not None:
                self.telegram.upload_max_mb = max(0, int(v))
        except Exception:
            pass
        try:
            gtt = os.getenv("GATEWAY_TASK_TIMEOUT_SEC")
            if gtt is not None:
                self.system.task_timeout = max(60, int(gtt))
        except Exception:
            pass
        try:
            ghi = os.getenv("GATEWAY_HEARTBEAT_INTERVAL_SEC")
            if ghi is not None:
                self.system.task_heartbeat_interval_sec = max(30, int(ghi))
        except Exception:
            pass
        try:
            gia = os.getenv("GATEWAY_INACTIVITY_TIMEOUT_SEC")
            if gia is not None:
                self.system.inactivity_timeout_sec = max(60, int(gia))
        except Exception:
            pass
        arq = (os.getenv("APP_RUN_QUEUE_TIMEOUT_SEC") or "").strip()
        if arq.isdecimal():
            self.system.app_run_queue_timeout_sec = max(60, int(arq))
        try:
            gst = os.getenv("GATEWAY_SDK_TURN_TIMEOUT_SEC")
            if gst is not None:
                self.system.sdk_turn_timeout_sec = max(0, int(gst))
        except Exception:
            pass
        # OpenCode env overrides
        try:
            v = os.getenv("OPENCODE_TIMEOUT_SEC")
            if v is not None:
                self.opencode.timeout_seconds = max(60, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("OPENCODE_DEFAULT_MODEL")
            if v:
                self.opencode.default_model = (
                    self._validated_default_model("opencode", v) or self.opencode.default_model
                )
        except Exception:
            pass
        # Claude / Codex default model env overrides (validated through the catalog).
        try:
            v = os.getenv("CLAUDE_DEFAULT_MODEL")
            if v:
                self.claude.default_model = self._validated_default_model("claude", v)
        except Exception:
            pass
        try:
            v = os.getenv("CODEX_DEFAULT_MODEL")
            if v:
                self.codex.default_model = self._validated_default_model("codex", v)
        except Exception:
            pass
        try:
            v = os.getenv("OPENCODE_DEFAULT_AGENT")
            if v:
                self.opencode.default_agent = v
        except Exception:
            pass
        # Quota coordinator enablement is read through the runtime flag registry
        # in TaskOrchestrator so DB overrides can take effect on the next gateway
        # restart. The registry reader still falls back to QUOTA_COORDINATOR_ENABLED.
        try:
            v = os.getenv("QUOTA_DB_PATH")
            if v:
                self.quota.db_path = v
        except Exception:
            pass
        try:
            v = os.getenv("QUOTA_PREWARM_MAX_ACTIVATION_PERCENT")
            if v is not None:
                self.quota.prewarm_max_activation_percent = max(0.0, float(v))
        except Exception:
            pass
        try:
            v = os.getenv("QUOTA_PREWARM_MODEL")
            if v:
                self.quota.prewarm_model = v.strip()
        except Exception:
            pass
        for _env, _attr, _floor in (
            ("QUOTA_PREWARM_MIN_INTERVAL_SEC", "prewarm_min_interval_sec", 0),
            ("QUOTA_PREWARM_MAX_PER_DAY", "prewarm_max_per_day", 0),
            ("QUOTA_PREWARM_DELAY_AFTER_RESET_SEC", "prewarm_delay_after_reset_sec", 0),
            ("QUOTA_PREWARM_CIRCUIT_COOLDOWN_SEC", "prewarm_circuit_cooldown_sec", 60),
            ("QUOTA_PREWARM_CIRCUIT_COOLDOWN_MAX_SEC", "prewarm_circuit_cooldown_max_sec", 60),
            ("QUOTA_SNAPSHOT_RETENTION_DAYS", "snapshot_retention_days", 0),
            ("QUOTA_EVENT_RETENTION_DAYS", "event_retention_days", 0),
        ):
            try:
                v = os.getenv(_env)
                if v is not None:
                    setattr(self.quota, _attr, max(_floor, int(v)))
            except Exception:
                pass
        try:
            v = os.getenv("QUOTA_OBSERVE_INTERVAL_SEC")
            if v is not None:
                self.quota.observe_interval_sec = max(30, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("QUOTA_OBSERVE_MAX_INTERVAL_SEC")
            if v is not None:
                self.quota.observe_max_interval_sec = max(self.quota.observe_interval_sec, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("QUOTA_RESET_PROBE_LEAD_SEC")
            if v is not None:
                self.quota.reset_probe_lead_sec = max(0, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("CLAUDE_GET_USAGE_TIMEOUT_SEC")
            if v is not None:
                self.quota.claude_get_usage_timeout_sec = max(1.0, float(v))
        except Exception:
            pass
        try:
            v = os.getenv("CLAUDE_QUOTA_PRINCIPAL_KEY")
            if v:
                self.quota.claude_principal_key = v
        except Exception:
            pass
        try:
            v = os.getenv("CODEX_QUOTA_PRINCIPAL_KEY")
            if v:
                self.quota.codex_principal_key = v
        except Exception:
            pass
        # Mesh env overrides
        try:
            v = os.getenv("MESH_ENABLED")
            if v is not None:
                self.mesh.enabled = v.lower() == "true"
        except Exception:
            pass
        try:
            v = os.getenv("MESH_DB_PATH")
            if v:
                self.mesh.db_path = v
        except Exception:
            pass
        try:
            v = os.getenv("MESH_TAILSCALE_IP")
            if v:
                self.mesh.tailscale_ip = v
        except Exception:
            pass
        try:
            v = os.getenv("MESH_BIND_HOST")
            if v is not None:
                self.mesh.bind_host = v.strip()
        except Exception:
            pass
        try:
            v = os.getenv("MESH_TASK_SERVER_PORT")
            if v is not None:
                self.mesh.task_server_port = int(v)
        except Exception:
            pass
        try:
            v = os.getenv("MESH_LOCAL_CARRIER_NODE_ID")
            if v is not None:
                self.mesh.local_carrier_node_id = v.strip()
        except Exception:
            pass
        try:
            v = os.getenv("WORKER_TOKEN")
            if v:
                self.mesh.worker_token = v
        except Exception:
            pass
        self.mesh.protected_cases_enabled = os.getenv(
            "AI_TEAM_PROTECTED_CASES_ENABLED",
            "false",
        ).strip().lower() in ("1", "true")
        jobs_read_mode: str = os.getenv("JOBS_READ_MODE", "controller").strip()
        if jobs_read_mode not in ("controller", "federated"):
            raise ValueError("JOBS_READ_MODE must be controller or federated")
        if jobs_read_mode == "federated":
            if not os.getenv("CONTROLLER_URL", "").strip() or not self.mesh.worker_token.strip():
                raise ValueError(
                    "JOBS_READ_MODE=federated requires CONTROLLER_URL and WORKER_TOKEN"
                )
            self.mesh.jobs_read_mode = "federated"
        else:
            self.mesh.jobs_read_mode = "controller"
        try:
            v = os.getenv("MESH_EMBEDDED_SERVER")
            if v is not None:
                self.mesh.embedded_server = v.lower() == "true"
        except Exception:
            pass
        try:
            v = os.getenv("DASHBOARD_PORT")
            if v is not None:
                self.mesh.dashboard_port = int(v)
        except Exception:
            pass
        try:
            v = os.getenv("DASHBOARD_TOKEN")
            if v:
                self.mesh.dashboard_token = v
        except Exception:
            pass
        try:
            v = os.getenv("CONTROL_API_ENABLED")
            if v is not None:
                self.mesh.control_api_enabled = v.lower() == "true"
        except Exception:
            pass
        try:
            v = os.getenv("CONTROL_API_HOST")
            if v is not None:
                self.mesh.control_api_host = v.strip()
        except Exception:
            pass
        try:
            v = os.getenv("CONTROL_API_BIND_HOST")
            if v is not None:
                self.mesh.control_api_bind_host = v.strip()
        except Exception:
            pass
        try:
            v = os.getenv("MESH_HEARTBEAT_TIMEOUT_SEC")
            if v is not None:
                self.mesh.node_heartbeat_timeout_sec = max(10, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_ONEOFF_QUEUE_TIMEOUT_SEC")
            if v is not None:
                self.mesh.oneoff_queue_timeout_sec = max(60, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_AFFINITY_OFFLINE_GRACE_SEC")
            if v is not None:
                self.mesh.affinity_offline_grace_sec = max(0, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_AFFINITY_OFFLINE_POLL_INTERVAL_SEC")
            if v is not None:
                self.mesh.affinity_offline_poll_interval_sec = max(0.5, float(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_CLAIM_LEASE_SEC")
            if v is not None:
                self.mesh.claim_lease_sec = max(30, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_CLAIM_MAX_RUNTIME_SEC")
            if v is not None:
                self.mesh.claim_max_runtime_sec = max(60, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_PENDING_REAPER_GRACE_SEC")
            if v is not None:
                self.mesh.pending_reaper_grace_sec = max(0, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_PENDING_MAX_AGE_SEC")
            if v is not None:
                self.mesh.pending_max_age_sec = max(0, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_SESSION_RECONCILE_INTERVAL_SEC")
            if v is not None:
                self.mesh.session_reconcile_interval_sec = max(0, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_ROUTING_FRESHNESS_WAIT_SEC")
            if v is not None:
                self.mesh.routing_freshness_wait_sec = max(0.0, float(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_WARM_WORKER_IDLE_TTL_SEC")
            if v is not None:
                self.mesh.warm_worker_idle_ttl_sec = max(0, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_ROUTING_LIVE_STATE_MAX_AGE_SEC")
            if v is not None:
                self.mesh.routing_live_state_max_age_sec = max(1, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_SHADOW_WRITE")
            if v is not None:
                self.mesh.shadow_write = v.lower() != "false"
        except Exception:
            pass
        try:
            v = os.getenv("MESH_HEALTH_WINDOW_SIZE")
            if v is not None:
                self.mesh.mesh_health_window_size = max(2, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("MESH_HEALTH_FAILURE_THRESHOLD")
            if v is not None:
                self.mesh.mesh_health_failure_threshold = max(1, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_ENABLED")
            if v is not None:
                self.telemetry.enabled = v.lower() != "false"
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_DETAILED_EVENTS")
            if v is not None:
                self.telemetry.detailed_events = v.lower() != "false"
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_UPLOAD_BATCH_SIZE")
            if v is not None:
                self.telemetry.upload_batch_size = max(1, min(200, int(v)))
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_UPLOAD_INTERVAL_MS")
            if v is not None:
                self.telemetry.upload_interval_ms = max(100, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_UPLOAD_MAX_BYTES")
            if v is not None:
                self.telemetry.upload_max_bytes = max(65_536, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_SPOOL_MAX_BYTES")
            if v is not None:
                self.telemetry.spool_max_bytes = max(1_048_576, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_EVENT_RETENTION_DAYS")
            if v is not None:
                self.telemetry.event_retention_days = max(1, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_SUMMARY_RETENTION_DAYS")
            if v is not None:
                self.telemetry.summary_retention_days = max(1, int(v))
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_TASK_SERVER_URL")
            if v:
                self.telemetry.task_server_url = v.rstrip("/")
        except Exception:
            pass
        try:
            v = os.getenv("TELEMETRY_OTLP_ENDPOINT")
            if v:
                self.telemetry.otlp_endpoint = v
        except Exception:
            pass

    def reload_from_env(self) -> None:
        """Reload environment-derived configuration fields at runtime.

        Notes:
        - Safe to call during runtime; only adjusts fields that are read on turn execution.
        - Base command is re-evaluated to reflect flag env changes.
        """
        # Recompute fields derived from env
        self.claude.skip_permissions = (
            os.getenv("CLAUDE_SKIP_PERMISSIONS", "false").lower() == "true"
        )
        self.claude.base_command = self._get_claude_command()
        self._apply_env_overrides()


# Global config instance
config = Config()
