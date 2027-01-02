"""Install presets and the checks that explain why an install cannot run a session.

The rules live here only: `main.py doctor` and the installer both read them.
Messages name variables and never include a token or a response body.
"""

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from importlib import import_module
from pathlib import Path
from shutil import which
from typing import Literal

import httpx
from dotenv import dotenv_values
from pydantic import BaseModel

Role = Literal["standalone", "controller", "worker"]
Status = Literal["ok", "warn", "fail", "skip"]
Env = Mapping[str, str]

_ROOT = Path(__file__).resolve().parents[2]
# The setup command links the installed release as `current`. That path survives an update.
_CURRENT = _ROOT.parent.parent / "current"
if _CURRENT.resolve() == _ROOT:
    _ROOT = _CURRENT
_TIMEOUT_SEC = 5
_RELOAD = (
    f"Run `cd {_ROOT} && docker compose up -d`. `docker compose restart` keeps the old values."
)
_PLACEHOLDER = re.compile(r"replace|change|your|generate", re.IGNORECASE)
_LOGIN_COMMANDS: dict[str, tuple[str, ...]] = {
    "claude": ("claude", "auth", "status"),
    "codex": ("codex", "login", "status"),
}
_LOGIN_HELP = {"claude": "claude auth login", "codex": "codex login"}
_WORKER_REQUIRED = (
    "WORKER_NODE_ID",
    "WORKER_TOKEN",
    "WORKER_TAILSCALE_IP",
    "CONTROLLER_URL",
    "WORKER_BACKENDS",
)
# compose.yaml sets these on its services, so the values in .env do not apply there.
COMPOSE_FIXED = {
    "MESH_ENABLED": "true",
    "MESH_EMBEDDED_SERVER": "false",
    "JOBS_READ_MODE": "controller",
    "GATEWAY_LOCAL_EXECUTION_ENABLED": "false",
}


class Check(BaseModel):
    id: str
    status: Status
    message: str
    fix: str = ""


class Preset(BaseModel):
    """What an installer writes: fixed values, new secrets, and what it must ask for."""

    fixed: dict[str, str]
    secrets: tuple[str, ...]
    required: tuple[str, ...]


_CONTROLLER_FIXED = {
    "MESH_ENABLED": "true",
    "MESH_EMBEDDED_SERVER": "false",
    "GATEWAY_LOCAL_EXECUTION_ENABLED": "false",
    # Both spend provider quota without a person asking.
    "CACHE_HEARTBEAT_ACTIVE": "0",
    "QUOTA_PREWARM_ENABLED": "0",
}

PRESETS: dict[Role, Preset] = {
    "standalone": Preset(
        fixed={
            **_CONTROLLER_FIXED,
            "MESH_TAILSCALE_IP": "127.0.0.1",
            "MESH_LOCAL_CARRIER_NODE_ID": "local",
            "WORKER_NODE_ID": "local",
            "WORKER_TAILSCALE_IP": "127.0.0.1",
            "WORKER_BACKENDS": "claude",
            "CONTROLLER_URL": "http://127.0.0.1:9002",
        },
        secrets=("WORKER_TOKEN", "DASHBOARD_TOKEN"),
        required=(
            "DOCKER_DATA_ROOT",
            "WORKER_PROJECTS_ROOT",
            "CLAUDE_BASE_CWD",
            "CLAUDE_ALLOWED_ROOT",
        ),
    ),
    "controller": Preset(
        fixed=_CONTROLLER_FIXED,
        secrets=("WORKER_TOKEN", "DASHBOARD_TOKEN"),
        required=("DOCKER_DATA_ROOT", "MESH_TAILSCALE_IP", "MESH_LOCAL_CARRIER_NODE_ID"),
    ),
    "worker": Preset(
        fixed={"WORKER_BACKENDS": "claude"},
        secrets=(),
        required=(
            "WORKER_NODE_ID",
            "WORKER_TOKEN",
            "WORKER_TAILSCALE_IP",
            "CONTROLLER_URL",
            "WORKER_PROJECTS_ROOT",
            "CLAUDE_BASE_CWD",
            "CLAUDE_ALLOWED_ROOT",
        ),
    ),
}


def infer_role(env: Env) -> Role:
    has_worker = bool(_get(env, "WORKER_NODE_ID"))
    has_controller = any(_get(env, name) for name in ("DOCKER_DATA_ROOT", "DASHBOARD_TOKEN"))
    if has_worker == has_controller:
        return "standalone"
    return "worker" if has_worker else "controller"


def _get(env: Env, name: str) -> str:
    return (env.get(name) or "").strip()


def _on(env: Env, name: str) -> bool:
    return _get(env, name).lower() in {"1", "true", "yes", "on"}


def _fail(check_id: str, message: str, fix: str) -> Check:
    return Check(id=check_id, status="fail", message=message, fix=fix)


def _warn(check_id: str, message: str, fix: str) -> Check:
    return Check(id=check_id, status="warn", message=message, fix=fix)


def _skip(check_id: str, reason: str) -> Check:
    return Check(id=check_id, status="skip", message=f"Not checked, because {reason}.")


def controller_env(env: Env) -> dict[str, str]:
    """The controller's settings after Compose has applied its own."""
    return {**env, **COMPOSE_FIXED} if _get(env, "DOCKER_DATA_ROOT") else dict(env)


def _token_problems(env: Env, role: Role) -> list[Check]:
    found: list[Check] = []
    worker, dashboard = _get(env, "WORKER_TOKEN"), _get(env, "DASHBOARD_TOKEN")
    if not worker and role != "worker":
        found.append(
            _fail(
                "config.worker_token",
                "WORKER_TOKEN is not set.",
                "Set WORKER_TOKEN to the output of `openssl rand -hex 32`.",
            )
        )
    for name, value in (("WORKER_TOKEN", worker), ("DASHBOARD_TOKEN", dashboard)):
        if value and _PLACEHOLDER.search(value):
            found.append(
                _fail(
                    f"config.{name.lower()}",
                    f"{name} still holds the example text.",
                    f"Set {name} to the output of `openssl rand -hex 32`.",
                )
            )
    if role != "worker" and worker and dashboard in {"", worker}:
        found.append(
            _warn(
                "config.dashboard_token",
                "The web UI uses the same secret as the workers.",
                "Set DASHBOARD_TOKEN to its own `openssl rand -hex 32` value.",
            )
        )
    return found


def _controller_problems(env: Env, role: Role) -> list[Check]:
    env = controller_env(env)
    found: list[Check] = []
    if not _on(env, "MESH_ENABLED"):
        found.append(
            _fail(
                "config.mesh_disabled",
                "MESH_ENABLED is off, so every agent session is refused.",
                "Set MESH_ENABLED=true.",
            )
        )
    # Only a separate task server signals the gateway through this URL.
    if _on(env, "MESH_EMBEDDED_SERVER") and _get(env, "GATEWAY_TURN_SIGNAL_URL"):
        found.append(
            _fail(
                "config.two_task_servers",
                "The gateway embeds a task server while a separate one is configured. "
                "Both need the same port.",
                "Set MESH_EMBEDDED_SERVER=false.",
            )
        )
    carrier = _get(env, "MESH_LOCAL_CARRIER_NODE_ID")
    if not carrier:
        message = (
            "MESH_LOCAL_CARRIER_NODE_ID is not set, so sessions without a machine are refused."
        )
        fix = "Set it to the WORKER_NODE_ID of the worker that should take them."
        # Without in-process execution, a standalone install has nothing else to run on.
        make = _fail if role == "standalone" else _warn
        found.append(make("config.local_carrier", message, fix))
    elif role == "standalone" and carrier != _get(env, "WORKER_NODE_ID"):
        found.append(
            _fail(
                "config.local_carrier",
                "MESH_LOCAL_CARRIER_NODE_ID and WORKER_NODE_ID differ, so new sessions are refused.",
                "Set both to the same value.",
            )
        )
    if _get(env, "JOBS_READ_MODE") == "federated" and not (
        _get(env, "CONTROLLER_URL") and _get(env, "WORKER_TOKEN")
    ):
        found.append(
            _fail(
                "config.jobs_read_mode",
                "JOBS_READ_MODE=federated needs CONTROLLER_URL and WORKER_TOKEN. The gateway will not start.",
                "Remove JOBS_READ_MODE, or set both variables.",
            )
        )
    if _on(env, "SESSION_METADATA_ENABLED") and not (
        _get(env, "SESSION_METADATA_BASE_URL") and _get(env, "SESSION_METADATA_API_KEY")
    ):
        found.append(
            _fail(
                "config.session_metadata",
                "Session metadata is on without an endpoint and key, so it does nothing.",
                "Set SESSION_METADATA_BASE_URL and SESSION_METADATA_API_KEY, "
                "or remove SESSION_METADATA_ENABLED.",
            )
        )
    return found


def _worker_problems(env: Env, role: Role) -> list[Check]:
    found: list[Check] = []
    missing = [name for name in _WORKER_REQUIRED if not _get(env, name)]
    if role == "standalone":
        missing = [name for name in missing if name != "WORKER_TOKEN"]
    if missing:
        found.append(
            _fail(
                "config.worker_required",
                f"The worker cannot start without {', '.join(missing)}.",
                "Set them in .env. See deploy/worker.env.example.",
            )
        )
    if not _get(env, "WORKER_PROJECTS_ROOT"):
        found.append(
            _warn(
                "config.projects_root",
                "WORKER_PROJECTS_ROOT is not set, so the web UI lists no projects.",
                "Set it to the folder that contains your projects.",
            )
        )
    if _on(env, "WORKER_CANARY"):
        make = _fail if role == "standalone" else _warn
        found.append(
            make(
                "config.worker_canary",
                "WORKER_CANARY is on, so this worker never takes work.",
                "Remove WORKER_CANARY.",
            )
        )
    if (
        _get(env, "CLAUDE_SKIP_PERMISSIONS").lower() == "false"
        and _get(env, "CLAUDE_DRIVER_TYPE") != "print_resume"
    ):
        found.append(
            _warn(
                "config.skip_permissions",
                "CLAUDE_SKIP_PERMISSIONS=false has no effect. Agents run without permission prompts.",
                "Remove it, and use a machine and projects folder where that is acceptable.",
            )
        )
    return found


def validate_config(env: Env, role: Role) -> list[Check]:
    """Every problem visible in the settings alone. Reads nothing else."""
    found = _token_problems(env, role)
    if role != "worker":
        found += _controller_problems(env, role)
    if role != "controller":
        found += _worker_problems(env, role)
    return found or [Check(id="config", status="ok", message=f"Settings fit a {role} install.")]


def _list(value: object) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _probe_health(client: httpx.Client, check_id: str, label: str, url: str, fix: str) -> Check:
    try:
        response = client.get(f"{url}/health")
    except (httpx.HTTPError, httpx.InvalidURL):
        return _fail(check_id, f"The {label} does not answer at {_origin(url)}.", fix)
    if response.status_code != 200:
        return _fail(
            check_id, f"The {label} at {_origin(url)} returned {response.status_code}.", fix
        )
    return Check(id=check_id, status="ok", message=f"The {label} answers at {_origin(url)}.")


def _origin(url: str) -> str:
    """Scheme, host and port only: a configured URL may carry credentials."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return "the configured address"
    return f"{parsed.scheme}://{parsed.host}:{parsed.port or 80}"


def _check_docker() -> list[Check]:
    """Why Compose cannot start anything. Empty when Docker answers."""
    executable = which("docker")
    if executable is None:
        fix = "Install Docker Engine with Compose v2: https://docs.docker.com/engine/install/"
        return [_fail("docker.access", "The docker command was not found.", fix)]
    try:
        done = subprocess.run(
            [executable, "version"], capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return [_fail("docker.access", "Docker did not answer.", "Check that Docker is running.")]
    if done.returncode == 0:
        return []
    if "permission denied" in done.stderr.lower():
        return [
            _fail(
                "docker.access",
                "Your user may not use Docker, so nothing can be started.",
                "An administrator can run `sudo usermod -aG docker <your user>`. Then log out and "
                "in again. Members of that group have full control of the machine.",
            )
        ]
    fix = "Start it with `sudo systemctl start docker`."
    return [_fail("docker.access", "Docker is not running or not reachable.", fix)]


def _owner_credential(client: httpx.Client, gateway: str, env: Env) -> str:
    """Sign in with the owner token, which may be accepted nowhere else. A gateway that
    cannot sign this check in still takes the token itself, and its answer is the check."""
    token = _get(env, "DASHBOARD_TOKEN") or _get(env, "WORKER_TOKEN")
    try:
        response = client.post(
            f"{gateway}/api/owner/session", headers={"Authorization": f"Bearer {token}"}
        )
        if response.status_code == 200:
            return str(response.json()["credential"])
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError):
        pass
    return token


def _probe_nodes(
    client: httpx.Client, gateway: str, env: Env
) -> tuple[Check, list[dict[str, object]]]:
    token = _owner_credential(client, gateway, env)
    fix = _RELOAD
    try:
        response = client.get(f"{gateway}/api/nodes", headers={"Authorization": f"Bearer {token}"})
        if response.status_code != 200:
            message = f"The gateway refused this token ({response.status_code})."
            return _fail("api.auth", message, fix), []
        nodes = response.json()["nodes"]
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError):
        return _fail("api.auth", "The gateway did not return its workers.", fix), []
    return Check(id="api.auth", status="ok", message="The gateway accepts the token."), nodes


def _probe_worker_token(client: httpx.Client, server: str, env: Env) -> Check:
    try:
        response = client.get(
            f"{server}/nodes", headers={"Authorization": f"Bearer {_get(env, 'WORKER_TOKEN')}"}
        )
        accepted = response.status_code == 200
    except (httpx.HTTPError, httpx.InvalidURL):
        accepted = False
    if accepted:
        message = "The task server accepts the worker token."
        return Check(id="task_server.auth", status="ok", message=message)
    return _fail(
        "task_server.auth",
        "The task server does not accept this WORKER_TOKEN.",
        f"Use the same WORKER_TOKEN on the controller and every worker. On the controller: {_RELOAD} "
        "Then restart every worker, because a running one keeps its old token.",
    )


def _last_heard(node: dict[str, object]) -> str:
    age = node.get("heartbeat_age_sec")
    heard = f", last heard {round(age)} s ago" if isinstance(age, int | float) else ""
    return f"{node.get('node_id')}{heard}"


def _check_workers(nodes: list[dict[str, object]], env: Env) -> Check:
    connected = [node for node in nodes if node.get("live") and _list(node.get("managed_backends"))]
    usable = [str(node.get("node_id")) for node in connected]
    fix = (
        "Start the worker and read its log. It needs an agent CLI from WORKER_BACKENDS on its PATH."
    )
    if not usable:
        return _fail("worker.online", "No connected worker can run an agent.", fix)
    carrier = _get(env, "MESH_LOCAL_CARRIER_NODE_ID")
    if carrier and carrier not in usable:
        return _fail(
            "worker.online", f"Worker '{carrier}' is not connected or has no usable agent.", fix
        )
    # A stopped worker still counts as connected until its heartbeat expires.
    heard = "; ".join(_last_heard(node) for node in connected)
    message = f"Connected: {heard}. A worker that stops is noticed after about 90 s."
    return Check(id="worker.online", status="ok", message=message)


def _service_env() -> dict[str, str]:
    """What a worker started by systemd sees: its variables and .env, not this shell."""
    configured = os.environ.get("AI_TEAM_ENV_FILE")
    path = Path(configured) if configured else _ROOT / ".env"
    settings = {name: value for name, value in dotenv_values(path).items() if value}
    try:
        manager = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SEC,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        manager = ""
    inherited = dict(line.split("=", 1) for line in manager.splitlines() if "=" in line)
    basic = ("HOME", "LANG", "LOGNAME", "PATH", "USER", "XDG_RUNTIME_DIR")
    here = {name: os.environ[name] for name in basic if name in os.environ}
    return {**inherited, **here, **settings}


def _logged_in(command: list[str], env: dict[str, str] | None = None) -> bool:
    try:
        done = subprocess.run(command, capture_output=True, timeout=20, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return False
    # Its output can name the account, so only the exit code is used.
    return done.returncode == 0


def _has_worker_service() -> bool:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return (config / "systemd" / "user" / "ai-team-worker.service").is_file()


def _check_claude_package() -> list[Check]:
    """A disk that was full during an install leaves modules that are cut off."""
    try:
        import_module("claude_agent_sdk")
    except (ImportError, EOFError, ValueError, SyntaxError) as e:
        message = f"The worker cannot load the Claude package: {type(e).__name__}: {e}"
        fix = (
            f"Run `{_ROOT}/.venv/bin/python -m compileall -q -f {_ROOT}/.venv/lib`, "
            "then `systemctl --user restart ai-team-worker`."
        )
        return [_fail("provider.claude_package", message, fix)]
    return []


def _check_logins(env: Env) -> list[Check]:
    checks: list[Check] = []
    for backend in _get(env, "WORKER_BACKENDS").split(","):
        command = _LOGIN_COMMANDS.get(backend.strip())
        if command is None:
            continue
        if command[0] == "claude":
            checks += _check_claude_package()
        check_id = f"provider.{command[0]}"
        executable = which(command[0])
        if executable is None:
            fix = f"Install it, or remove {command[0]} from WORKER_BACKENDS."
            checks.append(_fail(check_id, f"The {command[0]} command was not found.", fix))
            continue
        full = [executable, *command[1:]]
        logged_in = _logged_in(full)
        if logged_in and _has_worker_service() and not _logged_in(full, _service_env()):
            message = f"{command[0]} is logged in only inside this shell. The worker service cannot see it."
            fix = (
                f"Run `{_LOGIN_HELP[command[0]]}`, or add the key to {_ROOT / '.env'}. "
                "Then run `systemctl --user restart ai-team-worker`."
            )
            checks.append(_fail(check_id, message, fix))
            continue
        checks.append(
            Check(
                id=check_id,
                status="ok",
                message=f"{command[0]} reports a login in this shell. No request was sent to test it.",
            )
            if logged_in
            else _fail(
                check_id,
                f"{command[0]} reports no login in this shell.",
                f"Run `{_LOGIN_HELP[command[0]]}` as the user that runs the worker. "
                "If the worker gets a key from its own environment, run doctor with the same one.",
            )
        )
    return checks


def _check_return_path(
    client: httpx.Client, gateway: str, nodes: list[dict[str, object]], env: Env
) -> list[Check]:
    """Ask the gateway to call each worker, which is the path a firewall can block."""
    token = _owner_credential(client, gateway, env)
    checks: list[Check] = []
    for node in nodes:
        backends = [b for b in _list(node.get("managed_backends")) if b in _LOGIN_COMMANDS]
        address = str(node.get("tailscale_ip") or "")
        if not node.get("live") or not backends or address.startswith("127."):
            continue
        name = node.get("node_id")
        try:
            response = client.get(
                f"{gateway}/api/nodes/{name}/backend-auth/{backends[0]}/status",
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
            reached = response.status_code == 200
        except (httpx.HTTPError, httpx.InvalidURL):
            reached = False
        checks.append(
            Check(id="worker.return_path", status="ok", message=f"The gateway can call '{name}'.")
            if reached
            else _warn(
                "worker.return_path",
                f"The gateway cannot call '{name}'. New work can wait up to 30 seconds, "
                "and account management is unavailable.",
                "Allow TCP from the gateway to the worker's WORKER_API_PORT (default 9001).",
            )
        )
    return checks


def run_checks(
    env: Env,
    role: Role,
    *,
    client: httpx.Client | None = None,
    logins: Callable[[Env], list[Check]] = _check_logins,
    docker: Callable[[], list[Check]] = _check_docker,
) -> list[Check]:
    """Settings first, then the running services in the order they depend on each other."""
    checks = validate_config(env, role)
    # A proxy from the environment must never see these local requests or their token.
    with client or httpx.Client(timeout=_TIMEOUT_SEC, trust_env=False) as http:
        if role == "worker":
            server = _get(env, "CONTROLLER_URL").rstrip("/")
        else:
            port = _get(env, "MESH_TASK_SERVER_PORT") or "9002"
            server = f"http://{_get(env, 'MESH_TAILSCALE_IP') or '127.0.0.1'}:{port}"
        nodes: list[dict[str, object]] = []
        gateway = f"http://127.0.0.1:{_get(env, 'DASHBOARD_PORT') or '9003'}"
        if role != "worker":
            fix = f"Run `cd {_ROOT} && docker compose up -d`, then read `docker compose logs gateway`."
            health = _probe_health(http, "gateway.health", "gateway", gateway, fix)
            checks.append(health)
        fix = (
            "Check CONTROLLER_URL, and that this machine can reach it."
            if role == "worker"
            else f"Run `cd {_ROOT} && docker compose up -d`. Without Compose, run server_main.py."
        )
        task_server = _probe_health(http, "task_server.health", "task server", server, fix)
        checks.append(task_server)
        if role != "worker" and "fail" in {health.status, task_server.status}:
            # Before the services, whose own fixes need a working Docker.
            position = checks.index(health)
            checks[position:position] = docker()
        if task_server.status == "ok":
            checks.append(_probe_worker_token(http, server, env))
        else:
            checks.append(_skip("task_server.auth", "the task server does not answer"))
        if role != "worker" and health.status == "ok":
            auth, nodes = _probe_nodes(http, gateway, env)
            checks.append(auth)
            if auth.status != "ok":
                checks.append(_skip("worker.online", "the gateway refused the request"))
            elif task_server.status != "ok":
                # Workers report to the task server, so they look stopped without it.
                checks.append(_skip("worker.online", "the task server does not answer"))
            else:
                checks.append(_check_workers(nodes, env))
        elif role != "worker":
            for check_id in ("api.auth", "worker.online"):
                checks.append(_skip(check_id, "the gateway does not answer"))
        if role != "controller":
            checks += logins(env)
        if nodes:
            checks += _check_return_path(http, gateway, nodes, env)
    return checks
