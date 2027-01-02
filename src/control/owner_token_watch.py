"""Bring uses of the raw owner token to zero, then stop.

The gateway runs one pass a minute. It stores the uses counted since the last pass and
decides whether the owner should hear about them:

* at most one message in ``NOTICE_INTERVAL``, and only about a source not reported before;
* after ``QUIET_PERIOD`` of watching without an accepted use (time in which the gateway was
  down, or that a clock correction added, does not count), ``OWNER_TOKEN_RETIRED`` turns on, the
  owner gets one final message, and the token only signs devices in from then on;
* afterwards a message means that something new tried the token and was refused.

A message that could not be delivered is not marked as sent, so a pass ``RETRY_AFTER`` later
repeats it. That also holds for the final message, across restarts.
Retirement happens once: an owner who clears the flag is not overruled.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel

from src.control import caller_identity
from src.control.caller_identity import OWNER_TOKEN_RETIRED_FLAG, OwnerTokenUse

SIGN_IN_ROUTE = "/api/owner/session"
QUIET_PERIOD = timedelta(days=7)
NOTICE_INTERVAL = timedelta(hours=24)
# Everything seen on the first day is one message.
FIRST_NOTICE_AFTER = timedelta(hours=24)
INTERVAL_SEC = 60.0
# The most that one pass adds to the quiet time, however long ago the last one was.
MAX_STEP = timedelta(hours=1)
# A send can time out after the message went through, so a retry must not be quick.
RETRY_AFTER = timedelta(hours=1)
_MAX_LISTED = 5
RUNBOOK = "docs/RUNBOOKS/CALLER_IDENTITY.md"


class WatchState(BaseModel):
    started_at: datetime
    notified_at: datetime | None
    retired_at: datetime | None
    quiet_seconds: float = 0.0
    last_pass_at: datetime | None = None
    uses_seen: int = 0


class Notice(BaseModel):
    """One message to the owner, and what to mark once it was delivered."""

    title: str
    text: str
    sources: list[str]


def read_state(conn: sqlite3.Connection) -> WatchState | None:
    row = conn.execute(
        "SELECT started_at, notified_at, retired_at, quiet_seconds, last_pass_at, uses_seen "
        "FROM owner_token_watch WHERE id = 1"
    ).fetchone()
    return WatchState.model_validate(dict(row)) if row is not None else None


def accepted_uses(conn: sqlite3.Connection) -> int:
    """How often the token was accepted for anything but a sign-in. A count, because the
    time of a use is only as good as the clock was."""
    row = conn.execute(
        "SELECT COALESCE(SUM(uses), 0) FROM owner_token_uses WHERE refused = 0 AND route != ?",
        (SIGN_IN_ROUTE,),
    ).fetchone()
    return int(row[0])


def observe(conn: sqlite3.Connection, state: WatchState, now: datetime) -> WatchState:
    """``state`` after this pass: the quiet time grows by what was watched, or starts over."""
    uses = accepted_uses(conn)
    quiet = 0.0
    if state.last_pass_at is not None and uses == state.uses_seen:
        step = (now - state.last_pass_at).total_seconds()
        quiet = state.quiet_seconds + min(max(step, 0.0), MAX_STEP.total_seconds())
    return state.model_copy(update={"quiet_seconds": quiet, "last_pass_at": now, "uses_seen": uses})


def should_retire(state: WatchState) -> bool:
    return state.retired_at is None and state.quiet_seconds >= QUIET_PERIOD.total_seconds()


def retired_notice() -> Notice:
    return Notice(
        title="Your token is retired",
        text=(
            f"Nothing has used your raw owner token for {QUIET_PERIOD.days} days, so the gateway "
            "now accepts it only for signing in a device. Agents use their own identity. This "
            "check is finished; you will only hear from it if something new tries the token.\n"
            f"To undo: clear the {OWNER_TOKEN_RETIRED_FLAG} flag."
        ),
        sources=[],
    )


def pending_notice(conn: sqlite3.Connection, state: WatchState, now: datetime) -> Notice | None:
    """The final message until it was delivered; after that, or before retirement, a message
    about sources not reported yet. None when there is nothing to say or it is too early."""
    if state.retired_at is not None and (
        state.notified_at is None or state.notified_at < state.retired_at
    ):
        return retired_notice()
    if now - state.started_at < FIRST_NOTICE_AFTER:
        return None
    if state.notified_at is not None and now - state.notified_at < NOTICE_INTERVAL:
        return None
    rows = conn.execute(
        "SELECT source, peer, client, session_claim, route, refused, first_seen, last_seen, uses "
        "FROM owner_token_uses WHERE reported_at IS NULL ORDER BY last_seen DESC"
    ).fetchall()
    uses = [OwnerTokenUse.model_validate(dict(row)) for row in rows]
    if not uses:
        return None
    lines = [f"- {describe(conn, use)}" for use in uses[:_MAX_LISTED]]
    if len(uses) > _MAX_LISTED:
        lines.append(f"- and {len(uses) - _MAX_LISTED} more")
    return Notice(
        title="Your owner token was used",
        text=(
            "New uses of your raw owner token:\n"
            + "\n".join(lines)
            + "\n\nA browser you just signed in is expected. For anything else, run "
            f"`python scripts/agent_api.py GET /api/identity/owner-token` or see {RUNBOOK}."
        ),
        sources=[use.source for use in uses],
    )


def nodes_at(conn: sqlite3.Connection, peer: str) -> list[str]:
    """Carriers registered at this address and seen in the last 30 days."""
    cutoff = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    rows = conn.execute(
        "SELECT node_id FROM nodes WHERE tailscale_ip = ? AND last_heartbeat >= ? "
        "ORDER BY last_heartbeat DESC",
        (peer, cutoff),
    ).fetchall()
    return [str(row[0]) for row in rows]


def agents_working_at(conn: sqlite3.Connection, moment: str) -> list[str]:
    """Agents whose turn was running at ``moment``: who to ask first, not proof."""
    rows = conn.execute(
        "SELECT DISTINCT COALESCE(n.name, t.session_id) FROM mesh_tasks t "
        "LEFT JOIN caller_names n ON n.kind = 'agent' AND n.subject_id = t.session_id "
        "WHERE t.queue_protocol = 1 AND t.started_at <= ? "
        "AND (t.completed_at IS NULL OR t.completed_at >= ?) "
        "AND t.created_at >= ? LIMIT 6",
        (
            moment,
            moment,
            (datetime.fromisoformat(moment) - timedelta(days=2)).isoformat(),
        ),
    ).fetchall()
    return [str(row[0]) for row in rows]


def describe(conn: sqlite3.Connection, use: OwnerTokenUse) -> str:
    nodes = nodes_at(conn, use.peer)
    place = f"{nodes[0]} ({use.peer})" if nodes else use.peer or "an unknown address"
    verb = "signed in" if use.route == SIGN_IN_ROUTE else f"called {use.route}"
    if use.refused:
        verb = f"was refused at {use.route}"
    times = f"{use.uses}x, last {use.last_seen[:16].replace('T', ' ')} UTC"
    line = f"{use.client or 'unknown client'} on {place} {verb} ({times})"
    working = agents_working_at(conn, use.last_seen) if use.route != SIGN_IN_ROUTE else []
    return f"{line}; working then: {', '.join(working)}" if working else line


class WatchReport(BaseModel):
    """What the watch knows, for the owner and for whoever investigates a use."""

    state: WatchState | None
    uses: list[tuple[OwnerTokenUse, str]]


def report(conn: sqlite3.Connection) -> WatchReport:
    return WatchReport(
        state=read_state(conn),
        uses=[(use, describe(conn, use)) for use in caller_identity.list_owner_token_uses(conn)],
    )
