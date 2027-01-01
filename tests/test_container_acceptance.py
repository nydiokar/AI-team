"""[A85] Static, docker-free acceptance invariants for the worker container.

These tests parse the Dockerfile / compose files / harness as text and assert
the structural guarantees the executable acceptance gate depends on. They run
ANYWHERE (no docker, no build) and exist so a regression in the container
boundary is caught in ordinary CI, not only on a docker-capable host.

The EXECUTABLE proofs (image builds, runs non-root, mounts writable,
CODEX_HOME persists, adapters run in-image) live in
scripts/container_acceptance.sh and are DEFERRED to a docker env — see
docs/WORKER_CONTAINER_ACCEPTANCE.md. Nothing here claims those were run.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO / "Dockerfile"
COMPOSE_WORKER = REPO / "deploy" / "compose.worker.yaml"
ENTRYPOINT = REPO / "deploy" / "docker-entrypoint.sh"
HARNESS = REPO / "scripts" / "container_acceptance.sh"
PYPROJECT = REPO / "pyproject.toml"
UV_LOCK = REPO / "uv.lock"
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
DOCKERIGNORE = REPO / ".dockerignore"
DEPENDABOT = REPO / ".github" / "dependabot.yml"


@pytest.fixture(scope="module")
def dockerfile() -> str:
    return DOCKERFILE.read_text()


@pytest.fixture(scope="module")
def compose_worker() -> str:
    return COMPOSE_WORKER.read_text()


# --------------------------------------------------------------------------
# Non-root execution.
# --------------------------------------------------------------------------
def test_image_creates_dedicated_nonroot_user(dockerfile: str) -> None:
    """A non-root ai-team account (uid 10001) must be created in the image."""
    assert re.search(r"useradd\s+--uid\s+10001", dockerfile), (
        "expected a non-root ai-team user (uid 10001) to be created"
    )


def test_entrypoint_never_execs_as_root() -> None:
    """The entrypoint must drop privileges and must refuse to run as uid 0."""
    text = ENTRYPOINT.read_text()
    assert "setpriv" in text, "entrypoint must drop privileges via setpriv"
    assert "--reuid" in text and "--regid" in text
    # Root is explicitly rewritten to the ai-team fallback uid/gid.
    assert re.search(r'\[\s*"\$uid"\s*=\s*"0"\s*\]\s*&&\s*uid=10001', text), (
        "entrypoint must never leave the process running as uid 0"
    )
    assert re.search(r'\[\s*"\$gid"\s*=\s*"0"\s*\]\s*&&\s*gid=10001', text)


def test_compose_worker_cannot_regain_privileges(compose_worker: str) -> None:
    assert "no-new-privileges:true" in compose_worker
    # cap_drop ALL, only SETUID/SETGID re-added for the one-shot privilege drop.
    assert re.search(r"cap_drop:\s*\n\s*- ALL", compose_worker)
    caps = re.findall(r"- (SETUID|SETGID|[A-Z_]+)", compose_worker)
    assert set(caps) <= {"ALL", "SETUID", "SETGID"}, f"unexpected capability: {caps}"


# --------------------------------------------------------------------------
# Global tools are pinned in the one file Dependabot updates.
# --------------------------------------------------------------------------
def test_global_tools_are_pinned_where_dependabot_updates_them(dockerfile: str) -> None:
    manifest = json.loads((REPO / "deploy/agent-runtimes/package.json").read_text())
    assert set(manifest["dependencies"]) == {"@anthropic-ai/claude-code", "@openai/codex", "pnpm"}
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", v) for v in manifest["dependencies"].values())
    assert "directory: /deploy/agent-runtimes" in DEPENDABOT.read_text()
    assert not re.search(r"(codex|claude-code|pnpm)@\d", dockerfile), (
        "a version literal in the Dockerfile is never updated"
    )


def test_every_dependabot_group_can_be_merged_automatically() -> None:
    """The merge workflow selects PRs by this suffix in the branch Dependabot creates."""
    config = yaml.safe_load(DEPENDABOT.read_text())
    groups = [name for update in config["updates"] for name in update["groups"]]
    assert groups and all(name.endswith("-patch-minor") for name in groups)
    workflow = (REPO / ".github" / "workflows" / "merge-dependencies.yml").read_text()
    assert "'-patch-minor-'" in workflow
    # Holds even while the ruleset does not yet require the gate.
    assert workflow.index("check_name=workflow-gate") < workflow.index("gh pr merge")


def test_dependabot_can_run_its_own_uv() -> None:
    """Dependabot's uv lags releases; it rejects a project requiring a newer one."""
    assert "required-version" not in tomllib.loads(PYPROJECT.read_text())["tool"]["uv"]


# --------------------------------------------------------------------------
# Single dependency authority: pyproject + uv.lock. No second authority,
# no runtime pip-install of a runtime into a running container.
# --------------------------------------------------------------------------
def test_python_deps_install_from_locked_uv_project(dockerfile: str) -> None:
    assert "COPY pyproject.toml uv.lock ./" in dockerfile
    assert "uv sync --locked --no-install-project --no-default-groups" in dockerfile
    assert "uv sync --locked --no-default-groups --no-editable" in dockerfile
    assert re.search(r"ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+ AS uv-bin", dockerfile)
    dockerignore = DOCKERIGNORE.read_text().splitlines()
    assert "!uv.lock" in dockerignore
    assert "!constraints.txt" not in dockerignore


def test_no_redundant_dependency_manifests() -> None:
    assert not (REPO / "requirements.txt").exists(), (
        "requirements.txt would duplicate the pyproject/uv.lock dependency authority"
    )
    assert not (REPO / "constraints.txt").exists()
    # Dependabot parses every root *.txt as a manifest: a committed pip freeze with
    # a file:// path aborted all of its Python updates from 2026-12-16.
    assert [path.name for path in REPO.glob("*.txt")] == []


def test_no_runtime_pip_install_of_a_runtime(dockerfile: str) -> None:
    """Runtimes (node agents, codex, claude) must be baked at build time, never
    pip/npm-installed into a *running* container. All install RUNs live in the
    build stages above the ENTRYPOINT/CMD, never in the entrypoint script."""
    entry = ENTRYPOINT.read_text()
    assert "uv sync" not in entry and "pip install" not in entry and "npm install" not in entry, (
        "the entrypoint must not install anything at container start"
    )


def test_pyproject_and_lock_present() -> None:
    assert PYPROJECT.exists() and UV_LOCK.exists()
    assert 'name = "claude-agent-sdk"' in UV_LOCK.read_text()


def test_push_is_in_the_runtime_and_the_parquet_view_is_development_only(dockerfile: str) -> None:
    pyproject = tomllib.loads(PYPROJECT.read_text())
    dependencies = pyproject["project"]["dependencies"]
    optional = pyproject["project"]["optional-dependencies"]
    assert "ollama" in optional["llama"][0]
    dependency_names = {
        str(requirement).split(">", 1)[0].split("[", 1)[0] for requirement in dependencies
    }
    assert "pywebpush" in dependency_names
    assert not {"pandas", "pyarrow"} & dependency_names
    development = " ".join(pyproject["dependency-groups"]["dev"])
    assert "pandas" in development and "pyarrow" in development
    assert "push" not in optional and "dispatch" not in optional
    assert "ollama" not in dependency_names
    assert "FROM runtime AS worker-agents" in dockerfile
    assert "FROM runtime AS controller" in dockerfile


def test_ci_profile_uses_required_push_dispatch_and_excludes_only_ollama() -> None:
    ci = CI_WORKFLOW.read_text()
    assert "uv sync --locked --extra telegram" in ci
    assert "--extra push" not in ci and "--extra dispatch" not in ci and "--extra llama" not in ci
    assert "--all-extras" not in ci and "--all-groups" not in ci


# --------------------------------------------------------------------------
# Dedicated CODEX_HOME volume declared and pointed at the persistent mount.
# --------------------------------------------------------------------------
def test_codex_home_is_dedicated_persistent_volume(compose_worker: str) -> None:
    assert "CODEX_HOME: /app/.codex" in compose_worker, "CODEX_HOME must be set"
    # A dedicated bind volume backs /app/.codex so auth survives recreation.
    assert re.search(r"/workers/\$\{WORKER_NODE_ID\}/codex:/app/\.codex", compose_worker), (
        "a dedicated persistent volume must back CODEX_HOME (/app/.codex)"
    )


def test_claude_auth_dir_is_persistent_volume(compose_worker: str) -> None:
    assert re.search(r"/workers/\$\{WORKER_NODE_ID\}/claude:/app/\.claude", compose_worker), (
        "a dedicated persistent volume must back Claude auth (/app/.claude)"
    )


def test_project_root_mounted_read_write(compose_worker: str) -> None:
    assert re.search(
        r"\$\{WORKER_PROJECTS_ROOT[^}]*\}:\$\{WORKER_PROJECTS_ROOT\}:rw", compose_worker
    ), "the worker project root must be bind-mounted read-write"


# --------------------------------------------------------------------------
# Harness honesty: fails loudly without docker, never fakes success.
# --------------------------------------------------------------------------
def test_harness_skips_loudly_without_docker() -> None:
    text = HARNESS.read_text()
    assert "SKIPPED: docker unavailable (deferred gate)" in text, (
        "harness must announce a docker-absent skip"
    )
    # The skip path must exit NON-ZERO (2) so a skipped gate is never a pass.
    assert re.search(r"docker unavailable.*\n(?:.*\n){0,6}?\s*exit 2", text), (
        "the docker-absent path must exit non-zero"
    )


def test_harness_asserts_requested_vs_actual_codex() -> None:
    text = HARNESS.read_text()
    assert "codex version drift" in text, "harness must fail on requested-vs-actual codex drift"


def test_harness_proves_nonroot_and_persistence() -> None:
    text = HARNESS.read_text()
    assert "ran as root" in text, "harness must assert non-root execution"
    assert "did not persist across recreation" in text, (
        "harness must assert CODEX_HOME volume persistence across recreation"
    )
