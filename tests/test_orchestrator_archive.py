"""Regression coverage for the offloaded task-file archive seam.

``archive_task_file`` is the synchronous seam called via ``asyncio.to_thread``
from the per-task worker. These tests pin the move/no-op contract so offloading
the filesystem work cannot silently drop the ``task_archived`` signal.
"""

from pathlib import Path

from src.orchestrator import archive_task_file


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("task body", encoding="utf-8")
    return path


def test_archive_moves_file_and_returns_target(tmp_path: Path) -> None:
    source = _write(tmp_path / "tasks" / "t-1.task.md")
    processed = tmp_path / "tasks" / "processed"

    target = archive_task_file(str(source), "t-1", "completed", processed)

    assert target == processed / "t-1.completed.task.md"
    assert target is not None and target.read_text(encoding="utf-8") == "task body"
    assert not source.exists()


def test_archive_is_noop_for_already_processed_file(tmp_path: Path) -> None:
    processed = tmp_path / "tasks" / "processed"
    inside = _write(processed / "t-2.task.md")

    assert archive_task_file(str(inside), "t-2", "completed", processed) is None
    assert inside.exists()


def test_archive_is_noop_when_source_is_missing(tmp_path: Path) -> None:
    processed = tmp_path / "tasks" / "processed"

    assert (
        archive_task_file(
            str(tmp_path / "tasks" / "missing.task.md"), "t-3", "completed", processed
        )
        is None
    )
    assert processed.exists()
    assert list(processed.iterdir()) == []
