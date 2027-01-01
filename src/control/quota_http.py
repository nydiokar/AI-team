"""Bound the quota receivers through body parsing and the actual DB write."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable

from fastapi import HTTPException, Request
from pydantic import BaseModel, ValidationError

from src.services.quota_operations import QUOTA_BODY_LIMIT

from .turn_queue import BackingStoreError

_SLOTS = threading.BoundedSemaphore(4)
_BODY_TIMEOUT_SEC = 5.0


async def quota_request[M: BaseModel, R](
    request: Request, model: type[M], work: Callable[[M], R]
) -> R:
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="quota_observation_busy")
    release_here = True
    try:
        body = bytearray()
        async with asyncio.timeout(_BODY_TIMEOUT_SEC):
            async for chunk in request.stream():
                if len(body) + len(chunk) > QUOTA_BODY_LIMIT:
                    raise HTTPException(status_code=413, detail="quota_observation_body_too_large")
                body.extend(chunk)
        try:
            payload = model.model_validate_json(body)
        except (ValidationError, ValueError):
            raise HTTPException(status_code=422, detail="invalid_quota_observation") from None
        future = asyncio.get_running_loop().run_in_executor(None, work, payload)

        def finished(done: asyncio.Future[R]) -> None:
            _SLOTS.release()
            if not done.cancelled():
                done.exception()

        future.add_done_callback(finished)
        release_here = False
        return await asyncio.shield(future)
    except TimeoutError:
        raise HTTPException(status_code=408, detail="quota_observation_body_timeout") from None
    except (BackingStoreError, sqlite3.Error, OSError):
        raise HTTPException(status_code=503, detail="quota_observation_unavailable") from None
    finally:
        if release_here:
            _SLOTS.release()
