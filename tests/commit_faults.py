"""Break one exact COMMIT of a file-backed ``MeshDB``.

``lost``    the write is stored, but the caller is told that the COMMIT failed
``refused`` the write is not stored, and SQLite says so (busy)
``exit``    the write is stored and the process ends before anything after it runs
"""

import os
import sqlite3
from collections.abc import Callable
from typing import Any

from src.control.db import MeshDB

EXIT_CODE = 73


class _Connection:
    def __init__(self, conn: sqlite3.Connection, on_commit: Callable[[Any], None]) -> None:
        self._real = conn
        self._on_commit = on_commit

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
        if sql.strip().rstrip(";").upper() == "COMMIT":
            self._on_commit(self._real)
            return self._real.cursor()
        return self._real.execute(sql, *args)


def _error(text: str, code: int) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError(text)
    error.sqlite_errorcode = code
    return error


class CommitFault:
    """Applies ``mode`` to commit number ``at`` (from 1). ``seen`` counts the commits."""

    def __init__(self, db: MeshDB, mode: str, at: int = 1) -> None:
        self.seen = 0
        self._db, self._mode, self._at = db, mode, at
        self._conn = db._conn

    def __enter__(self) -> "CommitFault":
        self._db._conn = lambda: _Connection(self._conn(), self._commit)
        return self

    def __exit__(self, *_exc: object) -> None:
        del self._db._conn

    def _commit(self, conn: sqlite3.Connection) -> None:
        self.seen += 1
        hit = self.seen == self._at
        if hit and self._mode == "refused":
            raise _error("database is locked", sqlite3.SQLITE_BUSY)
        conn.execute("COMMIT;")
        if hit and self._mode == "exit":
            os._exit(EXIT_CODE)
        if hit and self._mode == "lost":
            raise _error("disk I/O error", sqlite3.SQLITE_IOERR)
