"""ASYNC-BLOCKING, run against small trees in a temporary Git repository."""

import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from scripts.quality import check_async_blocking as gate

CHECKER = Path(gate.__file__).resolve()

LEGACY = "async def handler(db):\n    db.get_task('a')\n"
CLEAN = """
import asyncio

async def handler(db, core):
    await asyncio.to_thread(db.get_task, "a")
    await asyncio.to_thread(lambda: db.get_task("a"))
    await asyncio.to_thread(core._session_for_turn, "a")
    await db.wait_closed()

    def step():
        return db.get_task("a")

    await asyncio.to_thread(step)

def synchronous(db):
    return db.get_task("a")
"""


def _write(root: Path, source: str) -> None:
    file = root / "src" / "module.py"
    file.parent.mkdir(exist_ok=True)
    file.write_text(source)


def _baseline(root: Path) -> None:
    """Record what the tree holds now."""
    found, _ = gate.scan(root)
    file = root / gate.BASELINE
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(gate.render_baseline(Counter({k: len(v) for k, v in found.items()})))


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Quality Test", "-c", "user.email=quality@example.test", *args],
        cwd=root,
        text=True,
        timeout=30,
    ).strip()


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECKER), "--root", str(root), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, LEGACY)
    _baseline(tmp_path)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "baseline")
    return tmp_path


def test_offloaded_and_synchronous_calls_are_clean(tmp_path: Path) -> None:
    _write(tmp_path, CLEAN)
    found, report = gate.scan(tmp_path)
    assert (found, report.coverage_errors) == ({}, [])


@pytest.mark.parametrize(
    ("body", "call"),
    [
        ("    db.get_task('a')\n", "db.get_task"),
        ("    self.orch.session_service.store.get('a')\n", "store.get"),
        ("    get_db().get_task('a')\n", "get_db().get_task"),
        ("    ledger = get_db()\n    ledger.get_task('a')\n", "ledger.get_task"),
        ("    read = db.get_task\n    read('a')\n", "read"),
        ("    core._session_for_turn(1, 'a')\n", "_session_for_turn"),
        ("    await asyncio.to_thread(db.get_task(db.key))\n", "db.get_task"),
        (
            "    def read():\n        return db.get_task('a')\n\n"
            "    def both():\n        return read()\n\n    both()\n",
            "both",
        ),
        (
            "    async def inner():\n        db.get_task('a')\n",
            "db.get_task",
        ),
        ("    x: MeshDB = get_db()\n    x.get_task(1)\n", "x.get_task"),
        (
            "    x: MeshDB = get_db()\n\n    async def inner():\n        x.get_task(1)\n",
            "x.get_task",
        ),
        ("    if (x := get_db()):\n        x.get_task(1)\n", "x.get_task"),
        ("    x = get_db() if core else None\n    x.get_task(1)\n", "x.get_task"),
    ],
    ids=[
        "call",
        "attribute",
        "opener",
        "alias",
        "method-alias",
        "wrapper",
        "argument",
        "local-def",
        "nested-async-def",
        "annotated-alias",
        "annotated-alias-of-outer",
        "walrus",
        "conditional",
    ],
)
def test_call_on_the_loop_is_found(tmp_path: Path, body: str, call: str) -> None:
    _write(tmp_path, f"async def handler(self, db, core):\n{body}")
    found, _ = gate.scan(tmp_path)
    assert [key[2] for key in found] == [call]


def test_new_call_fails_and_a_removed_one_must_be_pruned(repo: Path) -> None:
    assert _run(repo).returncode == 0

    _write(repo, LEGACY + "    db.get_task('b')\n")
    more = _run(repo)
    assert more.returncode == 1
    assert "src/module.py:3: handler: db.get_task on the event loop" in more.stdout

    _write(repo, "async def handler(db):\n    pass\n")
    gone = _run(repo)
    assert gone.returncode == 1
    assert "run --reduce" in gone.stdout
    assert _run(repo, "--reduce").returncode == 0
    assert gate.load_baseline((repo / gate.BASELINE).read_text()) == Counter()
    assert _run(repo).returncode == 0


def test_baseline_may_not_grow_over_the_base_revision(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, LEGACY + "    db.get_task('b')\n")
    _baseline(repo)  # the ledger is rewritten to match the new source

    assert _run(repo).returncode == 0
    grown = _run(repo, "--base", base)
    assert grown.returncode == 1
    assert "unauthorized baseline addition (1 x db.get_task)" in grown.stdout


def test_change_that_introduces_the_baseline_passes(repo: Path) -> None:
    empty = _git(repo, "hash-object", "-t", "tree", "/dev/null")
    before = _git(repo, "commit-tree", empty, "-m", "no baseline yet")

    assert _run(repo, "--base", before).returncode == 0


@pytest.mark.parametrize(
    "damage",
    [
        lambda root: _write(root, "async def handler(:\n"),
        lambda root: _write(root, "#" * (gate.MAX_FILE_BYTES + 1)),
        lambda root: (root / gate.BASELINE).write_text("not json\n"),
        lambda root: (root / gate.BASELINE).unlink(),
    ],
    ids=["malformed", "oversized", "bad-baseline", "no-baseline"],
)
def test_input_that_cannot_be_analyzed_is_a_coverage_error(repo: Path, damage) -> None:
    damage(repo)
    result = _run(repo)
    assert result.returncode == 2
    assert "COVERAGE ERROR" in result.stdout


def test_unknown_base_revision_is_a_coverage_error(repo: Path) -> None:
    assert _run(repo, "--base", "0" * 40).returncode == 2


def test_declared_wrappers_exist() -> None:
    """A renamed wrapper would silently stop being checked."""
    defined = {
        line.split("def ", 1)[1].split("(", 1)[0]
        for file in (gate.ROOT / gate.SCOPE).rglob("*.py")
        for line in file.read_text(encoding="utf-8").splitlines()
        if line.lstrip().startswith("def ")
    }
    assert gate.WRAPPERS <= defined
