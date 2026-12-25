import { describe, expect, it } from "vitest";
import {
  countWorkStatuses,
  filterByWorkStatus,
  splitRoster,
  workStatusIssueHref,
} from "./agentRoster";

const a = (agent_id: string, status?: string) => ({ agent_id, status });

describe("splitRoster", () => {
  it("separates stale agents from live/idle ones", () => {
    const { active, stale } = splitRoster([
      a("live_1", "live"),
      a("idle_1", "idle"),
      a("stale_1", "stale"),
      a("stale_2", "stale"),
    ]);
    expect(active.map((x) => x.agent_id)).toEqual(["live_1", "idle_1"]);
    expect(stale.map((x) => x.agent_id)).toEqual(["stale_1", "stale_2"]);
  });

  it("returns an empty stale list when everyone is active", () => {
    const { active, stale } = splitRoster([a("x", "live")]);
    expect(active).toHaveLength(1);
    expect(stale).toEqual([]);
  });

  it("treats a missing status as active — never hide a row silently", () => {
    const { active, stale } = splitRoster([a("mystery")]);
    expect(active.map((x) => x.agent_id)).toEqual(["mystery"]);
    expect(stale).toEqual([]);
  });

  it("does not mutate the input array", () => {
    const input = [a("s", "stale"), a("l", "live")];
    splitRoster(input);
    expect(input.map((x) => x.agent_id)).toEqual(["s", "l"]);
  });
});

describe("work-status roster helpers", () => {
  const rows = [
    { agent_id: "free", work_status: "available" },
    { agent_id: "working", work_status: "busy" },
    { agent_id: "stuck", work_status: "blocked" },
    { agent_id: "out", work_status: "away" },
    { agent_id: "silent", work_status: null },
  ];

  it("counts declared work states and undeclared rows separately", () => {
    expect(countWorkStatuses(rows)).toEqual({
      available: 1,
      busy: 1,
      blocked: 1,
      away: 1,
      undeclared: 1,
    });
  });

  it("filters quick-pill cohorts without hiding rows for All", () => {
    expect(filterByWorkStatus(rows, "all")).toHaveLength(5);
    expect(filterByWorkStatus(rows, "available").map((x) => x.agent_id)).toEqual(["free"]);
    expect(filterByWorkStatus(rows, "busy").map((x) => x.agent_id)).toEqual(["working"]);
    expect(filterByWorkStatus(rows, "blocked").map((x) => x.agent_id)).toEqual(["stuck"]);
  });

  it("excludes stale declarations from pill counts and their rows, but not from All", () => {
    const mixed = [
      { agent_id: "live_free", status: "live", work_status: "available" },
      { agent_id: "idle_busy", status: "idle", work_status: "busy" },
      { agent_id: "gone_free", status: "stale", work_status: "available" },
      { agent_id: "gone_busy", status: "stale", work_status: "busy" },
      { agent_id: "gone_stuck", status: "stale", work_status: "blocked" },
      { agent_id: "gone_silent", status: "stale", work_status: null },
    ];
    const counts = countWorkStatuses(mixed);
    expect(counts).toEqual({ available: 1, busy: 1, blocked: 0, away: 0, undeclared: 1 });
    for (const state of ["available", "busy", "blocked"] as const) {
      expect(filterByWorkStatus(mixed, state)).toHaveLength(counts[state]);
    }
    expect(filterByWorkStatus(mixed, "available").map((x) => x.agent_id)).toEqual(["live_free"]);
    expect(filterByWorkStatus(mixed, "all")).toHaveLength(6);
  });

  it("builds GitHub links for issue-shaped work-status refs", () => {
    expect(workStatusIssueHref("alanatcovasant/partyline#121"))
      .toBe("https://github.com/alanatcovasant/partyline/issues/121");
    expect(workStatusIssueHref("issue:alanatcovasant/partyline#121"))
      .toBe("https://github.com/alanatcovasant/partyline/issues/121");
    expect(workStatusIssueHref("https://example.invalid/x")).toBe("https://example.invalid/x");
    expect(workStatusIssueHref("not an issue ref")).toBeNull();
    expect(workStatusIssueHref(null)).toBeNull();
  });
});
