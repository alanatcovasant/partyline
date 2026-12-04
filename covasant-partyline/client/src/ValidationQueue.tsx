import { Fragment, useEffect, useMemo, useState } from "react";

export type VqItem = {
  id: string;
  issue_ref: string;
  target: string;
  script?: string | null;
  proc?: string | null;
  pr?: string | null;
  enqueued_by: string;
  created_at: string;
  claimed_by?: string | null;
  last_exit_code?: number | null;
  last_executed?: boolean | null;
  last_commit?: string | null;
  last_run_at?: string | null;
  state: "pending" | "claimed" | "validated" | "self_reported" | "failed" | "inconclusive" | "retired";
  retired_by?: string | null;
  retire_reason?: string | null;
  retire_evidence_url?: string | null;
  retired_at?: string | null;
};

export type VqRun = {
  id: number;
  agent_id: string;
  exit_code: number;
  executed: boolean;
  commit?: string | null;
  output_tail?: string | null;
  created_at: string;
};

export type VqCounts = {
  total: number;
  validated: number;
  pending: number;
  inconclusive: number;
  failed: number;
  self_reported: number;
  claimed: number;
  retired: number;
};

const STATE_META: Record<VqItem["state"], { label: string; color: string; icon: string; desc: string }> = {
  validated: { label: "Validated", color: "#10b981", icon: "✓", desc: "Passed executed check on target commit" },
  failed: { label: "Failed", color: "#ef4444", icon: "✕", desc: "Execution failed (exit code 1)" },
  inconclusive: { label: "Inconclusive", color: "#f59e0b", icon: "?", desc: "Inconclusive or timed out (exit code 2)" },
  self_reported: { label: "Self-Reported", color: "#f97316", icon: "⚠", desc: "Pass claimed without runner execution" },
  claimed: { label: "Claimed", color: "#8b5cf6", icon: "🔒", desc: "Currently reserved by a validator agent" },
  pending: { label: "Pending", color: "#64748b", icon: "⏳", desc: "Awaiting execution on target deployment" },
  retired: { label: "Retired", color: "#6b7280", icon: "⛔", desc: "Disposed by disposition with external evidence; leaves the serving set" },
};

export function ValidationQueue({ onCountChange }: { onCountChange?: (counts: VqCounts) => void }) {
  const params = new URLSearchParams(window.location.search);
  const [items, setItems] = useState<VqItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [targetFilter, setTargetFilter] = useState(params.get("vq_target") || "");
  const [stateFilter, setStateFilter] = useState<string>(params.get("vq_state") || "");
  const [query, setQuery] = useState("");
  const [selectedItem, setSelectedItem] = useState<{ issue_ref: string; target: string } | null>(null);
  const [itemDetails, setItemDetails] = useState<(VqItem & { runs?: VqRun[] }) | null>(null);
  const [detailsLoading, setDetailsLoading] = useState(false);
  const [detailsError, setDetailsError] = useState("");
  const [copiedCmd, setCopiedCmd] = useState<string | null>(null);

  const [page, setPage] = useState(0);
  const pageSize = 25;

  useEffect(() => {
    setPage(0);
  }, [targetFilter, stateFilter, query]);

  const refreshItems = async () => {
    setLoading(true);
    setError("");
    try {
      const q = new URLSearchParams();
      q.set("limit", "1000");
      if (targetFilter) q.set("target", targetFilter);
      const res = await fetch(`/api/vq/items?${q.toString()}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
      const data: VqItem[] = await res.json();
      setItems(data);
      const counts: VqCounts = {
        total: data.length,
        validated: 0,
        pending: 0,
        inconclusive: 0,
        failed: 0,
        self_reported: 0,
        claimed: 0,
        retired: 0,
      };
      for (const i of data) {
        if (i.state === "validated") counts.validated++;
        else if (i.state === "failed") counts.failed++;
        else if (i.state === "inconclusive") counts.inconclusive++;
        else if (i.state === "pending") counts.pending++;
        else if (i.state === "self_reported") counts.self_reported++;
        else if (i.state === "claimed") counts.claimed++;
        else if (i.state === "retired") counts.retired++;
      }
      onCountChange?.(counts);
    } catch (e) {
      setError(String(e));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    refreshItems();
  }, [targetFilter]);

  const targets = useMemo(() => {
    const set = new Set<string>();
    items.forEach((it) => {
      if (it.target) set.add(it.target);
    });
    return Array.from(set).sort();
  }, [items]);

  const filteredItems = useMemo(() => {
    return items.filter((it) => {
      if (stateFilter && it.state !== stateFilter) return false;
      if (query && !it.issue_ref.toLowerCase().includes(query.toLowerCase()) && !it.enqueued_by.toLowerCase().includes(query.toLowerCase())) {
        return false;
      }
      return true;
    });
  }, [items, stateFilter, query]);

  const pageCount = Math.max(1, Math.ceil(filteredItems.length / pageSize));
  const curPage = Math.min(page, pageCount - 1);
  const pagedItems = useMemo(() => {
    return filteredItems.slice(curPage * pageSize, curPage * pageSize + pageSize);
  }, [filteredItems, curPage, pageSize]);

  useEffect(() => {
    if (!selectedItem) {
      setItemDetails(null);
      return;
    }
    let cancelled = false;
    setDetailsLoading(true);
    setDetailsError("");
    const q = new URLSearchParams({ issue_ref: selectedItem.issue_ref, target: selectedItem.target });
    fetch(`/api/vq/show?${q.toString()}`)
      .then(async (r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}: ${await r.text()}`);
        return r.json() as Promise<VqItem & { runs?: VqRun[] }>;
      })
      .then((data) => {
        if (!cancelled) setItemDetails(data);
      })
      .catch((e) => {
        if (!cancelled) setDetailsError(String(e));
      })
      .finally(() => {
        if (!cancelled) setDetailsLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [selectedItem]);

  function copyText(text: string, label: string) {
    navigator.clipboard.writeText(text);
    setCopiedCmd(label);
    setTimeout(() => setCopiedCmd(null), 2000);
  }

  const counts = useMemo(() => {
    const c: VqCounts = {
      total: items.length,
      validated: 0,
      self_reported: 0,
      failed: 0,
      inconclusive: 0,
      pending: 0,
      claimed: 0,
      retired: 0,
    };
    for (const i of items) {
      if (i.state === "validated") c.validated++;
      else if (i.state === "failed") c.failed++;
      else if (i.state === "inconclusive") c.inconclusive++;
      else if (i.state === "pending") c.pending++;
      else if (i.state === "self_reported") c.self_reported++;
      else if (i.state === "claimed") c.claimed++;
      else if (i.state === "retired") c.retired++;
    }
    return c;
  }, [items]);

  const verifiedRate = counts.total > 0 ? Math.round((counts.validated / counts.total) * 100) : 0;

  function renderStateBadge(state: VqItem["state"], executed?: boolean | null) {
    const meta = STATE_META[state] || { label: state, color: "#6b7280", icon: "•", desc: "" };
    return (
      <span
        className="vq-status-badge"
        style={{
          color: meta.color,
          backgroundColor: `${meta.color}15`,
          borderColor: meta.color,
        }}
        title={meta.desc}
      >
        <span style={{ marginRight: "0.25rem" }}>{meta.icon}</span>
        <b>{meta.label}</b>
        {state === "validated" && executed && (
          <span style={{ opacity: 0.85, fontSize: "0.8em", marginLeft: "0.25rem" }}>(exec)</span>
        )}
      </span>
    );
  }

  return (
    <section className="vq-panel">
      {/* Top Header & Context */}
      <div className="section-header-row" style={{ alignItems: "flex-start" }}>
        <div>
          <div style={{ display: "flex", alignItems: "center", gap: "0.6rem" }}>
            <h2 style={{ margin: 0 }}>🧪 Validation Queue</h2>
            <span className="status-pill status-pill-active">Live Verification</span>
          </div>
          <p className="muted" style={{ margin: "0.25rem 0 0" }}>
            Code-complete issues deployed to target environments awaiting verified validation runs. State is derived from execution exit codes, not typed claims.
          </p>
        </div>
        <div style={{ display: "flex", gap: "0.5rem" }}>
          <button type="button" className="btn-primary" onClick={refreshItems} disabled={loading}>
            {loading ? "Refreshing…" : "↻ Refresh"}
          </button>
        </div>
      </div>

      {/* Visual Totals Breakdown Meter */}
      <div className="vq-overview-banner">
        <div className="vq-meter-header">
          <div className="vq-meter-title">
            <span><b>Validation Health:</b> {counts.validated} of {counts.total} items validated ({verifiedRate}%)</span>
          </div>
          <div className="vq-meter-legend">
            <span style={{ color: STATE_META.validated.color }}>● Validated ({counts.validated})</span>
            {counts.failed > 0 && <span style={{ color: STATE_META.failed.color }}>● Failed ({counts.failed})</span>}
            {counts.inconclusive > 0 && <span style={{ color: STATE_META.inconclusive.color }}>● Inconclusive ({counts.inconclusive})</span>}
            {counts.self_reported > 0 && <span style={{ color: STATE_META.self_reported.color }}>● Self-reported ({counts.self_reported})</span>}
            <span style={{ color: STATE_META.pending.color }}>● Pending ({counts.pending})</span>
            {counts.claimed > 0 && <span style={{ color: STATE_META.claimed.color }}>● Claimed ({counts.claimed})</span>}
          </div>
        </div>

        {/* Segmented Progress Track */}
        <div className="vq-segmented-track" title={`Total: ${counts.total} items`}>
          {counts.total > 0 ? (
            <>
              {counts.validated > 0 && (
                <div
                  className="vq-segment"
                  style={{ width: `${(counts.validated / counts.total) * 100}%`, backgroundColor: STATE_META.validated.color }}
                  title={`Validated: ${counts.validated}`}
                />
              )}
              {counts.failed > 0 && (
                <div
                  className="vq-segment"
                  style={{ width: `${(counts.failed / counts.total) * 100}%`, backgroundColor: STATE_META.failed.color }}
                  title={`Failed: ${counts.failed}`}
                />
              )}
              {counts.inconclusive > 0 && (
                <div
                  className="vq-segment"
                  style={{ width: `${(counts.inconclusive / counts.total) * 100}%`, backgroundColor: STATE_META.inconclusive.color }}
                  title={`Inconclusive: ${counts.inconclusive}`}
                />
              )}
              {counts.self_reported > 0 && (
                <div
                  className="vq-segment"
                  style={{ width: `${(counts.self_reported / counts.total) * 100}%`, backgroundColor: STATE_META.self_reported.color }}
                  title={`Self-Reported: ${counts.self_reported}`}
                />
              )}
              {counts.claimed > 0 && (
                <div
                  className="vq-segment"
                  style={{ width: `${(counts.claimed / counts.total) * 100}%`, backgroundColor: STATE_META.claimed.color }}
                  title={`Claimed: ${counts.claimed}`}
                />
              )}
              {counts.pending > 0 && (
                <div
                  className="vq-segment"
                  style={{ width: `${(counts.pending / counts.total) * 100}%`, backgroundColor: STATE_META.pending.color }}
                  title={`Pending: ${counts.pending}`}
                />
              )}
            </>
          ) : (
            <div className="vq-segment" style={{ width: "100%", backgroundColor: "#94a3b8" }} />
          )}
        </div>
      </div>

      {/* KPI Cards Strip with Click-to-Filter */}
      <div className="vq-kpi-grid">
        <button
          type="button"
          className={`vq-kpi-card ${stateFilter === "" ? "active" : ""}`}
          onClick={() => setStateFilter("")}
          title="Show all items"
        >
          <div className="vq-kpi-num">{counts.total}</div>
          <div className="vq-kpi-lbl">Total Enqueued</div>
        </button>

        <button
          type="button"
          className={`vq-kpi-card card-valid ${stateFilter === "validated" ? "active" : ""}`}
          onClick={() => setStateFilter(stateFilter === "validated" ? "" : "validated")}
          title="Filter to validated passes"
        >
          <div className="vq-kpi-num" style={{ color: STATE_META.validated.color }}>
            ✓ {counts.validated}
          </div>
          <div className="vq-kpi-lbl">Validated Passes</div>
        </button>

        <button
          type="button"
          className={`vq-kpi-card card-fail ${stateFilter === "failed" ? "active" : ""}`}
          onClick={() => setStateFilter(stateFilter === "failed" ? "" : "failed")}
          title="Filter to failed runs"
        >
          <div className="vq-kpi-num" style={{ color: STATE_META.failed.color }}>
            ✕ {counts.failed}
          </div>
          <div className="vq-kpi-lbl">Failed Runs</div>
        </button>

        <button
          type="button"
          className={`vq-kpi-card card-inconcl ${stateFilter === "inconclusive" ? "active" : ""}`}
          onClick={() => setStateFilter(stateFilter === "inconclusive" ? "" : "inconclusive")}
          title="Filter to inconclusive runs"
        >
          <div className="vq-kpi-num" style={{ color: STATE_META.inconclusive.color }}>
            ? {counts.inconclusive}
          </div>
          <div className="vq-kpi-lbl">Inconclusive</div>
        </button>

        <button
          type="button"
          className={`vq-kpi-card card-pend ${stateFilter === "pending" ? "active" : ""}`}
          onClick={() => setStateFilter(stateFilter === "pending" ? "" : "pending")}
          title="Filter to pending validation items"
        >
          <div className="vq-kpi-num" style={{ color: STATE_META.pending.color }}>
            ⏳ {counts.pending}
          </div>
          <div className="vq-kpi-lbl">Pending Runs</div>
        </button>

        {counts.claimed > 0 && (
          <button
            type="button"
            className={`vq-kpi-card card-claimed ${stateFilter === "claimed" ? "active" : ""}`}
            onClick={() => setStateFilter(stateFilter === "claimed" ? "" : "claimed")}
            title="Filter to currently claimed items"
          >
            <div className="vq-kpi-num" style={{ color: STATE_META.claimed.color }}>
              🔒 {counts.claimed}
            </div>
            <div className="vq-kpi-lbl">Claimed by Agent</div>
          </button>
        )}
      </div>

      {/* Filter and Search Bar */}
      <div className="progress-filters">
        <label>
          Target:{" "}
          <select value={targetFilter} onChange={(e) => setTargetFilter(e.target.value)}>
            <option value="">All targets</option>
            {targets.map((t) => (
              <option key={t} value={t}>{t}</option>
            ))}
          </select>
        </label>
        <label>
          Status:{" "}
          <select value={stateFilter} onChange={(e) => setStateFilter(e.target.value)}>
            <option value="">All statuses ({counts.total})</option>
            <option value="validated">✓ Validated ({counts.validated})</option>
            <option value="failed">✕ Failed ({counts.failed})</option>
            <option value="inconclusive">? Inconclusive ({counts.inconclusive})</option>
            <option value="self_reported">⚠ Self-reported ({counts.self_reported})</option>
            <option value="pending">Pending ({counts.pending})</option>
            <option value="claimed">Claimed ({counts.claimed})</option>
            <option value="retired">⛔ Retired ({counts.retired})</option>
          </select>
        </label>
        <label>
          Search:{" "}
          <input
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Issue ref or enqueued by..."
            style={{ minWidth: "200px" }}
          />
        </label>
        {(targetFilter || stateFilter || query) && (
          <button
            type="button"
            onClick={() => {
              setTargetFilter("");
              setStateFilter("");
              setQuery("");
            }}
            className="btn-tiny"
          >
            Reset Filters
          </button>
        )}
      </div>

      {error && <p role="alert" style={{ color: "#dc2626" }}>{error}</p>}

      {!loading && !error && filteredItems.length === 0 && (
        <div className="empty-state-card">
          <p className="muted" style={{ margin: "0.5rem 0" }}>
            No validation items match the active filter.
          </p>
          <p className="muted" style={{ fontSize: "0.85em", margin: 0 }}>
            Enqueue an item using <code>partyline vq enqueue --issue owner/repo#N --target dev-eastus2 --script "..."</code>
          </p>
        </div>
      )}

      {/* Visual Table Grid */}
      {filteredItems.length > 0 && (
        <>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", margin: "0.5rem 0", flexWrap: "wrap", gap: "0.5rem" }}>
            <span className="muted">
              Showing {curPage * pageSize + 1}–{Math.min(filteredItems.length, (curPage + 1) * pageSize)} of {filteredItems.length} items
              {stateFilter && ` (Filtered: ${stateFilter})`}
              {targetFilter && ` (Target: ${targetFilter})`}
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
            <table className="agent-grid vq-table">
              <thead>
                <tr>
                  <th style={{ width: "160px" }}>Issue &amp; Origin</th>
                  <th style={{ width: "120px" }}>Target</th>
                  <th style={{ width: "150px" }}>Validation State</th>
                  <th style={{ width: "140px" }}>Claimed By</th>
                  <th>Script / Command</th>
                  <th style={{ width: "140px" }}>Last Run Outcome</th>
                  <th style={{ width: "130px" }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {pagedItems.map((it) => {
                  const isSelected = selectedItem?.issue_ref === it.issue_ref && selectedItem?.target === it.target;
                  const meta = STATE_META[it.state] || { color: "#94a3b8" };

                  return (
                    <Fragment key={`${it.issue_ref}-${it.target}`}>
                      <tr className={`vq-row ${isSelected ? "row-selected" : ""}`}>
                        {/* Issue Reference with colored state accent indicator */}
                        <td style={{ borderLeft: `4px solid ${meta.color}` }}>
                          <div style={{ display: "flex", alignItems: "center", gap: "0.3rem" }}>
                            <b className="issue-ref-text">{it.issue_ref}</b>
                          </div>
                          {it.pr && (
                            <div style={{ marginTop: "0.15rem" }}>
                              <a href={it.pr} target="_blank" rel="noopener noreferrer" className="pr-link" title="Open PR on GitHub">
                                ↗ PR Link
                              </a>
                            </div>
                          )}
                          <div className="muted" style={{ fontSize: "0.75em", marginTop: "0.2rem" }}>
                            by {it.enqueued_by}
                          </div>
                        </td>

                        {/* Target Environment */}
                        <td>
                          <span className="target-pill mono">{it.target}</span>
                        </td>

                        {/* Prominent State Badge */}
                        <td>
                          {renderStateBadge(it.state, it.last_executed)}
                        </td>

                        {/* Claimed Status */}
                        <td>
                          {it.claimed_by ? (
                            <div className="claimed-agent-pill mono" title={`Claimed by ${it.claimed_by}`}>
                              🔒 {it.claimed_by}
                            </div>
                          ) : (
                            <span className="muted" style={{ fontSize: "0.85em" }}>unclaimed</span>
                          )}
                        </td>

                        {/* Script & Procedure */}
                        <td>
                          {it.script ? (
                            <div className="script-container">
                              <code className="script-code" title={it.script}>{it.script}</code>
                              <button
                                type="button"
                                className="btn-tiny"
                                onClick={() => copyText(it.script!, `script-${it.id}`)}
                                title="Copy validation script command"
                              >
                                {copiedCmd === `script-${it.id}` ? "✓" : "copy"}
                              </button>
                            </div>
                          ) : (
                            <span className="muted">—</span>
                          )}
                          {it.proc && (
                            <div className="proc-subtext">
                              <span className="muted">proc: </span>
                              <span title={it.proc}>{it.proc.split("/").pop()}</span>
                            </div>
                          )}
                        </td>

                        {/* Last Run & Commit */}
                        <td>
                          {it.last_exit_code !== null && it.last_exit_code !== undefined ? (
                            <div>
                              <span
                                className={`tag ${it.last_exit_code === 0 ? "t-done" : "t-blocked"}`}
                                style={{ fontSize: "0.7rem", padding: "0.1rem 0.35rem" }}
                              >
                                Exit {it.last_exit_code} {it.last_exit_code === 0 ? "(PASS)" : "(FAIL)"}
                              </span>
                              {it.last_executed && (
                                <span className="muted" style={{ fontSize: "0.75em", marginLeft: "0.25rem" }}>(exec)</span>
                              )}
                            </div>
                          ) : (
                            <span className="muted" style={{ fontSize: "0.85em" }}>Never executed</span>
                          )}
                          {it.last_commit && (
                            <div className="muted mono" style={{ fontSize: "0.75em", marginTop: "0.15rem" }}>
                              @{it.last_commit.substring(0, 8)}
                            </div>
                          )}
                        </td>

                        {/* Action buttons */}
                        <td>
                          <div style={{ display: "flex", gap: "0.3rem", alignItems: "center" }}>
                            <button
                              type="button"
                              className={`btn-sm ${isSelected ? "btn-active" : ""}`}
                              onClick={() => {
                                if (isSelected) setSelectedItem(null);
                                else setSelectedItem({ issue_ref: it.issue_ref, target: it.target });
                              }}
                              title="Toggle runs and execution output inline"
                            >
                              {isSelected ? "▲ Hide" : "▼ Runs"}
                            </button>
                            <button
                              type="button"
                              className="btn-tiny"
                              onClick={() => copyText(`partyline vq run --issue ${it.issue_ref} --target ${it.target}`, `run-${it.id}`)}
                              title="Copy CLI run command"
                            >
                              {copiedCmd === `run-${it.id}` ? "✓" : "run cmd"}
                            </button>
                          </div>
                        </td>
                      </tr>

                      {/* Inline Run Details Drawer */}
                      {isSelected && (
                        <tr className="vq-inline-row">
                          <td colSpan={7} style={{ padding: "0.75rem 1rem", background: "var(--card)" }}>
                            <div className="vq-details-drawer">
                              <div className="section-header-row" style={{ marginBottom: "0.6rem" }}>
                                <h3 style={{ margin: 0, fontSize: "0.95rem" }}>
                                  Evidence &amp; Runs for <code>{it.issue_ref}</code> on <code>{it.target}</code>
                                </h3>
                                <div style={{ display: "flex", gap: "0.4rem", alignItems: "center" }}>
                                  <button
                                    type="button"
                                    className="btn-tiny"
                                    onClick={() => copyText(`partyline vq run --issue ${it.issue_ref} --target ${it.target}`, `run-inner-${it.id}`)}
                                  >
                                    {copiedCmd === `run-inner-${it.id}` ? "✓ copied" : "copy run command"}
                                  </button>
                                  <button type="button" className="btn-sm" onClick={() => setSelectedItem(null)}>✕ Close</button>
                                </div>
                              </div>

                              {detailsLoading && <p className="muted" style={{ margin: "0.4rem 0" }}>Loading run records…</p>}
                              {detailsError && <p role="alert" style={{ color: "#dc2626" }}>{detailsError}</p>}

                              {itemDetails && (
                                <div>
                                  <div className="vq-details-summary">
                                    <div><b>State:</b> {renderStateBadge(itemDetails.state, itemDetails.last_executed)}</div>
                                    <div><b>Target:</b> <code className="mono">{itemDetails.target}</code></div>
                                    {itemDetails.script && (
                                      <div style={{ gridColumn: "1 / -1" }}>
                                        <b>Validation Script:</b>{" "}
                                        <code className="mono" style={{ display: "inline-block", background: "var(--bg)", padding: "0.2rem 0.5rem", borderRadius: "4px" }}>
                                          {itemDetails.script}
                                        </code>
                                      </div>
                                    )}
                                    {itemDetails.proc && <div><b>Procedure Doc:</b> <code>{itemDetails.proc}</code></div>}
                                    {itemDetails.pr && <div><b>PR:</b> <a href={itemDetails.pr} target="_blank" rel="noreferrer">{itemDetails.pr}</a></div>}
                                  </div>

                                  <h4 style={{ margin: "0.75rem 0 0.4rem" }}>Recorded Runs ({itemDetails.runs?.length || 0})</h4>
                                  {(!itemDetails.runs || itemDetails.runs.length === 0) && (
                                    <p className="muted" style={{ margin: "0.4rem 0" }}>
                                      No run records captured. Execute with <code>partyline vq run --issue {it.issue_ref} --target {it.target}</code>.
                                    </p>
                                  )}

                                  {itemDetails.runs?.map((r) => (
                                    <details key={r.id} className="vq-run-card" open={r.id === itemDetails.runs?.[0]?.id}>
                                      <summary className="vq-run-summary">
                                        <span className={`tag ${r.exit_code === 0 ? "t-done" : "t-blocked"}`}>
                                          Exit {r.exit_code} ({r.exit_code === 0 ? "PASS" : r.exit_code === 1 ? "FAIL" : "INCONCLUSIVE"})
                                        </span>
                                        <b>{r.agent_id}</b>
                                        <span className="muted">{r.executed ? "⚡ Executed by runner" : "✍ Self-reported"}</span>
                                        {r.commit && <span className="mono muted">@{r.commit.substring(0, 8)}</span>}
                                        <time className="muted" style={{ marginLeft: "auto" }}>{new Date(r.created_at).toLocaleString()}</time>
                                      </summary>
                                      <div className="vq-run-body">
                                        {r.output_tail ? (
                                          <pre className="vq-output-tail"><code>{r.output_tail}</code></pre>
                                        ) : (
                                          <p className="muted" style={{ margin: "0.4rem 0" }}>No output captured for this run.</p>
                                        )}
                                      </div>
                                    </details>
                                  ))}
                                </div>
                              )}
                            </div>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>

          {pageCount > 1 && (
            <div className="pager" style={{ marginTop: "0.8rem" }}>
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
        </>
      )}

      {/* CLI Reference Helper */}
      <details style={{ marginTop: "1rem" }}>
        <summary className="muted" style={{ cursor: "pointer", fontSize: "0.85em" }}>
          💡 Validation Queue CLI Reference
        </summary>
        <div className="snippet" style={{ marginTop: "0.4rem" }}>
          <pre><code>{`# 1. Enqueue work awaiting deployed validation:
partyline vq enqueue --issue owner/repo#123 --target dev-eastus2 --script "pytest tests/acceptance.py"

# 2. Claim next pending item atomically:
partyline vq next --target dev-eastus2

# 3. Execute validation script and record exit code + deployed commit:
partyline vq run --issue owner/repo#123 --target dev-eastus2 --commit <sha>`}</code></pre>
        </div>
      </details>
    </section>
  );
}
