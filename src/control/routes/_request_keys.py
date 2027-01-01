"""HTTP side of durable request keys: build the key from a request and word the refusals."""

from __future__ import annotations

from fastapi import HTTPException, Request
from pydantic import BaseModel

from src.control.request_keys import MAX_KEY_LENGTH, RequestKey, body_digest, request_scope


def request_key(
    route: str, request: Request, header: str | None, body: BaseModel
) -> RequestKey | None:
    """The key of this request, or None when the caller sent none."""
    if not header:
        return None
    if len(header) > MAX_KEY_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"Idempotency-Key is longer than {MAX_KEY_LENGTH} characters",
        )
    capability = getattr(request.state, "case_capability", None)
    # A Case capability is reissued per turn; its holder is not.
    caller: str = (
        f"case:{capability.case_id}:{capability.role}:{capability.principal_id}"
        if capability is not None
        else request.headers.get("authorization", "")
    )
    return RequestKey(scope=request_scope(route, caller), key=header, body_digest=body_digest(body))


def reused() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "ok": False,
            "reason": "request_key_reused",
            "detail": "This Idempotency-Key was already used for a different request. "
            "Send the new request with a new key.",
        },
    )


def store_unavailable() -> HTTPException:
    """Nothing was done: the key could not be looked up or reserved."""
    return HTTPException(
        status_code=503,
        detail={"ok": False, "reason": "request_key_store_unavailable"},
    )
