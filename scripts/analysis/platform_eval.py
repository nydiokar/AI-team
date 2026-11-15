#!/usr/bin/env python3
"""Platform success/evaluation metrics for AI-Team (Manager era: 2026-07 →).

Read-only. Queries state/mesh.db and reuses the gateway's own cost math
(src.services.pricing.estimate_cost) so every USD is the platform's number,
never a reinvented one. Emits a single JSON blob consumed by the HTML report
builder. No writes, no gateway lock, no paid calls.
"""
from __future__ import annotations

import json
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.services.pricing import TokenTotals, estimate_cost  # noqa: E402

import os  # noqa: E402

DB = Path(os.environ.get("EVAL_DB_PATH") or (ROOT / "state" / "mesh.db"))

# ---- cache double-count correction, mirrored from db._COST_INPUT_EXPR ----
INPUT_EXPR = (
    "CASE WHEN r.input_token_semantics = 'includes_cache'"
    " AND r.usage_source IN ('codex.rollout.token_count.last_token_usage',"
    " 'turn.completed.usage')"
    " THEN MAX(COALESCE(r.input_tokens,0) - COALESCE(r.cache_read_tokens,0), 0)"
    " ELSE COALESCE(r.input_tokens,0) END"
)


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def price_row(inp: int, out: int, cr: int, cc: int, model: str) -> Tuple[float, bool, int]:
    """Return (usd, known, total_tokens) using the gateway pricing table."""
    tt = TokenTotals(input=inp, output=out, cache_read=cr, cache_creation=cc)
    tt.total = inp + out + cr + cc
    est = estimate_cost(model or None, tt)
    usd = float(est.usd_total or 0.0) if est.known else 0.0
    return usd, bool(est.known), tt.total


def parse_ts(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def iso_week(dt: datetime) -> str:
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def pctile(xs: List[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    k = (len(s) - 1) * p
    f = math.floor(k)
    cc = math.ceil(k)
    if f == cc:
        return s[int(k)]
    return s[f] * (cc - k) + s[cc] * (k - f)


def main() -> None:
    c = conn()
    out: Dict[str, Any] = {}

    # ---------- window / cadence ----------
    cases = [dict(r) for r in c.execute(
        "SELECT flow_run_id, status, created_at, updated_at, objective_lock "
        "FROM flow_runs"
    )]
    for cs in cases:
        cs["created"] = parse_ts(cs["created_at"])
        cs["updated"] = parse_ts(cs["updated_at"])

    first = min((cs["created"] for cs in cases if cs["created"]), default=None)
    last = max((cs["updated"] for cs in cases if cs["updated"]), default=None)
    out["window"] = {
        "first_case": first.isoformat() if first else None,
        "last_activity": last.isoformat() if last else None,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "db_mtime": datetime.fromtimestamp(DB.stat().st_mtime, timezone.utc).isoformat(),
    }

    status_counts: Dict[str, int] = defaultdict(int)
    for cs in cases:
        status_counts[cs["status"] or "open"] += 1
    out["case_status"] = dict(status_counts)
    out["total_cases"] = len(cases)

    # ---------- reviews (quality / first-pass yield) ----------
    rev = [dict(r) for r in c.execute(
        "SELECT flow_run_id, event_type, created_at FROM flow_events "
        "WHERE event_type IN ('review.accepted','review.rework_requested','review.waived') "
        "ORDER BY created_at"
    )]
    rev_counts: Dict[str, int] = defaultdict(int)
    rework_cases: set = set()
    reviewed_cases: set = set()
    for r in rev:
        rev_counts[r["event_type"]] += 1
        reviewed_cases.add(r["flow_run_id"])
        if r["event_type"] == "review.rework_requested":
            rework_cases.add(r["flow_run_id"])
    acc = rev_counts["review.accepted"]
    rw = rev_counts["review.rework_requested"]
    wv = rev_counts["review.waived"]
    total_rev = acc + rw + wv
    out["reviews"] = {
        "accepted": acc, "rework_requested": rw, "waived": wv, "total": total_rev,
        "acceptance_rate_pct": round(acc / total_rev * 100, 1) if total_rev else None,
        "rework_rate_pct": round(rw / total_rev * 100, 1) if total_rev else None,
        "reviewed_cases": len(reviewed_cases),
        "cases_needing_rework": len(rework_cases),
        "first_pass_yield_pct": round(
            (len(reviewed_cases) - len(rework_cases)) / len(reviewed_cases) * 100, 1
        ) if reviewed_cases else None,
    }

    # ---------- mesh task reliability + latency ----------
    tasks = [dict(r) for r in c.execute(
        "SELECT status, created_at, claimed_at, completed_at, error_class FROM mesh_tasks"
    )]
    tstatus: Dict[str, int] = defaultdict(int)
    latencies: List[float] = []
    for t in tasks:
        tstatus[t["status"] or "unknown"] += 1
        cl, cp = parse_ts(t["claimed_at"]), parse_ts(t["completed_at"])
        if cl and cp and cp >= cl:
            latencies.append((cp - cl).total_seconds() / 60.0)
    completed = tstatus.get("completed", 0)
    failed = sum(v for k, v in tstatus.items() if k.startswith("failed"))
    tot_terminal = completed + failed
    out["tasks"] = {
        "total": len(tasks),
        "by_status": dict(tstatus),
        "completed": completed, "failed": failed,
        "success_rate_pct": round(completed / tot_terminal * 100, 1) if tot_terminal else None,
        "latency_min_median": round(statistics.median(latencies), 1) if latencies else None,
        "latency_min_p90": round(pctile(latencies, 0.9), 1) if latencies else None,
    }

    # ---------- cycle time (case created -> closed) ----------
    cycle_h: List[float] = []
    for cs in cases:
        if cs["status"] == "closed" and cs["created"] and cs["updated"]:
            dh = (cs["updated"] - cs["created"]).total_seconds() / 3600.0
            if dh >= 0:
                cycle_h.append(dh)
    out["cycle_time_h"] = {
        "median": round(statistics.median(cycle_h), 2) if cycle_h else None,
        "p90": round(pctile(cycle_h, 0.9), 2) if cycle_h else None,
        "n": len(cycle_h),
    }

    # ---------- token/cost by role, per case (THE headline) ----------
    # One pass: every session linked to a case, its role, per-model tokens.
    rows = c.execute(f"""
        SELECT fl.flow_run_id AS fid, fl.role AS role, t.session_id AS sid,
               COALESCE(NULLIF(r.model,''),'') AS model,
               SUM({INPUT_EXPR}) AS inp,
               SUM(COALESCE(r.output_tokens,0)) AS out,
               SUM(COALESCE(r.cache_read_tokens,0)) AS cr,
               SUM(COALESCE(r.cache_creation_tokens,0)) AS cc
        FROM flow_links fl
        JOIN llm_turns t ON t.session_id = fl.entity_id
        JOIN llm_model_requests r ON r.turn_id = t.turn_id
        WHERE fl.entity_type='session' AND fl.role IN ('manager','worker')
          AND r.is_duplicate=0
        GROUP BY fl.flow_run_id, fl.role, t.session_id, model
    """).fetchall()

    # per-case accumulation
    case_tok: Dict[str, Dict[str, Dict[str, float]]] = defaultdict(
        lambda: {"manager": defaultdict(float), "worker": defaultdict(float)}
    )
    agg = {"manager": defaultdict(float), "worker": defaultdict(float)}
    unpriced_tokens = 0
    priced_tokens = 0
    for r in rows:
        usd, known, total = price_row(r["inp"], r["out"], r["cr"], r["cc"], r["model"])
        role = r["role"]
        bucket = case_tok[r["fid"]][role]
        bucket["usd"] += usd
        bucket["input"] += r["inp"]
        bucket["output"] += r["out"]
        bucket["cache_read"] += r["cr"]
        bucket["cache_creation"] += r["cc"]
        bucket["total"] += total
        agg[role]["usd"] += usd
        agg[role]["input"] += r["inp"]
        agg[role]["output"] += r["out"]
        agg[role]["cache_read"] += r["cr"]
        agg[role]["cache_creation"] += r["cc"]
        agg[role]["total"] += total
        if known:
            priced_tokens += total
        else:
            unpriced_tokens += total

    mgr_usd = agg["manager"]["usd"]
    wk_usd = agg["worker"]["usd"]
    tot_usd = mgr_usd + wk_usd
    mgr_tok = agg["manager"]["total"]
    wk_tok = agg["worker"]["total"]
    out["role_aggregate"] = {
        "manager_usd": round(mgr_usd, 2),
        "worker_usd": round(wk_usd, 2),
        "total_usd": round(tot_usd, 2),
        "manager_share_pct": round(mgr_usd / tot_usd * 100, 1) if tot_usd else None,
        "worker_share_pct": round(wk_usd / tot_usd * 100, 1) if tot_usd else None,
        "manager_tokens": int(mgr_tok),
        "worker_tokens": int(wk_tok),
        "manager_token_share_pct": round(mgr_tok / (mgr_tok + wk_tok) * 100, 1) if (mgr_tok + wk_tok) else None,
        "leverage_worker_per_mgr_token": round(wk_tok / mgr_tok, 2) if mgr_tok else None,
        "leverage_worker_per_mgr_usd": round(wk_usd / mgr_usd, 2) if mgr_usd else None,
        "price_coverage_pct": round(priced_tokens / (priced_tokens + unpriced_tokens) * 100, 1)
        if (priced_tokens + unpriced_tokens) else None,
    }

    # per-case manager share distribution (cases with BOTH roles priced > 0)
    shares: List[float] = []
    mgr_usd_per_case: List[float] = []
    wk_usd_per_case: List[float] = []
    tot_usd_per_case: List[float] = []
    hist_bins = [0] * 10  # 0-10,...,90-100 %
    dual_cases = 0
    for fid, d in case_tok.items():
        m = d["manager"]["usd"]
        w = d["worker"]["usd"]
        if m + w <= 0:
            continue
        has_both = d["manager"]["total"] > 0 and d["worker"]["total"] > 0
        tot_usd_per_case.append(m + w)
        if has_both:
            dual_cases += 1
            sh = m / (m + w) * 100
            shares.append(sh)
            mgr_usd_per_case.append(m)
            wk_usd_per_case.append(w)
            idx = min(int(sh // 10), 9)
            hist_bins[idx] += 1

    out["manager_overhead"] = {
        "dual_role_cases": dual_cases,
        "share_mean_pct": round(statistics.mean(shares), 1) if shares else None,
        "share_median_pct": round(statistics.median(shares), 1) if shares else None,
        "share_p10_pct": round(pctile(shares, 0.1), 1) if shares else None,
        "share_p25_pct": round(pctile(shares, 0.25), 1) if shares else None,
        "share_p75_pct": round(pctile(shares, 0.75), 1) if shares else None,
        "share_p90_pct": round(pctile(shares, 0.9), 1) if shares else None,
        "share_min_pct": round(min(shares), 1) if shares else None,
        "share_max_pct": round(max(shares), 1) if shares else None,
        "histogram_bins": hist_bins,
        "mgr_usd_per_case_median": round(statistics.median(mgr_usd_per_case), 2) if mgr_usd_per_case else None,
        "wk_usd_per_case_median": round(statistics.median(wk_usd_per_case), 2) if wk_usd_per_case else None,
        "usd_per_case_median": round(statistics.median(tot_usd_per_case), 2) if tot_usd_per_case else None,
        "usd_per_case_mean": round(statistics.mean(tot_usd_per_case), 2) if tot_usd_per_case else None,
    }

    # cache efficiency (reuse) across all role sessions
    tot_input = agg["manager"]["input"] + agg["worker"]["input"]
    tot_cr = agg["manager"]["cache_read"] + agg["worker"]["cache_read"]
    out["cache"] = {
        "cache_read_tokens": int(tot_cr),
        "fresh_input_tokens": int(tot_input),
        "reuse_ratio_pct": round(tot_cr / (tot_cr + tot_input) * 100, 1) if (tot_cr + tot_input) else None,
    }

    # ---------- weekly time series ----------
    # cases closed per week + rework per week
    wk_closed: Dict[str, int] = defaultdict(int)
    wk_created: Dict[str, int] = defaultdict(int)
    for cs in cases:
        if cs["created"]:
            wk_created[iso_week(cs["created"])] += 1
        if cs["status"] == "closed" and cs["updated"]:
            wk_closed[iso_week(cs["updated"])] += 1
    wk_acc: Dict[str, int] = defaultdict(int)
    wk_rw: Dict[str, int] = defaultdict(int)
    for r in rev:
        dt = parse_ts(r["created_at"])
        if not dt:
            continue
        w = iso_week(dt)
        if r["event_type"] == "review.accepted":
            wk_acc[w] += 1
        elif r["event_type"] == "review.rework_requested":
            wk_rw[w] += 1
    # task success per week
    wk_task_ok: Dict[str, int] = defaultdict(int)
    wk_task_fail: Dict[str, int] = defaultdict(int)
    for t in tasks:
        dt = parse_ts(t["completed_at"]) or parse_ts(t["created_at"])
        if not dt:
            continue
        w = iso_week(dt)
        if t["status"] == "completed":
            wk_task_ok[w] += 1
        elif (t["status"] or "").startswith("failed"):
            wk_task_fail[w] += 1

    all_weeks = sorted(set(wk_created) | set(wk_closed) | set(wk_acc) | set(wk_rw)
                       | set(wk_task_ok) | set(wk_task_fail))
    series = []
    for w in all_weeks:
        a, rwk = wk_acc[w], wk_rw[w]
        ok, fl = wk_task_ok[w], wk_task_fail[w]
        series.append({
            "week": w,
            "created": wk_created[w],
            "closed": wk_closed[w],
            "accepted": a,
            "rework": rwk,
            "rework_rate_pct": round(rwk / (a + rwk) * 100, 1) if (a + rwk) else None,
            "task_ok": ok,
            "task_fail": fl,
            "task_success_pct": round(ok / (ok + fl) * 100, 1) if (ok + fl) else None,
        })
    out["weekly"] = series

    print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
