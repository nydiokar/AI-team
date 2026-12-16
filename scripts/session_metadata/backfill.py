"""Operator controls for the controller's session-metadata staging queue."""

import argparse
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from time import sleep

from pydantic import BaseModel

from src.control.db import MeshDB
from src.services.session_metadata import SOURCE_POLICY, _publish, _source
from src.services.session_metadata_provider import (
    CORRECTIVE_PROMPT_SHA256,
    GENERATION_POLICY,
    ORDINARY_CORRECTIVE_SHA256,
    ORDINARY_PROMPT_SHA256,
    PROMPT_SHA256,
    TARGETED_PROMPT_SHA256,
    MetadataFailure,
    valid_display_text,
)

PROMOTION_BATCH = 32


class PromotionBatch(BaseModel):
    seen: int = 0
    applied: int = 0
    quarantined: int = 0
    stale: int = 0


def status(conn: sqlite3.Connection) -> dict:
    by_state = dict(
        conn.execute(
            """
        SELECT CASE WHEN m.manual_title IS NOT NULL THEN 'manually_protected'
                    WHEN m.state IS NULL THEN 'undiscovered' ELSE m.state END AS category,
               COUNT(*)
        FROM sessions s LEFT JOIN session_metadata m USING(session_id)
        WHERE s.created_at < (SELECT applied_at FROM schema_version WHERE version = 55)
        GROUP BY category
        """
        ).fetchall()
    )
    return {
        "historical_total": sum(by_state.values()),
        "reconciliation": by_state,
        "queue": dict(
            conn.execute("SELECT state, COUNT(*) FROM session_metadata GROUP BY state").fetchall()
        ),
        "oldest_pending_unix": conn.execute(
            "SELECT MIN(queued_at) FROM session_metadata WHERE state IN ('pending', 'running')"
        ).fetchone()[0],
        "enabled": bool(
            conn.execute("SELECT enabled FROM session_metadata_backfill").fetchone()[0]
        ),
    }


def verify_quality_gate(review: dict) -> set[str]:
    cases = review.get("cases", [])
    if (
        review.get("prompt_sha256") != PROMPT_SHA256
        or review.get("source_policy") != SOURCE_POLICY
        or review.get("ordinary_prompt_sha256") != ORDINARY_PROMPT_SHA256
        or review.get("ordinary_corrective_sha256") != ORDINARY_CORRECTIVE_SHA256
        or review.get("targeted_prompt_sha256") != TARGETED_PROMPT_SHA256
        or review.get("corrective_prompt_sha256") != CORRECTIVE_PROMPT_SHA256
        or review.get("generation_policy") != GENERATION_POLICY
        or not review.get("reviewer")
        or review.get("release_acceptance") != "owner-navigation-2026-12-12"
        or review.get("baseline_integration_cases") != 317
        or len(cases) != 200
        or len({case["session_id"] for case in cases}) != len(cases)
    ):
        raise ValueError("review does not establish the release quality gate")
    for dimension, expected in (
        ("central_intent", 180),
        ("specific_title", 181),
        ("complementary_summary", 180),
    ):
        if sum(case.get(dimension) is True for case in cases) != expected:
            raise ValueError(f"release quality gate failed: {dimension}")
    critical = {case["session_id"] for case in cases if case.get("critical_fabrication") is True}
    if len(critical) != 6 or any(
        type(case.get("critical_fabrication")) is not bool for case in cases
    ):
        raise ValueError("review does not record the six measured critical errors")
    return critical


def promote(db: MeshDB, approved: list[dict], batch: int) -> PromotionBatch:
    if not 1 <= batch <= PROMOTION_BATCH:
        raise ValueError(f"batch must be between 1 and {PROMOTION_BATCH}")
    applied: list[str] = []
    result = PromotionBatch()
    with db._managed_write("session_metadata_promote") as conn:
        if not conn.execute(
            "SELECT enabled FROM session_metadata_backfill WHERE id = 1"
        ).fetchone()[0]:
            return result
        candidates = conn.execute(
            """
            SELECT m.*, json_extract(a.value, '$.decision') AS decision
            FROM json_each(?) a JOIN session_metadata m
                ON m.session_id = json_extract(a.value, '$.session_id')
                AND m.generation = json_extract(a.value, '$.generation')
            JOIN sessions s USING(session_id)
            WHERE m.state = 'staged' AND m.historical = 1 AND m.manual_title IS NULL
              AND m.session_created = s.created_at AND m.parent_id IS s.continued_from
            ORDER BY CAST(a.key AS INTEGER) LIMIT ?
            """,
            (json.dumps(approved), batch),
        ).fetchall()
        result.seen = len(candidates)
        for candidate in candidates:
            sid = candidate["session_id"]
            if candidate["decision"] == "quarantine":
                conn.execute(
                    "UPDATE session_metadata SET state = 'semantic_quarantine' WHERE session_id = ?",
                    (sid,),
                )
                result.quarantined += 1
                continue
            if candidate["decision"] != "approve":
                raise ValueError("review decisions must be approve or quarantine")
            title, summary = candidate["candidate_title"], candidate["candidate_summary"]
            if not valid_display_text(title, 60) or not valid_display_text(summary, 160):
                raise ValueError("candidate failed structural validation")
            try:
                source = _source(conn, sid)
            except MetadataFailure:
                source = None
            if (
                candidate["source_policy"] != SOURCE_POLICY
                or candidate["prompt_sha256"]
                not in (
                    ORDINARY_PROMPT_SHA256,
                    ORDINARY_CORRECTIVE_SHA256,
                    TARGETED_PROMPT_SHA256,
                    CORRECTIVE_PROMPT_SHA256,
                )
                or source is None
                or source.ref != candidate["source_id"]
                or source.revision != candidate["source_revision"]
                or hashlib.sha256(source.text.encode()).hexdigest() != candidate["source_hash"]
            ):
                conn.execute(
                    "UPDATE session_metadata SET state = 'pending', attempts = 0, due_at = 0 WHERE session_id = ?",
                    (sid,),
                )
                result.stale += 1
                continue
            conn.execute(
                """
                UPDATE session_metadata SET state = 'applied', promoted_by_backfill = 1,
                    generated_title = candidate_title, generated_summary = candidate_summary
                WHERE session_id = ?
                """,
                (sid,),
            )
            applied.append(sid)
    for sid in applied:
        _publish(sid)
    result.applied = len(applied)
    return result


def control(db: MeshDB, action: str) -> None:
    with db._managed_write("session_metadata_backfill_control") as conn:
        conn.execute("UPDATE session_metadata_backfill SET enabled = ?", (int(action == "resume"),))
        if action in {"cancel", "rollback"}:
            conn.execute(
                """
                UPDATE session_metadata SET state = 'cancelled', generation = generation + 1
                WHERE historical = 1 AND state IN ('pending', 'running', 'staged')
                """
            )
        if action == "resume":
            conn.execute(
                """
                UPDATE session_metadata SET state = 'pending', due_at = 0, attempts = 0
                WHERE historical = 1 AND state = 'cancelled'
                """
            )
        if action == "rollback":
            conn.execute(
                """
                UPDATE session_metadata SET state = 'rolled_back', promoted_by_backfill = 0,
                    generated_title = NULL, generated_summary = NULL
                WHERE promoted_by_backfill = 1
                """
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument(
        "action", choices=["status", "review", "resume", "pause", "cancel", "rollback", "promote"]
    )
    parser.add_argument("--review", type=Path)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--quality", type=Path)
    parser.add_argument("--continue-batches", action="store_true")
    args = parser.parse_args()
    with sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True) as conn:
        if conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] < 55:
            parser.error("metadata migration must be applied through the controller release")
        if args.action == "status":
            print(json.dumps(status(conn), indent=2))
            return
        if args.action == "review":
            if args.review is None:
                parser.error("review export needs a private destination via --review")
            conn.row_factory = sqlite3.Row
            fd = os.open(args.review, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                for row in conn.execute(
                    """
                    SELECT session_id, generation, source_id, source_hash, candidate_title, candidate_summary
                    FROM session_metadata WHERE state = 'staged' ORDER BY queued_at
                    """
                ):
                    output.write(json.dumps(dict(row)) + "\n")
            return
    db = MeshDB(str(args.db.resolve()))
    try:
        if args.action == "promote":
            if not args.review or not args.quality:
                parser.error(
                    "promotion requires candidate decisions and a quality review via --review and --quality"
                )
            critical = verify_quality_gate(json.loads(args.quality.read_text()))
            decisions = [
                json.loads(line) for line in args.review.read_text().splitlines() if line.strip()
            ]
            if len({item["session_id"] for item in decisions}) != len(decisions):
                parser.error("promotion decisions must identify unique sessions")
            if any(
                item["session_id"] in critical and item["decision"] != "quarantine"
                for item in decisions
            ):
                parser.error("sessions with measured critical errors must be quarantined")
            while True:
                result = promote(db, decisions, args.batch)
                print(result.model_dump_json(), flush=True)
                if not args.continue_batches or not result.seen or result.stale:
                    break
                sleep(1)
        else:
            control(db, args.action)
    finally:
        db.close()


if __name__ == "__main__":
    main()
