"""Offline coverage for worker-owned OpenCode model catalog discovery."""

from __future__ import annotations

import json
import subprocess

import pytest
from fastapi.routing import APIRoute

from config import models as models_module
from config.models import ModelOption
from src.worker import agent as agent_mod


class _Proc:
    def __init__(self, stdout, output: bytes, *, timeout: bool = False) -> None:
        self.returncode = 0
        self._output = output
        self._timeout = timeout
        self.killed = False
        stdout.write(output)
        stdout.flush()

    def wait(self, timeout: float | None = None) -> int:
        if self._timeout and timeout is not None:
            raise subprocess.TimeoutExpired(["opencode", "models"], timeout)
        return self.returncode

    def kill(self) -> None:
        self.killed = True


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models_module, "_OPENCODE_MODEL_CACHE", (0.0, []))


def test_discovery_parses_current_catalog_and_keeps_configured_default(monkeypatch) -> None:
    output = b"opencode/beam-free\nopencode/big-pickle\nopencode/deepseek-v4.1-flash-free\n"
    monkeypatch.setattr(
        models_module.subprocess, "Popen", lambda *_, **kw: _Proc(kw["stdout"], output)
    )
    monkeypatch.setattr(models_module, "_config_default", lambda backend: "opencode/big-pickle")

    options = models_module._read_opencode_model_list()

    assert [option.name for option in options] == [
        "opencode/beam-free",
        "opencode/big-pickle",
        "opencode/deepseek-v4.1-flash-free",
    ]
    assert [option.name for option in options if option.is_default] == ["opencode/big-pickle"]


def test_discovery_uses_supported_models_command(monkeypatch) -> None:
    commands: list[list[str]] = []

    def fake_popen(args, **kwargs):
        commands.append(args)
        return _Proc(kwargs["stdout"], b"opencode/current-model\n")

    monkeypatch.setattr(models_module.subprocess, "Popen", fake_popen)

    assert [option.name for option in models_module._read_opencode_model_list()] == [
        "opencode/current-model",
    ]
    assert commands and commands[0][1:] == ["models", "--standalone"]


def test_discovery_rejects_malformed_names_and_duplicates(monkeypatch) -> None:
    output = b"garbage\nopencode/good\nopencode/good\nopencode/bad name\nprovider/model/v2\n"
    monkeypatch.setattr(
        models_module.subprocess, "Popen", lambda *_, **kw: _Proc(kw["stdout"], output)
    )

    assert [option.name for option in models_module._read_opencode_model_list()] == [
        "opencode/good"
    ]


def test_discovery_kills_a_hung_cli_and_returns_no_models(monkeypatch) -> None:
    killed: list[bool] = []

    class _Hung:
        returncode = 0

        def __init__(self, stdout, output: bytes) -> None:
            self.killed = False

        def wait(self, timeout: float | None = None) -> int:
            if timeout is not None:
                raise subprocess.TimeoutExpired(["opencode", "models"], timeout)
            return 0

        def kill(self) -> None:
            self.killed = True
            killed.append(True)

    monkeypatch.setattr(
        models_module.subprocess, "Popen", lambda *_, **kw: _Hung(kw["stdout"], b"opencode/good\n")
    )

    assert models_module._read_opencode_model_list() == []
    assert killed == [True]


def test_discovery_honours_byte_cap(monkeypatch) -> None:
    output = b"x" * (models_module._OPENCODE_MODEL_BYTES + 10) + b"\nopencode/after-cap\n"
    monkeypatch.setattr(
        models_module.subprocess, "Popen", lambda *_, **kw: _Proc(kw["stdout"], output)
    )

    assert models_module._read_opencode_model_list() == []


def test_options_keep_last_good_catalog_when_probe_is_empty(monkeypatch) -> None:
    monkeypatch.setattr(models_module.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(
        models_module, "_OPENCODE_MODEL_CACHE", (1.0, [ModelOption("opencode/last-good")])
    )
    monkeypatch.setattr(models_module, "_read_opencode_model_list", lambda: [])

    assert [option.name for option in models_module.available_options("opencode-server")] == [
        "opencode/last-good",
    ]


def test_worker_advertises_discovered_opencode_models(monkeypatch) -> None:
    monkeypatch.setattr(
        models_module,
        "available_options",
        lambda backend: [ModelOption("opencode/tidepool-alpha-free", is_default=True)],
    )

    advertised = agent_mod._discover_node_models(["opencode-server"])

    assert advertised["opencode-server"] == [
        {"name": "opencode/tidepool-alpha-free", "is_default": True, "efforts": []},
    ]


def test_local_api_falls_back_to_a_live_worker_catalog(monkeypatch) -> None:
    from src.control.routes import monitoring

    class _DB:
        def list_nodes(self, status: str | None = None) -> list[dict]:
            assert status == "online"
            return [
                {
                    "node_id": "legacy",
                    "status": "online",
                    "backends": json.dumps(["claude", "codex", "opencode", "opencode-server"]),
                    "model_capabilities": json.dumps(
                        {
                            "opencode-server": [
                                {
                                    "name": "opencode/north-mini-code-free",
                                    "is_default": False,
                                    "efforts": [],
                                },
                            ],
                        }
                    ),
                },
                {
                    "node_id": "opencode-v2",
                    "status": "online",
                    "backends": json.dumps(["opencode-server"]),
                    "model_capabilities": json.dumps(
                        {
                            "opencode-server": [
                                {"name": "opencode/iceman-free", "is_default": True, "efforts": []},
                            ],
                        }
                    ),
                },
            ]

    class _Core:
        session_service = None
        quota_coordinator = None

    monkeypatch.setattr(monitoring.config.mesh, "local_carrier_node_id", "")
    monkeypatch.setattr("src.control.control_api._db", lambda: _DB())
    monkeypatch.setattr(models_module, "_opencode_options", lambda: [])
    router = monitoring.build_router(_Core(), require_auth=lambda: None)
    route = next(r for r in router.routes if isinstance(r, APIRoute) and r.path == "/api/models")
    response = route.endpoint(backend="opencode-server", node_id="__local__")

    assert json.loads(response.body)["models"] == [
        {"name": "opencode/iceman-free", "is_default": True, "efforts": []},
    ]


def test_local_api_prefers_configured_carrier_catalog(monkeypatch) -> None:
    from src.control.routes import monitoring

    class _DB:
        def list_nodes(self, status: str | None = None) -> list[dict]:
            assert status == "online"
            return [
                {
                    "node_id": "Horse",
                    "status": "online",
                    "backends": json.dumps(["claude", "codex", "opencode", "opencode-server"]),
                    "model_capabilities": json.dumps(
                        {
                            "opencode-server": [
                                {
                                    "name": "opencode/retired-model",
                                    "is_default": False,
                                    "efforts": [],
                                },
                            ],
                        }
                    ),
                },
                {
                    "node_id": "kanebra",
                    "status": "online",
                    "backends": json.dumps(["claude", "codex", "opencode", "opencode-server"]),
                    "model_capabilities": json.dumps(
                        {
                            "opencode-server": [
                                {"name": "opencode/live-model", "is_default": True, "efforts": []},
                            ],
                        }
                    ),
                },
            ]

    class _Core:
        session_service = None
        quota_coordinator = None

    monkeypatch.setattr(monitoring.config.mesh, "local_carrier_node_id", "kanebra")
    monkeypatch.setattr("src.control.control_api._db", lambda: _DB())
    monkeypatch.setattr(models_module, "_opencode_options", lambda: [])
    router = monitoring.build_router(_Core(), require_auth=lambda: None)
    route = next(r for r in router.routes if isinstance(r, APIRoute) and r.path == "/api/models")
    response = route.endpoint(backend="opencode-server", node_id="__local__")

    assert json.loads(response.body)["models"] == [
        {"name": "opencode/live-model", "is_default": True, "efforts": []},
    ]
