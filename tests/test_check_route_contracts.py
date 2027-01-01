"""The route contract gate: what counts as a violation, and what the ratchet refuses.

Run: ``uv run --locked pytest tests/test_check_route_contracts.py``
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from scripts.quality import check_route_contracts as gate
from src.control.body_cap import BodyCapMiddleware


class ThingOut(BaseModel):
    name: str


def _require_auth() -> None:
    return None


def _app() -> FastAPI:
    app = FastAPI()
    auth = APIRouter(dependencies=[Depends(_require_auth)])

    @auth.get("/enforced")
    def enforced() -> ThingOut:
        return ThingOut(name="a")

    @auth.get("/enforced-list", response_model=list[ThingOut])
    def enforced_list() -> list[dict[str, str]]:
        return []

    @auth.get("/documented-only", responses={200: {"model": ThingOut}})
    def documented_only() -> JSONResponse:
        return JSONResponse({})

    @auth.get("/bypassed", response_model=ThingOut)
    def bypassed():
        return JSONResponse({})

    @auth.get("/untyped")
    def untyped() -> dict[str, str]:
        return {}

    app.include_router(auth)

    @app.get("/open")
    def open_route() -> ThingOut:
        return ThingOut(name="a")

    late = APIRouter()

    @late.get("/auth-at-include")
    def auth_at_include() -> ThingOut:
        return ThingOut(name="a")

    app.include_router(late, prefix="/v1", dependencies=[Depends(_require_auth)])
    return app


def test_unenforced_response_models_are_reported() -> None:
    found = {v for v in gate.violations("t", _app()) if v.startswith("response ")}
    assert found == {
        "response t GET /documented-only",
        "response t GET /bypassed",
        "response t GET /untyped",
    }


def test_a_route_without_an_auth_dependency_is_reported() -> None:
    found = {v for v in gate.violations("t", _app()) if v.startswith("auth ")}
    assert found == {"auth t GET /open"}


def test_a_declared_body_without_a_cap_is_reported() -> None:
    app = FastAPI()
    app.add_middleware(BodyCapMiddleware, rules=[(r"/capped/[^/]+", 16)])

    @app.post("/capped/{thing_id}")
    def capped(thing_id: str, body: ThingOut) -> ThingOut:
        return body

    @app.put("/uncapped/{thing_id}")
    def uncapped(thing_id: str, body: ThingOut) -> ThingOut:
        return body

    @app.post("/no-body")
    def no_body() -> ThingOut:
        return ThingOut(name="a")

    found = {v for v in gate.violations("t", app) if v.startswith("body ")}
    assert found == {"body t PUT /uncapped/{thing_id}"}


def test_a_missing_body_cap_cannot_be_recorded() -> None:
    entry = "body t PUT /uncapped"
    assert gate.problems({entry}, {entry}, {entry}) == [f"new violation: {entry}"]


def test_ratchet_accepts_only_what_is_recorded() -> None:
    old = "response t GET /old"
    assert gate.problems({old}, {old}, {old}) == []


def test_ratchet_refuses_a_new_violation() -> None:
    new = "response t GET /new"
    assert gate.problems({new}, set(), set()) == [f"new violation: {new}"]


def test_ratchet_refuses_an_entry_the_base_revision_does_not_have() -> None:
    new = "response t GET /new"
    assert gate.problems({new}, {new}, set()) == [f"added to the baseline: {new}"]


def test_ratchet_refuses_a_resolved_entry_left_in_the_baseline() -> None:
    old = "response t GET /old"
    assert gate.problems(set(), {old}, {old}) == [f"resolved, remove with --reduce: {old}"]


def test_a_missing_auth_dependency_cannot_be_recorded() -> None:
    entry = "auth t GET /open"
    assert gate.problems({entry}, {entry}, {entry}) == [f"new violation: {entry}"]


def test_the_application_matches_its_baseline() -> None:
    assert gate.main([]) == 0
