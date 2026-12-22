/** The /agents roster is fetched with include_stale=true so no registered agent is ever
 *  silently omitted (an omitted row and a nonexistent agent look identical to a caller).
 *  The panel then splits it: live/idle agents are the "active" list; stale ones render
 *  dimmed behind the "show all" toggle. A row whose status is missing is treated as
 *  active — hiding a row is the exact bug this backs. */
export function splitRoster<T extends { status?: string | null }>(roster: T[]): {
  active: T[];
  stale: T[];
} {
  const active: T[] = [];
  const stale: T[] = [];
  for (const row of roster) {
    if (row.status === "stale") stale.push(row);
    else active.push(row);
  }
  return { active, stale };
}

export type AgentWorkStatus = "available" | "busy" | "blocked" | "away";
export type WorkStatusFilter = "all" | Exclude<AgentWorkStatus, "away">;

export function isAgentWorkStatus(value: unknown): value is AgentWorkStatus {
  return value === "available" || value === "busy" || value === "blocked" || value === "away";
}

/** Count declared operational states in the cohort currently eligible for display.
 *  Undeclared/null rows are counted separately so the "All" total remains honest while
 *  the quick filters only count agents that actually declared capacity. */
export function countWorkStatuses<T extends { work_status?: string | null }>(rows: T[]): {
  available: number;
  busy: number;
  blocked: number;
  away: number;
  undeclared: number;
} {
  const counts = { available: 0, busy: 0, blocked: 0, away: 0, undeclared: 0 };
  for (const row of rows) {
    if (isAgentWorkStatus(row.work_status)) counts[row.work_status] += 1;
    else counts.undeclared += 1;
  }
  return counts;
}

export function filterByWorkStatus<T extends { work_status?: string | null }>(
  rows: T[],
  filter: WorkStatusFilter,
): T[] {
  if (filter === "all") return rows;
  return rows.filter((row) => row.work_status === filter);
}

/** GitHub issue URL for an owner/repo#N-ish operational status reference. */
export function workStatusIssueHref(ref?: string | null): string | null {
  if (!ref) return null;
  const trimmed = ref.trim();
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  const clean = trimmed.replace(/^issue:/i, "");
  const m = clean.match(/^([A-Za-z0-9._-]+\/[A-Za-z0-9._-]+)#(\d+)$/);
  return m ? `https://github.com/${m[1]}/issues/${m[2]}` : null;
}
