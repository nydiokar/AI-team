"""The gateway's store of uploaded files: ``state/uploads/<file_id>/<filename>``.

A worker pulls a file from here before it runs the turn. The copy then stays for a
while, because it is also what the chat shows for a sent message: the worker's own
copy lives in a repo the gateway cannot read. ``prune`` is the only cleanup.
"""

import re
import shutil
import time
from pathlib import Path

RETENTION_SEC: int = 30 * 24 * 3600
MAX_TOTAL_BYTES: int = 2 * 1024**3

_FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def staged_file(root: Path, file_id: str) -> Path | None:
    """The stored file, or None when the id is malformed, unknown or expired."""
    if not _FILE_ID.fullmatch(file_id):
        return None
    try:
        return next((p for p in (root / file_id).iterdir() if p.is_file()), None)
    except OSError:
        return None


def prune(root: Path, keep: set[str], now: float | None = None) -> int:
    """Drop files past the retention age, and the oldest ones past the size cap.

    ``keep`` holds the ids a waiting or running turn still needs."""
    cutoff: float = (time.time() if now is None else now) - RETENTION_SEC
    stored: list[tuple[float, int, Path]] = []
    for path in root.glob("*/*"):
        try:
            stat = path.stat()
        except OSError:  # removed by a concurrent sweep
            continue
        stored.append((stat.st_mtime, stat.st_size, path.parent))
    total: int = 0
    removed: int = 0
    for mtime, size, folder in sorted(stored, key=lambda item: item[0], reverse=True):
        total += size
        if folder.name in keep or (mtime >= cutoff and total <= MAX_TOTAL_BYTES):
            continue
        shutil.rmtree(folder, ignore_errors=True)
        removed += 1
    return removed
