"""A111 P0 RED tests for Case-scoped evidence references."""

import pytest

from src.control.db import MeshDB


def _insert_job(
    db: MeshDB,
    job_id: str,
    case_id: str,
    status: str,
    *,
    assignment_id: str | None = None,
    launch_case_id: str | None = None,
) -> None:
    finished_at = "2026-12-04T00:00:00+00:00" if status in {"done", "failed", "lost"} else None
    exit_code = 0 if status == "done" else None
    case_link: str | None = launch_case_id if launch_case_id is not None else case_id
    db._conn().execute(
        """
        INSERT INTO jobs (
            id, session_id, node_id, label, started_at, finished_at, status,
            exit_code, tail, created_at, updated_at, launch_case_id, assignment_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            None,
            "node-1",
            "evidence job",
            "2026-12-04T00:00:00+00:00",
            finished_at,
            status,
            exit_code,
            "finished output",
            "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:00+00:00",
            case_link,
            assignment_id,
        ),
    )


def test_case_evidence_rejects_cross_case_terminal_job(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    other_case_id = db.open_case("unrelated work", "other-manager-session")
    _insert_job(db, "job-other-case", other_case_id, "done")

    with pytest.raises(ValueError):
        db.resolve_case_evidence_ref(case_id, "job:job-other-case")


def test_case_evidence_rejects_nonterminal_job(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    _insert_job(db, "job-still-running", case_id, "running")

    with pytest.raises(ValueError):
        db.resolve_case_evidence_ref(case_id, "job:job-still-running")


def test_case_evidence_resolves_same_case_terminal_job(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    _insert_job(db, "job-this-case", case_id, "done")

    assert db.resolve_case_evidence_ref(case_id, "job:job-this-case")


def test_case_evidence_resolves_job_through_case_assignment(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    db._conn().execute(
        """
        INSERT INTO delegated_assignments (
            assignment_id, case_id, requester_session_id, worker_session_id,
            expected_deliverable, active_turn_id, state, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'completed', ?)
        """,
        (
            "assignment-1",
            case_id,
            "manager-session",
            "worker-session",
            "output",
            "worker-task-1",
            "2026-12-04T00:00:01+00:00",
        ),
    )
    _insert_job(
        db,
        "job-assignment-case",
        case_id,
        "done",
        assignment_id="assignment-1",
        launch_case_id="",
    )

    assert db.resolve_case_evidence_ref(case_id, "job:job-assignment-case")


def test_case_evidence_resolves_completed_case_task(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    db._conn().execute(
        """
        INSERT INTO mesh_tasks (
            id, backend, action, payload, status, result, created_at, updated_at, flow_run_id
        ) VALUES (?, ?, ?, ?, 'completed', ?, ?, ?, ?)
        """,
        (
            "task-this-case",
            "claude",
            "create_session",
            "{}",
            '{"output":"finished"}',
            "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00",
            case_id,
        ),
    )

    resolved = db.resolve_case_evidence_ref(case_id, "task:task-this-case")
    assert resolved.source_id == "task-this-case"
    assert resolved.content == '{"output":"finished"}'


def test_case_evidence_rejects_unscoped_task(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    other_case_id = db.open_case("unrelated work", "other-manager-session")
    db._conn().execute(
        """
        INSERT INTO mesh_tasks (
            id, backend, action, payload, status, result, created_at, updated_at, flow_run_id
        ) VALUES (?, ?, ?, ?, 'completed', ?, ?, ?, ?)
        """,
        (
            "task-other-case",
            "claude",
            "create_session",
            "{}",
            '{"output":"finished"}',
            "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00",
            other_case_id,
        ),
    )

    with pytest.raises(ValueError):
        db.resolve_case_evidence_ref(case_id, "task:task-other-case")


def test_case_evidence_rejects_oversized_task_result(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    db._conn().execute(
        """
        INSERT INTO mesh_tasks (
            id, backend, action, payload, status, result, created_at, updated_at, flow_run_id
        ) VALUES (?, ?, ?, ?, 'completed', ?, ?, ?, ?)
        """,
        (
            "task-too-large",
            "claude",
            "create_session",
            "{}",
            "x" * (256 * 1024 + 1),
            "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:01+00:00",
            case_id,
        ),
    )

    with pytest.raises(ValueError, match="256 KiB"):
        db.resolve_case_evidence_ref(case_id, "task:task-too-large")


def test_case_evidence_rejects_arbitrary_path_reference(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")

    with pytest.raises(ValueError):
        db.resolve_case_evidence_ref(case_id, "../../results/task.json")
