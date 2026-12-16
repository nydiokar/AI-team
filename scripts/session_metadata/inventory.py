"""Read-only inventory and deterministic holdout selection for a restored snapshot."""

import argparse
import hashlib
import json
import os
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from itertools import zip_longest
from pathlib import Path

from scripts.session_metadata.validate import RUNS, records
from src.services.session_metadata import _source
from src.services.session_metadata_provider import MetadataFailure


def inventory(
    snapshot: Path, archive: Path, prior_reviews: tuple[Path, ...] = ()
) -> tuple[dict, list[dict]]:
    prior_ids: set[str] = set()
    prior_hashes: set[str] = set()
    for folder in (archive / "results").glob("intent_v2_*"):
        dataset = folder / "dataset.jsonl"
        if dataset.exists():
            for case in records(dataset):
                prior_ids.add(case["id"])
                prior_hashes.add(hashlib.sha256(case["prompt"].encode()).hexdigest())
    # A V3 source-policy substitution is still the same previously tested session.
    prior_sessions = {
        case["session_id"]
        for run in RUNS
        for case in records(archive / "results" / run / "dataset.jsonl")
        if case.get("session_id")
    }
    for review in prior_reviews:
        for case in records(review):
            prior_sessions.add(case["session_id"])
            prior_ids.add(case["source_id"])
            prior_hashes.add(case["source_hash"])
    categories: Counter[str] = Counter()
    types: Counter[str] = Counter()
    groups: defaultdict[tuple[str, str], list[dict]] = defaultdict(list)
    with closing(sqlite3.connect(f"{snapshot.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT s.session_id, s.continued_from, s.case_role,
                   EXISTS (SELECT 1 FROM flow_links l WHERE l.entity_type = 'session'
                           AND l.entity_id = s.session_id AND l.role = 'worker') AS delegated
            FROM sessions s ORDER BY s.session_id
            """
        )
        for row in rows:
            sid = row["session_id"]
            category = (
                "fork"
                if row["continued_from"]
                else ("worker" if row["delegated"] else row["case_role"] or "ordinary")
            )
            try:
                source = _source(conn, sid)
            except MetadataFailure as exc:
                categories[exc.reason] += 1
                types[category] += 1
                continue
            if source.manager:
                category = "manager"
            types[category] += 1
            categories["source_available"] += 1
            digest = hashlib.sha256(source.text.encode()).hexdigest()
            if sid in prior_sessions or source.ref in prior_ids or digest in prior_hashes:
                continue
            band = (
                "short"
                if len(source.text) <= 80
                else "long"
                if len(source.text) >= 3000
                else "medium"
            )
            groups[(category, band)].append(
                {
                    "session_id": sid,
                    "source_id": source.ref,
                    "source_hash": digest,
                    "type": category,
                    "length_band": band,
                }
            )
    populations = {"/".join(key): len(value) for key, value in sorted(groups.items())}
    ordered = [
        sorted(
            group,
            key=lambda case: hashlib.sha256(
                ("session-metadata-holdout-v1:" + case["session_id"]).encode(),
            ).digest(),
        )
        for _, group in sorted(groups.items())
    ]
    candidates = [case for round_ in zip_longest(*ordered) for case in round_ if case is not None]
    stats = {
        "sessions": sum(categories.values()),
        "inventory": dict(categories),
        "types": dict(types),
        "heldout_candidates": len(candidates),
        "heldout_populations": populations,
    }
    return stats, candidates[:100]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--holdout", required=True, type=Path)
    parser.add_argument("--exclude-holdout", type=Path, action="append", default=[])
    args = parser.parse_args()
    summary, holdout = inventory(args.db, args.archive, tuple(args.exclude_holdout))
    fd = os.open(args.holdout, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        for record in holdout:
            file.write(json.dumps(record) + "\n")
    print(json.dumps({**summary, "heldout_selected": len(holdout)}, indent=2))


if __name__ == "__main__":
    main()
