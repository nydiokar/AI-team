"""Exercise session navigation inference in a private, isolated database."""

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from src.control.db import MeshDB, _now
from src.core.interfaces import Session, SessionStatus
from src.services.session_metadata import MetadataWorker, _source, claim, provider_from_environment
from src.services.session_metadata_provider import (
    PROMPT_SHA256,
    LlamaMetadataProvider,
    Metadata,
    MetadataFailure,
    prompt_hash,
    validate_completion,
)

RUNS = ("intent_v2_20261212T150922Z", "intent_v2_20261212T150853Z")


def records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class RecordingProvider(LlamaMetadataProvider):
    def __init__(self, base_url: str, model: str, key: str, timeout: float = 15) -> None:
        super().__init__(base_url, model, key, timeout)
        self.attempts: list[dict] = []

    async def generate(
        self, source: str, *, manager_objective: bool = False, corrective: bool = False
    ) -> Metadata:
        attempt: dict = {
            "corrective": corrective,
            "prompt_sha256": prompt_hash(targeted=manager_objective, corrective=corrective),
        }
        self.attempts.append(attempt)
        start = time.perf_counter()
        try:
            result = await super().generate(
                source, manager_objective=manager_objective, corrective=corrective
            )
        except MetadataFailure as exc:
            attempt["failure"] = exc.reason
            raise
        finally:
            attempt["latency_seconds"] = time.perf_counter() - start
        attempt["result"] = result.model_dump()
        return result


def check_archive(archive: Path) -> list[dict]:
    evidence: list[dict] = []
    for run in RUNS:
        folder = archive / "results" / run
        config = json.loads((folder / "config.json").read_text())
        model = config["models"][0]
        if config["system_prompt_sha256"] != PROMPT_SHA256:
            raise ValueError(f"{run}: unexpected archived system prompt")
        if digest((folder / "prompt.txt").read_text().strip()) != PROMPT_SHA256:
            raise ValueError(f"{run}: unexpected prompt snapshot")
        cases = records(folder / "dataset.jsonl")
        raw = {row["id"]: row for row in records(folder / "raw.jsonl")}
        if len(cases) != config["sample_n"] or len(raw) != len(cases):
            raise ValueError(f"{run}: case count mismatch")
        for case in cases:
            archived = raw[case["id"]]
            if archived["input_sha256"] != digest(case["prompt"]):
                raise ValueError(f"{run}: source content mismatch")
            try:
                validate_completion(archived["response"], model, manager_objective=False)
                baseline_state = "accepted"
            except MetadataFailure as exc:
                baseline_state = exc.reason
            evidence.append(
                {
                    "case": case,
                    "archived": archived,
                    "archived_validation": baseline_state,
                    "settings": config["settings"],
                    "run": run,
                }
            )
    return evidence


def isolated_copy(source: Path, target: Path) -> None:
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with (
        closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as original,
        closing(sqlite3.connect(target)) as copy,
    ):
        original.backup(copy)


def select_case(db: MeshDB, case: dict) -> str:
    sid = case.get("session_id")
    if sid:
        return sid
    sid = f"synthetic-{case['id']}"
    now = _now()
    db.upsert_session(
        Session(sid, "codex", "/isolated", SessionStatus.IDLE, created_at=now, updated_at=now)
    )
    db.enqueue_task(
        "synthetic-task-" + case["id"],
        sid,
        None,
        "codex",
        "create_session",
        {"prompt": case["prompt"]},
        status="completed",
    )
    return sid


async def run(args: argparse.Namespace) -> None:
    evidence = check_archive(args.archive)
    if args.holdout:
        evidence = [
            {
                "case": {"id": row["source_id"], "session_id": row["session_id"]},
                "heldout": row,
                "run": "heldout",
                "settings": evidence[0]["settings"],
            }
            for row in records(args.holdout)
        ]
    if args.case_id:
        selected_ids = set(args.case_id)
        evidence = [entry for entry in evidence if entry["case"]["id"] in selected_ids]
        if {entry["case"]["id"] for entry in evidence} != selected_ids:
            raise ValueError("some selected case IDs were not present in the dataset")
    isolated_copy(args.snapshot, args.output / "evaluation.db")
    db = MeshDB(str(args.output / "evaluation.db"))
    provider: RecordingProvider | None = None
    try:
        if args.live:
            provider = provider_from_environment(RecordingProvider)
            settings = provider.payload("baseline")
            assert all(settings.get(key) == value for key, value in evidence[0]["settings"].items())
            assert (await provider._request("/models"))["data"]
        worker = MetadataWorker(db, provider, historical=False, interval=1) if provider else None
        summary: Counter[str] = Counter()
        fd = os.open(args.output / "results.jsonl", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            for entry in evidence:
                case = entry["case"]
                sid = select_case(db, case)
                result = {
                    "case_id": case["id"],
                    "run": entry["run"],
                    "archived_validation": entry.get("archived_validation"),
                    "archived_latency_seconds": entry.get("archived", {}).get("latency_s"),
                }
                try:
                    source = _source(db._conn(), sid)
                    expected_hash = (
                        entry["heldout"]["source_hash"]
                        if "heldout" in entry
                        else entry["archived"]["input_sha256"]
                    )
                    if "heldout" in entry and digest(source.text) != expected_hash:
                        raise ValueError(f"held-out source changed for {case['id']}")
                    result["source_comparison"] = (
                        "exact"
                        if digest(source.text) == expected_hash
                        else "structured_manager"
                        if source.manager
                        else "different_origin"
                    )
                    result["source_id"] = source.ref
                except MetadataFailure as exc:
                    result["source_comparison"] = exc.reason
                if worker and provider:
                    with db._managed_write("session_metadata_evaluation") as conn:
                        conn.execute(
                            """
                            INSERT INTO session_metadata(session_id, session_created, parent_id, historical, queued_at)
                            SELECT session_id, created_at, continued_from, 0, 0 FROM sessions WHERE session_id = ?
                            ON CONFLICT(session_id) DO UPDATE SET state = 'pending', due_at = 0, attempts = 0
                            """,
                            (sid,),
                        )
                    job = claim(db, historical=False, session_id=sid)
                    if job is not None:
                        provider.attempts.clear()
                        await worker.process(job)
                        state = (
                            db._conn()
                            .execute(
                                "SELECT state, failure FROM session_metadata WHERE session_id = ?",
                                (sid,),
                            )
                            .fetchone()
                        )
                        result["integration"] = state["state"]
                        result["attempts"] = provider.attempts[:]
                        if state["failure"]:
                            result["failure"] = state["failure"]
                        if worker.failures:
                            await asyncio.sleep(
                                max(0, worker.circuit_until - asyncio.get_running_loop().time())
                            )
                    else:
                        result["integration"] = "missing_session_or_deferred"
                output.write(json.dumps(result, ensure_ascii=False) + "\n")
                output.flush()
                if result["archived_validation"]:
                    summary[f"archived_{result['archived_validation']}"] += 1
                summary[f"source_{result['source_comparison']}"] += 1
                if worker:
                    summary[f"integration_{result['integration']}"] += 1
                    if worker.circuit_until == float("inf"):
                        raise RuntimeError("provider contract blocked; partial results preserved")
        print(json.dumps(summary, indent=2))
    finally:
        if provider:
            await provider.close()
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--holdout", type=Path)
    parser.add_argument("--case-id", action="append")
    args = parser.parse_args()
    args.output.mkdir(mode=0o700)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
