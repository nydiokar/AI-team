"""Install presets, conflict rules and the doctor's live checks."""

import importlib.util
import json
import re
import sys
from pathlib import Path

import httpx
import pytest
import yaml

import main
from config.settings import _MANAGED_ENV_KEYS
from src.core import install_check
from src.core.install_check import (
    COMPOSE_FIXED,
    PRESETS,
    Check,
    Role,
    _check_docker,
    _check_logins,
    infer_role,
    run_checks,
    validate_config,
)

WORKER_SECRET = "a1" * 32
DASHBOARD_SECRET = "b2" * 32
ANSWERS = {
    "DOCKER_DATA_ROOT": "/srv/ai-team",
    "MESH_TAILSCALE_IP": "100.64.0.1",
    "MESH_LOCAL_CARRIER_NODE_ID": "node-1",
    "WORKER_NODE_ID": "node-1",
    "WORKER_TOKEN": WORKER_SECRET,
    "WORKER_TAILSCALE_IP": "100.64.0.2",
    "CONTROLLER_URL": "http://100.64.0.1:9002",
    "WORKER_PROJECTS_ROOT": "/home/u/projects",
    "CLAUDE_BASE_CWD": "/home/u/projects",
    "CLAUDE_ALLOWED_ROOT": "/home/u/projects",
}
ROLES: tuple[Role, ...] = ("standalone", "controller", "worker")


def preset_env(role: Role) -> dict[str, str]:
    preset = PRESETS[role]
    secrets = {"WORKER_TOKEN": WORKER_SECRET, "DASHBOARD_TOKEN": DASHBOARD_SECRET}
    return {
        **{name: ANSWERS[name] for name in preset.required},
        **{name: secrets[name] for name in preset.secrets},
        **preset.fixed,
    }


@pytest.mark.parametrize("role", ROLES)
def test_presets_pass_and_are_recognised(role: Role) -> None:
    env = preset_env(role)
    assert [check.status for check in validate_config(env, role)] == ["ok"]
    assert infer_role(env) == role


@pytest.mark.parametrize(
    ("role", "changes", "check_id", "status"),
    [
        ("standalone", {"MESH_ENABLED": "false"}, "config.mesh_disabled", "fail"),
        (
            "standalone",
            {"MESH_EMBEDDED_SERVER": "true", "GATEWAY_TURN_SIGNAL_URL": "http://127.0.0.1:9003/x"},
            "config.two_task_servers",
            "fail",
        ),
        ("standalone", {"MESH_LOCAL_CARRIER_NODE_ID": ""}, "config.local_carrier", "fail"),
        ("standalone", {"MESH_LOCAL_CARRIER_NODE_ID": "other"}, "config.local_carrier", "fail"),
        ("controller", {"MESH_LOCAL_CARRIER_NODE_ID": ""}, "config.local_carrier", "warn"),
        ("standalone", {"WORKER_CANARY": "true"}, "config.worker_canary", "fail"),
        ("worker", {"WORKER_CANARY": "true"}, "config.worker_canary", "warn"),
        (
            "standalone",
            {"JOBS_READ_MODE": "federated", "CONTROLLER_URL": ""},
            "config.jobs_read_mode",
            "fail",
        ),
        ("standalone", {"SESSION_METADATA_ENABLED": "1"}, "config.session_metadata", "fail"),
        ("standalone", {"CLAUDE_SKIP_PERMISSIONS": "false"}, "config.skip_permissions", "warn"),
        ("standalone", {"WORKER_TOKEN": ""}, "config.worker_token", "fail"),
        ("worker", {"WORKER_TOKEN": "replace-with-a-token"}, "config.worker_token", "fail"),
        ("standalone", {"DASHBOARD_TOKEN": WORKER_SECRET}, "config.dashboard_token", "warn"),
        ("worker", {"CONTROLLER_URL": ""}, "config.worker_required", "fail"),
        ("worker", {"WORKER_PROJECTS_ROOT": ""}, "config.projects_root", "warn"),
    ],
)
def test_each_conflict_is_reported_with_a_fix(
    role: Role, changes: dict[str, str], check_id: str, status: str
) -> None:
    # No Compose: its fixed values would hide the controller conflicts.
    env = {**preset_env(role), "DOCKER_DATA_ROOT": "", **changes}
    found = {check.id: check for check in validate_config(env, role)}
    assert found[check_id].status == status
    assert found[check_id].fix


def test_compose_values_match_the_compose_file() -> None:
    root = Path(__file__).parent.parent
    services = yaml.safe_load((root / "compose.yaml").read_text())["services"]
    environment = services["gateway"]["environment"]
    assert {name: environment[name] for name in COMPOSE_FIXED} == COMPOSE_FIXED
    env = {**preset_env("standalone"), "MESH_ENABLED": "false"}
    assert [check.status for check in validate_config(env, "standalone")] == ["ok"]


def node(name: str = "local", **changes: object) -> dict[str, object]:
    base: dict[str, object] = {
        "node_id": name,
        "live": True,
        "managed_backends": ["claude"],
        "tailscale_ip": "127.0.0.1",
    }
    return {**base, **changes}


def checks_against(
    nodes: list[dict[str, object]],
    *,
    down: tuple[int, ...] = (),
    nodes_status: int = 200,
    return_status: int = 200,
    worker_token_status: int = 200,
    error: type[httpx.TransportError] = httpx.ConnectError,
    docker: tuple[Check, ...] = (),
) -> dict[str, Check]:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.port in down:
            raise error("no answer", request=request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.port == 9002:
            assert request.headers["Authorization"] == f"Bearer {WORKER_SECRET}"
            return httpx.Response(worker_token_status, json=[])
        assert request.headers["Authorization"] == f"Bearer {DASHBOARD_SECRET}"
        if request.url.path == "/api/nodes":
            return httpx.Response(nodes_status, json={"nodes": nodes})
        return httpx.Response(return_status, json={})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    found = run_checks(
        preset_env("standalone"),
        "standalone",
        client=client,
        logins=lambda env: [],
        docker=lambda: list(docker),
    )
    return {check.id: check for check in found}


def test_working_install_passes() -> None:
    found = checks_against([node()])
    assert {check.status for check in found.values()} == {"ok"}
    assert list(found) == [
        "config",
        "gateway.health",
        "task_server.health",
        "task_server.auth",
        "api.auth",
        "worker.online",
    ]


def test_live_failures_are_separated() -> None:
    assert checks_against([node()], down=(9003,))["gateway.health"].status == "fail"
    assert checks_against([node()], down=(9002,))["task_server.health"].status == "fail"
    assert checks_against([node()], nodes_status=401)["api.auth"].status == "fail"
    assert checks_against([])["worker.online"].status == "fail"
    assert checks_against([node(live=False)])["worker.online"].status == "fail"
    assert checks_against([node(managed_backends="[]")])["worker.online"].status == "fail"
    assert checks_against([node("other")])["worker.online"].status == "fail"


def test_checks_behind_a_failure_are_skipped_not_blamed() -> None:
    # A stopped task server makes every worker look stopped.
    found = checks_against([], down=(9002,))
    assert found["worker.online"].status == found["task_server.auth"].status == "skip"
    found = checks_against([node()], down=(9003,), error=httpx.ReadTimeout)
    assert found["gateway.health"].status == "fail"
    assert found["api.auth"].status == found["worker.online"].status == "skip"
    found = checks_against([node()], nodes_status=401)
    assert found["worker.online"].status == "skip"
    # `restart` does not reload .env, so the fix must name the command that does.
    assert "docker compose up -d" in found["api.auth"].fix


def test_docker_is_blamed_only_when_a_service_is_down() -> None:
    refused = Check(id="docker.access", status="fail", message="refused")
    assert "docker.access" not in checks_against([node()], docker=(refused,))
    found = list(checks_against([node()], down=(9003,), docker=(refused,)))
    assert found.index("docker.access") < found.index("gateway.health")


@pytest.mark.parametrize(
    ("script", "fixes"),
    [
        ("exit 0", []),
        ("echo 'permission denied while trying to connect' >&2; exit 1", ["usermod"]),
        ("echo 'Cannot connect to the Docker daemon' >&2; exit 1", ["systemctl start docker"]),
    ],
)
def test_docker_problems_get_their_own_fix(
    script: str, fixes: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "docker"
    fake.write_text(f"#!/bin/sh\n{script}\n")
    fake.chmod(0o755)
    monkeypatch.setattr("src.core.install_check.which", lambda name: str(fake))
    found = _check_docker()
    assert len(found) == len(fixes)
    assert all(fix in check.fix for fix, check in zip(fixes, found, strict=True))


def test_a_login_that_only_the_shell_has_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude = tmp_path / "claude"
    claude.write_text('#!/bin/sh\n[ -n "$ANTHROPIC_API_KEY" ]\n')
    claude.chmod(0o755)
    settings = tmp_path / ".env"
    settings.write_text("WORKER_BACKENDS=claude\n")
    systemctl = tmp_path / "systemctl"
    systemctl.write_text("#!/bin/sh\n")
    systemctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setattr("src.core.install_check.which", lambda name: str(claude))
    monkeypatch.setenv("AI_TEAM_ENV_FILE", str(settings))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-the-shell")
    env = {"WORKER_BACKENDS": "claude"}
    # A worker in a terminal inherits the shell, so its key is enough there.
    assert [check.status for check in _check_logins(env)] == ["ok"]

    unit = tmp_path / "config" / "systemd" / "user" / "ai-team-worker.service"
    unit.parent.mkdir(parents=True)
    unit.touch()
    (found,) = _check_logins(env)
    assert found.status == "fail"
    assert "restart ai-team-worker" in found.fix
    assert "sk-from-the-shell" not in found.model_dump_json()

    settings.write_text("ANTHROPIC_API_KEY=sk-from-the-file\n")
    assert [check.status for check in _check_logins(env)] == ["ok"]

    # For example from ~/.config/environment.d. The service inherits it.
    settings.write_text("")
    systemctl.write_text("#!/bin/sh\necho ANTHROPIC_API_KEY=sk-from-systemd\n")
    assert [check.status for check in _check_logins(env)] == ["ok"]


def test_wrong_worker_token_and_heartbeat_age_are_shown() -> None:
    refused = checks_against([node()], worker_token_status=401)["task_server.auth"]
    assert refused.status == "fail"
    assert "restart every worker" in refused.fix
    assert (
        "last heard 41 s ago"
        in checks_against([node(heartbeat_age_sec=41.2)])["worker.online"].message
    )


def test_blocked_return_path_is_a_warning() -> None:
    remote = node(tailscale_ip="100.64.0.2", managed_backends='["claude"]')
    assert checks_against([remote])["worker.return_path"].status == "ok"
    assert checks_against([remote], return_status=502)["worker.return_path"].status == "warn"


def test_doctor_json_sets_the_exit_code_and_hides_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in _MANAGED_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    for name, value in preset_env("standalone").items():
        monkeypatch.setenv(name, value)
    # Nothing listens here, so the live checks fail quickly.
    monkeypatch.setenv("DASHBOARD_PORT", "1")
    monkeypatch.setenv("MESH_TASK_SERVER_PORT", "1")
    monkeypatch.setattr("src.core.install_check.which", lambda name: None)
    with pytest.raises(SystemExit) as exit_info:
        main._doctor_command(["--json"])
    assert exit_info.value.code == 1
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["ok"] is False
    assert payload["role"] == "standalone"
    failed = {check["id"] for check in payload["checks"] if check["status"] == "fail"}
    assert failed == {
        "gateway.health",
        "task_server.health",
        "docker.access",
        "provider.claude",
    }
    assert WORKER_SECRET not in output
    assert DASHBOARD_SECRET not in output


def test_credentials_in_a_url_are_not_printed() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503)))
    env = {**preset_env("worker"), "CONTROLLER_URL": "http://user:hunter2@100.64.0.1:9002"}
    found = run_checks(env, "worker", client=client, logins=lambda env: [])
    assert "hunter2" not in "".join(check.model_dump_json() for check in found)


def test_a_claude_package_that_does_not_load_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(name: str) -> None:
        raise EOFError("marshal data too short")

    monkeypatch.setattr("src.core.install_check.import_module", broken)
    monkeypatch.setattr("src.core.install_check.which", lambda name: None)
    package, _login = _check_logins({"WORKER_BACKENDS": "claude"})
    assert package.status == "fail"
    assert "marshal data too short" in package.message
    assert "compileall" in package.fix


def test_fixes_name_the_folder_that_survives_an_update(tmp_path: Path) -> None:
    release = tmp_path / "releases" / "1.0.0"
    module = release / "src" / "core" / "install_check.py"
    module.parent.mkdir(parents=True)
    module.write_text(Path(install_check.__file__).read_text())
    (tmp_path / "current").symlink_to(release)
    spec = importlib.util.spec_from_file_location("installed_check", module)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    sys.modules["installed_check"] = loaded
    try:
        spec.loader.exec_module(loaded)
    finally:
        del sys.modules["installed_check"]
    assert f"cd {tmp_path / 'current'} && " in loaded._RELOAD


def test_every_check_is_explained_in_the_troubleshooting_page() -> None:
    root = Path(__file__).parents[1]
    source = Path(install_check.__file__).read_text()
    pattern = r'"((?:config|docker|gateway|task_server|api|worker|provider)\.[a-z_]+)"'
    page = (root / "docs" / "TROUBLESHOOTING.md").read_text()
    found = {*re.findall(pattern, source), "provider.claude", "provider.codex"}
    assert len(found) > 15
    assert [name for name in sorted(found) if f"`{name}`" not in page] == []
