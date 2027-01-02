"""
Global pytest configuration — cost & safety guards.

Several tests construct a real ``TaskOrchestrator`` (which starts a file
watcher) or call backends directly. Historically that could dispatch task files
to the **live, paid Claude CLI** during an ordinary ``pytest`` run, silently
burning tokens. This conftest makes that impossible:

  1. ``AI_TEAM_TEST_MODE=1`` is forced for the whole session, so the cost guard
     in ``src/core/test_guard.py`` blocks every paid backend spawn.
  2. ``MESH_ENABLED`` is forced off so no test starts the embedded task server
     or routes anything to a worker.
  3. The file watcher is neutralised so a stray ``*.task.md`` can't be picked up
     and executed.
  4. ``e2e`` tests are deselected by default; run them explicitly with
     ``pytest --run-e2e`` (and, for a real OpenCode run, also set
     ``AI_TEAM_ALLOW_OPENCODE_E2E=1``). Claude/Codex are never reachable.
  5. No ``.env`` file is read, and settings exported by the calling shell are
     dropped, so a run on a configured host sees what CI sees.

These guards are set BEFORE any test imports config.
"""

import ast
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from src.control.db import MeshDB

_ROOT = Path(__file__).resolve().parents[1]


def _app_env_keys() -> set[str]:
    """Every setting name in config/settings.py and .env.example. Read as text: importing
    settings would build config from the shell first."""
    name = re.compile(r"[A-Z][A-Z0-9]*_[A-Z0-9_]+")
    tree = ast.parse((_ROOT / "config" / "settings.py").read_text(encoding="utf-8"))
    strings = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    keys = {text for text in strings if name.fullmatch(text)}
    if "DASHBOARD_TOKEN" not in keys:
        raise RuntimeError("no setting names found in config/settings.py")
    example = (_ROOT / ".env.example").read_text(encoding="utf-8")
    keys.update(re.findall(r"^#?\s*([A-Z][A-Z0-9_]+)=", example, re.MULTILINE))
    # Read by the worker only, or set by it: an agent that runs the tests has a live credential.
    return keys | {
        "WORKER_STATE_DIR",
        "AI_TEAM_AGENT_CREDENTIAL_FILE",
        "AI_TEAM_AGENT_CREDENTIAL_DIR",
    }


# --- 1–2, 5. Force safe env as early as possible (import time) --------------
for _key in _app_env_keys():
    os.environ.pop(_key, None)
# Naming a file that never exists stops the .env search in every loader, here and in
# child processes. An empty file would not do: settings then clears every managed key
# it does not list, including the ones a test hands to its child.
os.environ["AI_TEAM_ENV_FILE"] = str(_ROOT / "tests" / "no-env-file-under-pytest")
os.environ["CLAUDE_SKIP_PERMISSIONS"] = "true"  # as CI sets it
os.environ["AI_TEAM_TEST_MODE"] = "1"
os.environ["MESH_ENABLED"] = "false"


@pytest.fixture
def historical_mesh_db(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, int], "MeshDB"]:
    """Build a historical schema directly, without seeding the current schema."""
    from src.control import db as db_module

    def open_at(path: str, version: int) -> "MeshDB":
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA user_version = 1")  # nonempty file skips template seeding
        finally:
            conn.close()
        migrations = db_module._get_migrations
        with monkeypatch.context() as setup:
            setup.setattr(
                db_module,
                "_get_migrations",
                lambda: [(v, sql) for v, sql in migrations() if v <= version],
            )
            setup.setattr(db_module, "_CURRENT_VERSION", version)
            return db_module.MeshDB(path)

    return open_at


@pytest.fixture(autouse=True, scope="session")
def _silence_db_migration_logs():
    """DB migration noise. The startup-scope runtime-flag read (get_db() in
    build_control_api) legitimately initializes a second MeshDB in some tests,
    so each test run replays every migration. That is intentional; silence the
    per-migration INFO lines during tests only, restoring the prior level after.
    """
    logger = logging.getLogger("src.control.db")
    previous_level = logger.level
    logger.setLevel(logging.WARNING)
    yield
    logger.setLevel(previous_level)


@pytest.fixture(autouse=True, scope="session")
def _migrated_db_template(tmp_path_factory):
    """[A104 test speed] Migrate ONE template database per test session and
    seed every NEW test database from it instead of replaying all migrations.

    Opening a brand-new ``MeshDB`` runs every numbered migration (~0.15 s on the
    Pi, thousands of times per run); copying a pre-migrated template and opening
    it costs ~3 ms. The template is built by THIS session's code at session start,
    so it can never drift from the migrations under test. Only an absent or EMPTY
    file is seeded (``_isolate_db`` pre-creates an empty temp file); any file a
    test built itself (e.g. a rewound schema) is opened untouched, and the normal
    idempotent schema pass still runs on every open."""
    import shutil
    import sqlite3

    import src.control.db as db_mod

    root = tmp_path_factory.mktemp("meshdb-template")
    built = root / "built.db"
    db_mod.MeshDB(str(built)).close()
    template = root / "template.db"
    src_conn, dst_conn = sqlite3.connect(str(built)), sqlite3.connect(str(template))
    try:
        src_conn.backup(dst_conn)  # one self-contained file (no -wal sidecar)
    finally:
        dst_conn.close()
        src_conn.close()

    original_init = db_mod.MeshDB.__init__

    def _seeded_init(self, db_path: str) -> None:
        target = Path(str(db_path))
        if str(db_path) != ":memory:" and (not target.exists() or target.stat().st_size == 0):
            target.parent.mkdir(parents=True, exist_ok=True)
            for ext in ("-wal", "-shm"):
                Path(str(target) + ext).unlink(missing_ok=True)
            shutil.copyfile(template, target)
        original_init(self, db_path)

    db_mod.MeshDB.__init__ = _seeded_init
    try:
        yield template
    finally:
        db_mod.MeshDB.__init__ = original_init


@pytest.fixture(autouse=True, scope="session")
def _enforce_test_mode():
    """Belt-and-suspenders: re-assert the guards for the whole session."""
    os.environ["AI_TEAM_TEST_MODE"] = "1"
    os.environ["MESH_ENABLED"] = "false"
    # If config was already imported, make sure its mesh flag reflects test mode.
    from config import config

    config.mesh.enabled = False
    yield


@pytest.fixture(autouse=True)
def _isolate_db():
    """Redirect the mesh DB to a unique temporary file per test so tests never
    touch the live ``state/mesh.db`` and see a clean, empty database.

    Phase 1 made ``SessionStore`` read from DB first. Without isolation,
    ``list_all()`` / ``get()`` return live production sessions, breaking
    tests that assert specific session counts or states.
    """
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    test_db = Path(tmp.name)

    import src.control.db as db_mod
    from config import config
    from src.services import session_store

    # The JSON copies and pending changes answer for a missing or unreadable row, so
    # one test's files must not reach the next.
    sessions_dir = Path(tempfile.mkdtemp(prefix="test-sessions-"))
    previous_sessions_dir = session_store._SESSIONS_DIR
    session_store._SESSIONS_DIR = sessions_dir

    previous_db_path = config.mesh.db_path
    previous_shadow_write = config.mesh.shadow_write

    old = db_mod._db_instance
    if old is not None:
        old.close()

    db_mod._db_instance = None
    config.mesh.shadow_write = True
    config.mesh.db_path = str(test_db)

    try:
        yield
    finally:
        current = db_mod._db_instance
        db_mod._db_instance = None

        if current is not None:
            current.close()

        session_store._SESSIONS_DIR = previous_sessions_dir
        shutil.rmtree(sessions_dir, ignore_errors=True)
        config.mesh.db_path = previous_db_path
        config.mesh.shadow_write = previous_shadow_write

        for ext in ("", "-wal", "-shm"):
            try:
                Path(str(test_db) + ext).unlink(missing_ok=True)
            except OSError:
                pass


@pytest.fixture(autouse=True)
def _disable_file_watcher(monkeypatch):
    """Neutralise the orchestrator file watcher so no .task.md auto-dispatches.

    Tests that need watcher behaviour explicitly drive it; the default-on
    background watcher is what historically caused live executions.
    """
    try:
        from src.services.file_watcher import AsyncFileWatcher
    except ImportError:
        pytest.fail("Could not import AsyncFileWatcher safety guard")

    async def _noop_start_async(self, *a, **k):
        return None

    async def _noop_stop_async(self, *a, **k):
        return None

    monkeypatch.setattr(AsyncFileWatcher, "start_async", _noop_start_async)
    monkeypatch.setattr(AsyncFileWatcher, "stop_async", _noop_stop_async)
    yield


@pytest.fixture(autouse=True)
def _isolate_turn_allowance(monkeypatch):
    """Fresh process-global waiting allowance per test.

    ``ALLOWANCE`` counts waiting turns in memory while every test uses its own
    temp DB, so admissions from earlier tests would otherwise exhaust the fleet
    cap for later ones. ``turn_scheduler`` binds the name at import, so patch both.
    """
    from src.control import turn_admission, turn_scheduler

    fresh = turn_admission.SharedWaitingAllowance()
    monkeypatch.setattr(turn_admission, "ALLOWANCE", fresh)
    monkeypatch.setattr(turn_scheduler, "ALLOWANCE", fresh)
    yield


@pytest.fixture(autouse=True)
def _session_turns_route_without_mesh(monkeypatch):
    """[A82 Stage 8a] This harness forces ``MESH_ENABLED=false`` for cost
    safety (guard 2: no task server is ever started), yet the managed-queue
    suites model registered carriers in the per-test DB. The production
    no-carrier policy (``_REFUSE_SESSION_TURNS_WITHOUT_MESH``: a session turn
    with the mesh off ⇒ typed ``carrier_required``) would therefore refuse
    every session turn here, so the harness routes them normally; the policy
    itself is asserted explicitly in ``tests/test_turn_queue_stage8a.py``."""
    from src.orchestrator import TaskOrchestrator

    monkeypatch.setattr(TaskOrchestrator, "_REFUSE_SESSION_TURNS_WITHOUT_MESH", False)
    yield


# --- 4. e2e marker + opt-in gate --------------------------------------------


def pytest_addoption(parser):
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="Run tests marked @pytest.mark.e2e (may invoke real backends — OpenCode only).",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "e2e: end-to-end test that may invoke a real backend; deselected unless --run-e2e.",
    )


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-e2e"):
        return
    skip_e2e = pytest.mark.skip(reason="e2e test skipped (pass --run-e2e to run)")
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(skip_e2e)
