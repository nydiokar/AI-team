#!/usr/bin/env python3
"""Read-only production timing study for #389. See the watched-job runbook."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median

from dotenv import dotenv_values

GATEWAY_ROLLOUT = "2026-12-28T04:06:00+00:00"
MIN_IDLE_SAMPLES = 30
TARGET_SECONDS = 5.0
STUDY_LENGTH = timedelta(days=7)
PRELIMINARY_AFTER = timedelta(days=2)
STAGES = {
    "register_to_start": ("registered", "started"),
    "exit_to_report": ("exit", "reported"),
    "report_to_admission": ("reported", "admitted"),
    "exit_to_admission": ("exit", "admitted"),
    "admission_to_claim": ("admitted", "claimed"),
    "claim_to_turn_start": ("claimed", "turn_started"),
}
SAMPLE_SQL = """
    SELECT j.id, j.node_id, j.status, j.notify_agent, j.created_at AS registered,
           j.started_epoch AS started, j.finished_at AS reported,
           w.created_at AS admitted, w.claimed_at AS claimed, w.started_at AS turn_started,
           w.status AS wake_status, c.consumed_at, c.action_state,
           j.label LIKE 'A127 study probe %' AS probe,
           EXISTS (
               SELECT 1 FROM mesh_tasks AS previous
               WHERE previous.session_id = j.session_id AND previous.queue_protocol = 1
                 AND previous.created_at <= j.finished_at
                 AND (w.id IS NULL OR previous.id <> w.id)
                 AND COALESCE(
                     previous.completed_at,
                     CASE WHEN previous.status IN ('completed', 'failed', 'withdrawn', 'cancelled')
                          THEN previous.updated_at END,
                     '9999'
                 ) > j.finished_at
           ) AS queued_at_report
    FROM jobs AS j
    LEFT JOIN mesh_tasks AS w ON w.queue_protocol = 1
         AND w.idempotency_scope = 'automation:' || j.session_id || ':watched_job'
         AND w.idempotency_key = 'watched:' || j.id
    LEFT JOIN job_completion_effects AS c ON c.job_id = j.id
    WHERE j.finished_at >= ? AND j.finished_at < ? AND j.command IS NOT NULL
    ORDER BY j.finished_at, j.id
"""


def timestamp(value: str) -> float:
    parsed = datetime.fromisoformat(value)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


def read_samples(
    db: Path, since: datetime, until: datetime, node: str, receipts: Path
) -> list[dict]:
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(SAMPLE_SQL, (since.isoformat(), until.isoformat())).fetchall()
    samples = []
    for row in rows:
        sample = dict(row)
        for key in ("registered", "reported", "admitted", "claimed", "turn_started"):
            if sample[key] is not None:
                sample[key] = timestamp(sample[key])
        sample["exit"] = None
        if sample["node_id"] == node:
            try:
                payload = json.loads((receipts / sample["id"] / "result.json").read_text())
                stamp = payload.get("finished_epoch")
                if isinstance(stamp, (int, float)) and math.isfinite(stamp):
                    sample["exit"] = stamp
            except FileNotFoundError:
                # A legacy, attached, or already pruned receipt has no exit timestamp here.
                pass
        samples.append(sample)
    return samples


def distribution(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "median": round(median(ordered), 3),
        "p90": round(ordered[math.ceil(0.90 * len(ordered)) - 1], 3),
        "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],
        "max": round(ordered[-1], 3),
    }


def summarize(samples: list[dict]) -> dict:
    expected = [s for s in samples if s["notify_agent"] and not s["consumed_at"]]
    idle = [s for s in expected if not s["queued_at_report"]]
    return {
        "jobs": len(samples),
        "lost": sum(s["status"] == "lost" for s in samples),
        "wake_requested": sum(bool(s["notify_agent"]) for s in samples),
        "wake_consumed": sum(bool(s["consumed_at"]) for s in samples),
        "missing_admission": sum(s["admitted"] is None for s in expected),
        "dead_actions": sum(s["action_state"] == "dead" for s in expected),
        "idle_at_report": len(idle),
        "idle_missing_exit": sum(s["exit"] is None for s in idle),
        "idle_missing_wake_with_exit": sum(
            s["exit"] is not None and s["admitted"] is None for s in idle
        ),
        "all": timings(samples),
        "idle": timings(idle),
        "busy": timings([s for s in expected if s["queued_at_report"]]),
    }


def timings(samples: list[dict]) -> dict:
    result = {}
    for key, (start, end) in STAGES.items():
        durations = [s[end] - s[start] for s in samples if None not in (s[end], s[start])]
        result[key] = distribution([value for value in durations if value >= 0])
        result[key]["negative"] = sum(value < 0 for value in durations)
    return result


def verdict(local: dict) -> str:
    exact = local["idle"]["exit_to_admission"]
    if exact["n"] < MIN_IDLE_SAMPLES or local["idle_missing_exit"] or exact["negative"]:
        return "Inconclusive for the production p95 target."
    if local["idle_missing_wake_with_exit"] or exact["p95"] >= TARGET_SECONDS:
        return "Target missed in the observed sample."
    return "Met the production p95 target on the measured Linux worker."


def format_stage(stage: dict) -> str:
    if not stage["n"]:
        return "n=0"
    return f"median {stage['median']:.3f}s · p95 {stage['p95']:.3f}s · n={stage['n']}"


def write_report(path: Path, value: str) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(value)
    temporary.replace(path)


def send_telegram(env_file: Path, message: str) -> int:
    config = dotenv_values(env_file)
    token = config["GATEWAY_TELEGRAM_BOT_TOKEN"]
    chat_id = config["GATEWAY_TELEGRAM_CHAT_ID"]
    data = urllib.parse.urlencode({"chat_id": int(chat_id), "text": message}).encode()
    try:
        with urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15
        ) as response:
            payload = json.load(response)
    except (OSError, ValueError) as exc:
        # Telegram puts the credential in the URL. Keep it out of the systemd journal.
        raise RuntimeError(f"Telegram delivery failed ({type(exc).__name__})") from None
    if not payload.get("ok"):
        raise RuntimeError("Telegram did not acknowledge delivery")
    return int(payload["result"]["message_id"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--rollout", type=Path, required=True, help="Verified local rollout JSON")
    parser.add_argument("--node", required=True)
    parser.add_argument("--env-file", type=Path, help="Enable production Telegram milestone sends")
    args = parser.parse_args()
    args.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    latest = args.directory / "latest.json"
    final = args.directory / "final.json"
    now = datetime.now(UTC)
    deploy = datetime.fromisoformat(GATEWAY_ROLLOUT)
    rollout = json.loads(args.rollout.read_text()) if args.rollout.exists() else None
    start = datetime.fromisoformat(rollout["verified_at"]) if rollout else now
    end = start + STUDY_LENGTH
    # Keep one hour for wakes, including retries, to settle beyond the observation window.
    finished = rollout is not None and now >= end + timedelta(hours=1)
    if final.exists():
        report = json.loads(final.read_text())
    else:
        previous = json.loads(latest.read_text())["samples"] if latest.exists() else []
        samples = {s["id"]: s for s in previous if s["reported"] < min(now, end).timestamp()}
        for sample in read_samples(
            args.db, deploy - timedelta(days=84), min(now, end), args.node, args.receipts
        ):
            prior = samples.get(sample["id"])
            if prior and sample["exit"] is None:
                sample["exit"] = prior["exit"]
            samples[sample["id"]] = sample
        all_samples = list(samples.values())
        historical = summarize([s for s in all_samples if s["reported"] < deploy.timestamp()])
        gateway_only = summarize(
            [s for s in all_samples if deploy.timestamp() <= s["reported"] < start.timestamp()]
        )
        post_rollout = [s for s in all_samples if s["reported"] >= start.timestamp()]
        nodes = sorted({args.node} | {s["node_id"] for s in post_rollout})
        per_node = {
            node: summarize([s for s in post_rollout if s["node_id"] == node]) for node in nodes
        }
        local = summarize(
            [
                s
                for s in post_rollout
                if s["node_id"] == args.node
                and s["registered"] >= start.timestamp()
                and not s.get("probe")
            ]
        )
        report = {
            "collected_at": now.isoformat(),
            "rollout": rollout,
            "ends_at": end.isoformat() if rollout else None,
            "pre_gateway_baseline": historical,
            "after_gateway_before_local_rollout": gateway_only,
            "post_rollout_by_node": per_node,
            "local_registered_after_rollout": local,
            "canaries": summarize([s for s in post_rollout if s.get("probe")]),
            "verdict": verdict(local) if finished else "Study in progress.",
            "samples": all_samples,
        }
        value = json.dumps(report, indent=2) + "\n"
        write_report(latest, value)
        if finished:
            write_report(final, value)
    local = report["local_registered_after_rollout"]
    baseline = report["pre_gateway_baseline"]["all"]["report_to_admission"]
    gateway_only = report["after_gateway_before_local_rollout"]["all"]["report_to_admission"]
    stage = "final" if finished else "preliminary" if rollout else "gateway pilot"
    message = (
        f"AI-Team #389 · {stage}\n"
        f"Report → admission before gateway change: {format_stage(baseline)}\n"
        f"Report → admission after gateway change, before local rollout: "
        f"{format_stage(gateway_only)}\n"
        f"{args.node} idle exit → admission after worker rollout: "
        f"{format_stage(local['idle']['exit_to_admission'])}\n"
        f"Worker exit → report: {format_stage(local['all']['exit_to_report'])}\n"
        f"Idle admission → claim: {format_stage(local['idle']['admission_to_claim'])}\n"
        f"{local['jobs']} local organic jobs, {local['lost']} marked lost.\n"
        "Canary exit → admission: "
        f"{format_stage(report['canaries']['all']['exit_to_admission'])}\n"
        f"{local['idle_missing_exit']} idle wakes without an exit receipt, "
        f"{local['idle_missing_wake_with_exit']} with an exit receipt but no admission.\n"
        f"{report['verdict']}\n"
        f"Evidence: {final if finished else latest}"
    )
    write_report(args.directory / "summary.txt", message + "\n")
    print(message)
    if args.env_file and rollout and now >= start + PRELIMINARY_AFTER:
        marker = args.directory / (
            "telegram-final.json" if finished else "telegram-preliminary.json"
        )
        if not marker.exists():
            message_id = send_telegram(args.env_file, message)
            write_report(
                marker, json.dumps({"message_id": message_id, "sent_at": now.isoformat()}) + "\n"
            )


if __name__ == "__main__":
    main()
