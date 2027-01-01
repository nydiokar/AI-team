"""The session cleanup script, run as a process over temporary databases only."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from src.control.db import MeshDB

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze_sessions.py"


def _session(db: sqlite3.Connection, sid: str, status: str = "closed", **extra: object) -> None:
    values: dict[str, object] = {
        "session_id": sid,
        "backend": "claude",
        "repo_path": "/tmp/x",
        "status": status,
        "created_at": "2026-01-02T03:04:05",
        "updated_at": "2026-01-02T03:04:05",
        **extra,
    }
    marks = ", ".join("?" for _ in values)
    db.execute(
        f"INSERT INTO sessions ({', '.join(values)}) VALUES ({marks})", list(values.values())
    )


@pytest.fixture
def database(tmp_path: Path) -> Path:
    # Where the script used to look, so a run that ignores --db still hits only this file.
    path = tmp_path / "state" / "mesh.db"
    path.parent.mkdir()
    MeshDB(str(path)).close()
    with closing(sqlite3.connect(path)) as db, db:
        _session(db, "done")
        _session(db, "idle-new", "idle")
        _session(db, "pinned", keep_pinned=1)
        _session(db, "noted", keep_note="why")
        _session(db, "with-job")
        _session(db, "with-mail")
        db.execute(
            "INSERT INTO agent_inbox (message_id, recipient_session_id, kind, created_at,"
            " updated_at) VALUES ('m', 'with-mail', 'completion', 't', 't')"
        )
        _session(db, "recent", created_at="2026-12-30T00:00:00")
        db.execute(
            "INSERT INTO jobs (id, session_id, node_id, label, command, started_at, created_at,"
            " updated_at) VALUES ('j', 'with-job', 'n', 'l', 'c', 't', 't', 't')"
        )
        db.execute(
            "INSERT INTO task_events (session_id, task_id, timestamp, success) VALUES ('done', 't1', 't', 1)"
        )
    return path


def _run(*args: object, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _sessions(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as db:
        return {row[0] for row in db.execute("SELECT session_id FROM sessions")}


def _audits(path: Path) -> Iterator[Path]:
    return path.parent.glob("*.cleanup-audit-*")


ALL = {"done", "idle-new", "pinned", "noted", "with-job", "with-mail", "recent"}


def test_database_and_scope_are_required(database: Path, tmp_path: Path) -> None:
    for args in (
        (),
        ("--apply",),
        ("--db", database, "--apply"),
        ("--db", tmp_path / "absent.db"),
        ("--db", database, "--created-before", "9999-01-01", "--apply"),
    ):
        assert _run(*args, cwd=tmp_path).returncode == 2, args
    assert not (tmp_path / "absent.db").exists()
    assert _sessions(database) == ALL


def test_dry_run_is_the_default_and_writes_nothing(database: Path, tmp_path: Path) -> None:
    before = database.read_bytes()
    done = _run("--db", database, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert "delete  done" in done.stdout
    assert "keep    idle-new: status is 'idle'" in done.stdout
    assert "keep    with-job: has jobs" in done.stdout
    assert "keep    with-mail: has agent inbox messages" in done.stdout
    assert database.read_bytes() == before
    assert not list(_audits(database))


def test_apply_deletes_only_finished_unreferenced_sessions_and_audits_them(
    database: Path, tmp_path: Path
) -> None:
    done = _run("--db", database, "--created-before", "2026-06-01", "--apply", cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert _sessions(database) == ALL - {"done"}
    (audit,) = _audits(database)
    record = json.loads(audit.read_text(encoding="utf-8"))
    assert [row["session_id"] for row in record["deleted"]["sessions"]] == ["done"]
    assert record["deleted"]["sessions"][0]["repo_path"] == "/tmp/x"
    assert record["deleted"]["task_events"][0]["session_id"] == "done"
    assert record["database"] == str(database) and "--apply" in record["arguments"]
    if os.name == "posix":
        assert stat.S_IMODE(audit.stat().st_mode) == 0o600


def test_named_scope_leaves_other_sessions(database: Path, tmp_path: Path) -> None:
    done = _run(
        "--db",
        database,
        "--session-id",
        "recent",
        "--session-id",
        "pinned",
        "--session-id",
        "gone",
        "--apply",
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr
    assert "keep    pinned: marked to keep" in done.stdout
    assert "keep    gone: not found" in done.stdout
    assert _sessions(database) == ALL - {"recent"}


# Runs the script with an fsync that fails, as a full or broken disk would.
_NO_FSYNC = """
import os, runpy, sys
def fail(_):
    raise OSError("disk full")
os.fsync = fail
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def test_nothing_is_deleted_without_a_durable_audit(database: Path, tmp_path: Path) -> None:
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            _NO_FSYNC,
            str(SCRIPT),
            "--db",
            str(database),
            "--session-id",
            "done",
            "--apply",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode != 0 and "disk full" in done.stderr
    assert _sessions(database) == ALL
    assert not list(_audits(database))


def test_every_session_column_in_the_schema_is_checked(database: Path) -> None:
    """A new table that refers to sessions must be added to the script's checks."""
    source = SCRIPT.read_text(encoding="utf-8")
    checks = source.split('REFERENCES_SQL: str = """')[1].split('"""')[0]
    handled = {
        "sessions": {"session_id"},
        "task_events": {"session_id"},
        "agent_inbox": {"recipient_session_id", "sender_session_id"},  # agent_inbox module
    }
    with closing(sqlite3.connect(database)) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        for table in tables:
            for column in (r[1] for r in db.execute(f"PRAGMA table_info({table})")):
                if not column.endswith("session_id") or column.endswith("backend_session_id"):
                    continue
                if column in handled.get(table, set()):
                    continue
                assert f"FROM {table}" in checks and column in checks, f"{table}.{column}"
