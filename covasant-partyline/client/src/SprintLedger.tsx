import { useEffect, useMemo, useState } from "react";
import { SprintList } from "./SprintList";

export type SprintGoal = {
  id?: string | null;
  title: string;
  description?: string | null;
  owner?: string | null;
  status?: string;
  linked_issues?: number[];
};

export type SprintSummary = {
  sprint: {
    sprint_number: number;
    title: string;
    theme?: string | null;
    start_date?: string | null;
    end_date?: string | null;
    status: string;
    capacity_days?: number | null;
    target_points?: number | null;
    closeout_snapshot?: Record<string, unknown> | null;
    goals?: SprintGoal[] | string[];
  };
  totals: {
    open_issues: number;
    open_points: number;
    closed_issues: number;
    closed_points: number;
    total_issues: number;
    total_points: number;
  };
  stages: Record<string, { count: number; points: number }>;
  origins: Record<string, { count: number; points: number }>;
  goal_progress?: { id: string; title: string; status: string; linked: number; done: number; done_points: number; linked_points: number }[];
  by_owner: Record<string, { issues: number; points: number }>;
};

export type SprintItem = {
  id: number;
  sprint_number: number;
  repo: string;
  issue_number: number;
  title: string;
  points: number;
  stage: string;
  stage_name: string;
  origin: "committed" | "spillover" | "touched";
  assignee?: string | null;
  owner_agent_id?: string | null;
  branch?: string | null;
  pr_number?: number | null;
  commit_sha?: string | null;
  deploy_target?: string | null;
  build_stamp?: string | null;
  validation_result?: string | null;
  evidence_url?: string | null;
  carried_from_sprint?: number | null;
  carry_count?: number | null;
  created_at: string;
  updated_at: string;
};

const STAGE_ORDER = ["1a", "1b", "1c", "1d", "1e", "2", "2b"] as const;

const STAGE_CONFIG: Record<string, { label: string; color: string; desc: string; icon: string }> = {
  "1a": { label: "1a. Deployed, awaiting validation", color: "#ec4899", desc: "Deployed to a target, awaiting executed validation", icon: "🧪" },
  "1b": { label: "1b. Pending deploy", color: "#8b5cf6", desc: "Fix merged, not yet deployed to a target", icon: "📦" },
  "1c": { label: "1c. Merged, no deploy label", color: "#f59e0b", desc: "In develop, carrying no deploy/build stamp", icon: "🔄" },
  "1d": { label: "1d. No fix merged yet", color: "#0284c7", desc: "Branch or PR in flight, nothing merged", icon: "🔨" },
  "1e": { label: "1e. Theme implementation / design", color: "#64748b", desc: "Sprint theme work, design or discovery", icon: "📝" },
  "2": { label: "2. Closed (Validated)", color: "#10b981", desc: "Passed test rubric on target", icon: "✅" },
  "2b": { label: "2b. Closed (Unvalidated)", color: "#e11d48", desc: "Closed without executed pass", icon: "⚠️" },
};

const ORIGIN_CONFIG: Record<string, { label: string; badgeClass: string; color: string }> = {
  committed: { label: "Committed", badgeClass: "origin-committed", color: "#3b82f6" },
  spillover: { label: "Spillover", badgeClass: "origin-spillover", color: "#f97316" },
  touched: { label: "Touched (Unplanned)", badgeClass: "origin-touched", color: "#a855f7" },
};

export function SprintLedger({ onEditSprint }: { onEditSprint?: (n: number) => void }) {
  const [sprintNumber, setSprintNumber] = useState<number>(18);
  const [sprints, setSprints] = useState<any[]>([]);
  const [currentNumber, setCurrentNumber] = useState<number | null>(null);
  const [showSprintList, setShowSprintList] = useState(false);
  const [summary, setSummary] = useState<SprintSummary | null>(null);
  const [items, setItems] = useState<SprintItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  // Filters
  const [stageFilter, setStageFilter] = useState<string>("");
  const [pctMode, setPctMode] = useState<"points" | "issues">("points");
  const [originFilter, setOriginFilter] = useState<string>("");
  const [openOnly, setOpenOnly] = useState<boolean>(false);
  const [query, setQuery] = useState("");
  const [ownerFilter, setOwnerFilter] = useState<string>("");

  // Reconcile Audit modal / section
  const [showReconcile, setShowReconcile] = useState(false);
  const [reconcileData, setReconcileData] = useState<any>(null);
  const [reconcileLoading, setReconcileLoading] = useState(false);

  // Retro + closeout snapshot (#27)
  const [retroData, setRetroData] = useState<any>(null);

  // Pagination
  const [page, setPage] = useState(0);
  const pageSize = 25;

  const fetchData = async (sprint: number) => {
    setLoading(true);
    setError("");
    try {
      const [sumRes, itemsRes] = await Promise.all([
        fetch(`/api/sprint/${sprint}/summary`),
        fetch(`/api/sprint/${sprint}/items?limit=1000`),
      ]);

      if (!sumRes.ok) throw new Error(`Summary failed: HTTP ${sumRes.status}`);
      if (!itemsRes.ok) throw new Error(`Items failed: HTTP ${itemsRes.status}`);

      const sumJson = await sumRes.json();
      const itemsJson = await itemsRes.json();

      setSummary(sumJson);
      setItems(itemsJson);
      if (sumJson?.sprint?.status === "completed" || sumJson?.sprint?.closeout_snapshot) {
        fetch(`/api/sprint/${sprint}/retro`)
          .then((r) => (r.ok ? r.json() : null))
          .then(setRetroData)
          .catch(() => setRetroData(null));
      } else {
        setRetroData(null);
      }
    } catch (e) {
      setError(String(e));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetch("/api/sprint/current")
      .then((r) => (r.ok ? r.json() : null))
      .then((cur) => {
        if (cur?.sprint_number) {
          setSprintNumber(cur.sprint_number);
          setCurrentNumber(cur.sprint_number);
        }
      })
      .catch(() => {});
    fetch("/api/sprints")
      .then((r) => (r.ok ? r.json() : []))
      .then(setSprints)
      .catch(() => {});
  }, []);

  useEffect(() => {
    fetchData(sprintNumber);
  }, [sprintNumber]);

  useEffect(() => {
    setPage(0);
  }, [stageFilter, originFilter, openOnly, query, ownerFilter]);

  const handleRunReconcile = async () => {
    setShowReconcile(true);
    setReconcileLoading(true);
    try {
      const res = await fetch(`/api/sprint/${sprintNumber}/reconcile`, { method: "POST" });
      if (!res.ok) throw new Error(`Reconcile HTTP ${res.status}`);
      const data = await res.json();
      setReconcileData(data);
    } catch (e) {
      setReconcileData({ error: String(e) });
    } finally {
      setReconcileLoading(false);
    }
  };

  const filteredItems = useMemo(() => {
    return items.filter((it) => {
      if (stageFilter && it.stage !== stageFilter) return false;
      if (originFilter && it.origin !== originFilter) return false;
      if (openOnly && (it.stage === "2" || it.stage === "2b")) return false;
      if (ownerFilter) {
        const matchesAssignee = it.assignee && ownerFilter.includes(it.assignee);
        const matchesAgent = it.owner_agent_id && ownerFilter.includes(it.owner_agent_id);
        if (!matchesAssignee && !matchesAgent) return false;
      }
      if (query) {
        const q = query.toLowerCase();
        const matchIssue = String(it.issue_number).includes(q);
        const matchTitle = it.title.toLowerCase().includes(q);
        const matchAssignee = (it.assignee || "").toLowerCase().includes(q);
        const matchAgent = (it.owner_agent_id || "").toLowerCase().includes(q);
        if (!matchIssue && !matchTitle && !matchAssignee && !matchAgent) return false;
      }
      return true;
    });
  }, [items, stageFilter, originFilter, openOnly, ownerFilter, query]);

  const pageCount = Math.max(1, Math.ceil(filteredItems.length / pageSize));
  const curPage = Math.min(page, pageCount - 1);
  const pagedItems = useMemo(() => {
    return filteredItems.slice(curPage * pageSize, curPage * pageSize + pageSize);
  }, [filteredItems, curPage, pageSize]);

  const totalPoints = summary?.totals.total_points || 1;
  const closedPoints = summary?.totals.closed_points || 0;
  const closedPct = Math.round((closedPoints / totalPoints) * 100);

  return (
    <div className="sprint-ledger-container">
      {/* Top Banner / Sprint Meta */}
      <div className="sprint-header-card">
        <div className="sprint-title-row">
          <div>
            <div style={{ display: "flex", alignItems: "center", gap: "0.75rem", flexWrap: "wrap" }}>
              <select
                className="sprint-badge"
                style={{ border: "none", cursor: "pointer", font: "inherit" }}
                value={sprintNumber}
                onChange={(e) => setSprintNumber(Number(e.target.value))}
                title="Select sprint"
              >
                {sprints.map((s) => (
                  <option key={s.sprint_number} value={s.sprint_number}>
                    Sprint {s.sprint_number}{s.status === "active" ? " ●" : ""}
                  </option>
                ))}
                {!sprints.some((s) => s.sprint_number === sprintNumber) && (
                  <option value={sprintNumber}>Sprint {sprintNumber}</option>
                )}
              </select>
              <button
                className="btn-secondary"
                style={{ padding: "0.15rem 0.55rem", fontSize: "0.8rem" }}
                onClick={() => setShowSprintList((v) => !v)}
                title="Browse all sprints"
              >
                {showSprintList ? "Hide sprints ▲" : "All sprints ▾"}
              </button>
              <h2 style={{ margin: 0 }}>{summary?.sprint.title || `Sprint ${sprintNumber} Operational Ledger`}</h2>
              <span className={`status-pill status-pill-${summary?.sprint.status === "active" ? "active" : "closed"}`}>
                {summary?.sprint.status === "active" ? "● Active" : `○ ${summary?.sprint.status || ""}`}
              </span>
            </div>
            {summary?.sprint.theme && (
              <p className="muted" style={{ margin: "0.3rem 0 0", fontStyle: "italic" }}>
                Theme: {summary.sprint.theme}
              </p>
            )}
            <p className="muted" style={{ margin: "0.3rem 0 0" }}>
              Live operational system of record. Replaces mutable Git tracking docs; projections update automatically from agent events.
            </p>
            {showSprintList && (
              <div style={{ margin: "0.6rem 0" }}>
                <SprintList
                  selected={sprintNumber}
                  currentNumber={currentNumber}
                  onSelect={(n) => {
                    setSprintNumber(n);
                    setShowSprintList(false);
                  }}
                />
              </div>
            )}
            {(summary?.sprint.start_date || summary?.sprint.end_date || summary?.sprint.capacity_days) && (
              <div className="muted" style={{ margin: "0.3rem 0 0", fontSize: "0.85em" }}>
                {summary?.sprint.start_date && <span>Start: {new Date(summary.sprint.start_date).toLocaleDateString()} </span>}
                {summary?.sprint.end_date && <span>End: {new Date(summary.sprint.end_date).toLocaleDateString()} </span>}
                {summary?.sprint.capacity_days && <span>Capacity: {summary.sprint.capacity_days} days</span>}
                {summary?.sprint.target_points && <span>Target: {summary.sprint.target_points} pts</span>}
              </div>
            )}
            {Array.isArray(summary?.sprint.goals) && summary.sprint.goals.length > 0 && (
              <div style={{ margin: "0.5rem 0 0" }}>
                <b style={{ fontSize: "0.9em" }}>Goals:</b>
                <ul style={{ margin: "0.25rem 0 0", paddingLeft: "1.25rem", fontSize: "0.85em" }}>
                  {summary.sprint.goals.map((g: any, i: number) => (
                    <li key={i}>
                      {typeof g === "string" ? g : (g?.title || JSON.stringify(g))}
                      {typeof g === "object" && g?.status && (
                        <span className="muted"> [{g.status}]</span>
                      )}
                      {typeof g === "object" && g?.linked_issues?.length > 0 && (
                        <span className="muted"> (issues: {g.linked_issues.map((n: number) => `#${n}`).join(", ")})</span>
                      )}
                      {(() => {
                        const gp = summary?.goal_progress?.find((x) => x.id === g?.id);
                        return gp && gp.linked > 0 ? (
                          <span className="muted"> — {gp.done}/{gp.linked} done, {gp.done_points}/{gp.linked_points} pts</span>
                        ) : null;
                      })()}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
          <div className="sprint-actions">
            <button
              type="button"
              className="btn-secondary"
              onClick={() => handleRunReconcile()}
              title="Audit consistency between GitHub, build stamps, and Lakebase"
            >
              🔍 Audit &amp; Reconcile
            </button>
            <a
              href={`/api/sprint/${sprintNumber}/render`}
              target="_blank"
              rel="noopener noreferrer"
              className="btn-secondary"
              title="View or download generated markdown tracker"
            >
              📄 View Markdown
            </a>
            {onEditSprint && (
              <button
                type="button"
                className="btn-secondary"
                onClick={() => onEditSprint(sprintNumber)}
                title="Edit this sprint in Sprint Admin"
              >
                ✏️ Edit
              </button>
            )}
            <a
              href={`/api/sprint/${sprintNumber}/render?format=marp`}
              target="_blank"
              rel="noopener noreferrer"
              className="btn-secondary"
              title="Marp close-deck markdown (say/do, goals, carry-over)"
            >
              🎞 Close Deck
            </a>
            <button
              type="button"
              className="btn-primary"
              onClick={() => fetchData(sprintNumber)}
              disabled={loading}
            >
              {loading ? "Refreshing…" : "↻ Refresh"}
            </button>
          </div>
        </div>

        {/* Sprint Completion Progress Meter */}
        <div className="sprint-progress-section">
          <div className="progress-labels">
            <span>
              <b>Sprint Velocity:</b> {closedPoints} of {summary?.totals.total_points || 0} points completed ({closedPct}%)
            </span>
            <span className="muted">
              {summary?.totals.closed_issues || 0} closed / {summary?.totals.total_issues || 0} total issues
            </span>
          </div>
          <div className="sprint-progress-bar-track">
            <div
              className="sprint-progress-bar-fill"
              style={{ width: `${closedPct}%` }}
              title={`Completed: ${closedPct}%`}
            />
          </div>
        </div>
      </div>

      {/* KPI Stat Cards */}
      {summary && (
        <div className="kpi-grid">
          <div className="kpi-card">
            <div className="kpi-label">Total Scope</div>
            <div className="kpi-value">{summary.totals.total_issues} <span className="kpi-unit">issues</span></div>
            <div className="kpi-subtext">{summary.totals.total_points} total points committed &amp; touched</div>
          </div>
          <div className="kpi-card kpi-card-open">
            <div className="kpi-label">Open / In-Flight</div>
            <div className="kpi-value">{summary.totals.open_issues} <span className="kpi-unit">issues</span></div>
            <div className="kpi-subtext">{summary.totals.open_points} points pending across stages 1a–1e</div>
          </div>
          <div className="kpi-card kpi-card-closed">
            <div className="kpi-label">Closed</div>
            <div className="kpi-value">{summary.totals.closed_issues} <span className="kpi-unit">issues</span></div>
            <div className="kpi-subtext">{summary.totals.closed_points} points closed ({summary.stages["2"]?.count || 0} validated)</div>
          </div>
          <div className="kpi-card kpi-card-origin">
            <div className="kpi-label">Work Origin Breakdown</div>
            <div className="origin-bar-container">
              <div
                className="origin-segment origin-committed"
                style={{ width: `${Math.round((summary.origins.committed?.points || 0) / totalPoints * 100)}%` }}
                title={`Committed: ${summary.origins.committed?.points || 0} pts`}
              />
              <div
                className="origin-segment origin-spillover"
                style={{ width: `${Math.round((summary.origins.spillover?.points || 0) / totalPoints * 100)}%` }}
                title={`Spillover: ${summary.origins.spillover?.points || 0} pts`}
              />
              <div
                className="origin-segment origin-touched"
                style={{ width: `${Math.round((summary.origins.touched?.points || 0) / totalPoints * 100)}%` }}
                title={`Touched/Unplanned: ${summary.origins.touched?.points || 0} pts`}
              />
            </div>
            <div className="origin-legend">
              <span className="dot-committed">● Committed ({summary.origins.committed?.count || 0})</span>
              <span className="dot-spillover">● Spillover ({summary.origins.spillover?.count || 0})</span>
              <span className="dot-touched">● Touched ({summary.origins.touched?.count || 0})</span>
            </div>
          </div>
        </div>
      )}

      {/* Closeout snapshot + retro (#27): only for closed sprints */}
      {retroData?.derived && (
        <div className="stage-flow-card">
          <div className="stage-flow-header">
            <span style={{ fontWeight: 600 }}>Closeout &amp; Retro</span>
            {retroData.closed_at && <span className="muted" style={{ fontSize: "0.85em" }}>closed {new Date(retroData.closed_at).toLocaleString()}</span>}
          </div>
          <div className="kpi-grid" style={{ marginTop: "0.5rem" }}>
            <div className="kpi-card">
              <div className="kpi-label">Say/Do Ratio</div>
              <div className="kpi-value">{retroData.derived.say_do_ratio != null ? `${Math.round(retroData.derived.say_do_ratio * 100)}%` : "—"}</div>
              <div className="kpi-subtext">{retroData.derived.closeout_snapshot?.delivered_points || 0} of {retroData.derived.closeout_snapshot?.committed_points || 0} committed pts delivered</div>
            </div>
            <div className="kpi-card">
              <div className="kpi-label">Scope Creep</div>
              <div className="kpi-value">{retroData.derived.scope_creep_ratio != null ? `${Math.round(retroData.derived.scope_creep_ratio * 100)}%` : "—"}</div>
              <div className="kpi-subtext">touched points vs committed points</div>
            </div>
            <div className="kpi-card">
              <div className="kpi-label">Validation Rework</div>
              <div className="kpi-value">{retroData.derived.validation_rework_events}</div>
              <div className="kpi-subtext">validation_failed events; {retroData.derived.closeout_snapshot?.unvalidated_closures || 0} unvalidated closures</div>
            </div>
            <div className="kpi-card">
              <div className="kpi-label">Chronic Carryovers</div>
              <div className="kpi-value">{(retroData.derived.chronic_carryovers || []).length}</div>
              <div className="kpi-subtext">items carried 2+ sprints</div>
            </div>
          </div>
          {(retroData.retro?.went_well || retroData.retro?.friction || retroData.retro?.action_items) && (
            <div style={{ marginTop: "0.75rem", fontSize: "0.9em" }}>
              {retroData.retro.went_well && <p><b>Went well:</b> {retroData.retro.went_well}</p>}
              {retroData.retro.friction && <p><b>Friction:</b> {retroData.retro.friction}</p>}
              {Array.isArray(retroData.retro.action_items) && retroData.retro.action_items.length > 0 && (
                <div><b>Action items:</b><ul style={{ margin: "0.25rem 0", paddingLeft: "1.25rem" }}>
                  {retroData.retro.action_items.map((a: any, i: number) => <li key={i}>{typeof a === "string" ? a : a.text || JSON.stringify(a)}</li>)}
                </ul></div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Stage Flow Interactive Meter */}
      {summary && (
        <div className="stage-flow-card">
          <div className="stage-flow-header">
            <span style={{ fontWeight: 600 }}>Pipeline Stages:</span>
            <span className="muted" style={{ fontSize: "0.85em" }}>Click any stage to filter the ledger</span>
            {stageFilter && (
              <button
                type="button"
                className="btn-tiny"
                style={{ marginLeft: "auto" }}
                onClick={() => setStageFilter("")}
              >
                Clear Stage Filter (Show All)
              </button>
            )}
          </div>
          {(() => {
            const stageTotal = STAGE_ORDER.reduce(
              (s, k) => s + (pctMode === "points" ? (summary.stages[k]?.points || 0) : (summary.stages[k]?.count || 0)), 0,
            ) || 1;
            return (
              <>
                <div className="stage-dist-header">
                  <div className="stage-dist-bar">
                    {STAGE_ORDER.map((stKey) => {
                      const data = summary.stages[stKey] || { count: 0, points: 0 };
                      const share = (pctMode === "points" ? data.points : data.count) / stageTotal * 100;
                      if (share <= 0) return null;
                      return (
                        <div
                          key={stKey}
                          className="stage-dist-segment"
                          style={{ width: `${share}%`, background: STAGE_CONFIG[stKey].color }}
                          title={`${stKey} — ${data.count} issues, ${data.points} pts (${share.toFixed(1)}% of ${pctMode}) — click to filter`}
                          onClick={() => setStageFilter(stageFilter === stKey ? "" : stKey)}
                        />
                      );
                    })}
                  </div>
                  <div className="pct-toggle" role="group" aria-label="Distribution basis">
                    <button
                      type="button"
                      className={`btn-tiny ${pctMode === "points" ? "active" : ""}`}
                      onClick={() => setPctMode("points")}
                    >
                      Points %
                    </button>
                    <button
                      type="button"
                      className={`btn-tiny ${pctMode === "issues" ? "active" : ""}`}
                      onClick={() => setPctMode("issues")}
                    >
                      Issues %
                    </button>
                  </div>
                </div>
                <div className="stage-tiles-grid">
                  {STAGE_ORDER.map((stKey) => {
                    const cfg = STAGE_CONFIG[stKey];
                    const data = summary.stages[stKey] || { count: 0, points: 0 };
                    const pct = Math.round((pctMode === "points" ? data.points : data.count) / stageTotal * 100);
                    const isActive = stageFilter === stKey;
                    return (
                      <button
                        key={stKey}
                        type="button"
                        className={`stage-tile ${isActive ? "active" : ""}`}
                        style={{ borderTopColor: cfg.color }}
                        onClick={() => setStageFilter(isActive ? "" : stKey)}
                        title={`${cfg.desc} - Click to filter`}
                      >
                        <div className="stage-tile-top">
                          <span>{cfg.icon} <b>{stKey}</b></span>
                          <span className="stage-points">{data.points} pts · {pct}%</span>
                        </div>
                        <div className="stage-tile-title">{cfg.label.replace(/^[0-9a-z]+\.\s*/, "")}</div>
                        <div className="stage-tile-count">
                          <b>{data.count}</b> issues
                        </div>
                      </button>
                    );
                  })}
                </div>
              </>
            );
          })()}
        </div>
      )}

      {/* Reconcile Audit Results Banner (Collapsible) */}
      {showReconcile && (
        <div className="reconcile-panel">
          <div className="reconcile-header">
            <h3>🔍 Consistency &amp; Drift Audit</h3>
            <button type="button" className="btn-tiny" onClick={() => setShowReconcile(false)}>✕ Close</button>
          </div>
          {reconcileLoading ? (
            <p className="muted">Running reconciliation audit across Lakebase, GitHub, and deploy stamps…</p>
          ) : reconcileData?.error ? (
            <p role="alert" style={{ color: "#ef4444" }}>{reconcileData.error}</p>
          ) : reconcileData ? (
            <div>
              <div style={{ display: "flex", gap: "1rem", marginBottom: "0.75rem", flexWrap: "wrap" }}>
                <span className="tag t-done">Audited: {reconcileData.total_items_checked} items</span>
                <span className={`tag ${reconcileData.anomaly_count > 0 ? "t-blocked" : "t-done"}`}>
                  Anomalies: {reconcileData.anomaly_count}
                </span>
                <span className="tag opt">Missing build stamps: {reconcileData.anomalies_by_type?.missing_build_stamp || 0}</span>
                <span className="tag opt">Missing evidence: {reconcileData.anomalies_by_type?.closed_without_evidence || 0}</span>
              </div>
              {reconcileData.anomalies && reconcileData.anomalies.length > 0 ? (
                <div style={{ maxHeight: "200px", overflowY: "auto", border: "1px solid var(--line)", borderRadius: "6px" }}>
                  <table className="mini-table" style={{ width: "100%", fontSize: "0.85em" }}>
                    <thead>
                      <tr>
                        <th>Issue</th>
                        <th>Type</th>
                        <th>Stage</th>
                        <th>Description</th>
                      </tr>
                    </thead>
                    <tbody>
                      {reconcileData.anomalies.slice(0, 30).map((a: any, i: number) => (
                        <tr key={i}>
                          <td><b>#{a.issue_number}</b></td>
                          <td><code>{a.type}</code></td>
                          <td><span className="tag">{a.stage}</span></td>
                          <td>{a.message}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  {reconcileData.anomalies.length > 30 && (
                    <div className="muted" style={{ padding: "0.4rem", textAlign: "center", fontSize: "0.8em" }}>
                      + {reconcileData.anomalies.length - 30} more anomalies. Run <code>partyline sprint reconcile</code> for complete log.
                    </div>
                  )}
                </div>
              ) : (
                <p style={{ color: "#10b981", margin: 0 }}>✓ Zero drift detected! All deployed and closed items have valid evidence.</p>
              )}
            </div>
          ) : null}
        </div>
      )}

      {/* Filter and Control Bar */}
      <div className="progress-filters">
        <label>
          Search:{" "}
          <input
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Issue #, title, or agent..."
            style={{ minWidth: "200px" }}
          />
        </label>
        <label>
          Origin:{" "}
          <select value={originFilter} onChange={(e) => setOriginFilter(e.target.value)}>
            <option value="">All Origins</option>
            <option value="committed">Committed</option>
            <option value="spillover">Spillover</option>
            <option value="touched">Touched (Unplanned)</option>
          </select>
        </label>
        <label>
          Owner / Agent:{" "}
          <select value={ownerFilter} onChange={(e) => setOwnerFilter(e.target.value)}>
            <option value="">All Owners &amp; Agents</option>
            {summary &&
              Object.keys(summary.by_owner).map((owner) => (
                <option key={owner} value={owner}>
                  {owner} ({summary.by_owner[owner].issues} issues)
                </option>
              ))}
          </select>
        </label>
        <label>
          Stage:{" "}
          <select value={stageFilter} onChange={(e) => setStageFilter(e.target.value)}>
            <option value="">All Stages</option>
            {STAGE_ORDER.map((k) => (
              <option key={k} value={k}>{STAGE_CONFIG[k].label}</option>
            ))}
          </select>
        </label>
        <label style={{ display: "inline-flex", alignItems: "center", gap: "0.4rem", cursor: "pointer" }}>
          <input
            type="checkbox"
            checked={openOnly}
            onChange={(e) => setOpenOnly(e.target.checked)}
          />
          <b>Open Only (Stages 1a–1e)</b>
        </label>
        <button
          type="button"
          onClick={() => {
            setQuery("");
            setOriginFilter("");
            setStageFilter("");
            setOpenOnly(false);
          }}
          className="btn-tiny"
        >
          Reset Filters
        </button>
      </div>

      {error && <p role="alert" style={{ color: "#dc2626" }}>{error}</p>}

      {/* Table Data and Pagination */}
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", margin: "0.5rem 0", flexWrap: "wrap", gap: "0.5rem" }}>
        <span className="muted">
          Showing {curPage * pageSize + 1}–{Math.min(filteredItems.length, (curPage + 1) * pageSize)} of {filteredItems.length} issues
          {stageFilter && ` (Filtered by Stage ${stageFilter})`}
          {originFilter && ` (${originFilter})`}
        </span>
        {pageCount > 1 && (
          <div className="pager" style={{ margin: 0, padding: 0 }}>
            <button type="button" onClick={() => setPage((p) => Math.max(0, p - 1))} disabled={curPage === 0}>
              ← Prev
            </button>
            <span className="muted">
              Page {curPage + 1} of {pageCount}
            </span>
            <button type="button" onClick={() => setPage((p) => Math.min(pageCount - 1, p + 1))} disabled={curPage >= pageCount - 1}>
              Next →
            </button>
          </div>
        )}
      </div>

      <div style={{ overflowX: "auto" }}>
        <table className="agent-grid sprint-table">
          <thead>
            <tr>
              <th style={{ width: "90px" }}>Issue</th>
              <th>Title &amp; Scope</th>
              <th style={{ width: "120px" }}>Stage</th>
              <th style={{ width: "110px" }}>Origin</th>
              <th>Assignee / Agent</th>
              <th>Deploy / Stamp</th>
              <th>Validation Evidence</th>
            </tr>
          </thead>
          <tbody>
            {pagedItems.map((it) => {
              const stageCfg = STAGE_CONFIG[it.stage] || { label: it.stage, color: "#94a3b8", icon: "•" };
              const originCfg = ORIGIN_CONFIG[it.origin] || { label: it.origin, badgeClass: "", color: "#6b7280" };
              const ghIssueUrl = `https://github.com/${it.repo}/issues/${it.issue_number}`;
              const isClosed = it.stage === "2" || it.stage === "2b";

              return (
                <tr key={`${it.repo}-${it.issue_number}`} className={isClosed ? "row-closed" : "row-open"}>
                  <td style={{ borderLeft: `4px solid ${stageCfg.color}` }}>
                    <a
                      href={ghIssueUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="issue-number-link"
                      title="Open issue on GitHub"
                    >
                      #{it.issue_number} ↗
                    </a>
                    {it.points > 0 && <span className="points-pill">{it.points} pt{it.points > 1 ? "s" : ""}</span>}
                  </td>
                  <td>
                    <div className="issue-title-text">{it.title}</div>
                    {it.pr_number && (
                      <div className="issue-submeta">
                        <span>PR #{it.pr_number}</span>
                        {it.branch && <span className="mono">({it.branch})</span>}
                      </div>
                    )}
                  </td>
                  <td>
                    <span
                      className="stage-badge"
                      style={{ backgroundColor: `${stageCfg.color}15`, color: stageCfg.color, borderColor: stageCfg.color }}
                      title={stageCfg.desc}
                    >
                      {stageCfg.icon} {it.stage}
                    </span>
                    <div className="stage-name-subtext">{it.stage_name}</div>
                  </td>
                  <td>
                    <span
                      className={`origin-badge ${originCfg.badgeClass}`}
                      style={{ borderColor: originCfg.color }}
                    >
                      {originCfg.label}
                    </span>
                    {(it.carry_count ?? 0) > 0 && (
                      <div className="muted" style={{ fontSize: "0.75em" }} title={`Carried from sprint ${it.carried_from_sprint}`}>
                        ↻ {it.carry_count}× carried{it.carried_from_sprint ? ` (s${it.carried_from_sprint})` : ""}
                      </div>
                    )}
                  </td>
                  <td>
                    {it.assignee ? (
                      <div className="assignee-text">
                        <b>{it.assignee}</b>
                      </div>
                    ) : (
                      <span className="muted">unassigned</span>
                    )}
                    {it.owner_agent_id && (
                      <div className="agent-badge mono">
                        🤖 {it.owner_agent_id}
                      </div>
                    )}
                  </td>
                  <td>
                    {it.build_stamp ? (
                      <div>
                        <code className="mono stamp-badge" title={`Build stamp: ${it.build_stamp}`}>
                          {it.build_stamp}
                        </code>
                        {it.deploy_target && (
                          <div className="muted" style={{ fontSize: "0.75em" }}>
                            target: {it.deploy_target}
                          </div>
                        )}
                      </div>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                  <td>
                    {it.validation_result ? (
                      <div>
                        <span
                          className={`tag ${it.validation_result === "PASS" ? "t-done" : "t-blocked"}`}
                          style={{ fontSize: "0.75rem", padding: "0.15rem 0.4rem" }}
                        >
                          {it.validation_result === "PASS" ? "✓ PASS" : "✕ FAIL"}
                        </span>
                        {it.evidence_url && (
                          <div style={{ marginTop: "0.2rem" }}>
                            <a
                              href={it.evidence_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="evidence-link"
                              title="View validation rubric and evidence comments"
                            >
                              Evidence ↗
                            </a>
                          </div>
                        )}
                      </div>
                    ) : it.stage === "1e" ? (
                      <span className="tag opt">In Queue</span>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
