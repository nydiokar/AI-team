import titleFixtures from "./caseTitles.golden.json";
import { describe, it, expect } from "vitest";
import {
  caseTitle,
  toCaseSummary,
  toWorkList,
  toCaseDetail,
  toLedger,
  toCaseTimeline,
  toCaseGraph,
  normalizeSessionRole,
  toSessionAffiliationIndex,
  toCaseRoster,
} from "./workAdapter";
import type {
  RawCaseSummary,
  RawCaseDetailResponse,
  RawWorkListResponse,
  RawCaseTimelineResponse,
  RawCaseGraphResponse,
  RawSessionAffiliationsResponse,
} from "./rawApi";

const baseCase: RawCaseSummary = {
  flow_run_id: "flow_a1b2c3d4",
  task_id: "task_1",
  objective_lock: null,
  current_stage: "impl",
  status: "active",
  created_at: "2026-07-08T10:00:00Z",
  updated_at: "2026-07-08T11:00:00Z",
  parent_flow_run_id: null,
  dispatched_by: null,
  dispatch_file: null,
  bucket: "active",
};

describe("caseTitle — honest display from the case's OWN objective", () => {
  it("prefers <real_objective> prose", () => {
    const t = caseTitle(
      "<objective_lock><real_objective>Ship the Work tab</real_objective><literal_request>x</literal_request></objective_lock>",
      "flow_x",
    );
    expect(t).toBe("Ship the Work tab");
  });

  it("falls back through the tag priority (interpreted_task, task_name)", () => {
    expect(caseTitle("<interpreted_task>Do the thing</interpreted_task>", "f")).toBe(
      "Do the thing",
    );
    expect(caseTitle("<task_name>A28-mobile</task_name>", "f")).toBe("A28-mobile");
  });

  it("uses the first meaningful line when there is no known tag", () => {
    expect(caseTitle("Just a plain objective\nsecond line", "f")).toBe(
      "Just a plain objective",
    );
  });

  it("never fabricates a name: empty/null objective → an id-based label", () => {
    const t = caseTitle(null, "flow_a1b2c3d4");
    expect(t.startsWith("case ")).toBe(true);
    expect(t).not.toContain("<");
    expect(caseTitle("   ", "flow_a1b2c3d4")).toBe(t);
  });

  it("caps very long titles so a blob never fills the row", () => {
    const long = "x".repeat(400);
    const t = caseTitle(`<real_objective>${long}</real_objective>`, "f");
    expect(t.length).toBeLessThanOrEqual(120);
    expect(t.endsWith("…")).toBe(true);
  });
});

describe("toCaseSummary / toWorkList", () => {
  it("maps snake_case rows to the domain summary", () => {
    const s = toCaseSummary(baseCase);
    expect(s.flowRunId).toBe("flow_a1b2c3d4");
    expect(s.currentStage).toBe("impl");
    expect(s.bucket).toBe("active");
    expect(s.parentFlowRunId).toBeNull();
  });

  it("normalizes an unexpected bucket value to unknown", () => {
    const s = toCaseSummary({ ...baseCase, bucket: "bogus" as never });
    expect(s.bucket).toBe("unknown");
  });

  it("always fills all six bucket counts (missing → 0)", () => {
    const raw: RawWorkListResponse = {
      cases: [baseCase],
      bucket_counts: { active: 1 } as never,
      total: 1,
    };
    const list = toWorkList(raw);
    expect(list.bucketCounts).toEqual({
      needs_decision: 0,
      blocked: 0,
      review: 0,
      active: 1,
      closed: 0,
      unknown: 0,
    });
    expect(list.cases).toHaveLength(1);
    expect(list.total).toBe(1);
  });

  it("tolerates a totally empty payload (flag OFF → no data)", () => {
    const list = toWorkList({} as never);
    expect(list.cases).toEqual([]);
    expect(list.total).toBe(0);
    expect(list.bucketCounts.unknown).toBe(0);
  });
});

describe("toCaseDetail — coverage + ledger honesty", () => {
  const raw: RawCaseDetailResponse = {
    case: baseCase,
    record: {},
    ledger: {
      tasks: [
        {
          entity_type: "task",
          entity_id: "task_1",
          role: "root_task",
          created_by: "system",
          created_at: "t",
          metadata_json: null,
        },
      ],
      sessions: [],
      approvals: [],
      artifacts: [],
      jobs: [],
      flows: [],
      other: [],
    },
    parent: null,
    children: [{ ...baseCase, flow_run_id: "flow_child", parent_flow_run_id: "flow_a1b2c3d4" }],
    counts: { links: 1, events: 2, children: 1 },
    coverage: { has_links: true, has_events: true, has_parent: false, is_root: true },
  };

  it("groups the ledger and surfaces empty sections explicitly", () => {
    const d = toCaseDetail(raw);
    expect(d.ledger.tasks).toHaveLength(1);
    expect(d.ledger.sessions).toEqual([]);
    expect(d.ledger.approvals).toEqual([]);
  });

  it("passes authoritative coverage/lineage through without inference", () => {
    const d = toCaseDetail(raw);
    expect(d.coverage.isRoot).toBe(true);
    expect(d.coverage.hasParent).toBe(false);
    expect(d.parent).toBeNull();
    expect(d.children).toHaveLength(1);
    expect(d.children[0].flowRunId).toBe("flow_child");
  });

  it.each([
    ["closed", "objective_satisfied", "objective_satisfied"],
    ["cancelled", "cancelled", "cancelled"],
    ["closed", null, null],
    ["closed", "unknown_disposition", null],
  ])("reads the stored outcome for %s with disposition %s", (status, disposition, expected) => {
    const detail = toCaseDetail({ ...raw, case: { ...baseCase, status }, record: { disposition } });
    expect(detail.disposition).toBe(expected);
  });

  it("toLedger tolerates missing sections", () => {
    const l = toLedger(undefined);
    expect(l.tasks).toEqual([]);
    expect(l.other).toEqual([]);
  });
});

describe("toCaseTimeline", () => {
  it("maps events + evidence and falls back to a computed count", () => {
    const raw: RawCaseTimelineResponse = {
      flow_run_id: "flow_a1b2c3d4",
      events: [
        {
          id: 7,
          event_type: "flow.created",
          actor: "system",
          from_state: null,
          to_state: "objective_lock",
          entity_type: "task",
          entity_id: "task_1",
          payload_json: null,
          created_at: "t",
        },
      ],
      evidence: [],
      event_count: undefined as never,
    };
    const tl = toCaseTimeline(raw);
    expect(tl.events).toHaveLength(1);
    expect(tl.events[0].id).toBe("7");
    expect(tl.events[0].eventType).toBe("flow.created");
    expect(tl.eventCount).toBe(1);
  });
});

describe("toCaseGraph", () => {
  it("maps nodes (with derived titles) and edges", () => {
    const raw: RawCaseGraphResponse = {
      flow_run_id: "flow_a1b2c3d4",
      nodes: [
        {
          flow_run_id: "flow_a1b2c3d4",
          rel: "self",
          current_stage: "impl",
          status: "active",
          bucket: "active",
          objective_lock: "<real_objective>Root case</real_objective>",
        },
        {
          flow_run_id: "flow_child",
          rel: "child",
          current_stage: null,
          status: null,
          bucket: "unknown",
          objective_lock: null,
        },
      ],
      edges: [{ from: "flow_a1b2c3d4", to: "flow_child", role: "child_flow" }],
    };
    const g = toCaseGraph(raw);
    expect(g.nodes[0].title).toBe("Root case");
    expect(g.nodes[0].rel).toBe("self");
    expect(g.nodes[1].title.startsWith("case ")).toBe(true);
    expect(g.edges[0]).toEqual({ from: "flow_a1b2c3d4", to: "flow_child", role: "child_flow" });
  });
});

describe("normalizeSessionRole — authoritative role, never invented", () => {
  it("keeps the named session roles (case-insensitive)", () => {
    expect(normalizeSessionRole("manager")).toBe("manager");
    expect(normalizeSessionRole("WORKER")).toBe("worker");
    expect(normalizeSessionRole("reviewer")).toBe("reviewer");
    expect(normalizeSessionRole("evidence")).toBe("evidence");
  });

  it("falls back to the generic 'session' for empty/unknown roles", () => {
    expect(normalizeSessionRole(null)).toBe("session");
    expect(normalizeSessionRole("")).toBe("session");
    expect(normalizeSessionRole("root_task")).toBe("session");
  });
});

describe("toSessionAffiliationIndex — whole-substrate, never fabricated", () => {
  it("keys by session id with normalized role and derived case title", () => {
    const raw: RawSessionAffiliationsResponse = {
      affiliations: [
        { session_id: "s1", flow_run_id: "flow_1", role: "worker",
          objective_lock: "<real_objective>Ship it</real_objective>", case_status: "active" },
        { session_id: "s2", flow_run_id: "flow_2", role: "custodian",
          objective_lock: null, case_status: null },
      ],
      total: 2,
    };
    const idx = toSessionAffiliationIndex(raw);
    expect(idx.size).toBe(2);
    // Title derived by the SAME caseTitle logic as the Work list/detail;
    // authoritative case status carried verbatim for the label.
    expect(idx.get("s1")).toEqual({
      sessionId: "s1", flowRunId: "flow_1", role: "worker", caseTitle: "Ship it",
      caseStatus: "active",
    });
    // Absent case status is carried as null (never inferred).
    expect(idx.get("s2")!.caseStatus).toBeNull();
    // Unknown role normalized; missing objective falls back to a short case id.
    expect(idx.get("s2")!.role).toBe("session");
    expect(idx.get("s2")!.caseTitle.startsWith("case ")).toBe(true);
  });

  it("drops rows without a flow_run_id and never invents entries", () => {
    const raw: RawSessionAffiliationsResponse = {
      affiliations: [
        { session_id: "s1", flow_run_id: null, role: "worker",
          objective_lock: "x", case_status: null },
        { session_id: "", flow_run_id: "flow_1", role: "worker",
          objective_lock: "x", case_status: null },
      ],
      total: 2,
    };
    expect(toSessionAffiliationIndex(raw).size).toBe(0);
  });

  it("keeps the first of duplicate session ids (server dedup is authoritative)", () => {
    const raw: RawSessionAffiliationsResponse = {
      affiliations: [
        { session_id: "s1", flow_run_id: "flow_first", role: "worker",
          objective_lock: "First", case_status: "active" },
        { session_id: "s1", flow_run_id: "flow_second", role: "reviewer",
          objective_lock: "Second", case_status: "closed" },
      ],
      total: 2,
    };
    expect(toSessionAffiliationIndex(raw).get("s1")!.flowRunId).toBe("flow_first");
  });

  it("empty index for an empty/absent substrate", () => {
    expect(toSessionAffiliationIndex({ affiliations: [], total: 0 }).size).toBe(0);
  });
});

describe("toCaseRoster", () => {
  it("maps sessions, jobs, snake→camel tokens, and counts", () => {
    const raw = {
      flow_run_id: "flow_x",
      sessions: [
        {
          session_id: "mgr1", role: "manager", present: true, backend: "claude",
          status: "busy", model: "sonnet", node: "__local__",
          last_activity: "2026-07-22T10:00:00Z", last_report: "reviewing T1",
          turn_count: 4,
          tokens: { input: 100, output: 20, cache_read: 5, cache_creation: 0, total: 120 },
        },
      ],
      jobs: [
        {
          job_id: "job_a", label: "IGNITION_1", command_summary: "claude -p --model opus",
          session_id: "mgr1", node: "gateway-host", status: "running",
          started_at: "t1", started_epoch: 1000, finished_at: null,
          exit_code: null, tail: null, orphaned: false, is_agent_spawn: true,
        },
      ],
      counts: { sessions: 1, jobs: 1, running_jobs: 1 },
      token_totals: { input: 100, output: 20, cache_read: 5, cache_creation: 0, total: 120 },
    };
    const roster = toCaseRoster(raw);
    expect(roster.flowRunId).toBe("flow_x");
    expect(roster.sessions[0].role).toBe("manager");
    expect(roster.sessions[0].tokens.cacheRead).toBe(5);
    expect(roster.sessions[0].turnCount).toBe(4);
    expect(roster.jobs[0].isAgentSpawn).toBe(true);
    expect(roster.jobs[0].startedEpoch).toBe(1000);
    expect(roster.counts.runningJobs).toBe(1);
    expect(roster.tokenTotals.total).toBe(120);
  });

  it("defaults missing fields honestly (unknown role → session, tokens → 0)", () => {
    const roster = toCaseRoster({
      flow_run_id: "f",
      sessions: [{
        session_id: "s", role: null, present: false, backend: null, status: null,
        model: null, node: null, last_activity: null, last_report: null,
        turn_count: 0, tokens: { input: 0, output: 0, cache_read: 0, cache_creation: 0, total: 0 },
      }],
      jobs: [],
      counts: { sessions: 1, jobs: 0, running_jobs: 0 },
      token_totals: { input: 0, output: 0, cache_read: 0, cache_creation: 0, total: 0 },
    });
    expect(roster.sessions[0].role).toBe("session");
    expect(roster.sessions[0].present).toBe(false);
    expect(roster.tokenTotals.total).toBe(0);
  });
});


describe("shared Python/JavaScript title goldens", () => {
  for (const fixture of titleFixtures) {
    it(fixture.name, () => {
      const expected = String.fromCharCode(...fixture.expected_utf16);
      expect(caseTitle(fixture.objective, fixture.flow_run_id)).toBe(expected);
      const transport = JSON.parse(JSON.stringify({ affiliations: [{
        session_id: "s", flow_run_id: fixture.flow_run_id, role: "worker",
        case_status: "closed", case_title: expected,
      }], total: 1 }));
      expect(toSessionAffiliationIndex(transport).get("s")?.caseTitle).toBe(expected);
    });
  }
});
