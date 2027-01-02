"""Delete finished sessions that never had a turn, with an audit record of every row.

A session is deleted only when it is closed or cancelled, has no mesh_tasks row,
is not kept, pinned or paused, and nothing else refers to it. Its task_events and
session_metadata rows go with it. Session JSON files on disk are NOT touched, so
the gateway can still answer for a deleted session from its JSON copy.

Before the delete commits, the complete rows are written to
``<db>.cleanup-audit-<time>.json`` (mode 0600). No audit, no delete.

Usage:
  python scripts/analyze_sessions.py --db PATH                                 # dry run
  python scripts/analyze_sessions.py --db PATH --session-id ID [...] --apply
  python scripts/analyze_sessions.py --db PATH --created-before 2026-12-01 --apply
"""

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path

from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.control import agent_inbox  # noqa: E402

BUSY_TIMEOUT_SEC: float = 5.0
FINISHED: tuple[str, ...] = ("closed", "cancelled")

# One row per kind of record that refers to session :sid. The agent inbox is asked
# through its own module, the only reader of that table.
REFERENCES_SQL: str = """
SELECT 'turns (mesh_tasks)' WHERE EXISTS (SELECT 1 FROM mesh_tasks WHERE session_id = :sid)
UNION ALL SELECT 'turns sent to other sessions (mesh_tasks)'
    WHERE EXISTS (SELECT 1 FROM mesh_tasks WHERE sender_session_id = :sid)
UNION ALL SELECT 'app run attempts'
    WHERE EXISTS (SELECT 1 FROM inference_run_attempts WHERE session_id = :sid)
UNION ALL SELECT 'jobs' WHERE EXISTS (SELECT 1 FROM jobs WHERE session_id = :sid)
UNION ALL SELECT 'approvals' WHERE EXISTS (SELECT 1 FROM approvals WHERE session_id = :sid)
UNION ALL SELECT 'Case links (flow_links)' WHERE EXISTS
    (SELECT 1 FROM flow_links WHERE entity_type = 'session' AND entity_id = :sid)
UNION ALL SELECT 'Case history (flow_events)' WHERE EXISTS
    (SELECT 1 FROM flow_events WHERE entity_type = 'session' AND entity_id = :sid)
UNION ALL SELECT 'delegated assignments' WHERE EXISTS
    (SELECT 1 FROM delegated_assignments
      WHERE requester_session_id = :sid OR worker_session_id = :sid)
UNION ALL SELECT 'Case birth authority'
    WHERE EXISTS (SELECT 1 FROM case_birth_authorities WHERE session_id = :sid)
UNION ALL SELECT 'Case capability'
    WHERE EXISTS (SELECT 1 FROM case_capabilities WHERE session_id = :sid)
UNION ALL SELECT 'Case evidence reads'
    WHERE EXISTS (SELECT 1 FROM case_evidence_reads WHERE session_id = :sid)
UNION ALL SELECT 'sender capability'
    WHERE EXISTS (SELECT 1 FROM mesh_sender_capabilities WHERE sender_session_id = :sid)
UNION ALL SELECT 'cache heartbeat'
    WHERE EXISTS (SELECT 1 FROM session_cache_heartbeats WHERE session_id = :sid)
UNION ALL SELECT 'cache heartbeat owner'
    WHERE EXISTS (SELECT 1 FROM session_cache_heartbeat_owners WHERE session_id = :sid)
UNION ALL SELECT 'telemetry turns' WHERE EXISTS (SELECT 1 FROM llm_turns WHERE session_id = :sid)
UNION ALL SELECT 'telemetry events' WHERE EXISTS (SELECT 1 FROM llm_events WHERE session_id = :sid)
UNION ALL SELECT 'a continuation of it'
    WHERE EXISTS (SELECT 1 FROM sessions WHERE continued_from = :sid)
UNION ALL SELECT 'a child of it (session_metadata)'
    WHERE EXISTS (SELECT 1 FROM session_metadata WHERE parent_id = :sid)
UNION ALL SELECT 'a manual title' WHERE EXISTS
    (SELECT 1 FROM session_metadata WHERE session_id = :sid AND COALESCE(manual_title, '') != '')
"""

Row = dict[str, str | int | float | None]


class AuditRecord(BaseModel):
    time: str
    database: str
    arguments: list[str]
    deleted: dict[str, list[Row]]  # table name -> complete rows


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--db", required=True, type=Path, help="database file; must exist")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--session-id", action="append", help="a session to delete; repeatable")
    scope.add_argument(
        "--created-before", type=date.fromisoformat, help="sessions created before YYYY-MM-DD (UTC)"
    )
    parser.add_argument("--apply", action="store_true", help="delete; the default only reports")
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error(f"no such database: {args.db}")
    if args.apply and not (args.session_id or args.created_before):
        parser.error("--apply needs --session-id or --created-before")
    if args.created_before and args.created_before > datetime.now(UTC).date():
        parser.error("--created-before cannot be in the future")
    return args


def refusal(conn: sqlite3.Connection, session: sqlite3.Row) -> str:
    """Why this session must stay; empty when it is safe to delete."""
    if session["status"] not in FINISHED:
        return f"status is {session['status']!r}, not closed or cancelled"
    if session["keep_pinned"] or session["keep_note"]:
        return "marked to keep"
    if session["turn_queue_paused"] or session["turn_queue_hold"]:
        return "its turn queue is paused or held"
    if session["current_case_id"]:
        return "belongs to a Case"
    found = conn.execute(REFERENCES_SQL, {"sid": session["session_id"]}).fetchall()
    kinds = [row[0] for row in found]
    if agent_inbox.refers_to_session(conn, session["session_id"]):
        kinds.append("agent inbox messages")
    return "has " + ", ".join(kinds) if kinds else ""


def select(
    conn: sqlite3.Connection, session_ids: list[str] | None, created_before: date | None
) -> tuple[list[str], dict[str, str]]:
    """Split the sessions in scope into those to delete and those to keep, with reasons."""
    rows = {row["session_id"]: row for row in conn.execute("SELECT * FROM sessions")}
    delete: list[str] = []
    skipped: dict[str, str] = {}
    for sid in dict.fromkeys(session_ids or sorted(rows)):
        session = rows.get(sid)
        if session is None:
            skipped[sid] = "not found"
            continue
        if created_before:
            try:
                created = datetime.fromisoformat(session["created_at"]).date()
            except ValueError:
                skipped[sid] = "unreadable creation time"
                continue
            if created >= created_before:
                continue
        reason = refusal(conn, session)
        if reason:
            skipped[sid] = reason
        else:
            delete.append(sid)
    return delete, skipped


def report(delete: list[str], skipped: dict[str, str]) -> None:
    for sid, reason in skipped.items():
        print(f"keep    {sid}: {reason}")
    for sid in delete:
        print(f"delete  {sid}")
    print(f"to delete: {len(delete)}, kept: {len(skipped)}")


def rows_to_delete(conn: sqlite3.Connection, session_ids: list[str]) -> dict[str, list[Row]]:
    rows: dict[str, list[Row]] = {"sessions": [], "task_events": [], "session_metadata": []}
    for sid in session_ids:
        found = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (sid,))
        rows["sessions"] += map(dict, found)
        found = conn.execute("SELECT * FROM task_events WHERE session_id = ?", (sid,))
        rows["task_events"] += map(dict, found)
        found = conn.execute("SELECT * FROM session_metadata WHERE session_id = ?", (sid,))
        rows["session_metadata"] += map(dict, found)
    return rows


def write_audit(database: Path, record: AuditRecord) -> Path:
    """Write the record beside the database and make it durable, or raise."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = database.with_name(f"{database.name}.cleanup-audit-{stamp}.json")
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(record.model_dump(), stream, indent=1)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "posix":  # the new name must survive a power loss too
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


# The connection and the writes stay at module level: controller_db.yaml allows them there.
if __name__ == "__main__":
    args = parse_args(sys.argv[1:])
    database: Path = args.db.resolve()
    mode: str = "rw" if args.apply else "ro"  # neither creates a file
    db = sqlite3.connect(
        f"{database.as_uri()}?mode={mode}",
        uri=True,
        timeout=BUSY_TIMEOUT_SEC,
        isolation_level=None,
    )
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")  # session_metadata rows cascade
        # Selection and delete share one transaction, so nothing changes between them.
        if args.apply:
            db.execute("BEGIN IMMEDIATE")
        else:
            db.execute("BEGIN")
        delete, skipped = select(db, args.session_id, args.created_before)
        report(delete, skipped)
        if not args.apply:
            print("DRY RUN: pass --apply with a scope to delete.")
        elif delete:
            audit: Path = write_audit(
                database,
                AuditRecord(
                    time=datetime.now(UTC).isoformat(),
                    database=str(database),
                    arguments=sys.argv[1:],
                    deleted=rows_to_delete(db, delete),
                ),
            )
            db.executemany("DELETE FROM task_events WHERE session_id = ?", [(s,) for s in delete])
            db.executemany("DELETE FROM sessions WHERE session_id = ?", [(s,) for s in delete])
            db.execute("COMMIT")
            print(f"APPLIED. deleted: {len(delete)}. audit: {audit}")
    finally:
        db.close()  # an uncommitted transaction is rolled back
