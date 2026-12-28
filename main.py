#!/usr/bin/env python3
"""
Main entry point for the Telegram Coding Gateway.
"""

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# Add src to path after site-packages to avoid shadowing third-party modules (e.g., telegram)
src_path = Path(__file__).parent / "src"
if str(src_path) not in sys.path:
    sys.path.append(str(src_path))

from config import config
from src.core.observability import init_logging
from src.core.process_utils import (
    current_process_create_time,
    pid_exists,
    process_matches_entrypoint,
    terminate_process_tree,
)
from src.orchestrator import TaskOrchestrator

# Configure logging via the shared observability spine: bracketed-context
# format, automatic [node=<hostname>] on every line, secret redaction, and a
# rotating file handler at logs/orchestrator.log. This is the same init the
# worker uses, so gateway and worker logs are formatted identically and can be
# correlated by task_id across machines.
logs_dir = Path(config.system.logs_dir)
init_logging(
    node_id=socket.gethostname(),
    level=config.system.log_level,
    log_file=str(logs_dir / "orchestrator.log"),
    logs_dir=str(logs_dir),
)

logger = logging.getLogger(__name__)


class _GatewayInstanceLock:
    """Single-instance guard with takeover for the same gateway process."""

    def __init__(self, lock_path: Path, app_root: Path):
        self.lock_path = lock_path
        self.app_root = app_root.resolve()
        self.acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        existing = self._read_lock()
        if existing:
            pid = int(existing.get("pid") or 0)
            started = float(existing.get("create_time") or 0)
            if pid in (os.getpid(), os.getppid()):
                # A recycled pid namespace (container restart) can hand us the
                # stale lock's pid: it is us or our parent, never a rival.
                logger.warning(
                    f"Stale gateway lock names our own process tree (pid={pid}); replacing it"
                )
            elif pid and process_matches_entrypoint(
                pid,
                started=started,
                app_root=self.app_root,
                entrypoint=self.app_root / "main.py",
            ):
                logger.warning(
                    f"Existing gateway instance detected (pid={pid}); terminating it before restart"
                )
                terminate_process_tree(pid)
            elif pid and pid_exists(pid):
                raise RuntimeError(
                    f"Lock file points to live PID {pid}, but it does not look like this gateway process. "
                    "Refusing to replace it automatically."
                )
            self.lock_path.unlink(missing_ok=True)

        payload = {
            "pid": os.getpid(),
            "create_time": current_process_create_time(),
            "root": str(self.app_root),
            "entrypoint": str((self.app_root / "main.py").resolve()),
        }
        self.lock_path.write_text(json.dumps(payload), encoding="utf-8")
        self.acquired = True

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            current = self._read_lock()
            if current and int(current.get("pid") or 0) == os.getpid():
                self.lock_path.unlink(missing_ok=True)
        except Exception:
            pass
        self.acquired = False

    def _read_lock(self) -> dict | None:
        if not self.lock_path.exists():
            return None
        try:
            raw = self.lock_path.read_text(encoding="utf-8").strip()
            if not raw:
                return None
            if raw.startswith("{"):
                data = json.loads(raw)
                return data if isinstance(data, dict) else None
            return {"pid": int(raw)}
        except Exception:
            return None


def _render_status(status) -> None:
    """Pure formatter for a status dict — no side effects, no locks.

    Kept module-level so read-only callers (e.g. `main.py status`) can print
    status WITHOUT constructing an OrchestratorCLI, whose __init__ acquires the
    single-instance takeover lock and would terminate the running gateway.
    """
    print("Component Status:")
    components = status["components"]

    print(
        f"  Claude Code CLI: {'[OK] Available' if components['claude_available'] else '[--] Not available'}"
    )

    llama_status = status["llama_status"]
    if llama_status.get("helpers_enabled"):
        print(f"  Ollama helpers: [OK] Available ({llama_status['model']})")
    else:
        print("  Ollama helpers: [--] Optional helper disabled")

    print(
        f"  External task watcher: {'[OK] Running' if components['file_watcher_running'] else '[--] Stopped'}"
    )

    telegram_status = status.get("telegram", {})
    if telegram_status.get("configured"):
        label = "[OK] Running" if telegram_status.get("running") else "[--] Configured but stopped"
        print(f"  Telegram Bot: {label}")
    else:
        print("  Telegram Bot: [--] Not configured (set GATEWAY_TELEGRAM_BOT_TOKEN)")

    print()
    print("Task Status:")
    tasks = status["tasks"]
    print(f"  Active: {tasks['active']}")
    print(f"  Queued: {tasks['queued']}")
    print(f"  Completed: {tasks['completed']}")
    print(f"  Workers: {tasks['workers']}")


class OrchestratorCLI:
    """Command-line interface for the orchestrator"""

    def __init__(self):
        self._instance_lock = _GatewayInstanceLock(
            logs_dir / "gateway.lock",
            Path(__file__).parent,
        )
        self._instance_lock.acquire()
        try:
            self.orchestrator = TaskOrchestrator()
        except Exception:
            self._instance_lock.release()
            raise
        self.shutdown_event = asyncio.Event()
        self._shutdown_requested = False

    async def start(self):
        """Start the orchestrator"""

        # Setup signal handlers
        for sig in [signal.SIGINT, signal.SIGTERM]:
            signal.signal(sig, self._signal_handler)

        try:
            print("Telegram Coding Gateway")
            print("=======================")
            print()

            # Start orchestrator
            await self.orchestrator.start()

            # Print status
            status = self.orchestrator.get_status()
            self._print_status(status)

            print()
            print("Orchestrator is running. Press Ctrl+C to stop.")
            print(f"Compatibility watcher directory: {Path(config.system.tasks_dir).resolve()}")
            print()

            # Wait for shutdown signal
            await self.shutdown_event.wait()

        except KeyboardInterrupt:
            pass
        finally:
            print("\nShutting down...")
            await self.orchestrator.stop()
            self._instance_lock.release()
            print("Shutdown complete.")

    def _signal_handler(self, signum, frame):
        """Handle shutdown signals"""
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        logger.info(f"Received signal {signum}, initiating shutdown")
        self.shutdown_event.set()

    def _print_status(self, status):
        """Print formatted status (delegates to the module-level formatter)."""
        _render_status(status)


async def create_sample_task():
    """Create a sample task for testing"""

    orchestrator = TaskOrchestrator()

    print("Creating sample compatibility task file...")

    sample_description = """
    Review the database connection code in our application and identify any
    potential issues with connection pooling, timeout handling, and error recovery.
    Focus on performance and reliability improvements.
    """

    task_id = orchestrator.create_task_from_description(sample_description)
    print(f"Created sample task: {task_id}")
    print(f"Compatibility task file: {Path(config.system.tasks_dir) / f'{task_id}.task.md'}")


async def show_status():
    """Show current orchestrator status"""

    orchestrator = TaskOrchestrator()
    await orchestrator._check_component_status()

    status = orchestrator.get_status()

    print("Telegram Coding Gateway Status")
    print("==============================")
    print()

    # Read-only: format directly. Do NOT construct OrchestratorCLI here — its
    # __init__ acquires the single-instance takeover lock and would terminate
    # the running gateway. `status` must never touch that lock.
    _render_status(status)


async def test_telegram_interface():
    """Test Telegram interface functionality"""

    orchestrator = TaskOrchestrator()

    if not orchestrator.telegram_interface:
        print("❌ Telegram interface not configured")
        print("Set GATEWAY_TELEGRAM_BOT_TOKEN environment variable to enable Telegram")
        return

    if not orchestrator.telegram_interface.is_available():
        print("❌ Telegram interface not available")
        print("Check that python-telegram-bot is installed and bot token is valid")
        return

    print("✅ Telegram interface is available and configured")
    print("Bot token: [CONFIGURED]")
    print("Allowed users: [CONFIGURED]")

    # Test notification functionality
    try:
        # Start bot temporarily for sending message
        await orchestrator.telegram_interface.start()
        await orchestrator.telegram_interface.notify_completion(
            "test_task",
            "This is a test notification from the Telegram Coding Gateway",
            success=True,
        )
        # Give Telegram API a brief moment
        import asyncio as _asyncio

        await _asyncio.sleep(1.0)
        await orchestrator.telegram_interface.stop()
        print("✅ Test notification dispatched (check your Telegram)")
    except Exception as e:
        print(f"❌ Failed to send test notification: {e}")


def _telemetry_reconcile(args=None):
    """Repair stale turn projections from terminal mesh-task state."""
    args = list(args or [])
    turn_id = None
    since_hours = 1.0
    index = 0
    while index < len(args):
        if args[index] == "--turn-id" and index + 1 < len(args):
            turn_id = args[index + 1]
            index += 2
            continue
        if args[index] == "--since" and index + 1 < len(args):
            try:
                since_hours = max(0.0, float(args[index + 1]))
            except ValueError:
                print("--since must be a non-negative number of hours")
                return
            index += 2
            continue
        print(f"Unknown telemetry-reconcile argument: {args[index]}")
        return

    from src.control.db import get_db
    from src.control.telemetry_store import TelemetryStore

    db = get_db()
    if db is None:
        print("Telemetry database is unavailable")
        return
    result = TelemetryStore(db).reconcile(
        turn_id=turn_id,
        since_hours=since_hours,
    )
    print(
        json.dumps(
            {
                "reconciled": result["reconciled"],
                "skipped": result["skipped"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def _telemetry_cleanup(args=None):
    """Apply configured telemetry event and summary retention."""
    args = list(args or [])
    event_days = config.telemetry.event_retention_days
    summary_days = config.telemetry.summary_retention_days
    index = 0
    while index < len(args):
        if args[index] == "--event-days" and index + 1 < len(args):
            try:
                event_days = max(1, int(args[index + 1]))
            except ValueError:
                print("--event-days must be a positive integer")
                return
            index += 2
            continue
        if args[index] == "--summary-days" and index + 1 < len(args):
            try:
                summary_days = max(1, int(args[index + 1]))
            except ValueError:
                print("--summary-days must be a positive integer")
                return
            index += 2
            continue
        print(f"Unknown telemetry-cleanup argument: {args[index]}")
        return

    from src.control.db import get_db
    from src.control.telemetry_store import TelemetryStore

    db = get_db()
    if db is None:
        print("Telemetry database is unavailable")
        return
    result = TelemetryStore(db).cleanup(
        event_retention_days=event_days,
        summary_retention_days=summary_days,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main():
    """Main entry point"""

    if len(sys.argv) > 1:
        command = sys.argv[1]
        # Maintenance commands
        if command == "clean":
            _handle_clean(sys.argv[2:])
            return
        if command == "validate-artifacts":
            _validate_artifacts(sys.argv[2:])
            return
        if command == "create-sample-artifact":
            _create_sample_artifact()
            return
        if command == "doctor":
            _doctor_command(sys.argv[2:])
            return
        if command == "health":
            _health(sys.argv[2:])
            return
        if command == "status":
            asyncio.run(show_status())
            return
        if command == "stats":
            _print_stats(sys.argv[2:])
            return
        if command == "create-sample":
            asyncio.run(create_sample_task())
            return
        if command == "test-telegram":
            asyncio.run(test_telegram_interface())
            return
        if command == "tail-events":
            _tail_events(sys.argv[2:])
            return
        if command == "telemetry-reconcile":
            _telemetry_reconcile(sys.argv[2:])
            return
        if command == "telemetry-cleanup":
            _telemetry_cleanup(sys.argv[2:])
            return
        if command == "reload-workers":
            asyncio.run(_reload_workers())
            return
        if command == "git-commit":
            _handle_git_commit(sys.argv[2:])
            return
        if command == "git-commit-all":
            _handle_git_commit_all(sys.argv[2:])
            return
        if command == "git-status":
            _handle_git_status()
            return
        if command == "help":
            print_help()
            return
        print(f"Unknown command: {command}")
        print_help()
        sys.exit(1)
    else:
        # Default: start the orchestrator
        cli = OrchestratorCLI()
        asyncio.run(cli.start())


def print_help():
    """Print help information"""
    print("""Telegram Coding Gateway

Usage:
    python main.py                 Start the gateway
    python main.py status          Show component status
    python main.py stats           Show metrics from logs/events.ndjson
    python main.py create-sample   Create a sample task for testing
    python main.py test-telegram   Test Telegram interface (if configured)
    python main.py clean tasks     Archive loose tasks to tasks/processed
    python main.py clean artifacts --days N   Delete results/summaries older than N days
    python main.py validate-artifacts        Validate results/*.json against schema
    python main.py create-sample-artifact    Generate a sample artifact (new schema)
    python main.py doctor [--json]           Print effective config and check that a session can run
    python main.py health [--json]          Print machine-readable local health and exit non-zero on failure
    python main.py tail-events [--task TASK_ID] [--lines N]   Show recent NDJSON events
    python main.py telemetry-reconcile [--turn-id ID] [--since HOURS]
    python main.py telemetry-cleanup [--event-days N] [--summary-days N]
    python main.py reload-workers  Reload worker pool from environment
    python main.py git-commit <task_id> [--no-branch] [--push]  Commit task changes safely
    python main.py git-commit-all <task_id> [--no-branch] [--push]  Commit all staged changes
    python main.py git-status     Show git repository status and safety info
    python main.py help            Show this help

Environment Setup:
    Copy .env.example to .env and configure:
    - GATEWAY_TELEGRAM_BOT_TOKEN (optional for Telegram integration)
    - GATEWAY_TELEGRAM_ALLOWED_USERS (optional)
    - GATEWAY_TELEGRAM_CHAT_ID (optional)
    - CLAUDE_BASE_CWD / CLAUDE_ALLOWED_ROOT (recommended for bounded workspace scope)

Directory Structure:
    tasks/      - Optional compatibility drop-folder for .task.md files
    results/    - Task execution results
    summaries/  - Task result summaries
    logs/       - System logs

For full functionality, ensure Claude Code CLI or Codex CLI is installed and accessible.
""")


def _handle_clean(args):
    """Handle maintenance clean commands"""
    if not args:
        print("Usage: python main.py clean [tasks|artifacts] [--days N]")
        return
    action = args[0]
    if action == "tasks":
        _clean_tasks()
        print("Archived loose tasks to tasks/processed")
        return
    if action == "artifacts":
        days = 30
        # Simple flag parsing
        if len(args) >= 3 and args[1] == "--days":
            try:
                days = int(args[2])
            except Exception:
                pass
        n = _clean_artifacts(days)
        print(f"Deleted {n} old artifacts older than {days} days")
        return
    print("Unknown clean target. Use 'tasks' or 'artifacts'.")


def _clean_tasks():
    tasks_dir = Path(config.system.tasks_dir)
    processed = tasks_dir / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    for p in tasks_dir.glob("*.task.md"):
        target = processed / f"{p.stem}.archived.task.md"
        try:
            if p.resolve().parent != processed.resolve():
                p.replace(target)
        except Exception:
            continue


def _clean_artifacts(days: int) -> int:
    from datetime import datetime, timedelta

    cutoff = datetime.now() - timedelta(days=days)
    removed = 0
    for base in (Path(config.system.results_dir), Path(config.system.summaries_dir)):
        base.mkdir(parents=True, exist_ok=True)
        for p in base.glob("*"):
            try:
                # Compare local wall times to preserve calendar-day retention across DST.
                mtime = datetime.fromtimestamp(p.stat().st_mtime)  # noqa: DTZ006
                if mtime < cutoff:
                    p.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                continue
    return removed


def _print_stats(args=None):
    """Compute and print lightweight metrics from logs/events.ndjson"""
    import json
    from datetime import datetime

    args = args or []
    write_json = "--write-json" in args

    events_path = Path(config.system.logs_dir) / "events.ndjson"
    if not events_path.exists():
        print("No events found. Run the orchestrator to generate events.")
        return

    total_tasks = 0
    successes = 0
    failures = 0
    durations = []
    by_type = {}
    by_error = {}
    first_ts = None
    last_ts = None

    with events_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            # timestamps
            try:
                ts = datetime.fromisoformat(ev.get("timestamp", ""))
                if ts:
                    first_ts = ts if first_ts is None else min(first_ts, ts)
                    last_ts = ts if last_ts is None else max(last_ts, ts)
            except Exception:
                pass
            if ev.get("event") == "claude_finished":
                total_tasks += 1
                status = ev.get("status", "").upper()
                if status == "SUCCESS":
                    successes += 1
                elif status == "FAILED":
                    failures += 1
                dur = ev.get("duration_s")
                if isinstance(dur, (int, float)):
                    durations.append(float(dur))
                t = ev.get("task_type", "unknown")
                by_type.setdefault(t, {"total": 0, "success": 0, "failed": 0}).update(
                    {k: v for k, v in {"total": by_type.get(t, {}).get("total", 0) + 1}.items()}
                )
                if status == "SUCCESS":
                    by_type[t]["success"] += 1
                else:
                    by_type[t]["failed"] += 1
                ec = (ev.get("error_class") or "none").lower()
                by_error[ec] = by_error.get(ec, 0) + 1

    if total_tasks == 0:
        print("No completed tasks found in events.")
        return

    success_rate = (successes / total_tasks) * 100.0 if total_tasks else 0.0
    d_sorted = sorted(durations)

    def pct(p: float) -> float:
        if not d_sorted:
            return 0.0
        idx = max(0, min(len(d_sorted) - 1, int(round((p / 100.0) * (len(d_sorted) - 1)))))
        return d_sorted[idx]

    print("Metrics (from logs/events.ndjson)")
    print("=================================")
    if first_ts and last_ts:
        print(f"Window: {first_ts.isoformat()} -> {last_ts.isoformat()}")
    print(
        f"Tasks: total={total_tasks} success={successes} failed={failures} success_rate={success_rate:.1f}%"
    )
    print("Durations (s):")
    print(f"  p50={pct(50):.2f}  p90={pct(90):.2f}  p95={pct(95):.2f}  p99={pct(99):.2f}")
    print("By Task Type:")
    for t, d in sorted(by_type.items()):
        tot = d["total"]
        sr = (d["success"] / tot * 100.0) if tot else 0.0
        print(f"  {t}: total={tot} success={d['success']} failed={d['failed']} sr={sr:.1f}%")
    print("Error Classes:")
    for ec, cnt in sorted(by_error.items(), key=lambda x: (-x[1], x[0])):
        print(f"  {ec}: {cnt}")

    if write_json:
        payload = {
            "window": {
                "from": first_ts.isoformat() if first_ts else None,
                "to": last_ts.isoformat() if last_ts else None,
            },
            "tasks": {
                "total": total_tasks,
                "success": successes,
                "failed": failures,
                "success_rate": success_rate,
                "durations": {
                    "p50": pct(50),
                    "p90": pct(90),
                    "p95": pct(95),
                    "p99": pct(99),
                },
                "by_type": by_type,
                "by_error": by_error,
            },
        }
        out = Path(config.system.logs_dir) / "metrics.json"
        try:
            out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"Wrote {out}")
        except Exception as e:
            print(f"Failed to write metrics: {e}")


def _tail_events(args=None):
    """Print recent events from logs/events.ndjson (Windows-friendly).

    Usage:
      python main.py tail-events [--task TASK_ID] [--lines N]
    """
    import json as _json
    from collections import deque as _deque

    args = args or []
    task_filter = None
    max_lines = 50
    # Simple flag parsing
    it = iter(args)
    for a in it:
        if a == "--task":
            try:
                task_filter = next(it)
            except StopIteration:
                break
        elif a == "--lines":
            try:
                max_lines = max(1, int(next(it)))
            except Exception:
                pass
    events_path = Path(config.system.logs_dir) / "events.ndjson"
    if not events_path.exists():
        print("No events file found.")
        return
    buf = _deque(maxlen=max_lines)
    try:
        with events_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = _json.loads(line)
                except Exception:
                    continue
                if task_filter and ev.get("task_id") != task_filter:
                    continue
                buf.append(ev)
    except Exception as e:
        print(f"Failed to read events: {e}")
        return
    for ev in buf:
        ts = ev.get("timestamp", "")
        name = ev.get("event", "")
        tid = ev.get("task_id", "-")
        extra = {k: v for k, v in ev.items() if k not in ("timestamp", "event", "task_id")}
        print(f"{ts}  {name:18s}  task={tid}  {extra}")


def _validate_artifacts(args=None):
    """Validate artifacts against docs/schema/results.schema.json

    Usage:
      python main.py validate-artifacts [--ignore-legacy] [glob1] [glob2] ...

    By default this is strict and fails on legacy artifacts (no schema_version).
    Use --ignore-legacy to skip those.
    """
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path

    schema_path = _Path("docs/schema/results.schema.json")
    results_dir = _Path(config.system.results_dir)

    if not schema_path.exists():
        print("Schema not found: docs/schema/results.schema.json")
        _sys.exit(1)
    if not results_dir.exists():
        try:
            results_dir.mkdir(parents=True, exist_ok=True)
            print(f"Created results directory: {results_dir}")
        except Exception as e:
            print(f"Failed to create results directory {results_dir}: {e}")
            _sys.exit(1)

    try:
        schema = _json.loads(schema_path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"Failed to read schema: {e}")
        _sys.exit(1)

    # Minimal validator to avoid external deps: check required keys and simple types
    def _type_ok(value, expected):
        if expected == "string":
            return isinstance(value, str)
        if expected == "boolean":
            return isinstance(value, bool)
        if expected == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if expected == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if expected == "object":
            return isinstance(value, dict)
        if expected == "array":
            return isinstance(value, list)
        return True

    def _validate_required(doc, subschema, path_prefix="$"):
        errors = []
        required = subschema.get("required", [])
        for key in required:
            if key not in doc:
                errors.append(f"{path_prefix}.{key}: required property missing")
        for key, prop in subschema.get("properties", {}).items():
            if key in doc:
                val = doc[key]
                expected_type = prop.get("type")
                if isinstance(expected_type, list):
                    # Allow any of listed types
                    if not any(_type_ok(val, t) for t in expected_type if isinstance(t, str)):
                        errors.append(f"{path_prefix}.{key}: invalid type")
                elif isinstance(expected_type, str):
                    if not _type_ok(val, expected_type):
                        errors.append(f"{path_prefix}.{key}: expected {expected_type}")
                # Recurse for nested objects
                if isinstance(val, dict) and isinstance(prop.get("properties"), dict):
                    errors.extend(_validate_required(val, prop, f"{path_prefix}.{key}"))
        return errors

    # Parse flags and patterns
    args = args or []
    ignore_legacy = "--ignore-legacy" in args
    patterns = [a for a in args if not a.startswith("--")] or ["*.json"]

    # Resolve matched files (support absolute/relative and results/ globs)
    matched_files = []
    for pat in patterns:
        p = _Path(pat)
        if any(ch in pat for ch in ("/", "\\", ":")):
            matched_files.extend(sorted(p.parent.glob(p.name)))
        else:
            matched_files.extend(sorted(_Path(results_dir).glob(pat)))

    if not matched_files:
        print("No artifacts matched the given patterns.")
        return

    total = 0
    ok = 0
    failed = 0
    skipped_legacy = 0
    for p in matched_files:
        total += 1
        try:
            doc = _json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"{p.name}: invalid JSON: {e}")
            failed += 1
            continue
        if "schema_version" not in doc and ignore_legacy:
            print(f"{p.name}: SKIP (legacy, no schema_version)")
            skipped_legacy += 1
            continue
        errors = _validate_required(doc, schema)
        # Extra checks: schema_version exact match if present
        sv = doc.get("schema_version")
        if sv != "1.0":
            errors.append("$.schema_version: must equal '1.0'")
        if errors:
            print(f"{p.name}: INVALID")
            for e in errors[:10]:
                print(f"  - {e}")
            if len(errors) > 10:
                print(f"  ... and {len(errors) - 10} more")
            failed += 1
        else:
            print(f"{p.name}: OK")
            ok += 1

    print()
    print(
        f"Validation summary: total={total} ok={ok} failed={failed} skipped_legacy={skipped_legacy}"
    )
    if failed:
        _sys.exit(1)


def _create_sample_artifact():
    """Create a new-schema sample artifact via orchestrator writer."""
    from datetime import UTC, datetime

    from src.core.interfaces import TaskResult as _TaskResult

    orch = TaskOrchestrator()
    # One UTC clock read for both the id and the stored timestamp: consistent
    # with the gateway's UTC-aware storage convention (src/core/timeutil.py).
    now = datetime.now(UTC)
    task_id = f"sample_{now.strftime('%Y%m%d_%H%M%S')}"
    tr = _TaskResult(
        task_id=task_id,
        success=True,
        output="Sample Summary\n\nDetailed content...",
        errors=[],
        files_modified=[],
        execution_time=0.02,
        timestamp=now.isoformat(),
        raw_stdout="stdout preview...\nmore lines...",
        raw_stderr="",
        parsed_output={"content": "ok", "meta": {"note": "sample"}},
        return_code=0,
    )
    orch._write_artifacts(task_id, tr)
    print(f"Created sample artifact: {Path(config.system.results_dir) / (task_id + '.json')}")


def _doctor_command(args):
    """Print effective configuration, then check whether a session can run."""
    from src.core.install_check import infer_role, run_checks

    if "--json" not in args:
        _doctor()
    role = infer_role(os.environ)
    checks = run_checks(os.environ, role)
    ok = all(check.status != "fail" for check in checks)
    if "--json" in args:
        payload = {"ok": ok, "role": role, "checks": [check.model_dump() for check in checks]}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"\nInstall checks ({role}):")
        for check in checks:
            print(f"  {check.status.upper():4s} {check.id}: {check.message}")
            if check.fix:
                print(f"       Fix: {check.fix}")
    if not ok:
        sys.exit(1)


def _doctor():
    """Print effective configuration and check CLI availability."""
    from pathlib import Path as _Path
    from shutil import which as _which
    from subprocess import run as _run

    # Reload env-derived fields to reflect current environment
    try:
        config.reload_from_env()
    except Exception:
        pass

    print("Effective configuration:")
    print(f"  Log level        : {config.system.log_level}")
    print(f"  CLAUDE timeout (s): {config.claude.timeout}")
    print(f"  CLAUDE max_turns  : {config.claude.max_turns} (0=unlimited/CLI default)")
    asks = config.claude.driver_type == "print_resume" and not config.claude.skip_permissions
    print(f"  Permission prompts: {'on' if asks else 'off, agents act without asking'}")
    try:
        print(f"  Guarded write    : {getattr(config.system, 'guarded_write', False)}")
    except Exception:
        pass
    print(f"  Base CWD          : {config.claude.base_cwd}")
    print(f"  Allowed root      : {config.claude.allowed_root}")
    if not config.claude.base_cwd or not config.claude.allowed_root:
        print(
            "  Scope warning     : CLAUDE_BASE_CWD / CLAUDE_ALLOWED_ROOT are unset; path safety is weaker"
        )

    # Basic directory diagnostics (existence and readability)
    print("\nDirectory diagnostics:")
    dirs = {
        "tasks_dir": _Path(config.system.tasks_dir),
        "results_dir": _Path(config.system.results_dir),
        "summaries_dir": _Path(config.system.summaries_dir),
        "logs_dir": _Path(config.system.logs_dir),
    }
    for name, path in dirs.items():
        try:
            path.mkdir(parents=True, exist_ok=True)
            readable = path.exists()
            writable = False
            try:
                # Non-destructive writeability probe in logs dir only
                if name == "logs_dir":
                    tmp = path / ".doctor.tmp"
                    tmp.write_text("ok", encoding="utf-8")
                    tmp.unlink(missing_ok=True)
                    writable = True
            except Exception:
                writable = False
            print(
                f"  {name:14s}: {str(path)} | exists={readable} writable={writable if name == 'logs_dir' else 'n/a'}"
            )
        except Exception as e:
            print(f"  {name:14s}: {str(path)} | ERROR: {e}")

    # Validate working directory allowlist relationship
    try:
        base = _Path(config.claude.base_cwd).resolve() if config.claude.base_cwd else None
        allowed = (
            _Path(config.claude.allowed_root).resolve() if config.claude.allowed_root else None
        )
        if base and allowed:
            within = (allowed in base.parents) or (base == allowed)
            print(f"\nWorking directory allowlist: base_within_allowed={within}")
            if not within:
                print("  WARNING: base CWD is outside allowed root; cwd overrides may be rejected.")
    except Exception as e:
        print(f"\nWorking directory allowlist: check failed: {e}")

    exe = _which("claude") or "claude"
    print(f"\nClaude executable: {exe}")
    try:
        r = _run([exe, "--version"], capture_output=True, text=True, timeout=5)
        print(f"  --version rc={r.returncode} out={r.stdout.strip()[:80]}")
    except Exception as e:
        print(f"  Version check failed: {e}")
    try:
        r2 = _run([exe, "auth", "status"], capture_output=True, text=True, timeout=5)
        print(f"  auth status rc={r2.returncode} (0 means logged in)")
    except Exception as e:
        print(f"  Auth check failed: {e}")


def _health(args=None):
    """Local operability check with exit code for supervisors."""
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path
    from shutil import which as _which

    args = args or []
    as_json = "--json" in args

    checks = {}

    dirs = {
        "tasks_dir": _Path(config.system.tasks_dir),
        "results_dir": _Path(config.system.results_dir),
        "summaries_dir": _Path(config.system.summaries_dir),
        "logs_dir": _Path(config.system.logs_dir),
    }
    dir_errors = {}
    for name, path in dirs.items():
        try:
            path.mkdir(parents=True, exist_ok=True)
            checks[name] = True
        except Exception as e:
            checks[name] = False
            dir_errors[name] = str(e)

    checks["telegram_configured"] = bool(config.telegram.bot_token)
    checks["claude_cli"] = bool(_which("claude"))
    checks["codex_cli"] = bool(_which("codex"))
    checks["backend_available"] = bool(checks["claude_cli"] or checks["codex_cli"])

    required = {*dirs, "backend_available"}
    payload = {
        "ok": all(checks[name] for name in required),
        "checks": checks,
        "errors": dir_errors,
    }

    if as_json:
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Health: {'OK' if payload['ok'] else 'FAIL'}")
        for key, value in checks.items():
            missing = "FAIL" if key in required else "not set up (optional)"
            print(f"  {key:20s}: {'OK' if value else missing}")
        for key, value in dir_errors.items():
            print(f"  {key:20s}: {value}")

    if not payload["ok"]:
        _sys.exit(1)
    return


def _handle_git_commit(args):
    """Handle git-commit command"""
    if not args:
        print("Usage: python main.py git-commit <task_id> [--no-branch] [--push]")
        print("Example: python main.py git-commit abc123 --push")
        return

    task_id = args[0]
    create_branch = "--no-branch" not in args
    push_branch = "--push" in args

    try:
        from src.services.git_automation import GitAutomationService

        git_service = GitAutomationService()

        # For CLI, we'll use a generic description since we don't have task context
        task_description = f"Task {task_id} changes"

        print(f"Committing changes for task {task_id}...")
        result = git_service.safe_commit_task(
            task_id=task_id,
            task_description=task_description,
            create_branch=create_branch,
            push_branch=push_branch,
        )

        if result["success"]:
            print(f"✅ Successfully committed task {task_id}")
            if result["branch_name"]:
                print(f"📁 Branch: {result['branch_name']}")
            if result["files_committed"]:
                print(f"📄 Files committed: {len(result['files_committed'])}")
            if result["sensitive_files_blocked"]:
                print(f"🚫 Sensitive files blocked: {len(result['sensitive_files_blocked'])}")
                for file_path in result["sensitive_files_blocked"]:
                    print(f"  • {file_path}")
            if push_branch and result["branch_name"]:
                print("🚀 Branch pushed to remote")
        else:
            print(f"❌ Failed to commit task {task_id}:")
            for error in result["errors"]:
                print(f"  • {error}")

    except ImportError as e:
        print(f"❌ Git automation service not available: {e}")
    except Exception as e:
        print(f"❌ Error: {e}")


def _handle_git_commit_all(args):
    """Handle git-commit-all command"""
    if not args:
        print("Usage: python main.py git-commit-all <task_id> [--no-branch] [--push]")
        print("⚠️  This commits ALL staged changes - use with caution!")
        return

    task_id = args[0]
    create_branch = "--no-branch" not in args
    push_branch = "--push" in args

    try:
        from src.services.git_automation import GitAutomationService

        git_service = GitAutomationService()

        task_description = f"Task {task_id} changes"

        print(f"Committing all staged changes for task {task_id}...")
        result = git_service.commit_all_staged(
            task_id=task_id,
            task_description=task_description,
            create_branch=create_branch,
            push_branch=push_branch,
        )

        if result["success"]:
            print(f"✅ Successfully committed all staged changes for task {task_id}")
            if result["branch_name"]:
                print(f"📁 Branch: {result['branch_name']}")
            if result["files_committed"]:
                print(f"📄 Files committed: {len(result['files_committed'])}")
            if push_branch and result["branch_name"]:
                print("🚀 Branch pushed to remote")
        else:
            print(f"❌ Failed to commit staged changes for task {task_id}:")
            for error in result["errors"]:
                print(f"  • {error}")

    except ImportError as e:
        print(f"❌ Git automation service not available: {e}")
    except Exception as e:
        print(f"❌ Error: {e}")


def _handle_git_status():
    """Handle git-status command"""
    try:
        from src.services.git_automation import GitAutomationService

        git_service = GitAutomationService()

        print("📊 Git Repository Status")
        print("=" * 30)

        status = git_service.get_git_status_summary()

        if "error" in status:
            if "Not in a git repository" in status["error"]:
                print("❌ Not in a git repository")
            else:
                print(f"❌ {status['error']}")
            return

        print(f"🌿 Branch: {status['current_branch']}")
        print(
            f"🧹 Working directory: {'Clean' if status['working_directory_clean'] else 'Has changes'}"
        )

        if not status["working_directory_clean"]:
            changes = status["changes"]
            print("\n📝 Changes:")
            print(f"  • Modified: {changes['modified']}")
            print(f"  • Created: {changes['created']}")
            print(f"  • Deleted: {changes['deleted']}")
            print(f"  • Total: {changes['total']}")

            if status["staged_files"]:
                print(f"\n📦 Staged files: {len(status['staged_files'])}")
                for file_path in status["staged_files"][:5]:
                    print(f"  • {file_path}")
                if len(status["staged_files"]) > 5:
                    print(f"  • ... and {len(status['staged_files']) - 5} more")

            if status["unstaged_files"]:
                print(f"\n📄 Unstaged files: {len(status['unstaged_files'])}")
                for file_path in status["unstaged_files"][:5]:
                    print(f"  • {file_path}")
                if len(status["unstaged_files"]) > 5:
                    print(f"  • ... and {len(status['unstaged_files']) - 5} more")

            # Safety information
            safety = status["safety"]
            if safety["has_sensitive_files"]:
                print(f"\n🚫 Sensitive files detected: {len(safety['sensitive_files'])}")
                for file_path in safety["sensitive_files"][:5]:
                    print(f"  • {file_path}")
                if len(safety["sensitive_files"]) > 5:
                    print(f"  • ... and {len(safety['sensitive_files']) - 5} more")

    except ImportError as e:
        print(f"❌ Git automation service not available: {e}")
    except Exception as e:
        print(f"❌ Error: {e}")


async def _reload_workers():
    """Reload worker pool configuration from environment variables"""
    print("Reloading worker pool configuration from environment...")

    # Create a temporary orchestrator to access the reload functionality
    orchestrator = TaskOrchestrator()

    try:
        # Check if we need to start the orchestrator first to access workers
        if not orchestrator.running:
            print(
                "Note: Orchestrator is not currently running. This would only apply to a running instance."
            )
            print("Current environment configuration:")
            config.reload_from_env()
            print(f"  MAX_CONCURRENT_TASKS: {config.system.max_concurrent_tasks}")
            print(f"  MAX_QUEUE_SIZE: {config.system.max_queue_size}")
            print(f"  TELEGRAM_RATE_LIMIT_REQUESTS: {config.system.telegram_rate_limit_requests}")
            print(
                f"  TELEGRAM_RATE_LIMIT_WINDOW_SEC: {config.system.telegram_rate_limit_window_sec}"
            )
        else:
            # This would be used if orchestrator is running (future enhancement)
            await orchestrator.reload_worker_pool()
            print("Worker pool reloaded successfully")

    except Exception as e:
        print(f"Failed to reload worker pool: {e}")


if __name__ == "__main__":
    main()
