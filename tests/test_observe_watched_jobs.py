"""Production observation joins controller timestamps to worker receipts."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.observe_watched_jobs import read_samples, summarize, timestamp, verdict
from tests.test_turn_queue_4d import _env, _kind, _process
from tests.test_turn_queue_producer1 import _no_cli_spawn  # noqa: F401


def test_collect_wake_stages_without_commands_or_output(tmp_path, monkeypatch):
    db, orchestrator = _env(tmp_path, monkeypatch)
    begin = datetime.now(UTC) - timedelta(minutes=1)
    for job_id in ("job_a", "job_b"):
        db.register_job(
            job_id=job_id,
            session_id="sess-1",
            node_id="worker-a",
            label="Build private project",
            command="private command",
            notify_agent=True,
        )
        db.complete_job(job_id, 0, "private output")
        _process(orchestrator, db.get_job(job_id))
    # Leave the first wake queued when the second command finishes.
    assert len(_kind(db, "watched_job")) == 2
    reported = timestamp(db.get_job("job_a")["finished_at"])
    receipt = tmp_path / "job_a"
    receipt.mkdir()
    (receipt / "result.json").write_text(json.dumps({"finished_epoch": reported - 0.25}))
    rows = read_samples(Path(db._path), begin, datetime.now(UTC), "worker-a", tmp_path)
    assert len(rows) == 2
    idle, busy = rows
    assert idle["exit"] == reported - 0.25
    assert idle["admitted"] >= reported
    assert not idle["queued_at_report"]
    assert busy["queued_at_report"]
    assert busy["exit"] is None
    assert "private" not in json.dumps(rows)
    stats = summarize(rows)
    assert stats["idle"]["exit_to_report"]["median"] == 0.25
    assert stats["busy"]["report_to_admission"]["n"] == 1
    assert verdict(stats) == "Inconclusive for the production p95 target."
