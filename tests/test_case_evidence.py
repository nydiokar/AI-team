"""A111 P0 RED tests for Case-scoped evidence references."""

import pytest

from src.control.db import MeshDB


def _insert_job(db: MeshDB, job_id: str, case_id: str, status: str) -> None:
    finished_at = "2026-12-04T00:00:00+00:00" if status in {"done", "failed", "lost"} else None
    exit_code = 0 if status == "done" else None
    db._conn().execute(
        """
        INSERT INTO jobs (
            id, session_id, node_id, label, started_at, finished_at, status,
            exit_code, tail, created_at, updated_at, launch_case_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id, "worker-session", "node-1", "evidence job", "2026-12-04T00:00:00+00:00",
            finished_at, status, exit_code, "finished output", "2026-12-04T00:00:00+00:00",
            "2026-12-04T00:00:00+00:00", case_id,
        ),
    )


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: a terminal job linked to another Case is not evidence for this Case",
)
def test_case_evidence_rejects_cross_case_terminal_job(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    other_case_id = db.open_case("unrelated work", "other-manager-session")
    _insert_job(db, "job-other-case", other_case_id, "done")

    with pytest.raises(ValueError):
        db.resolve_case_evidence_ref(case_id, "job:job-other-case")


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: a running job has no durable terminal result to cite as evidence",
)
def test_case_evidence_rejects_nonterminal_job(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    _insert_job(db, "job-still-running", case_id, "running")

    with pytest.raises(ValueError):
        db.resolve_case_evidence_ref(case_id, "job:job-still-running")


@pytest.mark.xfail(
    strict=True,
    reason="A111 P0: valid evidence requires a terminal job result linked to the same Case",
)
def test_case_evidence_resolves_same_case_terminal_job(tmp_path):
    db = MeshDB(str(tmp_path / "mesh.db"))
    case_id = db.open_case("inspect this output", "manager-session")
    _insert_job(db, "job-this-case", case_id, "done")

    assert db.resolve_case_evidence_ref(case_id, "job:job-this-case")
