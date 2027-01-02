"""Every Control API route requires the Bearer token unless it is on an explicit allowlist.

Auth is declared two ways across ``src/control/routes/`` — router-level in the
all-authenticated areas, per-route in the mixed ones — so a new route added to a mixed
router without ``dependencies=[Depends(require_auth)]`` would be silently public. This
pins the routes that use their own authentication or allow anonymous access.
"""

import types

from fastapi.routing import iter_route_contexts

from src.control import control_api

# (method, path) -> why it is outside the operator Bearer dependency.
CUSTOM_AUTH_ROUTES = {
    ("GET", "/health"): "liveness probe",
    ("GET", "/api/events/stream"): "SSE; authenticates the token in the handler",
    ("GET", "/api/agent/peers"): "requires the caller's mesh session credential",
    ("GET", "/api/agent/capacity-requests"): "requires the caller's mesh session credential",
    ("POST", "/api/agent/capacity-requests"): "requires the caller's mesh session credential",
    ("POST", "/api/sessions/{session_id}/turn-requests"): "operator Bearer OR agent-sender scope",
    ("POST", "/api/runs"): "app key only; no other credential is accepted",
    ("GET", "/api/runs/{run_id}"): "app key only; no other credential is accepted",
    ("POST", "/api/runs/{run_id}/cancel"): "app key only; no other credential is accepted",
}


def _dep_calls(dependant) -> set:
    out = set()
    for d in dependant.dependencies:
        out.add(d.call)
        out |= _dep_calls(d)
    return out


def test_every_api_route_requires_auth_except_allowlist(monkeypatch):
    # Built SPA routes have their own host gate and tests; API auth must not
    # depend on whether this checkout happens to contain web/dist.
    monkeypatch.setattr(control_api, "_mount_web_ui", lambda app: None)
    app = control_api.build_control_api(types.SimpleNamespace())
    custom_auth = set()
    for ctx in iter_route_contexts(app.routes):
        dependant = getattr(ctx.route, "dependant", None)
        if dependant is None:  # static mounts (web UI) carry no dependant
            continue
        if not any(getattr(c, "__name__", "") == "_require_auth" for c in _dep_calls(dependant)):
            custom_auth |= {(m, ctx.path) for m in ctx.methods - {"HEAD"}}
    assert custom_auth == set(CUSTOM_AUTH_ROUTES)
