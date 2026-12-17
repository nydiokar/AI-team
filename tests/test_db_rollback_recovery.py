"""Rollback-failure recovery for managed and legacy SQLite writes.

A cleanup error must never replace the primary write error, and a connection
left with an open transaction must not be reused by a later write on the same
thread.
"""

import sqlite3
from pathlib import Path

import pytest

from src.control.db import MeshDB


class _RollbackFailConn:
    """Delegate to a real connection but refuse every ROLLBACK."""

    def __init__(self, real: sqlite3.Connection) -> None:
        self._real = real

    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
        if sql.strip().upper().startswith("ROLLBACK"):
            raise sqlite3.OperationalError("injected rollback failure")
        return self._real.execute(sql, *args)

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)


def test_legacy_write_preserves_primary_error_and_discards_conn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = MeshDB(str(tmp_path / "m.db"))
    real = db._conn()

    with monkeypatch.context() as patch:
        patch.setattr(db, "_conn", lambda: _RollbackFailConn(real))
        with pytest.raises(sqlite3.IntegrityError, match="injected primary"):
            with db._write():
                raise sqlite3.IntegrityError("injected primary")

    assert getattr(db._local, "conn", None) is None
    fresh = db._conn()
    assert fresh is not real
    with db._write() as conn:
        conn.execute("CREATE TABLE recovered (x INTEGER)")
    assert db._conn().execute("SELECT COUNT(*) FROM recovered").fetchone()[0] == 0


def test_managed_write_preserves_primary_error_with_rollback_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = MeshDB(str(tmp_path / "m.db"))
    real = db._conn()

    with monkeypatch.context() as patch:
        patch.setattr(db, "_conn", lambda: _RollbackFailConn(real))
        with pytest.raises(sqlite3.IntegrityError, match="injected primary") as caught:
            with db._managed_write("probe", deadline_sec=1.0):
                raise sqlite3.IntegrityError("injected primary")

    assert any("ROLLBACK also failed" in note for note in caught.value.__notes__)
    assert getattr(db._local, "conn", None) is None
    with db._write() as conn:
        conn.execute("CREATE TABLE recovered (x INTEGER)")
    assert db.get_task("no-row") is None


def test_managed_write_restores_busy_timeout_after_body_error(tmp_path: Path) -> None:
    db = MeshDB(str(tmp_path / "m.db"))

    with pytest.raises(RuntimeError, match="boom"):
        with db._managed_write("probe", deadline_sec=1.0):
            raise RuntimeError("boom")

    assert db._conn().execute("PRAGMA busy_timeout").fetchone()[0] == 15000
