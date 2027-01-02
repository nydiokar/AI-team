"""App run routes (#475): an app key creates, reads and cancels its own runs.

These three routes take app keys and nothing else, and an app key reaches nothing else
(``app_keys.AppKeyScopeMiddleware``). The owner route at the end reports the counts.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, JsonValue

from src.control import app_keys, app_run_admission
from src.control import control_api as core
from src.control.app_keys import AppKey
from src.control.app_runs import (
    COST_WINDOW_DAYS,
    TERMINAL_STATUSES,
    AppRunCounts,
    AppRunRecord,
    AppRunUsage,
    RunCreate,
    RunRefused,
    RunStatus,
)
from src.control.caller_identity import Caller
from src.control.node_inspector import nudge_node_direct
from src.control.turn_queue import TurnQueueError
from src.control.turn_scheduler import notify_turn_queue_changed, subscribe_turn_changes
from src.services.pricing import TokenTotals, estimate_cost

MAX_WAIT_SEC = 30
MAX_WAITERS_PER_APP = 8
MAX_WAITERS = 32
# Checking a request costs gateway threads, and a refused one counts against no limit.
MAX_ADMISSIONS_PER_APP = 2
# How often a waiter looks for a client that left, and re-reads without a signal.
_SLICE_SEC = 0.5
_REREAD_SEC = 2.0
# The turn signal is shared by every turn, so a busy gateway must not become a busy read.
_MIN_REREAD_SEC = 0.1


# Documents the credential in the OpenAPI file; ``_require_app_key`` checks it.
_APP_KEY_SCHEME = HTTPBearer(auto_error=False, scheme_name="AppKey", description="aitk_… app key")


class RunAccepted(BaseModel):
    run_id: str
    status: RunStatus


class RunAttemptOut(BaseModel):
    attempt: int
    created_at: str
    ended_at: str | None
    outcome: str | None


class RunOut(BaseModel):
    run_id: str
    status: RunStatus
    error_code: str | None
    output: JsonValue
    model_used: str | None
    usage: JsonValue
    access: str
    backend: str
    model: str
    created_at: str
    updated_at: str
    completed_at: str | None
    attempts: list[RunAttemptOut]


class AppRunSummary(AppRunCounts):
    # An estimate from tokens and model. None: no run could be priced.
    estimated_cost_usd_30d: float | None
    # Finished runs that are not in the estimate: no price for the model, or no usage.
    unpriced_runs_30d: int


def app_run_summaries(counts: list[AppRunCounts], usage: list[AppRunUsage]) -> list[AppRunSummary]:
    """Open runs and estimated cost per app, for the apps that have either."""
    open_runs = {c.app: c for c in counts}
    cost: dict[str, float] = {}
    unpriced: dict[str, int] = {}
    for row in usage:
        unpriced[row.app] = unpriced.get(row.app, 0) + row.runs_without_usage
        if not row.runs_with_usage:
            continue
        usd = estimate_cost(
            row.model,
            TokenTotals(
                input=row.input,
                output=row.output,
                cache_read=row.cache_read,
                cache_creation=row.cache_creation,
            ),
        ).usd_total
        if usd is None:
            unpriced[row.app] += row.runs_with_usage
        else:
            cost[row.app] = cost.get(row.app, 0.0) + usd
    return [
        AppRunSummary(
            app=app,
            waiting=open_runs[app].waiting if app in open_runs else 0,
            running=open_runs[app].running if app in open_runs else 0,
            estimated_cost_usd_30d=round(cost[app], 6) if app in cost else None,
            unpriced_runs_30d=unpriced.get(app, 0),
        )
        for app in sorted(open_runs.keys() | unpriced.keys())
    ]


class RunCountsOut(BaseModel):
    apps: list[AppRunSummary]


def _refusal(status: int, reason: str, message: str = "") -> HTTPException:
    detail: dict[str, object] = {"ok": False, "reason": reason}
    if message:
        detail["message"] = message
    return HTTPException(status_code=status, detail=detail)


def _run_out(record: AppRunRecord) -> RunOut:
    return RunOut.model_validate(record.model_dump())


class _Waiters:
    """Open ``?wait=`` requests, bounded per app and in total."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.per_app: Counter[str] = Counter()

    @contextmanager
    def place(self, app: str) -> Iterator[None]:
        with self.lock:
            if self.per_app[app] >= MAX_WAITERS_PER_APP or self.per_app.total() >= MAX_WAITERS:
                raise _refusal(429, "too_many_waiters")
            self.per_app[app] += 1
        try:
            yield
        finally:
            with self.lock:
                self.per_app[app] -= 1


class _Admissions:
    """Requests being checked and stored, bounded per app."""

    def __init__(self) -> None:
        self.per_app: Counter[str] = Counter()

    async def run[Result](self, app: str, operation: Callable[[], Result]) -> Result:
        """``_stored(operation)``, or ``429``. The place is held until the thread
        ends, also when the client has left."""
        if self.per_app[app] >= MAX_ADMISSIONS_PER_APP:
            raise _refusal(429, "too_many_admissions")
        self.per_app[app] += 1
        task = asyncio.ensure_future(_stored(operation))

        def leave(done: asyncio.Future[Result]) -> None:
            self.per_app[app] -= 1
            if not done.cancelled():
                done.exception()  # retrieved, also when nobody waits any more

        task.add_done_callback(leave)
        return await asyncio.shield(task)


def _store() -> Any:
    db = core._db()
    if db is None:
        raise _refusal(503, "run_store_unavailable")
    return db


async def _stored[Result](operation: Callable[[], Result]) -> Result:
    """One blocking run operation off the event loop, with its refusals as HTTP."""
    try:
        return await asyncio.to_thread(operation)
    except RunRefused as exc:
        raise _refusal(exc.status, exc.reason, exc.message) from None
    except TurnQueueError as exc:
        raise _refusal(exc.status_code, exc.code) from exc
    except sqlite3.Error as exc:
        raise _refusal(503, "run_store_unavailable") from exc


def build_router(orchestrator: Any, *, require_auth: Callable[..., Awaitable[None]]) -> APIRouter:
    router = APIRouter()
    waiters = _Waiters()
    admissions = _Admissions()

    async def _require_app_key(
        request: Request,
        _documented: HTTPAuthorizationCredentials | None = Security(_APP_KEY_SCHEME),
    ) -> AppKey:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        value = value.strip()
        if not value:
            raise _refusal(401, "not_authenticated")
        if value.lower().startswith(app_keys.KEY_PREFIX):
            db = _store()
            authorization = request.headers["authorization"]
            key = await _stored(lambda: app_keys.live_key(db.app_key_record, authorization))
            if key is None:
                raise _refusal(401, "invalid_app_key")
            request.state.caller = Caller(kind="app", id=key.key_id, name=key.app)
            return key
        # Some other credential: a live one learns that these routes are not for it.
        await require_auth(request, HTTPAuthorizationCredentials(scheme=scheme, credentials=value))
        raise _refusal(403, "app_key_required")

    async def _own_run(db: Any, key: AppKey, run_id: str) -> AppRunRecord:
        record = await _stored(lambda: db.get_app_run(key.app, run_id))
        if record is None:
            raise _refusal(404, "run_not_found")
        return record

    @router.post("/api/runs", status_code=202, response_model=RunAccepted)
    async def create_run(
        body: RunCreate,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        key: AppKey = Depends(_require_app_key),
    ) -> RunAccepted:
        """Create a run. App key only; ``Idempotency-Key`` is required, and a repeat
        with the same body returns the same run (`409 idempotency_key_reused` for
        another body). The body is limited to 4 MiB, and instructions, text and
        schema together to 262,144 characters. Other refusals: `403 not_allowed`,
        `409 access_unavailable`, `422 invalid_schema`, `422 invalid_image`,
        `422 unknown_model`, `429 daily_limit_reached`, `429 run_queue_full`.
        Temporary, send the same request again: `429 too_many_admissions` (more than
        two requests of this app are being checked) and, for a body over 256 KiB,
        `429 concurrency_limit_reached` (two of its large bodies are being read).

        In `output_schema`, `pattern` uses Rust regex syntax (no look-around or
        back-references), with at most 256 characters, 1,000 parts after repetitions
        are expanded and 32 different patterns; a string over 10,000 characters does
        not satisfy it. `patternProperties` is refused."""
        db = _store()
        record, _ = await admissions.run(
            key.app,
            lambda: app_run_admission.admit_run(
                db,
                orchestrator.session_service.store,
                key,
                body,
                idempotency_key,
            ),
        )
        return RunAccepted(run_id=record.run_id, status=record.status)

    @router.get("/api/runs/{run_id}", response_model=RunOut)
    async def get_run(
        request: Request,
        run_id: str,
        wait: int = Query(default=0, ge=0, le=MAX_WAIT_SEC),
        key: AppKey = Depends(_require_app_key),
    ) -> RunOut:
        """One of the app's own runs. With ``wait``, answers when the run ends or after
        that many seconds (`429 too_many_waiters`)."""
        db = _store()
        if not wait:
            return _run_out(await _own_run(db, key, run_id))
        loop = asyncio.get_running_loop()
        end = loop.time() + wait
        with subscribe_turn_changes() as changes, waiters.place(key.app):
            while True:
                # Cleared before the read, so a change during it is not lost.
                changes.clear()
                record = await _own_run(db, key, run_id)
                reread = loop.time() + _REREAD_SEC
                if record.status in TERMINAL_STATUSES:
                    return _run_out(record)
                await asyncio.sleep(_MIN_REREAD_SEC)
                while True:
                    now = loop.time()
                    if now >= end or await request.is_disconnected():
                        return _run_out(record)
                    if await changes.wait(min(_SLICE_SEC, end - now)) or loop.time() >= reread:
                        break

    @router.post("/api/runs/{run_id}/cancel", response_model=RunOut)
    async def cancel_run(run_id: str, key: AppKey = Depends(_require_app_key)) -> RunOut:
        """Cancel one of the app's own runs. A waiting run ends at once; a working one
        stays ``running`` until its attempt stops. Repeating is harmless."""
        db = _store()
        done = await _stored(lambda: db.cancel_app_run(key.app, run_id))
        if done is None:
            raise _refusal(404, "run_not_found")
        if done.turn_changed:
            notify_turn_queue_changed()
        if done.node_id:
            # The cancel is claimable now; polling covers a nudge that fails.
            await asyncio.to_thread(nudge_node_direct, done.node_id, db)
        return _run_out(done.record)

    @router.get(
        "/api/app-runs/counts",
        response_model=RunCountsOut,
        dependencies=[Depends(require_auth)],
    )
    async def run_counts(request: Request) -> RunCountsOut:
        """Per app: waiting and running runs, and the estimated cost of the runs that
        ended in the last 30 days, with how many of them are not in the estimate. The
        cost is ``null`` when none could be priced. Owner only."""
        caller = core._caller(request)
        shared_is_owner = (
            caller is not None and caller.kind == "node" and not core._has_owner_token()
        )
        if caller is None or not (caller.kind in ("owner", "owner_token") or shared_is_owner):
            raise _refusal(403, "owner_required")
        db = _store()
        since = (datetime.now(UTC) - timedelta(days=COST_WINDOW_DAYS)).isoformat()
        apps = await _stored(
            lambda: app_run_summaries(db.app_run_counts(), db.app_run_usage(since))
        )
        return RunCountsOut(apps=apps)

    return router
