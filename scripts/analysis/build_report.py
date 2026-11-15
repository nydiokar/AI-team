#!/usr/bin/env python3
"""Render the platform evaluation JSON into a self-contained HTML report.

Pure stdlib. Inline SVG charts (no CDN, opens offline). Reads the JSON on
stdin or from --in, writes HTML to --out.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

# ---- palette ----
BG = "#0f1419"
CARD = "#1a2027"
INK = "#e6edf3"
MUTE = "#8b949e"
MGR = "#f0883e"   # manager = orange
WK = "#58a6ff"    # worker = blue
GOOD = "#3fb950"
WARN = "#d29922"
BAD = "#f85149"
GRID = "#2d333b"
ACC = "#a371f7"


def esc(s: Any) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def donut(a: float, b: float, la: str, lb: str, ca: str, cb: str) -> str:
    """Two-slice donut, a+b scaled to 360."""
    tot = a + b or 1
    import math
    r, cx, cy, w = 70, 110, 110, 26
    ang0 = -90
    seg = []
    for val, col in ((a, ca), (b, cb)):
        sweep = val / tot * 360
        ang1 = ang0 + sweep
        large = 1 if sweep > 180 else 0
        x0 = cx + r * math.cos(math.radians(ang0))
        y0 = cy + r * math.sin(math.radians(ang0))
        x1 = cx + r * math.cos(math.radians(ang1))
        y1 = cy + r * math.sin(math.radians(ang1))
        seg.append(
            f'<path d="M {x0:.1f} {y0:.1f} A {r} {r} 0 {large} 1 {x1:.1f} {y1:.1f}" '
            f'stroke="{col}" stroke-width="{w}" fill="none"/>'
        )
        ang0 = ang1
    pa = a / tot * 100
    pb = b / tot * 100
    return f'''<svg viewBox="0 0 220 240" width="220" height="240">
{''.join(seg)}
<text x="110" y="104" text-anchor="middle" fill="{INK}" font-size="15" font-weight="700">{la}</text>
<text x="110" y="124" text-anchor="middle" fill="{ca}" font-size="22" font-weight="800">{pa:.0f}%</text>
<text x="110" y="222" text-anchor="middle" fill="{MUTE}" font-size="12">{lb}: <tspan fill="{cb}" font-weight="700">{pb:.0f}%</tspan></text>
</svg>'''


def grouped_bars(weeks: List[Dict], keys: List[tuple], title: str, h: int = 180) -> str:
    """keys = [(field, color, label), ...] grouped bar chart over weeks."""
    if not weeks:
        return ""
    W, pad_l, pad_b, pad_t = 760, 44, 46, 20
    plot_w = W - pad_l - 16
    plot_h = h - pad_b - pad_t
    maxv = max((max((wk.get(k[0]) or 0) for k in keys) for wk in weeks), default=1) or 1
    n = len(weeks)
    group_w = plot_w / n
    bar_w = group_w / (len(keys) + 0.6)
    bars = []
    grids = []
    for gi in range(5):
        gy = pad_t + plot_h - plot_h * gi / 4
        val = maxv * gi / 4
        grids.append(f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{W-16}" y2="{gy:.1f}" stroke="{GRID}" stroke-width="1"/>')
        grids.append(f'<text x="{pad_l-6}" y="{gy+4:.1f}" text-anchor="end" fill="{MUTE}" font-size="10">{val:.0f}</text>')
    for i, wk in enumerate(weeks):
        gx = pad_l + i * group_w
        for ki, (field, col, _lab) in enumerate(keys):
            v = wk.get(field) or 0
            bh = v / maxv * plot_h
            bx = gx + ki * bar_w + group_w * 0.1
            by = pad_t + plot_h - bh
            bars.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w*0.9:.1f}" height="{bh:.1f}" fill="{col}" rx="1.5"><title>{esc(wk["week"])} {field}={v}</title></rect>')
        lbl = wk["week"].replace("2026-", "")
        bars.append(f'<text x="{gx+group_w/2:.1f}" y="{h-pad_b+16}" text-anchor="middle" fill="{MUTE}" font-size="9" transform="rotate(0)">{lbl}</text>')
    leg = ' &nbsp; '.join(f'<span style="color:{c}">■</span> {l}' for _f, c, l in keys)
    return f'''<div class="chart"><div class="ctitle">{title}</div>
<svg viewBox="0 0 {W} {h}" width="100%" height="{h}">{''.join(grids)}{''.join(bars)}</svg>
<div class="legend">{leg}</div></div>'''


def line_chart(weeks: List[Dict], field: str, color: str, title: str,
               band: Optional[tuple] = None, h: int = 180, pct: bool = True) -> str:
    pts = [(i, wk) for i, wk in enumerate(weeks) if wk.get(field) is not None]
    if not pts:
        return ""
    W, pad_l, pad_b, pad_t = 760, 44, 40, 20
    plot_w = W - pad_l - 16
    plot_h = h - pad_b - pad_t
    vals = [wk.get(field) for _i, wk in pts]
    vmax = max(vals + [1]) if pct else max(vals + [1])
    vmax = max(vmax * 1.1, 1)
    vmin = 0
    n = len(weeks)
    def X(i): return pad_l + (i / max(n - 1, 1)) * plot_w
    def Y(v): return pad_t + plot_h - (v - vmin) / (vmax - vmin) * plot_h
    grids = []
    for gi in range(5):
        gy = pad_t + plot_h - plot_h * gi / 4
        val = vmax * gi / 4
        grids.append(f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{W-16}" y2="{gy:.1f}" stroke="{GRID}" stroke-width="1"/>')
        grids.append(f'<text x="{pad_l-6}" y="{gy+4:.1f}" text-anchor="end" fill="{MUTE}" font-size="10">{val:.0f}</text>')
    bandel = ""
    if band:
        y0, y1 = Y(band[1]), Y(band[0])
        bandel = f'<rect x="{pad_l}" y="{y0:.1f}" width="{plot_w:.1f}" height="{(y1-y0):.1f}" fill="{GOOD}" opacity="0.08"/>'
    path = "M " + " L ".join(f"{X(i):.1f} {Y(wk[field]):.1f}" for i, wk in pts)
    dots = "".join(
        f'<circle cx="{X(i):.1f}" cy="{Y(wk[field]):.1f}" r="3.5" fill="{color}"><title>{esc(wk["week"])}: {wk[field]}</title></circle>'
        for i, wk in pts)
    xlabels = "".join(
        f'<text x="{X(i):.1f}" y="{h-pad_b+16}" text-anchor="middle" fill="{MUTE}" font-size="9">{wk["week"].replace("2026-","")}</text>'
        for i, wk in enumerate(weeks) if i % 1 == 0)
    return f'''<div class="chart"><div class="ctitle">{title}</div>
<svg viewBox="0 0 {W} {h}" width="100%" height="{h}">{''.join(grids)}{bandel}
<path d="{path}" stroke="{color}" stroke-width="2.5" fill="none"/>{dots}{xlabels}</svg></div>'''


def histogram(bins: List[int], title: str) -> str:
    W, H, pad_l, pad_b, pad_t = 760, 200, 44, 44, 16
    plot_w = W - pad_l - 16
    plot_h = H - pad_b - pad_t
    maxv = max(bins + [1])
    bw = plot_w / len(bins)
    bars = []
    for i, v in enumerate(bins):
        bh = v / maxv * plot_h
        bx = pad_l + i * bw
        by = pad_t + plot_h - bh
        # color gradient from worker-heavy (blue) to manager-heavy (orange)
        frac = i / (len(bins) - 1)
        col = WK if frac < 0.45 else (ACC if frac < 0.55 else MGR)
        bars.append(f'<rect x="{bx+2:.1f}" y="{by:.1f}" width="{bw-4:.1f}" height="{bh:.1f}" fill="{col}" rx="2"><title>{i*10}-{i*10+10}% manager: {v} cases</title></rect>')
        if v:
            bars.append(f'<text x="{bx+bw/2:.1f}" y="{by-4:.1f}" text-anchor="middle" fill="{INK}" font-size="10">{v}</text>')
        bars.append(f'<text x="{bx+bw/2:.1f}" y="{H-pad_b+16}" text-anchor="middle" fill="{MUTE}" font-size="9">{i*10}</text>')
    mid = pad_l + plot_w * 0.5
    return f'''<div class="chart"><div class="ctitle">{title}</div>
<svg viewBox="0 0 {W} {H}" width="100%" height="{H}">
<line x1="{mid}" y1="{pad_t}" x2="{mid}" y2="{pad_t+plot_h}" stroke="{MUTE}" stroke-width="1" stroke-dasharray="4 3"/>
<text x="{mid}" y="{H-8}" text-anchor="middle" fill="{MUTE}" font-size="10">50/50 split →  % of case cost spent on the Manager</text>
{''.join(bars)}</svg></div>'''


def kpi(label: str, value: str, sub: str = "", color: str = INK) -> str:
    return f'''<div class="kpi"><div class="kv" style="color:{color}">{value}</div>
<div class="kl">{label}</div><div class="ks">{sub}</div></div>'''


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", dest="out", required=True)
    args = ap.parse_args()
    d: Dict[str, Any] = json.load(open(args.inp))

    win = d["window"]
    ra = d["role_aggregate"]
    mo = d["manager_overhead"]
    rv = d["reviews"]
    tk = d["tasks"]
    ct = d["cycle_time_h"]
    ca = d["cache"]
    # review loop era: weeks that actually have reviews
    rweeks = [w for w in d["weekly"] if (w.get("accepted") or 0) + (w.get("rework") or 0) > 0]
    # throughput: weeks with case activity
    cweeks = [w for w in d["weekly"] if (w.get("created") or 0) + (w.get("closed") or 0) > 0]
    # reliability: weeks with terminal tasks
    tweeks = [w for w in d["weekly"] if (w.get("task_ok") or 0) + (w.get("task_fail") or 0) >= 10]

    first = win["first_case"][:10]
    last = win["last_activity"][:10]
    gen = win["generated_at"][:10]

    kpis = "".join([
        kpi("Cases closed", f'{d["case_status"].get("closed",0)}', f'{d["total_cases"]} opened', GOOD),
        kpi("Tasks executed", f'{tk["total"]:,}', f'{tk["success_rate_pct"]}% success', WK),
        kpi("First-pass yield", f'{rv["first_pass_yield_pct"]}%', f'{rv["cases_needing_rework"]}/{rv["reviewed_cases"]} needed rework', WARN if rv["first_pass_yield_pct"] < 75 else GOOD),
        kpi("Review acceptance", f'{rv["acceptance_rate_pct"]}%', f'{rv["accepted"]} of {rv["total"]} verdicts', GOOD),
        kpi("Known spend", f'${ra["total_usd"]:,.0f}', f'{ra["price_coverage_pct"]}% priced', INK),
        kpi("Median cost / case", f'${mo["usd_per_case_median"]}', f'mean ${mo["usd_per_case_mean"]}', ACC),
    ])

    mgr_share = ra["manager_share_pct"]
    verdict_color = WARN if mgr_share >= 45 else GOOD
    usd_dir = "more" if mgr_share > 50 else ("about the same" if abs(mgr_share - 50) < 1.5 else "fewer")
    half_phrase = ("roughly half the bill" if abs(mgr_share - 50) < 6
                   else (f"the larger share ({mgr_share}%)" if mgr_share > 50 else f"just under half ({mgr_share}%)"))
    donut_usd = donut(ra["manager_usd"], ra["worker_usd"], "Manager", "Workers", MGR, WK)
    donut_tok = donut(ra["manager_tokens"], ra["worker_tokens"], "Manager", "Workers", MGR, WK)

    quality = grouped_bars(rweeks, [("accepted", GOOD, "accepted"), ("rework", BAD, "rework")],
                           "Review verdicts per week (volume)")
    rework_line = line_chart(rweeks, "rework_rate_pct", BAD, "Rework rate per week (%) — lower is better", band=(0, 10))
    throughput = grouped_bars(cweeks, [("created", ACC, "opened"), ("closed", GOOD, "closed")],
                              "Cases opened vs closed per week")
    reliab = line_chart(tweeks, "task_success_pct", WK, "Task execution success rate per week (%)", band=(95, 100))
    hist = histogram(mo["histogram_bins"], "Distribution of Manager cost share across cases (n=%d cases with both roles)" % mo["dual_role_cases"])

    html = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI-Team Platform Evaluation — {gen}</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;background:{BG};color:{INK};font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;-webkit-font-smoothing:antialiased}}
.wrap{{max-width:960px;margin:0 auto;padding:40px 24px 80px}}
h1{{font-size:30px;margin:0 0 4px;letter-spacing:-.5px}}
h2{{font-size:19px;margin:46px 0 14px;padding-top:18px;border-top:1px solid {GRID};letter-spacing:-.2px}}
.sub{{color:{MUTE};font-size:13px;margin-bottom:8px}}
.lead{{color:{INK};background:{CARD};border:1px solid {GRID};border-left:3px solid {MGR};border-radius:8px;padding:16px 18px;margin:20px 0}}
.lead b{{color:{MGR}}}
.grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}}
.kpi{{background:{CARD};border:1px solid {GRID};border-radius:10px;padding:16px}}
.kv{{font-size:26px;font-weight:800;letter-spacing:-.5px}}
.kl{{font-size:13px;margin-top:2px}}
.ks{{font-size:11px;color:{MUTE};margin-top:3px}}
.chart{{background:{CARD};border:1px solid {GRID};border-radius:10px;padding:16px 16px 10px;margin:14px 0}}
.ctitle{{font-size:13px;color:{MUTE};margin-bottom:8px;font-weight:600}}
.legend{{font-size:12px;color:{MUTE};text-align:center;margin-top:4px}}
.row{{display:flex;gap:14px;flex-wrap:wrap}}
.donutcard{{background:{CARD};border:1px solid {GRID};border-radius:10px;padding:14px 10px;flex:1;min-width:220px;text-align:center}}
.donutcard .dt{{font-size:13px;color:{MUTE};margin-bottom:4px;font-weight:600}}
table{{width:100%;border-collapse:collapse;font-size:13.5px;margin:8px 0}}
th,td{{text-align:left;padding:8px 10px;border-bottom:1px solid {GRID}}}
th{{color:{MUTE};font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.4px}}
td.n{{text-align:right;font-variant-numeric:tabular-nums;font-weight:600}}
.note{{font-size:12.5px;color:{MUTE};background:{CARD};border:1px solid {GRID};border-radius:8px;padding:14px 16px;margin-top:10px}}
.note b{{color:{INK}}}
.pill{{display:inline-block;padding:2px 9px;border-radius:20px;font-size:11px;font-weight:700}}
.foot{{color:{MUTE};font-size:12px;margin-top:40px;border-top:1px solid {GRID};padding-top:16px}}
</style></head><body><div class="wrap">

<h1>AI-Team Platform Evaluation</h1>
<div class="sub">Manager era · {first} → {last} · generated {gen} · source <code>state/mesh.db</code></div>

<div class="lead">
<b>Does the Manager earn its keep?</b> Over this window the orchestration platform closed
<b>{d["case_status"].get("closed",0)} cases</b> and executed <b>{tk["total"]:,} worker tasks</b> at a
<b>{tk["success_rate_pct"]}%</b> task-success rate, catching <b>{rv["rework_requested"]} defects</b> at the review
gate before close. The Manager itself consumed <b>{mgr_share}% of the ${ra["total_usd"]:,.0f}</b> known spend —
so orchestration is <b>not cheap overhead; it is {half_phrase}</b>. Whether that is "worth it" is a
value judgement the data frames but cannot settle alone (there is no manager-free control arm) — see the
Manager section and caveats below.
</div>

<h2>1 · Executive scorecard</h2>
<div class="grid">{kpis}</div>

<h2>2 · The Manager question — where does the money go?</h2>
<p class="sub">Attributable spend split by role across {mo["dual_role_cases"]} cases that ran both a Manager and at
least one Worker. USD uses the gateway's own pricing table (<code>src/services/pricing.py</code>), with the
cache double-count correction applied exactly as the cost explorer does.</p>
<div class="row">
<div class="donutcard"><div class="dt">Spend (USD)</div>{donut_usd}</div>
<div class="donutcard"><div class="dt">Raw tokens</div>{donut_tok}</div>
<div class="donutcard" style="text-align:left;padding:18px">
<div class="dt">What the split means</div>
<table>
<tr><td>Manager spend</td><td class="n" style="color:{MGR}">${ra["manager_usd"]:,.0f}</td></tr>
<tr><td>Worker spend</td><td class="n" style="color:{WK}">${ra["worker_usd"]:,.0f}</td></tr>
<tr><td>Manager token share</td><td class="n">{ra["manager_token_share_pct"]}%</td></tr>
<tr><td>Worker tokens / Manager token</td><td class="n">{ra["leverage_worker_per_mgr_token"]}×</td></tr>
<tr><td>Worker $ / Manager $</td><td class="n">{ra["leverage_worker_per_mgr_usd"]}×</td></tr>
</table>
</div></div>
<div class="note">
<b>Read this carefully.</b> The Manager burns <b>fewer tokens</b> ({ra["manager_token_share_pct"]}% of the total)
but <b>{usd_dir} dollars</b> ({mgr_share}%). That gap is the whole story: the Manager runs on
premium reasoning models while Workers do bulk edits on cheaper ones, so each Manager token costs
{"far " if mgr_share > ra["manager_token_share_pct"] else ""}more per unit.
The <b>leverage ratio</b> — {ra["leverage_worker_per_mgr_token"]}× worker tokens per manager token — says every unit
of orchestration "thinking" unlocks ~1.4× its volume in actual work. A healthy delegation engine wants this
number <i>high</i>; ~1.4× is modest, meaning the Manager is a heavy, deliberative coordinator, not a thin router.
</div>

<h3 style="font-size:15px;margin:22px 0 6px">Per-case distribution (not just the average)</h3>
<p class="sub">Averages hide the shape. Here is how the Manager's cost share is distributed case by case — token
spend is heavy-tailed, so the median and spread matter more than the mean.</p>
{hist}
<table>
<tr><th>Manager cost share per case</th><th>p10</th><th>p25</th><th>median</th><th>mean</th><th>p75</th><th>p90</th><th>max</th></tr>
<tr><td>% of case $ on Manager</td>
<td class="n">{mo["share_p10_pct"]}</td><td class="n">{mo["share_p25_pct"]}</td>
<td class="n" style="color:{MGR}">{mo["share_median_pct"]}</td><td class="n">{mo["share_mean_pct"]}</td>
<td class="n">{mo["share_p75_pct"]}</td><td class="n">{mo["share_p90_pct"]}</td><td class="n">{mo["share_max_pct"]}</td></tr>
</table>
<div class="note">Median case spends <b>{mo["share_median_pct"]}%</b> on the Manager (so the typical case is a near
even manager/worker split), but the range is wide: the leanest 10% of cases spend ≤{mo["share_p10_pct"]}% on
orchestration, while the heaviest 10% spend ≥{mo["share_p90_pct"]}% — these are cases where the Manager did a lot
of planning/review for comparatively little worker execution (small or heavily-reworked tasks). Median
all-in cost per case: <b>${mo["usd_per_case_median"]}</b> (Manager ${mo["mgr_usd_per_case_median"]} + Worker ${mo["wk_usd_per_case_median"]}).</div>

<h2>3 · Quality — is the review gate working, and improving?</h2>
<p class="sub">First-pass yield = reviewed cases that never needed rework. Rework rate = share of verdicts sent back.
The shaded band marks the ≤10% rework target.</p>
{quality}
{rework_line}
<div class="note"><b>First-pass yield {rv["first_pass_yield_pct"]}%</b> · acceptance {rv["acceptance_rate_pct"]}% ·
{rv["rework_requested"]} rework + {rv["waived"]} waived across {rv["reviewed_cases"]} reviewed cases.
The rework rate hovers around the 8–16% band with no strong downward trend yet — the gate is <i>catching</i>
defects consistently (good), but the upstream dispatch quality is not yet visibly <i>learning</i> to avoid them.</div>

<h2>4 · Throughput & cycle time</h2>
{throughput}
<div class="grid">
{kpi("Median cycle time", f'{ct["median"]} h', f'created → closed, n={ct["n"]}', WK)}
{kpi("p90 cycle time", f'{ct["p90"]} h', "long-tail cases span days", WARN)}
{kpi("Median task latency", f'{tk["latency_min_median"]} min', f'p90 {tk["latency_min_p90"]} min', WK)}
</div>
<div class="note">Half of all cases close within <b>{ct["median"]} hours</b> of opening, but the p90 stretches to
<b>{ct["p90"]:.0f} hours</b> — a few long-lived cases dominate the tail (multi-task features, blocked waits).
Individual worker tasks turn around in a median of {tk["latency_min_median"]} minutes.</div>

<h2>5 · Reliability — execution success over time</h2>
{reliab}
<div class="note">Task execution success holds in the <b>{tk["success_rate_pct"]}%</b> range across the window
({tk["completed"]:,} completed / {tk["failed"]} failed). The early dip in June/July reflects pre-Manager mesh
bootstrap churn; once the Manager-driven loop stabilised (August+) success sits consistently inside the 95–100% band.</div>

<h2>6 · Efficiency — prompt-cache reuse</h2>
<div class="grid">
{kpi("Cache reuse", f'{ca["reuse_ratio_pct"]}%', "of input served from cache", GOOD)}
{kpi("Cache-read tokens", f'{ca["cache_read_tokens"]/1e9:.1f} B', "re-read context", WK)}
{kpi("Fresh input tokens", f'{ca["fresh_input_tokens"]/1e6:.1f} M', "newly billed at full rate", MUTE)}
</div>
<div class="note">Prompt caching is doing enormous work: <b>{ca["reuse_ratio_pct"]}%</b> of input context is served from
cache at ~0.1× the base rate rather than re-billed in full. Without it the input bill would be roughly an order of
magnitude larger — this is the single biggest reason the platform is affordable at this scale.</div>

<h2>7 · Methodology & honest caveats</h2>
<div class="note">
<b>Source.</b> All numbers come from <code>state/mesh.db</code> (SQLite), read-only. Cost uses the gateway's own
<code>estimate_cost()</code> pricing table and the exact <code>_COST_INPUT_EXPR</code> cache-correction — these are
the platform's numbers, not reinvented ones.<br><br>
<b>Attribution.</b> Role split covers the {mo["dual_role_cases"]} cases with both a Manager and Worker session linked
via <code>flow_links</code>. Price coverage is <b>{ra["price_coverage_pct"]}%</b> of tokens (models absent from the
price table contribute tokens but $0, so dollar figures are an honest <i>floor</i>).<br><br>
<b>What this canNOT prove.</b> There is <b>no manager-free control arm</b> in the data, so we cannot A/B the
counterfactual "same work, no Manager". The {mgr_share}% orchestration spend buys: a review gate that caught
{rv["rework_requested"]} reworks, unattended multi-task throughput ({tk["total"]:,} tasks), and audit/traceability —
but "is that worth half the bill" remains a judgement call the data informs rather than decides.<br><br>
<b>Window edges.</b> Cancelled cases ({d["case_status"].get("cancelled",0)}) are almost entirely the 2026-07-06→12
bootstrap/testing churn, not production failures. Review events begin mid-July when the emitter went live, so
quality charts start there even though cases predate them.
</div>

<div class="foot">Generated {win["generated_at"]} · DB last modified {win["db_mtime"]} ·
Reproduce: <code>.venv/bin/python scripts/analysis/platform_eval.py | build_report.py</code></div>

</div></body></html>'''

    open(args.out, "w").write(html)
    print(f"wrote {args.out} ({len(html):,} bytes)")


if __name__ == "__main__":
    main()
