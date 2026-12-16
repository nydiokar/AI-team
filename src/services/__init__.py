"""Application services: sessions, git, notifications, filesystem, parsing, inspection."""

from .notification_service import NotificationService
from .path_resolver import PathResolution, PathResolver
from .result_text import (
    extract_text_from_payload,
    format_file_change_lines,
    session_reply_text,
    short_failure_reason,
)
from .session_service import SessionService
from .session_store import SessionStore
from .task_parser import TaskParser
from .workflow_service import WorkflowService

try:
    from .file_watcher import AsyncFileWatcher, FileWatcher
except ModuleNotFoundError as exc:
    if exc.name != "watchdog":
        raise

    class _MissingWatchdog:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("File watching requires the optional 'watchdog' package")

    FileWatcher = _MissingWatchdog
    AsyncFileWatcher = _MissingWatchdog

__all__ = [
    "TaskParser",
    "PathResolver",
    "PathResolution",
    "SessionStore",
    "SessionService",
    "WorkflowService",
    "extract_text_from_payload",
    "session_reply_text",
    "short_failure_reason",
    "format_file_change_lines",
    "NotificationService",
    "FileWatcher",
    "AsyncFileWatcher",
]
